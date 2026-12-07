"""Tidy the records by hand, once your code has settled (for example after a push).

    ./fim tidy [--no-judge]

1. collect  pair everything in ~/fim-edit-logs into records. The logs hold every
            edit, so they also give each file's newest text.
2. check    a record whose answer (the suggestion you kept, or what you wrote)
            is still in its file's newest text is kept (spaces and line breaks
            don't count).
3. changed  where the answer is gone, the judge model (Qwen4-35B-A3B) gets the
            answer with the code around it then, and the same file now. Code
            changes for many reasons (a TODO done and removed, the feature
            changed, a refactor, a tool or an agent); those keep the record. It
            is dropped only when the same code was rewritten to say the same
            thing another way: a style fix or a correction. Dropped records stay
            dropped. Without the judge model they wait for the next tidy.
4. judge    the judge model looks at the kept misses it hasn't seen before
            (inferable or not). Skip 3 and 4 with --no-judge.

The completion server is stopped while the judge model runs and started again
at the end. Everything stays on this machine. `./fim auto`, and the nightly run
if you installed it, trains only on records that a tidy kept; records that came
in since the last tidy wait for the next. Kept and dropped: out/auto/tidy.json.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Callable, Dict, List, Optional, Tuple

STATE = "tidy.json"
WINDOW = 16000  # chars of the file now that the judge model sees

SYSTEM = (
    "You pick training data that shows how one developer writes code. You get code the "
    "developer wrote at some point, with the code around it then, and the same file as it "
    "is now; that code is no longer in it word for word. Code changes later for many "
    "reasons: a TODO was done and removed, the feature changed, code was moved, split or "
    "deleted, a tool or an AI agent refactored it. None of those mean the original was "
    "badly written: keep it. Drop it only if the same code is still there in spirit but "
    "rewritten to do the same thing in another way, i.e. its style was changed or a "
    "mistake in it was fixed. If you cannot find where it was, keep it. Answer with JSON "
    'only: {"keep": true|false, "reason": "<one short sentence>"}'
)


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


def newest_text(rec: dict, latest: Dict[str, Tuple[int, str]]) -> Optional[str]:
    hit = latest.get(rec.get("logged_file") or "") or latest.get(rec.get("filepath") or "")
    return hit[1] if hit else None


def still_there(rec: dict, text: Optional[str], cache: Dict[int, str]) -> bool:
    """Whether the record's answer is in the file's newest text (spaces and line
    breaks ignored). Unknown text counts as still there."""
    want = _norm(rec.get("final") or "")
    if not want or text is None:
        return True
    if id(text) not in cache:
        cache[id(text)] = _norm(text)
    return want in cache[id(text)]


def window(text: str, rec: dict, size: int = WINDOW) -> Optional[str]:
    """The part of the file now around where the answer was, or None if not found."""
    if len(text) <= size:
        return text
    inf = rec.get("infill") or {}
    before = [l.strip() for l in (inf.get("input_prefix") or "").split("\n") if len(l.strip()) >= 8]
    after = [l.strip() for l in (inf.get("input_suffix") or "").split("\n") if len(l.strip()) >= 8]
    for line in before[::-1][:5] + after[:5]:
        i = text.find(line)
        if i >= 0:
            lo = max(0, min(i - size // 2, len(text) - size))
            return text[lo:lo + size]
    return None


def messages(rec: dict, now: str) -> list:
    inf = rec.get("infill") or {}
    user = (
        "=== CODE BEFORE IT, THEN ===\n" + (inf.get("input_prefix") or "")[-3000:] +
        "\n=== WHAT THE DEVELOPER WROTE ===\n" + (rec.get("final") or "") +
        "\n=== CODE AFTER IT, THEN ===\n" + (inf.get("input_suffix") or "")[:1500] +
        "\n=== THE SAME FILE NOW ===\n" + now +
        "\n=== END ===\nKeep this as an example of how the developer writes?"
    )
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def parse_keep(text: str) -> Optional[dict]:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    m = re.search(r"\{.*\}", text, flags=re.S)
    if not m:
        return None
    try:
        v = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(v.get("keep"), bool):
        return None
    return {"keep": v["keep"], "reason": str(v.get("reason", ""))[:300]}


def load(auto_dir: str) -> Optional[dict]:
    path = os.path.join(auto_dir, STATE)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save(auto_dir: str, state: dict) -> None:
    os.makedirs(auto_dir, exist_ok=True)
    path = os.path.join(auto_dir, STATE)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1)
    os.replace(path + ".tmp", path)


def check(records: List[dict], state: Optional[dict], key: Callable[[dict], str],
          latest: Dict[str, Tuple[int, str]]) -> Tuple[List[dict], List[dict]]:
    """Returns the records kept as they are and the changed ones for the judge model.
    Records dropped before, or kept by the judge model before, are not asked again."""
    dropped = set((state or {}).get("dropped", []))
    kept_by_judge = set((state or {}).get("kept_changed", []))
    cache: Dict[int, str] = {}
    kept, changed = [], []
    for r in records:
        k = key(r)
        if k in dropped:
            continue
        if k in kept_by_judge or still_there(r, newest_text(r, latest), cache):
            kept.append(r)
        else:
            changed.append(r)
    return kept, changed


def decide(changed: List[dict], latest: Dict[str, Tuple[int, str]],
           chat: Callable[[list], str]) -> Dict[int, Optional[dict]]:
    """Asks the judge model about each changed record: {id(record): verdict or None}."""
    out: Dict[int, Optional[dict]] = {}
    for r in changed:
        now = window(newest_text(r, latest) or "", r)
        if now is None:
            out[id(r)] = {"keep": True, "reason": "the spot was not found in the file now"}
            continue
        verdict = None
        for _ in range(2):
            verdict = parse_keep(chat(messages(r, now)))
            if verdict:
                break
        out[id(r)] = verdict
    return out


def new_state(state: Optional[dict], key: Callable[[dict], str], kept: List[dict],
              changed: List[dict], verdicts: Dict[int, Optional[dict]]) -> Tuple[dict, List[dict], int]:
    """Applies the verdicts. Returns the new state, all kept records and how many were
    dropped now. Changed records with no verdict wait for the next tidy."""
    dropped = set((state or {}).get("dropped", []))
    kept_changed = set((state or {}).get("kept_changed", []))
    all_kept, newly = list(kept), 0
    for r in changed:
        v = verdicts.get(id(r))
        if v is None:
            continue
        if v["keep"]:
            kept_changed.add(key(r))
            all_kept.append(r)
        else:
            dropped.add(key(r))
            newly += 1
    st = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "kept": sorted(key(r) for r in all_kept),
          "kept_changed": sorted(kept_changed), "dropped": sorted(dropped)}
    return st, all_kept, newly


def tidied(records: List[dict], state: Optional[dict], key: Callable[[dict], str]) -> List[dict]:
    """The records the last tidy kept."""
    if not state:
        return []
    kept = set(state.get("kept", []))
    return [r for r in records if key(r) in kept]


def parser():
    import argparse
    from . import auto
    ap = argparse.ArgumentParser(prog="fim tidy", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--edits-dir", default="~/fim-edit-logs", help="FIM Local's log folder")
    ap.add_argument("--no-judge", action="store_true",
                    help="skip the judge model: changed records then wait for a tidy with it")
    ap.add_argument("--judge-quant", default=os.environ.get("JUDGE_QUANT", "UD-IQ4_XS"))
    ap.add_argument("--keep-completion", action="store_true", help="leave the completion server running")
    ap.add_argument("--auto-dir", default=auto.AUTO_DIR)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    from . import auto
    a = parser().parse_args(argv)
    return auto.locked(a, lambda: auto.Round(a, [], kind="tidy").tidy())


if __name__ == "__main__":
    import sys
    sys.exit(main())
