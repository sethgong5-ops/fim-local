"""Pair each suggestion FIM Local showed with what you ended up writing there.

The log holds every edit, every suggestion with the cursor offset at which it
was shown, and every accept. Replaying the edits to that moment gives the text
around the cursor; from then on two positions are tracked through every edit:

    p = end of the text before the suggestion, q = start of the text after it.

Edits between p and q are what ended up "in the hole". Tracking is by edit
offsets, not line numbers, so lines added above or below do not matter. The
result is final when the hole has not changed for `settle_ms`, when an edit
touches the text right around it (you moved on and rewrote the surroundings),
when the file is reloaded with different text, or when the recording ends.
"""

from __future__ import annotations

import difflib
import json
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from . import secrets
from .sources import Completion, Event, find_edit_logs, is_code_file_event, read_edit_log, suggestion_from_event

PREFIX_ANCHOR = 200
SUFFIX_ANCHOR = 100
FIM_PREFIX, FIM_SUFFIX, FIM_MIDDLE, EOT = "<|fim_prefix|>", "<|fim_suffix|>", "<|fim_middle|>", "<|endoftext|>"


# ---------------------------------------------------------------- utf-16 ----

def _has_astral(s: str) -> bool:
    return any(ord(ch) > 0xFFFF for ch in s)


def utf16_to_index(doc: str, off: int, astral: bool) -> int:
    """VS Code offsets count UTF-16 code units; Python indexes code points."""
    if not astral:
        return min(off, len(doc))
    units = 0
    for i, ch in enumerate(doc):
        if units >= off:
            return i
        units += 2 if ord(ch) > 0xFFFF else 1
    return len(doc)


# ---------------------------------------------------------------- tracking --

def suffix_anchor(suffix: str) -> str:
    """First line of the suffix plus the next line, capped."""
    lines = suffix.split("\n")
    a = "\n".join(lines[:2])
    return a[:SUFFIX_ANCHOR]


@dataclass
class Tracker:
    c: Completion
    file: str
    csv: str
    pa: str
    sa: str
    p: int
    q: int
    request_time: int
    last_change: int
    edits_in_hole: int = 0
    reason: Optional[str] = None
    middle: Optional[str] = None
    done: bool = False
    cur_rel: int = 0  # cursor - p at the request (>0 when the hole starts at the line's indentation)
    nested: bool = False  # requested inside another suggestion's hole
    superseded: bool = False  # the same spot asked again (e.g. switching suggestions) and that one accepted

    def apply(self, s: int, e: int, ins: str, now: int, doc_before: str) -> None:
        """Update for a replacement of doc[s:e] by ins (Python indices)."""
        if self.done:
            return
        delta = len(ins) - (e - s)
        lpa, lsa = len(self.pa), len(self.sa)
        if e <= self.p - lpa and not (lpa == 0 and s == e == self.p):  # before the prefix anchor
            self.p += delta
            self.q += delta
        elif s < self.p:  # touches the prefix anchor
            self.finish(doc_before, "anchor_changed")
        elif e <= self.q:  # inside the hole (incl. typing at p or at q)
            self.q += delta
            self.last_change = now
            self.edits_in_hole += 1
        elif s < self.q + lsa or s < self.q:  # touches the suffix anchor
            self.finish(doc_before, "anchor_changed")
        # else: after the suffix anchor, nothing to do

    def finish(self, doc: str, reason: str) -> None:
        if self.done:
            return
        self.middle = doc[self.p:self.q]
        self.reason = reason
        self.done = True


# ---------------------------------------------------------------- labels ----

def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def truncate_to_completion_lines(middle: str, completion: str) -> (str, bool):
    k = max(completion.count("\n") + 1, 1)
    lines = middle.split("\n")
    if len(lines) <= k:
        return middle, False
    return "\n".join(lines[:k]), True


def outcome(accepted: bool, middle: str, completion: str) -> str:
    m, c = middle.rstrip(), completion.rstrip()
    if not m.strip():
        return "empty"
    if m == c:
        return "accepted_kept" if accepted else "rejected_but_typed_same"
    return "accepted_edited" if accepted else "rejected_typed_other"


INFILL_REPO, INFILL_SEP = "<|repo_name|>", "<|file_sep|>"


def render_infill(infill: dict) -> str:
    """The prompt llama-server builds from an /infill request for Qwen2.5-Coder
    (repo-level FIM pattern), before it cuts it to fit its batch and context."""
    parts = [INFILL_REPO, "myproject\n"]
    for ch in infill.get("input_extra") or []:
        parts += [INFILL_SEP, (ch.get("filename") or "tmp") + "\n", ch.get("text") or ""]
    parts += [INFILL_SEP, "filename\n", FIM_PREFIX, infill.get("input_prefix") or "",
              infill.get("prompt") or "", FIM_SUFFIX, infill.get("input_suffix") or "", FIM_MIDDLE]
    return "".join(parts)


