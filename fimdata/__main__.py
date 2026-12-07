"""./fim <command> [options]   (./fim <command> --help for each)

Day to day:
  serve      start / stop / status of the completion server FIM Local talks to
  tidy       by hand, once your code has settled: the judge model drops answers you rewrote in another style
  auto       one full round on the tidied records: fine-tune the 7B, compare with the 30B
  schedule   run `auto` every night with launchd (off until you install it)

The steps of a round, to run by hand:
  collect    pair FIM Local's suggestions with what you wrote -> out/records.jsonl
  judge      optional: the judge model marks misses it could not have guessed
  export     records -> out/train/train.jsonl and valid.jsonl
  train      LoRA fine-tune, fuse, convert to GGUF
  evaluate   compare models on the held-out samples
  judge-server  start the judge model by hand (to try it or read its errors)
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib
import json
import subprocess
import sys
import urllib.parse

from . import collect as collect_mod
from . import export as export_mod
from . import judge as judge_mod

# commands whose module has its own argument parser
DELEGATED = {
    "serve": "serve",
    "auto": "auto",
    "tidy": "tidy",
    "schedule": "schedule",
    "train": "finetune",
    "evaluate": "evaluate",
    "judge-server": "judge_server",
}


def _read_jsonl(path):
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="fim", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="command")
    for name in DELEGATED:
        sub.add_parser(name, add_help=False)

    c = sub.add_parser("collect", help="pair suggestions with what you wrote into records.jsonl")
    c.add_argument("--edits-dir", default="~/fim-edit-logs", help="FIM Local's log folder")
    c.add_argument("-o", "--out", default="out/records.jsonl")
    c.add_argument("--settle", type=float, default=30, help="seconds without change before the hole counts as final")
    c.add_argument("--max-age", type=float, default=600, help="stop following a suggestion after this many seconds")
    c.add_argument("--keep-all", action="store_true",
                   help="keep every suggestion, even repeats while typing in the same spot")

    j = sub.add_parser("judge", help="optional: ask the judge model which misses were avoidable")
    j.add_argument("records", nargs="?", default="out/records.jsonl")
    j.add_argument("-o", "--out", default="out/records.judged.jsonl")
    j.add_argument("--serve", action="store_true",
                   help="start the judge model on 127.0.0.1 first and stop it when done")
    j.add_argument("--endpoint", default="http://127.0.0.1:8080/v1", help="OpenAI-compatible base URL")
    j.add_argument("--model", default="qwen4-judge")
    j.add_argument("--allow-remote", action="store_true")

    e = sub.add_parser("export", help="write train.jsonl and valid.jsonl")
    e.add_argument("records", nargs="?", default="out/records.jsonl")
    e.add_argument("-o", "--out", default="out/train")
    e.add_argument("--outcomes", default="", help="comma list, e.g. accepted_edited,rejected_typed_other")
    e.add_argument("--require-inferable", action="store_true",
                   help="drop misses the judge marked not inferable or could not judge")
    e.add_argument("--require-settled", action="store_true",
                   help="drop records cut off by max-age, reloads or end of recording")
    e.add_argument("--valid", type=float, default=0.1, help="share of samples held out for validation")
    e.add_argument("--split", choices=["file", "time"], default="file",
                   help="file: no file on both sides (default); time: newest samples held out")
    return ap


def _judge(a) -> int:
    judge_mod.check_endpoint(a.endpoint, a.allow_remote)
    proc = None
    if a.serve:
        from . import judge_server
        port = urllib.parse.urlparse(a.endpoint).port or 8080
        cmd = judge_server.resolve(judge_server.parser().parse_args(["--port", str(port)]))
        print("starting: " + " ".join(cmd), file=sys.stderr)
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not judge_server.wait_ready(port, proc):
            proc.terminate()
            print("The judge model did not start. Run `./fim judge-server` to see its errors.", file=sys.stderr)
            return 2
    try:
        chat = judge_mod.http_chat(a.endpoint, a.model)
        out = judge_mod.judge_records(_read_jsonl(a.records), chat, log=lambda s: print(s, file=sys.stderr))
        collect_mod.write_jsonl(a.out, out)
    finally:
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in DELEGATED:
        mod = importlib.import_module("." + DELEGATED[argv[0]], __package__)
        return mod.main(argv[1:]) or 0

    a = _parser().parse_args(argv)
    if a.cmd == "collect":
        records, stats = collect_mod.collect(a.edits_dir, a.settle, a.max_age, not a.keep_all)
        collect_mod.write_jsonl(a.out, records)
        print(json.dumps(dataclasses.asdict(stats), ensure_ascii=False, indent=2))
        if stats.log_files == 0:
            print(f"No FIM Local logs (edits-*.jsonl) in {a.edits_dir}. Is FIM Local installed and recording?",
                  file=sys.stderr)
        return 0
    if a.cmd == "judge":
        return _judge(a)
    if a.cmd == "export":
        outcomes = {x.strip() for x in a.outcomes.split(",") if x.strip()} or None
        res = export_mod.export(
            list(_read_jsonl(a.records)), a.out, outcomes, a.require_inferable, a.require_settled, a.valid, a.split
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
