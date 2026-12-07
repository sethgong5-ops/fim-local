"""Compare completion models on held-out samples, the way the editor would ask them.

    ./fim evaluate --data out/train A.gguf [B.gguf ...]

Each model is started in turn on a free 127.0.0.1 port with the same settings
as the completion server. Every sample in valid.jsonl is sent as it was sent
while you coded (/infill), greedily, and the answer is compared with what you actually wrote:

  exact       share of samples where the suggestion, cut to as many lines as
              you wrote, equals your code (trailing spaces aside)
  similarity  mean character similarity (difflib ratio) of the same
  same        how many answers the judge model found do the same as your code
              though written differently (`!a.length` for `a.length === 0`);
              these count as exactly right (./fim auto, unless --no-judge)
  own         the same two, only on samples where you wrote something other
              than the suggestion you were shown. Where you kept a suggestion,
              the right answer is that model's own words, so the model that
              made it scores well there for free; `own` is the fair comparison
              with the model that completes your code day to day.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import sys
from typing import Callable, Dict, List, Optional

from . import servers
from .collect import EOT
from .serve import completion_command

N_PREDICT = 128
# outcomes where what you wrote is not the suggestion you were shown
OWN_OUTCOMES = {"accepted_edited", "rejected_typed_other"}


def load_valid(data_dir: str) -> List[dict]:
    path = os.path.join(data_dir, "valid.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def target(row: dict) -> str:
    m = row["fim_middle"]
    return m[: -len(EOT)] if m.endswith(EOT) else m


def request(row: dict, n_predict: int = N_PREDICT) -> tuple:
    inf = row["infill"]
    return "/infill", {"n_predict": n_predict, "top_k": 1, "cache_prompt": True, "samplers": ["top_k", "infill"],
                       "input_prefix": inf.get("input_prefix") or "", "input_suffix": inf.get("input_suffix") or "",
                       "input_extra": inf.get("input_extra") or [], "prompt": inf.get("prompt") or ""}


def cut(generated: str, wanted: str) -> str:
    """The answer cut to as many lines as you wrote, trailing spaces dropped."""
    n = max(1, len(wanted.split("\n")))
    return "\n".join(generated.split("\n")[:n]).rstrip()


def compare(generated: str, wanted: str, same: bool = False) -> Dict[str, float]:
    c = cut(generated, wanted)
    if same or c == wanted.rstrip():
        return {"exact": 1.0, "similarity": 1.0, "same": 0.0 if c == wanted.rstrip() else 1.0}
    return {"exact": 0.0, "similarity": difflib.SequenceMatcher(None, c, wanted.rstrip()).ratio(), "same": 0.0}


def _mean(cs: List[Dict[str, float]]) -> Dict[str, float]:
    if not cs:
        return {"n": 0, "exact": 0.0, "similarity": 0.0, "same": 0}
    return {"n": len(cs), "exact": round(sum(c["exact"] for c in cs) / len(cs), 4),
            "similarity": round(sum(c["similarity"] for c in cs) / len(cs), 4),
            "same": int(sum(c.get("same", 0) for c in cs))}


def misses(rows: List[dict], answers: List[str]) -> List[tuple]:
    """(row index, cut answer) for each answer that is not your code letter for letter."""
    out = []
    for i, (row, a) in enumerate(zip(rows, answers)):
        c = cut(a, target(row))
        if c.strip() and c != target(row).rstrip():
            out.append((i, c))
    return out


def generate(rows: List[dict], call: Callable[[str, dict], str]) -> List[str]:
    answers = []
    for row in rows:
        path, body = request(row)
        answers.append(call(path, body))
    return answers


def score_answers(rows: List[dict], answers: List[str], same: Optional[Dict[tuple, bool]] = None) -> Dict:
    """same: {(row index, cut answer): True} for answers the judge found equivalent."""
    same = same or {}
    cs = [compare(a, target(row), same.get((i, cut(a, target(row))), False))
          for i, (row, a) in enumerate(zip(rows, answers))]
    own = [c for c, row in zip(cs, rows) if row.get("outcome") in OWN_OUTCOMES]
    return {**_mean(cs), "own": _mean(own)}


def score(rows: List[dict], call: Callable[[str, dict], str]) -> Dict:
    return score_answers(rows, generate(rows, call))


def generate_model(model: str, rows: List[dict], log_path: str = None) -> List[str]:
    """Start the model on its own, ask it every sample, stop it."""
    server = servers.find_llama_server()
    if not server:
        raise SystemExit("llama-server not found: run scripts/setup.sh")
    port = servers.free_port()
    cmd = completion_command(server, model, port) + ["-np", "1"]
    with servers.Server(cmd, port, log_path):
        return generate(rows, lambda path, body: servers.post(port, path, body).get("content", ""))


def evaluate_model(model: str, rows: List[dict], log_path: str = None) -> Dict[str, float]:
    return score_answers(rows, generate_model(model, rows, log_path))


def better(new: Dict[str, float], old: Dict[str, float], min_gain: float = 0.005) -> bool:
    """The new model wins if it is at least as often exactly right and clearly closer on average."""
    return new["exact"] >= old["exact"] and new["similarity"] >= old["similarity"] + min_gain


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="fim evaluate", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("models", nargs="+")
    ap.add_argument("--data", default="out/train", help="folder with valid.jsonl")
    a = ap.parse_args(argv)
    rows = load_valid(a.data)
    if not rows:
        print(f"no samples in {a.data}/valid.jsonl", file=sys.stderr)
        return 2
    for m in a.models:
        print(json.dumps({"model": m, **evaluate_model(m, rows)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