# ---------------------------------------------------------------- replay ----

@dataclass
class Stats:
    log_files: int = 0
    suggested: int = 0  # suggestions shown, and ones held back as unsure
    hidden: int = 0  # records whose suggestion was held back as unsure
    hidden_typed_same: int = 0  # ... where you then wrote exactly what was held back (the bar may be too high)
    suggest_unmatched: int = 0  # ... whose request did not fit the text at that point
    accepts_logged: int = 0
    skipped_duplicate: int = 0  # shown while typing inside another suggestion's spot, not accepted,
    #                             or shown again at the same spot where a later one was accepted
    skipped_excluded_path: int = 0
    dropped_secret: int = 0
    dropped_empty: int = 0
    kept: int = 0
    by_outcome: Dict[str, int] = field(default_factory=dict)
    by_reason: Dict[str, int] = field(default_factory=dict)


def _steps(events: List[Event]):
    """Group consecutive content edits of the same file at the same time
    (multi-cursor) so they can be applied highest offset first."""
    i = 0
    while i < len(events):
        e = events[i]
        if e.type == "change":
            group = [e]
            j = i + 1
            while (
                j < len(events)
                and events[j].type == "change"
                and events[j].file == e.file
                and (events[j].group == e.group if e.group is not None else events[j].time == e.time)
            ):
                group.append(events[j])
                j += 1
            yield "edit", group
            i = j
        else:
            yield "other", [e]
            i += 1


def replay(path: str, events: List[Event], settle_ms: int, max_age_ms: int, dedupe: bool,
           stats: Stats, latest: Optional[Dict[str, Tuple[int, str]]] = None) -> List[Tracker]:
    """latest, if given, gets each file's text at the end of this log, where this log
    touched the file later than the one already there: {file: (time, text)}."""
    docs: Dict[str, str] = {}
    touched: Dict[str, int] = {}
    astral: Dict[str, bool] = {}
    suggested: Dict[str, Completion] = {}
    active: List[Tracker] = []
    finished: List[Tracker] = []

    def sweep(now: int) -> None:
        for t in active:
            if t.done:
                continue
            if now - t.last_change >= settle_ms:
                t.finish(docs[t.file], "settled")
            elif now - t.request_time >= max_age_ms:
                t.finish(docs[t.file], "max_age")
        for t in [t for t in active if t.done]:
            active.remove(t)
            finished.append(t)

    def hole_start(c: Completion, doc: str, cursor: int) -> Optional[int]:
        """Where the hole starts, if the request fits the text at the cursor."""
        pa = c.prefix[-PREFIX_ANCHOR:]
        sa = suffix_anchor(c.suffix)
        if not pa and not sa:
            return None
        k = cursor
        if c.ws_tail:  # the request left out the indentation before the cursor
            while k > 0 and doc[k - 1] in " \t":
                k -= 1
        if doc[cursor:cursor + len(sa)] != sa:
            return None
        if doc[max(0, k - len(pa)):k] != pa:
            # On the first line llama.vscode's prompt still has input_prefix "\n"
            # (an empty list of lines joined, plus "\n").
            if not (pa == c.prefix and pa.startswith("\n") and doc[:k] == pa[1:]):
                return None
        return k

    for kind, group in _steps(events):
        now = group[0].time
        sweep(now)
        e = group[0]
        if not is_code_file_event(e):
            continue
        f = e.file
        if e.type == "open":
            if f in docs and docs[f] != e.text:
                for t in active:
                    if t.file == f:
                        t.finish(docs[f], "file_reloaded")
            docs[f] = e.text or ""
            astral[f] = _has_astral(docs[f])
            touched[f] = now
            continue
        if f not in docs:
            continue  # no full snapshot of this file yet
        if kind == "edit":
            for ch in sorted(group, key=lambda x: x.offset, reverse=True):
                doc = docs[f]
                s = utf16_to_index(doc, ch.offset, astral[f])
                end = utf16_to_index(doc, ch.offset + ch.length, astral[f])
                ins = ch.text or ""
                for t in active:
                    if t.file == f:
                        t.apply(s, end, ins, now, doc)
                docs[f] = doc[:s] + ins + doc[end:]
                if not astral[f] and _has_astral(ins):
                    astral[f] = True
            touched[f] = now
        elif e.type == "suggest":
            c = suggestion_from_event(e)
            if c is None:
                continue
            stats.suggested += 1
            doc = docs[f]
            cursor = utf16_to_index(doc, e.offset, astral[f])
            p = hole_start(c, doc, cursor)
            if p is None:
                stats.suggest_unmatched += 1
                continue
            suggested[c.completion_id] = c
            if secrets.excluded_path(f):
                stats.skipped_excluded_path += 1
                continue
            # Shown inside another suggestion's hole (typing on with a suggestion
            # showing): kept only if it turns out to be accepted.
            nested = dedupe and any(
                t.c.completion_id != c.completion_id and t.file == f and not t.done and t.p <= cursor <= t.q
                for t in active)
            active.append(Tracker(c=c, file=f, csv=path, pa=c.prefix[-PREFIX_ANCHOR:], sa=suffix_anchor(c.suffix),
                                  p=p, q=cursor, request_time=now, last_change=now, cur_rel=cursor - p,
                                  nested=nested))
        elif e.type == "accept":
            d = e.data or {}
            c = suggested.get(d.get("id"))
            if c is None:
                continue
            stats.accepts_logged += 1
            c.accepted = True
            c.accept_kind = d.get("kind")
            idx = d.get("index")
            if isinstance(idx, int) and 0 <= idx < len(c.completions):
                c.completion = c.completions[idx]
            # Switching suggestions (Alt+]) asks again at the same spot; the earlier,
            # unaccepted showing is the same choice, not a suggestion you typed over.
            for t in active:
                if (not t.done and t.c is not c and not t.c.accepted and t.file == f
                        and t.c.prefix == c.prefix and t.c.suffix == c.suffix):
                    t.superseded = True

    for t in active:
        t.finish(docs[t.file], "recording_end")
        finished.append(t)
    if latest is not None:
        for f, text in docs.items():
            if f not in latest or touched.get(f, 0) >= latest[f][0]:
                latest[f] = (touched.get(f, 0), text)
    return finished


