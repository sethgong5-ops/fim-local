"""Reader for FIM Local's logs.

FIM Local (extension/) writes edits-*.jsonl under its outputDirectory (default
~/fim-edit-logs): one JSON event per line, see extension/recorder.js for the
fields. Besides every edit, the logs hold "suggest" events (each suggestion
shown, with the exact request sent to llama-server) and "accept" events (Tab,
accept line, accept word), so nothing about acceptance has to be guessed.
"""

from __future__ import annotations

import datetime
import glob
import json
import os
import urllib.parse
from dataclasses import dataclass
from typing import List, Optional


@dataclass
class Completion:
    """One suggestion shown in the editor."""
    completion_id: str
    timestamp: str
    filepath: str  # absolute path, forward slashes
    prefix: str  # text before the cursor as sent (input_prefix + prompt)
    suffix: str
    completion: str  # the suggestion (the accepted one, once an accept is logged)
    accepted: bool
    infill: dict  # input_extra/input_prefix/prompt/input_suffix as sent to /infill
    completions: List[str]  # all suggestions returned (n_cmpl)
    ws_tail: bool = False  # cursor line held only spaces/tabs, which the request left out
    shown: Optional[List[str]] = None  # inline items as offered (without the line's indentation)
    accept_kind: Optional[str] = None  # "full" (Tab), "line" or "word" when accepted
    cached: Optional[bool] = None  # served from the extension's cache, not a new request
    hidden: bool = False  # not shown: the model was unsure (completion = what it wrote)
    confidence: Optional[List[Optional[float]]] = None  # lowest token probability on each first line


@dataclass
class Event:
    seq: int
    time: int  # ms
    file: str
    offset: int
    length: int
    text: Optional[str]
    type: str  # open, change, cursor, suggest, accept, ...
    group: Optional[int] = None  # edits from one VS Code change event (multi-cursor)
    data: Optional[dict] = None  # suggest/accept events


def normalise_path(p: str) -> str:
    if p.startswith("file://"):
        p = urllib.parse.unquote(urllib.parse.urlparse(p).path)
    return p.replace("\\", "/")


def _iso(ms: int) -> str:
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def find_edit_logs(root: str) -> List[str]:
    root = os.path.expanduser(root)
    if os.path.isfile(root):
        return [root]
    return sorted(glob.glob(os.path.join(root, "**", "edits-*.jsonl"), recursive=True))


def read_edit_log(path: str) -> List[Event]:
    """Read one FIM Local log (see extension/recorder.js)."""
    events: List[Event] = []
    seq = 0
    chunks: dict = {}  # chunk id -> {"filename", "text"}
    last_req: dict = {}  # file -> previous suggest's full request, for "same"
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                if n == 1:
                    raise ValueError(f"{path}: not a FIM Local log")
                continue  # a line cut short when VS Code quit
            if n == 1 and ev.get("type") != "session":
                raise ValueError(f"{path}: not a FIM Local log (no session line)")
            typ = ev.get("type")
            t = int(ev.get("t") or 0)
            f = normalise_path(ev.get("file") or "")
            if typ == "open":
                last_req.pop(f, None)
                seq += 1
                events.append(Event(seq, t, f, 0, 0, ev.get("text") or "", "open"))
            elif typ == "change":
                g = n
                for c in ev.get("changes") or []:
                    seq += 1
                    events.append(Event(seq, t, f, int(c.get("offset") or 0), int(c.get("length") or 0),
                                        c.get("text") or "", "change", g))
            elif typ == "cursor":
                seq += 1
                events.append(Event(seq, t, f, int(ev.get("offset") or 0), int(ev.get("length") or 0),
                                    None, "cursor"))
            elif typ == "chunk":
                chunks[ev.get("id")] = {"filename": ev.get("file") or "", "text": ev.get("text") or ""}
            elif typ == "suggest":
                req = dict(ev.get("request") or {})
                prev = last_req.get(f) or {}
                if any(k not in prev for k in ev.get("same") or []):
                    continue  # refers to a request we never saw (should not happen)
                for k in ev.get("same") or []:
                    req[k] = prev[k]
                if "input_prefix" not in req or "input_suffix" not in req:
                    continue
                last_req[f] = req
                seq += 1
                events.append(Event(seq, t, f, int(ev.get("offset") or 0), 0, None, "suggest", data={
                    "id": f"{os.path.basename(path)}:{ev.get('id')}",
                    "input_prefix": req["input_prefix"],
                    "input_suffix": req["input_suffix"],
                    "prompt": req.get("prompt") or "",
                    "input_extra": [chunks[i] for i in req.get("extra") or [] if i in chunks],
                    "completions": [c for c in ev.get("completions") or [] if isinstance(c, str)],
                    "shown": [c for c in ev.get("shown") or [] if isinstance(c, str)],
                    "cached": bool(ev.get("cached")),
                    "hidden": bool(ev.get("hidden")),
                    "confidence": ev.get("confidence") if isinstance(ev.get("confidence"), list) else None,
                }))
            elif typ == "accept":
                seq += 1
                events.append(Event(seq, t, f, 0, 0, None, "accept", data={
                    "id": f"{os.path.basename(path)}:{ev.get('id')}",
                    "kind": ev.get("kind"),
                    "index": ev.get("index"),
                    "text": ev.get("text"),
                }))
            else:
                if typ == "pause":
                    last_req.clear()
                elif typ == "close":
                    last_req.pop(f, None)
                seq += 1
                events.append(Event(seq, t, f, 0, 0, None, typ or "other"))
    return events


def suggestion_from_event(e: Event) -> Optional[Completion]:
    """A Completion for a FIM Local suggest event (accepted=False until an accept event)."""
    d = e.data or {}
    comps = d.get("completions") or []
    if not any(c.strip() for c in comps):
        return None
    prompt = d.get("prompt") or ""
    return Completion(
        completion_id=d["id"],
        timestamp=_iso(e.time),
        filepath=e.file,
        prefix=d["input_prefix"] + prompt,
        suffix=d["input_suffix"],
        completion=next(c for c in comps if c.strip()),
        accepted=False,
        infill={"input_extra": d.get("input_extra") or [], "input_prefix": d["input_prefix"],
                "prompt": prompt, "input_suffix": d["input_suffix"]},
        completions=comps,
        ws_tail=(prompt == ""),
        shown=d.get("shown"),
        cached=d.get("cached"),
        hidden=bool(d.get("hidden")),
        confidence=d.get("confidence"),
    )


def is_code_file_event(e: Event) -> bool:
    """Editor events on real files; terminal and extension-log rows are skipped."""
    if e.type.startswith("terminal") or e.file == "TERMINAL" or not e.file:
        return False
    if e.file.startswith("extension-output-") or e.file.startswith("output:"):
        return False
    return True
