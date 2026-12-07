"""One round of fine-tuning the 7B, start to finish, with no hand work.

    ./fim auto [--force] [--no-judge] [training options, e.g. --iters 1200]

1. collect   pair everything in ~/fim-edit-logs into records, and keep the ones
             the last `./fim tidy` kept (run it by hand once your code has
             settled; records that came in since then wait for the next tidy)
2. check     stop here if fewer than --min-new records came in since the last round
3. judge     the judge model (Qwen4-35B-A3B) looks at misses it hasn't seen
             before (usually `./fim tidy` already did); verdicts are kept in
             out/auto/judge-cache.jsonl
4. export    newest 10% of samples held out (--split time), so no model in the
             comparison has trained on them
5. train     LoRA on the 7B base model with all samples, fuse, convert to GGUF
6. compare   the new 7B, the best 7B so far (the untrained base the first time)
             and the model that completes your code (the 30B) answer the
             held-out samples one after another (./fim evaluate); then the
             judge model looks at each answer that differs from your code and
             says whether it does the same thing written differently; those
             count as right (verdicts kept in out/auto/same-cache.jsonl)
7. keep      the new 7B becomes out/finetuned.gguf only if it beats the best 7B
             so far; otherwise it is deleted and the report says why
8. report    how the best 7B compares with the 30B on the places where you wrote
             something other than the suggestion (where you kept a suggestion,
             the 30B's own words are the answer, so it would win those for
             free). Which model completes your code stays your choice:
             `./fim serve use 7b` switches to the fine-tuned 7B and follows each
             better one from then on; `./fim serve use 30b` switches back.

While the judge model and training need the memory, the completion server
started with `./fim serve start` is stopped, and started again at the
end, also when something fails. Only one model is loaded at a time. Everything
runs on 127.0.0.1. Each round leaves out/auto/<time>/report.json, and one line
in out/auto/history.jsonl.
Options this command doesn't know go to `./fim train` (e.g. --iters 1200).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
from typing import Callable, Dict, List, Optional

from . import collect as collect_mod
from . import evaluate as evaluate_mod
from . import export as export_mod
from . import judge as judge_mod
from . import judge_server
from . import serve
from . import servers
from . import tidy as tidy_mod

ROOT = servers.ROOT
AUTO_DIR = os.path.join(ROOT, "out", "auto")
VENV_PY = os.path.join(ROOT, ".venv", "bin", "python")


def _read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _key(rec: dict) -> str:
    return rec["completion_id"] + ":" + hashlib.sha1(rec["final"].encode("utf-8")).hexdigest()[:16]


class Round:
    """A round with replaceable steps, so tests can swap the slow ones."""

    def __init__(self, a: argparse.Namespace, passthrough: List[str], log: Callable[[str], None] = print,
                 kind: str = "round"):
        self.a, self.passthrough, self.log, self.kind = a, passthrough, log, kind
        self.stamp = time.strftime("%Y%m%d-%H%M%S")
        self.dir = os.path.join(a.auto_dir, self.stamp + ("" if kind == "round" else "-" + kind))
        self.state_path = os.path.join(a.auto_dir, "state.json")
        self.cache_path = os.path.join(a.auto_dir, "judge-cache.jsonl")
        self.same_cache_path = os.path.join(a.auto_dir, "same-cache.jsonl")
        self.report: Dict = {"time": self.stamp, "steps": []}

    def note(self, step: str, **info) -> None:
        self.report["steps"].append({"step": step, **info})
        self.log(f"[{step}] " + json.dumps(info, ensure_ascii=False))

    # ------------------------------------------------------------ steps

    def collect(self, latest: Optional[dict] = None) -> List[dict]:
        records, stats = collect_mod.collect(self.a.edits_dir, latest=latest)
        self.note("collect", records=len(records), suggested=stats.suggested, accepts_logged=stats.accepts_logged)
        return records

    def tidied(self, records: List[dict]) -> List[dict]:
        state = tidy_mod.load(self.a.auto_dir)
        kept = tidy_mod.tidied(records, state, _key)
        if state is None:
            self.note("tidy", none_yet="no records are tidied yet: run ./fim tidy once your code has settled")
        else:
            self.note("tidy", last=state.get("time"), kept=len(kept), waiting=len(records) - len(kept)
                      - sum(1 for r in records if _key(r) in set(state.get("dropped", []))))
        return kept

    def free_memory(self) -> bool:
        """Stop the completion server we started, so one model is loaded at a time.
        Returns whether to start it again at the end."""
        if serve.running() and not self.a.keep_completion:
            serve.stop()
            self.note("memory", stopped="completion server (started again at the end)")
            return True
        if servers.is_up(serve.PORT) and not serve.running():
            self.note("memory", warning="a llama-server you started yourself is on :8012; "
                                        "it keeps its memory meanwhile")
        return False

    def tidy(self) -> int:
        """./fim tidy: keep records whose answer is still in the file, let the judge
        model decide on the changed ones, then judge the kept misses."""
        os.makedirs(self.dir, exist_ok=True)
        latest: dict = {}
        records = self.collect(latest)
        state = tidy_mod.load(self.a.auto_dir)
        kept, changed = tidy_mod.check(records, state, _key, latest)
        self.note("check", unchanged=len(kept), changed=len(changed))
        restart = False
        try:
            verdicts: dict = {}
            misses = [r for r in kept + changed if r["outcome"] in judge_mod.JUDGED_OUTCOMES]
            model = None if self.a.no_judge else judge_server.find_model(judge_server.MODEL_DIR, self.a.judge_quant)
            if model and (changed or misses):
                restart = self.free_memory()
                port = servers.free_port()
                with servers.Server(self._judge_cmd(port), port, os.path.join(self.dir, "judge-server.log")):
                    chat = judge_mod.http_chat(f"http://{servers.HOST}:{port}/v1", judge_server.ALIAS)
                    verdicts = tidy_mod.decide(changed, latest, chat)
                    state, kept, newly = tidy_mod.new_state(state, _key, kept, changed, verdicts)
                    self.note("changed", kept=sum(1 for v in verdicts.values() if v and v["keep"]),
                              dropped=newly, undecided=sum(1 for v in verdicts.values() if v is None))
                    self.judge(kept, chat)
            else:
                state, kept, _ = tidy_mod.new_state(state, _key, kept, changed, {})
                if changed:
                    self.note("changed", waiting=len(changed),
                              why="--no-judge" if self.a.no_judge else "no judge model (scripts/setup.sh downloads it)")
                self.judge(kept)
            tidy_mod.save(self.a.auto_dir, state)
            self.note("tidy", kept=len(kept), dropped_total=len(state["dropped"]))
            self.report["result"] = "tidied"
        except (Exception, SystemExit) as e:
            self.report["result"] = "failed"
            self.report["error"] = f"{type(e).__name__}: {e}"
            self.log(traceback.format_exc())
            return self.finish(code=1, restart=restart)
        return self.finish(restart=restart)

    def judge(self, records: List[dict], chat: Optional[Callable[[list], str]] = None) -> bool:
        """Marks misses the context could not have given; chat, if given, is a judge
        model that is already running."""
        if self.a.no_judge:
            self.note("judge", skipped="--no-judge")
            return False
        model = judge_server.find_model(judge_server.MODEL_DIR, self.a.judge_quant)
        if not model:
            self.note("judge", skipped=f"no judge model in {judge_server.MODEL_DIR} (scripts/setup.sh downloads it)")
            return False
        cache = {}
        if os.path.exists(self.cache_path):
            with open(self.cache_path, encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        row = json.loads(line)
                        cache[row["key"]] = row["judge"]
        for r in records:
            if r["outcome"] in judge_mod.JUDGED_OUTCOMES and _key(r) in cache:
                r["judge"] = cache[_key(r)]
        cached = sum(1 for r in records if r.get("judge"))
        todo = [r for r in records if r["outcome"] in judge_mod.JUDGED_OUTCOMES and not r.get("judge")]
        if todo:
            if chat is not None:
                done = list(judge_mod.judge_records(todo, chat, log=lambda s: None))
            else:
                port = servers.free_port()
                with servers.Server(self._judge_cmd(port), port, os.path.join(self.dir, "judge-server.log")):
                    chat = judge_mod.http_chat(f"http://{servers.HOST}:{port}/v1", judge_server.ALIAS)
                    done = list(judge_mod.judge_records(todo, chat, log=lambda s: None))
            by_id = {id(t): d for t, d in zip(todo, done)}
            with open(self.cache_path, "a", encoding="utf-8") as f:
                for r in records:
                    d = by_id.get(id(r))
                    if d is not None:
                        r["judge"] = d["judge"]
                        if d["judge"] is not None:  # unparsed ones get another try next round
                            f.write(json.dumps({"key": _key(r), "judge": d["judge"]}, ensure_ascii=False) + "\n")
        judged = [r for r in records if r.get("judge")]
        self.note("judge", new=len(todo), cached=cached,
                  not_inferable=sum(1 for r in judged if not r["judge"]["inferable"]))
        return True

    def export(self, records: List[dict], judged: bool) -> dict:
        res = export_mod.export(records, os.path.join(self.dir, "train"), require_inferable=judged,
                                valid_fraction=self.a.valid, split_by="time")
        self.note("export", **res)
        return res

    def baseline(self) -> str:
        """The 7B to beat: the best fine-tuned one so far, else --baseline, else the base."""
        path = serve.finetuned() or self.a.baseline or serve.base_gguf()
        if not serve.finetuned():
            self.note("baseline", model=path)
        return path

    def train(self) -> str:
        out = os.path.join(self.dir, "model")
        py = VENV_PY if os.path.exists(VENV_PY) else sys.executable
        cmd = [py, "-m", "fimdata.finetune", "--data", os.path.join(self.dir, "train"), "--out", out]
        subprocess.run(cmd + self.passthrough, check=True, cwd=ROOT)
        shutil.rmtree(os.path.join(out, "fused"), ignore_errors=True)  # about 15 GB, the GGUF has it all
        gguf = os.path.join(out, "qwen2.5-coder-7b-fim-q8_0.gguf")
        self.note("train", model=gguf)
        return gguf

    def answers(self, model: str, rows: List[dict]) -> List[str]:
        return evaluate_mod.generate_model(model, rows, os.path.join(self.dir, "eval-server.log"))

    def _judge_cmd(self, port: int) -> List[str]:
        return judge_server.resolve(judge_server.parser().parse_args(
            ["--port", str(port), "--quant", self.a.judge_quant]))

    def same(self, rows: List[dict], answers: Dict[str, List[str]]) -> Dict[tuple, bool]:
        """Ask the judge model which answers that differ from your code do the same thing."""
        if self.a.no_judge:
            self.note("same", skipped="--no-judge")
            return {}
        if not judge_server.find_model(judge_server.MODEL_DIR, self.a.judge_quant):
            self.note("same", skipped=f"no judge model in {judge_server.MODEL_DIR}")
            return {}
        items = []
        for ans in answers.values():
            for i, c in evaluate_mod.misses(rows, ans):
                items.append(((i, c), (rows[i]["infill"], c, evaluate_mod.target(rows[i]).rstrip())))
        cache: Dict[str, bool] = {}
        if os.path.exists(self.same_cache_path):
            with open(self.same_cache_path, encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        row = json.loads(line)
                        cache[row["key"]] = row["same"]
        before = dict(cache)
        need = [it for _, it in items if judge_mod.same_key(*it) not in cache]
        if need:
            port = servers.free_port()
            with servers.Server(self._judge_cmd(port), port, os.path.join(self.dir, "judge-server.log")):
                chat = judge_mod.http_chat(f"http://{servers.HOST}:{port}/v1", judge_server.ALIAS)
                judge_mod.judge_same(need, chat, cache)
            with open(self.same_cache_path, "a", encoding="utf-8") as f:
                for k, v in cache.items():
                    if k not in before:
                        f.write(json.dumps({"key": k, "same": v}) + "\n")
        out = {pos: True for pos, it in items if cache.get(judge_mod.same_key(*it))}
        self.note("same", differing=len(items), asked=len({judge_mod.same_key(*it) for it in need}),
                  same=len(out))
        return out

    # ------------------------------------------------------------ the round

    def run(self) -> int:
        a = self.a
        os.makedirs(self.dir, exist_ok=True)
        state = _read_json(self.state_path, {})
        records = self.tidied(self.collect())
        new = len(records) - state.get("trained_records", 0)
        if new < a.min_new and not a.force:
            self.note("check", stop=f"{new} new records since the last round, waiting for {a.min_new}")
            self.report["result"] = "waiting"
            return self.finish(keep_dir=False)
        self.note("check", new=new)

        daily = serve.current_model()  # what completes your code (the 30B unless you chose otherwise)
        restart = self.free_memory()
        try:
            old = self.baseline()
            judged = self.judge(records)
            res = self.export(records, judged)
            if res["valid"] < a.min_valid:
                self.note("compare", stop=f"only {res['valid']} held-out samples, need {a.min_valid} "
                                          "to tell which model is better; not training yet")
                self.report["result"] = "waiting"
                return self.finish(restart=restart)
            new_model = self.train()
            state["trained_records"] = len(records)
            rows = evaluate_mod.load_valid(os.path.join(self.dir, "train"))
            models: List[str] = []
            for m in [old, new_model] + ([daily] if daily and not serve.follows_finetuned() else []):
                if os.path.realpath(m) not in {os.path.realpath(x) for x in models}:
                    models.append(m)
            # one model loaded at a time, then the judge model on its own
            answers = {os.path.realpath(m): self.answers(m, rows) for m in models}
            same = self.same(rows, answers)
            scores = {k: evaluate_mod.score_answers(rows, v, same) for k, v in answers.items()}
            old_score, new_score = scores[os.path.realpath(old)], scores[os.path.realpath(new_model)]
            win = evaluate_mod.better(new_score, old_score, a.min_gain)
            self.note("compare", old={"model": old, **old_score}, new={"model": new_model, **new_score},
                      keep_new=win)
            if win:
                if serve.finetuned():
                    state["previous"] = serve.finetuned()
                state["finetuned"] = serve.set_finetuned(new_model)
                self.report["result"] = "improved"
            else:
                self.report["result"] = "kept_old"
                self.report["why"] = ("the new 7B was not better on the held-out samples "
                                      f"(exact {new_score['exact']} vs {old_score['exact']}, "
                                      f"similarity {new_score['similarity']} vs {old_score['similarity']})")
                os.remove(new_model)  # 8 GB; the adapters stay, and the report has the scores
            best7 = (new_model, new_score) if win else (old, old_score)
            self.daily(best7, daily, scores)
            _write_json(self.state_path, state)
            self.prune(state)
        except (Exception, SystemExit) as e:
            self.report["result"] = "failed"
            self.report["error"] = f"{type(e).__name__}: {e}"
            self.log(traceback.format_exc())
            return self.finish(code=1, restart=restart)
        return self.finish(restart=restart)

    def daily(self, best7: tuple, restart_with: Optional[str], scores: Dict[str, dict]) -> None:
        """How the best 7B compares with the model that completes your code."""
        path7, score7 = best7
        if not restart_with:
            self.note("daily", skipped="no completion model chosen yet (./fim serve init)")
            return
        if serve.follows_finetuned() or os.path.realpath(restart_with) == os.path.realpath(path7):
            self.note("daily", model="the fine-tuned 7B (you chose `./fim serve use 7b`); "
                                     "it follows each better 7B")
            return
        d = scores[os.path.realpath(restart_with)]
        own7, ownd = score7["own"], d["own"]
        info = {"model": restart_with, **d}
        if ownd["n"] < self.a.min_valid:
            advice = (f"only {ownd['n']} held-out places where you wrote your own code; "
                      f"need {self.a.min_valid} to say which model is closer")
        elif evaluate_mod.better(own7, ownd, self.a.min_gain):
            advice = ("the fine-tuned 7B is closer to what you write yourself "
                      f"(exact {own7['exact']} vs {ownd['exact']}, similarity {own7['similarity']} "
                      f"vs {ownd['similarity']}); `./fim serve use 7b` to switch")
        else:
            advice = ("the model you use now is still as close or closer to what you write yourself "
                      f"(exact {ownd['exact']} vs {own7['exact']}, similarity {ownd['similarity']} "
                      f"vs {own7['similarity']}); keep it")
        self.note("daily", **info)
        self.report["advice"] = advice

    def prune(self, state: dict) -> None:
        """Keep the GGUF files of the best and the previous fine-tuned 7B only."""
        keep = {os.path.realpath(p) for p in (state.get("finetuned"), state.get("previous")) if p}
        for d in os.listdir(self.a.auto_dir):
            model_dir = os.path.join(self.a.auto_dir, d, "model")
            if not os.path.isdir(model_dir):
                continue
            for f in os.listdir(model_dir):
                p = os.path.join(model_dir, f)
                if f.endswith(".gguf") and os.path.realpath(p) not in keep:
                    os.remove(p)

    def finish(self, code: int = 0, restart: bool = False, keep_dir: bool = True) -> int:
        if restart:
            try:
                serve.start()
                self.note("memory", started=f"completion server with {serve.current_model()}")
            except SystemExit as e:
                self.note("memory", error=f"could not start the completion server again: {e}")
        if keep_dir:
            _write_json(os.path.join(self.dir, "report.json"), self.report)
        else:
            shutil.rmtree(self.dir, ignore_errors=True)
        if self.kind != "round":
            return code
        line = {"time": self.stamp, "result": self.report.get("result")}
        for k in ("why", "advice", "error"):
            if k in self.report:
                line[k] = self.report[k]
        with open(os.path.join(self.a.auto_dir, "history.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
        return code


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="fim auto", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--edits-dir", default="~/fim-edit-logs", help="FIM Local's log folder")
    ap.add_argument("--min-new", type=int, default=200, help="new records needed before training again")
    ap.add_argument("--min-valid", type=int, default=20, help="held-out samples needed to compare models")
    ap.add_argument("--min-gain", type=float, default=0.005, help="how much closer the new model must be on average")
    ap.add_argument("--valid", type=float, default=0.1, help="share of the newest samples held out")
    ap.add_argument("--force", action="store_true", help="train even without enough new records")
    ap.add_argument("--no-judge", action="store_true", help="skip the judge model")
    ap.add_argument("--judge-quant", default=os.environ.get("JUDGE_QUANT", "UD-IQ4_XS"))
    ap.add_argument("--keep-completion", action="store_true",
                    help="leave the completion server running (with the 30B that needs more than 64 GB)")
    ap.add_argument("--baseline", default=None,
                    help="7B GGUF to beat the first time (default: the base model, converted once)")
    ap.add_argument("--auto-dir", default=AUTO_DIR)
    return ap


def locked(a: argparse.Namespace, fn: Callable[[], int]) -> int:
    """Run fn unless a round or a tidy is already running."""
    os.makedirs(a.auto_dir, exist_ok=True)
    with open(os.path.join(a.auto_dir, ".lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("another round or tidy is still running", file=sys.stderr)
            return 0
        return fn()


def main(argv: Optional[List[str]] = None) -> int:
    a, passthrough = parser().parse_known_args(argv)
    return locked(a, lambda: Round(a, passthrough).run())


if __name__ == "__main__":
    sys.exit(main())
