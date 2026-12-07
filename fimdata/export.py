"""Turn records into training files.

train.jsonl, valid.jsonl  {"infill", "fim_middle", "outcome"}: the request FIM
             Local sent and what you wrote, for `./fim train`, which trains on
             the middle only (see train_mlx.py for why plain mlx_lm.lora is not
             used). `outcome` (kept, edited, typed something else) lets
             `./fim evaluate` score the places you wrote yourself apart.

The validation split never shares a file with the training split ("file", the
default), or holds the newest samples ("time"). A random split would put
near-identical samples (the same spot completed twice a minute apart) on both
sides and make the validation loss look better than it is.
"""

from __future__ import annotations

import hashlib
import os
from typing import Iterable, List, Optional, Tuple

from .collect import EOT, write_jsonl

# misses the judge looks at; a miss it marks not inferable is dropped with --require-inferable
PAIR_OUTCOMES = {"accepted_edited", "rejected_typed_other"}


def keep(rec: dict, outcomes: Optional[set], require_inferable: bool, require_settled: bool) -> bool:
    if outcomes and rec["outcome"] not in outcomes:
        return False
    if require_settled and rec["final_reason"] not in ("settled", "anchor_changed"):
        return False
    if require_inferable and rec["outcome"] in PAIR_OUTCOMES:
        j = rec.get("judge")
        if not j or not j.get("inferable"):
            return False
    return True


def _h(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def split_valid(recs: List[dict], fraction: float, by: str = "file") -> Tuple[List[dict], List[dict]]:
    """Return (train, valid).

    file: whole files go to valid, picked in a fixed pseudo-random order (hash of
          the path) until about `fraction` of the samples are in valid. A file
          never appears on both sides. At least one file stays in train.
    time: the newest `fraction` of samples by timestamp go to valid.
    """
    if fraction <= 0 or len(recs) < 2:
        return list(recs), []
    target = max(1, round(len(recs) * fraction))
    if by == "time":
        order = sorted(range(len(recs)), key=lambda i: (recs[i].get("timestamp") or 0, i))
        valid_idx = set(order[-target:])
        return ([r for i, r in enumerate(recs) if i not in valid_idx],
                [r for i, r in enumerate(recs) if i in valid_idx])
    if by != "file":
        raise ValueError(f"unknown split {by!r}")
    files: dict = {}
    for r in recs:
        files.setdefault(r.get("filepath") or "", []).append(r)
    if len(files) < 2:
        return list(recs), []
    valid_files = set()
    n = 0
    for f in sorted(files, key=_h):
        if n >= target or len(valid_files) + 1 >= len(files):
            break
        # skip a file that would overshoot by more than half the target, so one
        # big file can't swallow the validation set
        if n + len(files[f]) > target * 1.5:
            continue
        valid_files.add(f)
        n += len(files[f])
    if not valid_files:  # every file is big: take the smallest one
        valid_files.add(min(files, key=lambda f: (len(files[f]), _h(f))))
    return ([r for r in recs if (r.get("filepath") or "") not in valid_files],
            [r for r in recs if (r.get("filepath") or "") in valid_files])


def mlx_row(rec: dict) -> dict:
    # train_mlx rebuilds the prompt exactly as llama-server does (token by token,
    # cut to the same budget), so training sees what the model sees while you code
    return {"infill": rec["infill"], "fim_middle": rec["final"] + EOT, "outcome": rec.get("outcome")}


def export(
    records: Iterable[dict],
    out_dir: str,
    outcomes: Optional[set] = None,
    require_inferable: bool = False,
    require_settled: bool = False,
    valid_fraction: float = 0.1,
    split_by: str = "file",
) -> dict:
    kept: List[dict] = [r for r in records
                        if r.get("infill") is not None and keep(r, outcomes, require_inferable, require_settled)]
    train_recs, valid_recs = split_valid(kept, valid_fraction, split_by)
    write_jsonl(os.path.join(out_dir, "train.jsonl"), [mlx_row(r) for r in train_recs])
    write_jsonl(os.path.join(out_dir, "valid.jsonl"), [mlx_row(r) for r in valid_recs])
    return {"kept": len(kept), "train": len(train_recs), "valid": len(valid_recs),
            "valid_files": len({r.get("filepath") for r in valid_recs}), "split": split_by,
            **({"note": "training needs at least --batch-size samples in valid.jsonl (default 2); "
                        "collect more"}
               if 0 < len(valid_recs) < 4 else {})}