def to_record(t: Tracker) -> dict:
    c = t.c
    middle_full = t.middle or ""
    middle, truncated = truncate_to_completion_lines(middle_full, c.completion)
    rec = {
        "completion_id": c.completion_id,
        "timestamp": c.timestamp,
        "filepath": c.filepath or t.file,
        "logged_file": t.file,  # the file's name in the log
        "accepted": c.accepted,
        "accept_kind": c.accept_kind,
        "outcome": outcome(c.accepted, middle, c.completion),
        "shared_prefix_chars": _common_prefix(middle, c.completion),
        "similarity": round(difflib.SequenceMatcher(None, middle, c.completion).ratio(), 3),
        "final_reason": t.reason,
        "seconds_to_final": round((t.last_change - t.request_time) / 1000, 1),
        "edits_in_hole": t.edits_in_hole,
        "truncated": truncated,
        "prompt": render_infill(c.infill),
        "completion": c.completion,
        "final": middle,
        "final_untruncated": middle_full,
        "log_file": os.path.basename(t.csv),
        "nested": t.nested,
        "shown": c.shown,
        "cached": c.cached,
        "hidden": c.hidden,
        "confidence": c.confidence,
        "infill": c.infill,
        "completions": c.completions,
        "indent_in_hole": t.cur_rel,  # leading indentation that was on the line already
    }
    return rec


def collect(edits_dir: str, settle_s: float = 30, max_age_s: float = 600,
            dedupe: bool = True, latest: Optional[Dict[str, Tuple[int, str]]] = None) -> (List[dict], Stats):
    """latest, if given, gets each file's newest text in the logs (see replay)."""
    stats = Stats()
    records: List[dict] = []
    for path in find_edit_logs(edits_dir):
        try:
            events = read_edit_log(path)
        except (ValueError, UnicodeDecodeError):
            continue
        stats.log_files += 1
        for t in replay(path, events, int(settle_s * 1000), int(max_age_s * 1000), dedupe, stats, latest):
            rec = to_record(t)
            if (t.nested and not rec["accepted"]) or t.superseded:
                stats.skipped_duplicate += 1  # typed over while another suggestion's hole was open
                continue
            stats.by_reason[rec["final_reason"]] = stats.by_reason.get(rec["final_reason"], 0) + 1
            if rec["outcome"] == "empty":
                stats.dropped_empty += 1
                continue
            if secrets.find_secret([rec["prompt"], rec["completion"], rec["final_untruncated"]]):
                stats.dropped_secret += 1
                continue
            stats.by_outcome[rec["outcome"]] = stats.by_outcome.get(rec["outcome"], 0) + 1
            if rec["hidden"]:
                stats.hidden += 1
                stats.hidden_typed_same += rec["outcome"] == "rejected_but_typed_same"
            records.append(rec)
    stats.kept = len(records)
    records.sort(key=lambda r: r["timestamp"])
    return records, stats


def write_jsonl(path: str, rows) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
