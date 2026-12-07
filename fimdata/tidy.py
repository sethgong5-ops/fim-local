"""Tidy the records by hand, once your code has settled (for example after a push).

    ./fim tidy [--no-judge]

1. collect  pair everything in ~/fim-edit-logs into records
2. check    a record whose answer (the suggestion you kept, or what you wrote)
            no longer appears in its file is dropped for good: you changed it
            later, so it is not how you write any more. Spaces and line breaks
            don't count. Nothing is ever replaced, only dropped. The files are
            read on this machine and nothing is sent anywhere.
3. judge    the judge model (Qwen4-35B-A3B) looks at the kept misses it hasn't
            seen before (skip with --no-judge). The completion server is
            stopped meanwhile and started again at the end.

`./fim auto`, and the nightly run if you installed it, trains only on records
that a tidy kept. Records that came in since the last tidy wait for the next.
Which records were kept or dropped: out/auto/tidy.json.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Callable, Dict, List, Optional, Tuple

STATE = "tidy.json"


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


def read_file(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def still_there(rec: dict, files: Dict[str, Optional[str]], read: Callable[[str], Optional[str]] = read_file) -> bool:
    """Whether the record's answer still appears in its file (spaces and line breaks ignored)."""
    want = _norm(rec.get("final") or "")
    if not want:
        return True
    path = rec.get("filepath") or ""
    if path not in files:
        text = read(path)
        files[path] = None if text is None else _norm(text)
    text = files[path]
    return text is not None and want in text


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
          read: Callable[[str], Optional[str]] = read_file) -> Tuple[List[dict], dict, int]:
    """Returns the kept records, the new state and how many were dropped this time."""
    dropped = set((state or {}).get("dropped", []))
    files: Dict[str, Optional[str]] = {}
    kept, newly = [], 0
    for r in records:
        k = key(r)
        if k in dropped:
            continue
        if still_there(r, files, read):
            kept.append(r)
        else:
            dropped.add(k)
            newly += 1
    new_state = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "kept": sorted(key(r) for r in kept),
                 "dropped": sorted(dropped)}
    return kept, new_state, newly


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
    ap.add_argument("--no-judge", action="store_true", help="only drop the changed ones, skip the judge model")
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
