import contextlib
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fimdata import collect, export, judge  # noqa: E402
from fimdata import train_mlx  # noqa: E402
from fimdata.sources import read_edit_log  # noqa: E402

FILE = "/Users/me/proj/src/app.ts"
HAVE_NODE = bool(__import__("shutil").which("node"))


def u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


class Sim:
    """Writes a FIM Local log (see extension/recorder.js): edits, suggestions
    shown with the request llama.vscode's logic sends, and accepts."""

    def __init__(self, doc: str, file: str = FILE):
        self.doc, self.file = doc, file
        self.t = 1_700_000_000_000
        self.n = 0
        self.shown = {}
        self.events = [{"type": "chunk", "t": self.t, "id": "k1", "file": "src/other.ts", "text": "export const x = 1;\n"},
                       {"type": "open", "t": self.t, "file": file, "lang": "typescript", "text": doc}]

    def wait(self, sec):
        self.t += int(sec * 1000)

    def replace(self, s, e, text):
        self.events.append({"type": "change", "t": self.t, "file": self.file, "reason": None,
                            "changes": [{"offset": u16(self.doc[:s]), "length": u16(self.doc[s:e]), "text": text}]})
        self.doc = self.doc[:s] + text + self.doc[e:]
        self.t += 50
        return s + len(text)

    def type_chars(self, pos, text):
        for ch in text:
            pos = self.replace(pos, pos, ch)
        return pos

    def reopen(self, text):
        self.doc = text
        self.events.append({"type": "open", "t": self.t, "file": self.file, "lang": "typescript", "text": text})

    def suggest(self, cursor, completions):
        """A suggestion shown at `cursor`, split the way llama.vscode splits the text."""
        self.n += 1
        sid = str(self.n)
        before, after = self.doc[:cursor], self.doc[cursor:]
        line_start = before.rfind("\n") + 1
        line_prefix = before[line_start:]
        line_end = after.find("\n")
        line_suffix = after if line_end < 0 else after[:line_end]
        rest = "" if line_end < 0 else after[line_end + 1:]
        prev_lines = before[:line_start].split("\n")[:-1] if line_start else []
        ws = line_prefix.strip(" \t") == ""
        shown = [c[len(line_prefix):] if ws and c.startswith(line_prefix) else c for c in completions]
        self.shown[sid] = shown
        self.events.append({
            "type": "suggest", "t": self.t, "file": self.file, "id": sid, "offset": u16(before), "cached": False,
            "request": {"input_prefix": "\n".join(prev_lines) + "\n", "prompt": "" if ws else line_prefix,
                        "input_suffix": line_suffix + "\n" + rest + "\n",
                        "n_indent": len(line_prefix) - len(line_prefix.lstrip()), "extra": ["k1"]},
            "completions": list(completions), "shown": shown,
        })
        return sid

    def accept(self, sid, at, kind="full", index=0, text=None):
        """Tab (full), Shift+Tab (line) or Ctrl+Right (word): logs the accept and inserts the text."""
        text = text if text is not None else self.shown[sid][index]
        if kind == "line":
            text = text.split("\n")[0]
        self.events.append({"type": "accept", "t": self.t, "file": self.file, "id": sid, "kind": kind,
                            "index": index, "text": text})
        return self.replace(at, at, text)

    def tick(self):
        self.events.append({"type": "cursor", "t": self.t, "file": self.file, "offset": 0, "length": 0})

    def write(self, d):
        with open(os.path.join(d, "edits-20261207T000000-abc123.jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "session", "t": 0, "version": 2}) + "\n")
            for ev in self.events:
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
            fh.write('{"type": "change", "t": 1, "fi')  # last line cut off when VS Code quit


BASE = "export function add(a: number, b: number) {\n  \n}\n"
CUR = BASE.index("  \n") + 2


class CollectTests(unittest.TestCase):
    def run_sim(self, sim, **kw):
        with tempfile.TemporaryDirectory() as d:
            sim.write(d)
            recs, st = collect.collect(d, **kw)
        self.assertEqual(st.log_files, 1)
        return recs, st

    def test_tab_accept_on_indented_empty_line(self):
        s = Sim(BASE)
        # the line holds only "  ": the request leaves it out and the model
        # answers from the start of the line, indentation included
        sid = s.suggest(CUR, ["  return a + b;"])
        s.wait(0.5)
        s.accept(sid, CUR)  # inserts "return a + b;", the part not on the line already
        s.wait(40)
        s.tick()
        recs, st = self.run_sim(s)
        self.assertEqual((st.suggested, st.accepts_logged), (1, 1))
        r = recs[0]
        self.assertEqual((r["outcome"], r["accepted"], r["accept_kind"]), ("accepted_kept", True, "full"))
        self.assertEqual(r["final"], "  return a + b;")
        self.assertEqual(r["final_reason"], "settled")
        self.assertEqual(r["indent_in_hole"], 2)
        self.assertEqual(r["filepath"], FILE)
        self.assertEqual(r["shown"], ["return a + b;"])
        self.assertTrue(r["prompt"].startswith("<|repo_name|>myproject\n<|file_sep|>src/other.ts\nexport const x = 1;\n"
                                               "<|file_sep|>filename\n<|fim_prefix|>export function"))
        self.assertTrue(r["prompt"].endswith("<|fim_suffix|>\n}\n\n<|fim_middle|>"))
        with tempfile.TemporaryDirectory() as d:
            export.export(recs, d, valid_fraction=0)
            with open(os.path.join(d, "train.jsonl")) as fh:
                row = json.loads(fh.readline())
        self.assertEqual(row["infill"]["prompt"], "")
        self.assertEqual(row["fim_middle"], "  return a + b;<|endoftext|>")

    def test_accepted_then_edited_and_lines_added_above(self):
        s = Sim(BASE)
        sid = s.suggest(CUR, ["  return a + b;"])
        s.accept(sid, CUR)
        s.replace(0, 0, "// header\n// more\n")  # shifts everything
        plus = s.doc.index("+")
        s.replace(plus, plus + 1, "-")
        s.wait(40)
        s.tick()
        recs, _ = self.run_sim(s)
        self.assertEqual(recs[0]["outcome"], "accepted_edited")
        self.assertEqual(recs[0]["final"], "  return a - b;")

    def test_typed_over_with_dedupe(self):
        s = Sim(BASE)
        s.suggest(CUR, ["  return a + b;"])
        pos = CUR
        for i, ch in enumerate("return b + a;"):
            pos = s.replace(pos, pos, ch)
            if i in (2, 5):
                s.suggest(pos, ["rn a + b;" if i == 2 else " a + b;"])
        s.wait(40)
        s.tick()
        recs, st = self.run_sim(s)
        self.assertEqual(len(recs), 1)
        self.assertEqual((recs[0]["outcome"], recs[0]["accepted"]), ("rejected_typed_other", False))
        self.assertEqual(recs[0]["final"], "  return b + a;")
        self.assertEqual(st.skipped_duplicate, 2)
        recs_all, _ = self.run_sim(s, dedupe=False)
        self.assertEqual(len(recs_all), 3)

    def test_a_held_back_suggestion_is_still_a_record(self):
        s = Sim(BASE)
        s.suggest(CUR, ["  return a + b;"])
        s.events[-1].update(shown=[], hidden=True, confidence=[0.21])
        s.type_chars(CUR, "return a + b;")
        s.wait(40)
        s.tick()
        recs, st = self.run_sim(s)
        self.assertEqual((recs[0]["hidden"], recs[0]["confidence"], recs[0]["outcome"]),
                         (True, [0.21], "rejected_but_typed_same"))
        self.assertEqual((st.hidden, st.hidden_typed_same), (1, 1))  # it would have been right

    def test_second_of_several_suggestions_accepted(self):
        s = Sim(BASE)
        sid = s.suggest(CUR, ["  return 0;", "  return a + b;"])
        s.accept(sid, CUR, index=1)
        s.wait(40)
        s.tick()
        recs, _ = self.run_sim(s)
        self.assertEqual(recs[0]["completion"], "  return a + b;")
        self.assertEqual(recs[0]["outcome"], "accepted_kept")

    def test_switching_suggestions_counts_once(self):
        s = Sim(BASE)
        s.suggest(CUR, ["  return 0;", "  return a + b;"])
        sid = s.suggest(CUR, ["  return 0;", "  return a + b;"])  # asked again by Alt+]
        s.accept(sid, CUR, index=1)
        s.wait(40)
        s.tick()
        recs, stats = self.run_sim(s)
        self.assertEqual(len(recs), 1)
        self.assertEqual((recs[0]["completion"], recs[0]["outcome"]), ("  return a + b;", "accepted_kept"))

    def test_mid_line_accept_word_then_typed(self):
        s = Sim("const total = items.\n")
        cur = len("const total = items.")
        sid = s.suggest(cur, ["reduce((a, b) => a + b, 0);"])
        pos = s.accept(sid, cur, kind="word", text="reduce(")
        s.type_chars(pos, "(s, x) => s + x, 0);")
        s.wait(40)
        s.tick()
        recs, _ = self.run_sim(s)
        r = recs[0]
        self.assertEqual((r["accepted"], r["accept_kind"], r["outcome"]), (True, "word", "accepted_edited"))
        self.assertEqual(r["final"], "reduce((s, x) => s + x, 0);")
        self.assertEqual(r["shared_prefix_chars"], len("reduce(("))
        self.assertEqual(r["indent_in_hole"], 0)

    def test_nested_suggestion_kept_only_if_accepted(self):
        s = Sim(BASE)
        s.suggest(CUR, ["  return a * b;"])
        pos = s.type_chars(CUR, "ret")
        sid = s.suggest(pos, ["urn a + b;"])
        s.accept(sid, pos)
        s.wait(40)
        s.tick()
        recs, st = self.run_sim(s)
        self.assertEqual(len(recs), 2)
        outer = [r for r in recs if not r["nested"]][0]
        inner = [r for r in recs if r["nested"]][0]
        self.assertEqual((outer["final"], outer["accepted"]), ("  return a + b;", False))
        self.assertEqual((inner["final"], inner["accepted"]), ("urn a + b;", True))

        s = Sim(BASE)
        s.suggest(CUR, ["  return a * b;"])
        pos = s.type_chars(CUR, "ret")
        s.suggest(pos, ["urn a * b;"])  # not accepted
        s.type_chars(pos, "urn 1;")
        s.wait(40)
        s.tick()
        recs, st = self.run_sim(s)
        self.assertEqual((len(recs), st.skipped_duplicate), (1, 1))

    def test_anchor_changed_stops_tracking(self):
        s = Sim(BASE)
        sid = s.suggest(CUR, ["  return a + b;"])
        s.accept(sid, CUR)
        i = s.doc.index("number, b")
        s.replace(i, i + 6, "bigint")  # rewrites the line above (prefix anchor)
        s.wait(40)
        s.tick()
        recs, _ = self.run_sim(s)
        self.assertEqual(recs[0]["final_reason"], "anchor_changed")
        self.assertEqual(recs[0]["final"], "  return a + b;")

    def test_file_reloaded(self):
        s = Sim(BASE)
        sid = s.suggest(CUR, ["  return a + b;"])
        s.accept(sid, CUR)
        s.wait(1)
        s.reopen("something else\n")
        recs, _ = self.run_sim(s)
        self.assertEqual(recs[0]["final_reason"], "file_reloaded")

    def test_truncates_to_completion_lines(self):
        s = Sim(BASE)
        s.suggest(CUR, ["  return a + b;"])
        s.replace(CUR, CUR, "const s = a + b;\n  log(s);\n  return s;")
        s.wait(40)
        s.tick()
        recs, _ = self.run_sim(s)
        self.assertEqual(recs[0]["final"], "  const s = a + b;")
        self.assertTrue(recs[0]["truncated"])

    def test_secret_dropped(self):
        key = "const key = '" + "AKIA" + "ABCDEFGHIJKLMNOP" + "';"
        s = Sim(BASE)
        sid = s.suggest(CUR, ["  " + key])
        s.accept(sid, CUR)
        s.wait(40)
        s.tick()
        recs, st = self.run_sim(s)
        self.assertEqual(recs, [])
        self.assertEqual(st.dropped_secret, 1)

    def test_excluded_path(self):
        s = Sim("API_URL=\n", file="/Users/me/proj/.env")
        sid = s.suggest(len("API_URL="), ["http://x"])
        s.accept(sid, len("API_URL="))
        s.wait(40)
        s.tick()
        recs, st = self.run_sim(s)
        self.assertEqual(recs, [])
        self.assertEqual(st.skipped_excluded_path, 1)

    def test_utf16_offsets(self):
        doc = "const face = '\U0001F600';\nfunction f() {\n  \n}\n"
        cur = doc.index("  \n") + 2
        s = Sim(doc)
        sid = s.suggest(cur, ["  return face;"])
        s.accept(sid, cur)
        s.wait(40)
        s.tick()
        recs, _ = self.run_sim(s)
        self.assertEqual(recs[0]["final"], "  return face;")

    def test_empty_and_unknown_are_ignored(self):
        s = Sim(BASE)
        s.suggest(CUR, ["  "])
        s.events.append({"type": "accept", "t": s.t, "file": FILE, "id": "99", "kind": "full", "index": 0, "text": "x"})
        recs, st = self.run_sim(s)
        self.assertEqual((st.suggested, st.accepts_logged, recs), (0, 0, []))

    def test_multi_cursor_change_applied_as_one_step(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "edits-x.jsonl")
            with open(p, "w") as fh:
                for ev in [
                    {"type": "session", "t": 0, "version": 2},
                    {"type": "open", "t": 1, "file": "/p/a.ts", "text": "a\nb\n"},
                    # two cursors, offsets relative to the text before the change
                    {"type": "change", "t": 2, "file": "/p/a.ts", "reason": None,
                     "changes": [{"offset": 0, "length": 0, "text": "// "}, {"offset": 2, "length": 0, "text": "// "}]},
                    # a separate change in the same millisecond must not join that group
                    {"type": "change", "t": 2, "file": "/p/a.ts", "reason": None,
                     "changes": [{"offset": 0, "length": 0, "text": "X"}]},
                ]:
                    fh.write(json.dumps(ev) + "\n")
            evs = [e for e in read_edit_log(p) if e.type == "change"]
            steps = [g for kind, g in collect._steps(evs) if kind == "edit"]
            self.assertEqual([len(g) for g in steps], [2, 1])

    def test_not_a_fim_local_log(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "edits-y.jsonl")
            with open(p, "w") as fh:
                fh.write('{"type": "open"}\n')
            with self.assertRaises(ValueError):
                read_edit_log(p)


class JudgeTests(unittest.TestCase):
    rec = {
        "completion_id": "x", "outcome": "rejected_typed_other", "final_reason": "settled",
        "prompt": "<|fim_prefix|>a<|fim_suffix|>b<|fim_middle|>", "completion": "1", "final": "2",
        "infill": {"input_prefix": "a", "prompt": "", "input_suffix": "b", "input_extra": []},
    }

    def test_parse_and_filter(self):
        self.assertEqual(judge.parse_verdict('<think>hm</think> {"inferable": false, "reason": "r"}'),
                         {"inferable": False, "reason": "r"})
        self.assertIsNone(judge.parse_verdict("no json"))
        out = list(judge.judge_records([self.rec, {**self.rec, "outcome": "accepted_kept"}],
                                       lambda m: '{"inferable": false, "reason": "missing"}', log=lambda s: None))
        self.assertFalse(out[0]["judge"]["inferable"])
        self.assertNotIn("judge", out[1])
        with tempfile.TemporaryDirectory() as d:
            res = export.export(out, d, require_inferable=True)
        self.assertEqual(res["kept"], 1)  # only the accepted_kept record remains

    def test_refuses_remote(self):
        with self.assertRaises(SystemExit):
            judge.check_endpoint("https://api.example.com/v1", allow_remote=False)
        judge.check_endpoint("http://127.0.0.1:11434/v1", allow_remote=False)

    def test_http_chat_against_local_server(self):
        seen = {}

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                seen["path"] = self.path
                seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                body = json.dumps({"choices": [{"message": {"content": '{"inferable": true, "reason": "ok"}'}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            chat = judge.http_chat(f"http://127.0.0.1:{srv.server_port}/v1", "m")
            out = list(judge.judge_records([self.rec], chat, log=lambda s: None))
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(seen["path"], "/v1/chat/completions")
        self.assertEqual(seen["body"]["chat_template_kwargs"], {"enable_thinking": False})
        self.assertTrue(out[0]["judge"]["inferable"])


FAKE_SERVER = r"""#!/usr/bin/env python3
import http.server, json, sys
args = sys.argv[1:]
port = int(args[args.index("--port") + 1])
assert args[args.index("--host") + 1] == "127.0.0.1"
class H(http.server.BaseHTTPRequestHandler):
    def reply(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        self.reply({"status": "ok"})
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.reply({"choices": [{"message": {"content": '{"inferable": false, "reason": "fake"}'}}]})
    def log_message(self, *a):
        pass
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
"""


class JudgeServerTests(unittest.TestCase):
    def model_dir(self, d):
        m = os.path.join(d, "Qwen4-35B-A3B-GGUF")
        os.makedirs(os.path.join(m, "UD-IQ4_XS"))
        os.makedirs(os.path.join(m, "engram"))
        for f in ("UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00002-of-00002.gguf",
                  "UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf",
                  "mmproj-F16.gguf", "engram/Qwen4-35B-A3B-engram-Q8_0.gguf",
                  "engram/Qwen4-35B-A3B-engram-IQ4_NL.gguf"):
            open(os.path.join(m, f), "w").close()
        return m

    def fake_server(self, d):
        path = os.path.join(d, "llama-server")
        with open(path, "w") as f:
            f.write(FAKE_SERVER.replace("#!/usr/bin/env python3", "#!" + sys.executable))
        os.chmod(path, 0o755)
        return path

    def test_command(self):
        from fimdata import judge_server
        with tempfile.TemporaryDirectory() as d:
            m = self.model_dir(d)
            a = judge_server.parser().parse_args(["--model-dir", m, "--llama-server", "/x/llama-server",
                                                  "--quant", "UD-IQ4_XS", "--engram", "Q8_0"])
            cmd = judge_server.resolve(a)
        self.assertTrue(cmd[cmd.index("-m") + 1].endswith("UD-IQ4_XS-00001-of-00002.gguf"))
        self.assertTrue(cmd[cmd.index("--ple") + 1].endswith("engram-Q8_0.gguf"))
        self.assertEqual(cmd[cmd.index("--host") + 1], "127.0.0.1")
        self.assertEqual(cmd[cmd.index("--reasoning") + 1], "off")
        self.assertNotIn("mmproj", " ".join(cmd))
        with tempfile.TemporaryDirectory() as d, self.assertRaises(SystemExit):
            judge_server.resolve(judge_server.parser().parse_args(["--model-dir", d, "--llama-server", "x"]))

    def test_judge_serve_end_to_end(self):
        from fimdata import judge_server
        from fimdata import __main__ as cli
        import contextlib
        import io
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with tempfile.TemporaryDirectory() as d:
            m = self.model_dir(d)
            server = self.fake_server(d)
            recs = os.path.join(d, "records.jsonl")
            with open(recs, "w") as f:
                f.write(json.dumps(JudgeTests.rec) + "\n")
            out = os.path.join(d, "judged.jsonl")
            old = (judge_server.MODEL_DIR, judge_server.find_llama_server)
            judge_server.MODEL_DIR = m
            judge_server.find_llama_server = lambda: server
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    rc = cli.main(["judge", recs, "-o", out, "--serve",
                                   "--endpoint", f"http://127.0.0.1:{port}/v1"])
            finally:
                judge_server.MODEL_DIR, judge_server.find_llama_server = old
            self.assertEqual(rc, 0)
            with open(out) as f:
                rows = [json.loads(x) for x in f]
        self.assertEqual(rows[0]["judge"], {"inferable": False, "reason": "fake"})


def _rec(i, path, ts=None):
    return {"completion_id": f"c{i}", "timestamp": ts if ts is not None else i, "filepath": path,
            "outcome": "accepted_kept", "final_reason": "settled",
            "prompt": f"<|fim_prefix|>p{i}<|fim_suffix|>s{i}<|fim_middle|>", "completion": "x", "final": f"m{i}",
            "infill": {"input_prefix": f"p{i}", "prompt": "", "input_suffix": f"s{i}", "input_extra": []}}


class ExportTests(unittest.TestCase):
    def test_split_by_file_never_shares_a_file(self):
        recs = [_rec(i, f"src/f{i % 20}.ts") for i in range(200)]
        train, valid = export.split_valid(recs, 0.1, "file")
        self.assertEqual(len(train) + len(valid), 200)
        self.assertTrue(valid)
        self.assertFalse({r["filepath"] for r in train} & {r["filepath"] for r in valid})
        self.assertLessEqual(len(valid), 30)
        # same input, same split
        self.assertEqual([r["completion_id"] for r in valid],
                         [r["completion_id"] for r in export.split_valid(recs, 0.1, "file")[1]])

    def test_split_by_file_big_file_and_single_file(self):
        recs = [_rec(i, "big.ts") for i in range(90)] + [_rec(100 + i, f"s{i}.ts") for i in range(10)]
        train, valid = export.split_valid(recs, 0.1, "file")
        self.assertNotIn("big.ts", {r["filepath"] for r in valid})
        self.assertTrue(valid)
        one = [_rec(i, "only.ts") for i in range(10)]
        self.assertEqual(export.split_valid(one, 0.1, "file"), (one, []))

    def test_split_by_time_holds_out_newest(self):
        recs = [_rec(i, "a.ts", ts=1000 - i) for i in range(20)]
        train, valid = export.split_valid(recs, 0.1, "time")
        self.assertEqual(sorted(r["timestamp"] for r in valid), [999, 1000])
        self.assertTrue(max(r["timestamp"] for r in train) < min(r["timestamp"] for r in valid))

    def test_training_files_have_infill_fields(self):
        recs = [_rec(i, f"f{i % 5}.ts") for i in range(50)]
        recs.append({**_rec(99, "old.ts"), "infill": None})  # no request: not usable
        with tempfile.TemporaryDirectory() as d:
            res = export.export(recs, d)
            with open(os.path.join(d, "train.jsonl")) as fh:
                rows = [json.loads(l) for l in fh]
            with open(os.path.join(d, "valid.jsonl")) as fh:
                vrows = [json.loads(l) for l in fh]
            self.assertEqual(sorted(os.listdir(d)), ["train.jsonl", "valid.jsonl"])
        self.assertEqual((res["kept"], res["train"] + res["valid"]), (50, 50))
        self.assertEqual(set(rows[0]), {"infill", "fim_middle", "outcome"})
        self.assertTrue(rows[0]["fim_middle"].endswith("<|endoftext|>"))
        self.assertTrue(vrows)


class FakeTok:
    """One token per character, special tokens kept whole."""
    SPECIAL = ["<|fim_prefix|>", "<|fim_suffix|>", "<|fim_middle|>", "<|endoftext|>"]

    def encode(self, text, add_special_tokens=False):
        out, i = [], 0
        while i < len(text):
            for k, sp in enumerate(self.SPECIAL):
                if text.startswith(sp, i):
                    out.append(1000 + k)
                    i += len(sp)
                    break
            else:
                out.append(ord(text[i]))
                i += 1
        return out


class InfillTok(FakeTok):
    """FakeTok with the repo-level FIM tokens Qwen2.5-Coder has."""
    SPECIAL = FakeTok.SPECIAL + ["<|repo_name|>", "<|file_sep|>"]
    IDS = {sp: 1000 + i for i, sp in enumerate(SPECIAL)}

    def convert_tokens_to_ids(self, s):
        return self.IDS.get(s)

    def encode(self, text, add_special_tokens=False, split_special_tokens=False):
        if split_special_tokens:
            return [ord(c) for c in text]
        return super().encode(text)


class TrainMlxTests(unittest.TestCase):
    def test_offset_starts_at_middle(self):
        infill = {"input_prefix": "ab", "prompt": "", "input_suffix": "c"}
        row = {"infill": infill, "fim_middle": "xy<|endoftext|>"}
        ds = train_mlx.FimDataset([row], InfillTok())
        tokens, offset = ds.process(ds[0])
        self.assertEqual(offset, len(train_mlx.infill_tokens(InfillTok(), infill, train_mlx.InfillParams())))
        self.assertEqual(tokens[offset - 1], InfillTok.IDS["<|fim_middle|>"])
        self.assertEqual(tokens[offset:], [ord("x"), ord("y"), 1003])

    def test_skips_samples_longer_than_max_seq_length(self):
        rows = [{"infill": {"input_prefix": "", "input_suffix": ""}, "fim_middle": "a" * n} for n in (3, 50)]
        ds = train_mlx.FimDataset(rows, InfillTok(), max_seq_length=30)
        self.assertEqual((len(ds), ds.skipped_long), (1, 1))

    def test_rejects_other_formats(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "train.jsonl")
            for line in ('{"text": "abc"}\n', '{"fim_prompt": "a", "fim_middle": "b"}\n'):
                with open(p, "w") as f:
                    f.write(line)
                with self.assertRaises(ValueError):
                    train_mlx.read_rows(__import__("pathlib").Path(p))


class FimLocalTests(unittest.TestCase):
    """FIM Local logs: suggestions shown and accepts are recorded, nothing is inferred."""

    @unittest.skipUnless(__import__("shutil").which("node"), "node not installed")
    def test_real_extension_session(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            logs = os.path.join(d, "logs")
            script = os.path.join(os.path.dirname(__file__), "fimlocal_session.js")
            subprocess.run(["node", script, logs], check=True)
            recs, st = collect.collect(logs)
        self.assertEqual((st.suggested, st.suggest_unmatched, st.accepts_logged), (12, 0, 2))
        self.assertEqual(st.skipped_duplicate, 9)  # cached suggestions while typing over the second one
        got = [(r["outcome"], r["accepted"], r["accept_kind"], r["completion"], r["final"]) for r in recs]
        self.assertEqual(got, [
            ("accepted_kept", True, "full", "  return a + b;", "  return a + b;"),
            ("rejected_typed_other", False, None, "  return a * b;", "  return a / b;"),
            ("accepted_edited", True, "line", "  const y = x * x;\n  return y;",
             "  const y = x * x;\n  return y + 0;"),
        ])
        r = recs[0]
        self.assertEqual(r["indent_in_hole"], 2)
        self.assertEqual(r["shown"], ["return a + b;"])
        self.assertEqual(r["filepath"], "/Users/me/proj/src/app.ts")
        self.assertEqual(r["prompt"], "<|repo_name|>myproject\n<|file_sep|>filename\n<|fim_prefix|>"
                         "const s = '\U0001F600';\nfunction add(a, b) {\n<|fim_suffix|>\n}\nfunction mul(a, b) {\n  \n}\n"
                         "function sq(x) {\n  \n}\n\n<|fim_middle|>")

    def _log(self, d, events):
        p = os.path.join(d, "edits-1.jsonl")
        with open(p, "w") as fh:
            fh.write(json.dumps({"type": "session", "t": 0, "version": 2}) + "\n")
            for e in events:
                fh.write(json.dumps(e) + "\n")
        return p

    def test_repeated_request_parts_and_chunks_are_restored(self):
        f = "/p/a.ts"
        with tempfile.TemporaryDirectory() as d:
            p = self._log(d, [
                {"type": "open", "t": 1, "file": f, "lang": "ts", "text": "x\n"},
                {"type": "chunk", "t": 2, "id": "c1", "file": "/p/b.ts", "text": "B\n"},
                {"type": "suggest", "t": 3, "file": f, "id": "1", "offset": 1, "cached": False,
                 "request": {"input_prefix": "P\n", "input_suffix": "S\n", "prompt": "x", "n_indent": 0, "extra": ["c1"]},
                 "completions": ["y"], "shown": ["y"]},
                {"type": "suggest", "t": 4, "file": f, "id": "2", "offset": 1, "cached": True, "same": ["input_prefix", "input_suffix"],
                 "request": {"prompt": "xy", "n_indent": 0, "extra": ["c1", "unknown"]}, "completions": ["z"], "shown": ["z"]},
                {"type": "close", "t": 5, "file": f},
                {"type": "suggest", "t": 6, "file": f, "id": "3", "offset": 1, "same": ["input_prefix"],
                 "request": {"input_suffix": "S\n", "prompt": "x"}, "completions": ["y"], "shown": ["y"]},
                {"type": "accept", "t": 7, "file": f, "id": "1", "kind": "full", "index": 0, "text": "y"},
            ])
            evs = [e for e in read_edit_log(p) if e.type in ("suggest", "accept")]
        self.assertEqual([e.type for e in evs], ["suggest", "suggest", "accept"])  # the one after close is dropped
        a, b = evs[0].data, evs[1].data
        self.assertEqual((b["input_prefix"], b["input_suffix"], b["prompt"]), ("P\n", "S\n", "xy"))
        self.assertEqual(b["input_extra"], [{"filename": "/p/b.ts", "text": "B\n"}])
        self.assertEqual(a["id"], "edits-1.jsonl:1")
        self.assertEqual(evs[2].data["id"], "edits-1.jsonl:1")

    def test_suggest_that_does_not_fit_the_text_is_counted_not_paired(self):
        f = "/p/a.ts"
        with tempfile.TemporaryDirectory() as d:
            self._log(d, [
                {"type": "open", "t": 1, "file": f, "lang": "ts", "text": "abc\ndef\n"},
                {"type": "suggest", "t": 2, "file": f, "id": "1", "offset": 3,
                 "request": {"input_prefix": "zzz\n", "input_suffix": "\ndef\n", "prompt": "abc"},
                 "completions": ["X"], "shown": ["X"]},
            ])
            recs, st = collect.collect(d)
        self.assertEqual((st.suggested, st.suggest_unmatched, len(recs)), (1, 1, 0))

    def test_records_export_for_training(self):
        import subprocess
        if not __import__("shutil").which("node"):
            self.skipTest("node not installed")
        with tempfile.TemporaryDirectory() as d:
            logs = os.path.join(d, "logs")
            subprocess.run(["node", os.path.join(os.path.dirname(__file__), "fimlocal_session.js"), logs], check=True)
            recs, _ = collect.collect(logs)
            rows = [export.mlx_row(r) for r in recs]
        # rebuilt token by token by train_mlx, like llama-server does
        self.assertEqual(sorted(rows[0]["infill"]), ["input_extra", "input_prefix", "input_suffix", "prompt"])
        self.assertEqual([r["fim_middle"] for r in rows], [r["final"] + collect.EOT for r in recs])


class InfillTokensTests(unittest.TestCase):
    Tok = InfillTok

    def test_layout_and_budget_match_llama_server(self):
        tok = self.Tok()
        I = self.Tok.IDS
        infill = {"input_extra": [{"filename": "a.ts", "text": "AA"}, {"text": "BB"}],
                  "input_prefix": "p" * 10, "prompt": "xy", "input_suffix": "s" * 10}
        full = train_mlx.infill_tokens(tok, infill, train_mlx.InfillParams(n_batch=64, n_ctx=1000, n_predict=4))
        expect = ([I["<|repo_name|>"]] + [ord(c) for c in "myproject\n"]
                  + [I["<|file_sep|>"]] + [ord(c) for c in "a.ts\nAA"]
                  + [I["<|file_sep|>"]] + [ord(c) for c in "tmp\nBB"]
                  + [I["<|file_sep|>"]] + [ord(c) for c in "filename\n"]
                  + [I["<|fim_prefix|>"]] + [ord("p")] * 10 + [ord("x"), ord("y")]
                  + [I["<|fim_suffix|>"]] + [ord("s")] * 10 + [I["<|fim_middle|>"]])
        self.assertEqual(full, expect)
        # n_batch 16: prefix keeps its last 12 tokens (3/4), suffix 16/4 - 2 - len(prompt) = 0;
        # n_ctx 30: extra keeps its last 30 - 16 - 2*4 = 6 tokens
        cut = train_mlx.infill_tokens(tok, {**infill, "input_prefix": "0123456789abcdefghij"},
                                      train_mlx.InfillParams(n_batch=16, n_ctx=30, n_predict=4))
        self.assertEqual(cut[:6], [ord(c) for c in "ename\n"])
        self.assertEqual(cut[6], I["<|fim_prefix|>"])
        self.assertEqual(cut[7:19], [ord(c) for c in "89abcdefghij"])
        self.assertEqual(cut[-2:], [I["<|fim_suffix|>"], I["<|fim_middle|>"]])
        # code that contains "<|fim_middle|>" as text stays text
        t = train_mlx.infill_tokens(tok, {"input_prefix": "<|fim_middle|>", "input_suffix": ""},
                                    train_mlx.InfillParams())
        self.assertEqual(t.count(I["<|fim_middle|>"]), 1)

    def test_long_sample_drops_other_files_first(self):
        tok = self.Tok()
        row = {"infill": {"input_extra": [{"filename": "f", "text": "z" * 100}], "input_prefix": "p" * 10,
                          "prompt": "", "input_suffix": "s"}, "fim_middle": "m<|endoftext|>"}
        ds = train_mlx.FimDataset([row], tok, max_seq_length=40)
        self.assertEqual((len(ds), ds.cut_extra, ds.skipped_long), (1, 1, 0))
        tokens, off = ds.process(ds[0])
        self.assertLessEqual(len(tokens), 40)
        self.assertEqual(tokens[off:], [ord("m"), 1003])



class FinetuneTests(unittest.TestCase):
    def steps(self, *argv):
        from fimdata import finetune
        import argparse
        ap = argparse.ArgumentParser()
        for k, v in [("--data", "d"), ("--model", "m"), ("--out", "o"), ("--name", "n"), ("--outtype", "q8_0"),
                     ("--llama-cpp", "l"), ("--convert-python", None), ("--n-batch", 1024), ("--n-ctx", 32768),
                     ("--n-predict", 128)]:
            ap.add_argument(k, default=v, type=type(v) if isinstance(v, int) else None)
        for k in ("--dequantize", "--no-grad-checkpoint"):
            ap.add_argument(k, action="store_true")
        a, rest = ap.parse_known_args(list(argv))
        return {name: cmd for name, _, cmd in finetune.build_steps(a, rest)}

    def test_defaults_and_overrides(self):
        st = self.steps("--iters", "50", "--batch-size=1")
        train = st["train"]
        self.assertEqual(train[1:3], ["-m", "fimdata.train_mlx"])
        self.assertEqual(train[train.index("--iters") + 1], "50")  # ours, not the default 600
        self.assertEqual(train.count("--iters"), 1)
        self.assertNotIn("--batch-size", train)  # given as --batch-size=1
        self.assertIn("--batch-size=1", train)
        self.assertEqual(train[train.index("--max-seq-length") + 1], "4096")
        self.assertIn("--grad-checkpoint", train)
        self.assertEqual(train[train.index("--infill-n-batch") + 1], "1024")
        self.assertEqual(st["fuse"][1:4], ["-m", "mlx_lm", "fuse"])
        self.assertEqual(st["convert"][1:], [os.path.join("l", "convert_hf_to_gguf.py"), os.path.join("o", "fused"),
                                             "--outtype", "q8_0", "--outfile", os.path.join("o", "n-q8_0.gguf")])

    def test_dry_run_cli(self):
        from fimdata import finetune
        import contextlib
        import io
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(buf):
            rc = finetune.main(["--dry-run", "--out", d, "--model", "nowhere"])
        self.assertEqual(rc, 0)
        self.assertIn("convert_hf_to_gguf.py", buf.getvalue())
        self.assertIn("./fim serve use", buf.getvalue())

    def test_missing_inputs_reported(self):
        from fimdata import finetune
        import contextlib
        import io
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(err):
            rc = finetune.main(["--out", d, "--model", os.path.join(d, "none"), "--data", d, "--llama-cpp", d])
        self.assertEqual(rc, 2)
        self.assertIn("scripts/setup.sh", err.getvalue())

try:
    import mlx.core  # noqa: F401
    import mlx_lm  # noqa: F401
    HAVE_MLX = True
except Exception:
    HAVE_MLX = False


@unittest.skipUnless(HAVE_MLX, "mlx-lm not installed")
class MlxIntegrationTests(unittest.TestCase):
    """Builds a tiny random Qwen2 model and runs the real mlx_lm trainer on it."""

    @classmethod
    def setUpClass(cls):
        import mlx.core as mx
        from mlx.utils import tree_flatten
        from mlx_lm.models import qwen2
        from tokenizers import Tokenizer, models, pre_tokenizers, trainers
        from transformers import PreTrainedTokenizerFast

        cls.tmp = tempfile.TemporaryDirectory()
        d = cls.tmp.name
        cls.model_dir = os.path.join(d, "model")
        os.makedirs(cls.model_dir)
        special = FakeTok.SPECIAL + ["<|repo_name|>", "<|file_sep|>"]
        tok = Tokenizer(models.BPE(unk_token=None))
        tok.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok.train_from_iterator(["function add(a, b) { return a + b; }"] * 10,
                                trainers.BpeTrainer(vocab_size=300, special_tokens=special,
                                                    initial_alphabet=pre_tokenizers.ByteLevel.alphabet()))
        from tokenizers import decoders
        tok.decoder = decoders.ByteLevel()
        hf = PreTrainedTokenizerFast(tokenizer_object=tok, eos_token="<|endoftext|>",
                                     additional_special_tokens=special[:3] + special[4:])
        hf.save_pretrained(cls.model_dir)
        cfg = dict(model_type="qwen2", hidden_size=32, num_hidden_layers=2, intermediate_size=64,
                   num_attention_heads=4, num_key_value_heads=2, rms_norm_eps=1e-6,
                   vocab_size=len(hf), max_position_embeddings=512, rope_theta=10000.0,
                   tie_word_embeddings=True)
        model = qwen2.Model(qwen2.ModelArgs(**cfg))
        mx.save_safetensors(os.path.join(cls.model_dir, "model.safetensors"),
                            dict(tree_flatten(model.parameters())))
        json.dump(cfg, open(os.path.join(cls.model_dir, "config.json"), "w"))
        cls.hf = hf

        recs = [_rec(i, f"src/f{i % 6}.ts") for i in range(60)]
        for r in recs[::2]:  # half of them with another file's chunk as context
            r["infill"] = {"input_prefix": "function add(a, b) {\n", "prompt": "  ",
                           "input_suffix": "\n}\n", "input_extra": [{"filename": "src/x.ts", "text": "let a = 1;\n"}]}
        cls.data_out = os.path.join(d, "train")
        export.export(recs, cls.data_out)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_loss_counts_only_middle_tokens(self):
        from mlx_lm import load
        from mlx_lm.tuner.datasets import CacheDataset
        from mlx_lm.tuner.trainer import default_loss, iterate_batches

        model, tok = load(self.model_dir)
        args = __import__("types").SimpleNamespace(data=self.data_out,
                                                   max_seq_length=512, train=True)
        train, valid, _ = train_mlx.load_fim_dataset(args, tok)
        self.assertGreater(len(valid), 0)
        expected = infills = 0
        for i in range(len(train)):
            p, m = train.encode(train[i])
            self.assertEqual(self.hf.convert_ids_to_tokens(p[-1]), "<|fim_middle|>")
            self.assertEqual(self.hf.convert_ids_to_tokens(p[0]), "<|repo_name|>")
            if train[i]["infill"]["input_extra"]:
                infills += 1
                self.assertEqual(self.hf.convert_ids_to_tokens(p).count("<|file_sep|>"), 2)
            expected += len(m)
        self.assertGreater(infills, 0)
        n = 0
        for batch, lengths in iterate_batches(CacheDataset(train), 1, 512):
            _, ntoks = default_loss(model, batch, lengths)
            n += ntoks.item()
            off, length = lengths[0].tolist()
            self.assertGreater(off, 0)
        # mlx-lm's mask runs one step past the last real token (into padding), for
        # every dataset type; everything else counted is the middle, none of the prompt
        self.assertEqual(n, expected + len(train))

    def test_train_mlx_runs(self):
        adapters = os.path.join(self.tmp.name, "adapters")
        train_mlx.main(["--model", self.model_dir, "--train", "--data", self.data_out,
                        "--iters", "2", "--batch-size", "2", "--num-layers", "1", "--val-batches", "1",
                        "--steps-per-eval", "2", "--adapter-path", adapters])
        self.assertTrue(os.path.exists(os.path.join(adapters, "adapters.safetensors")))



FAKE_LLAMA = r"""#!PYTHON
import http.server, json, os, sys
args = sys.argv[1:]
port = int(args[args.index("--port") + 1])
assert args[args.index("--host") + 1] == "127.0.0.1"
model = os.path.basename(args[args.index("-m") + 1])
answers = json.loads(os.environ.get("FAKE_ANSWERS", "{}"))
class H(http.server.BaseHTTPRequestHandler):
    def reply(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        self.reply({"status": "ok"})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.startswith("/v1/chat"):
            self.reply({"choices": [{"message": {"content": '{"inferable": true, "same": false, "reason": "ok"}'}}]})
        else:
            a = answers.get(model, "")
            if isinstance(a, dict):
                a = a.get(body.get("input_prefix"), "")
            self.reply({"content": a})
    def log_message(self, *a):
        pass
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
"""


class AutoTests(unittest.TestCase):
    def test_compare_and_better(self):
        from fimdata import evaluate
        self.assertEqual(evaluate.compare("x = 1\ny = 2\nz", "x = 1\ny = 2  ")["exact"], 1.0)
        self.assertEqual(evaluate.compare("x = 2", "x = 1")["exact"], 0.0)
        s = evaluate.score([{"infill": {"input_prefix": "a", "input_suffix": "b"}, "fim_middle": "x = 1" + collect.EOT,
                             "outcome": "accepted_kept"},
                            {"infill": {"input_prefix": "q", "input_suffix": "b"}, "fim_middle": "q",
                             "outcome": "rejected_typed_other"}],
                           lambda path, body: "x = 1" if body["input_prefix"] == "a" else "w")
        self.assertEqual((s["n"], s["exact"]), (2, 0.5))
        self.assertEqual((s["own"]["n"], s["own"]["exact"]), (1, 0.0))  # only the place you wrote yourself
        old = {"exact": 0.2, "similarity": 0.5}
        self.assertTrue(evaluate.better({"exact": 0.2, "similarity": 0.52}, old))
        self.assertFalse(evaluate.better({"exact": 0.1, "similarity": 0.9}, old))
        self.assertFalse(evaluate.better({"exact": 0.2, "similarity": 0.501}, old))

    def test_same_counts_as_exact(self):
        from fimdata import evaluate
        rows = [{"infill": {"input_prefix": "if (", "input_suffix": ") {}"}, "fim_middle": "!a.length" + collect.EOT,
                 "outcome": "rejected_typed_other"},
                {"infill": {"input_prefix": "x = ", "input_suffix": ""}, "fim_middle": "1",
                 "outcome": "rejected_typed_other"}]
        answers = ["a.length === 0", "2"]
        misses = evaluate.misses(rows, answers)
        self.assertEqual(misses, [(0, "a.length === 0"), (1, "2")])
        asked = []

        def chat(messages):
            asked.append(messages[1]["content"])
            return '{"same": true}' if "a.length === 0" in messages[1]["content"] else '{"same": false}'
        items = [(rows[i]["infill"], c, evaluate.target(rows[i])) for i, c in misses]
        cache = {}
        verdicts = judge.judge_same(items + items, chat, cache)  # the second copy is not asked again
        self.assertEqual(len(asked), 2)
        same = {pos: True for pos, it in zip(misses, items) if verdicts.get(judge.same_key(*it))}
        s = evaluate.score_answers(rows, answers, same)
        self.assertEqual((s["exact"], s["same"], s["own"]["same"]), (0.5, 1, 1))
        self.assertEqual(evaluate.score_answers(rows, answers)["exact"], 0.0)  # without the judge
        self.assertIsNone(judge.parse_same("nope"))
        self.assertTrue(judge.parse_same('<think>x</think>{"same": true, "reason": "r"}'))

    def test_schedule_plist(self):
        from fimdata import schedule
        p = schedule.build_plist(3, 0, None, ["--no-judge"])
        self.assertEqual(p["StartCalendarInterval"], {"Hour": 3, "Minute": 0})
        self.assertEqual(p["ProgramArguments"][:2], ["/usr/bin/caffeinate", "-i"])
        self.assertEqual(p["ProgramArguments"][3:], [os.path.join(ROOT, "fim"), "auto", "--no-judge"])

    def test_serve_models(self):
        from fimdata import serve
        with tempfile.TemporaryDirectory() as d:
            saved = (serve.CURRENT, serve.FINETUNED, serve.COMPLETION_GGUF, serve.BASE_GGUF)
            try:
                serve.CURRENT, serve.FINETUNED = os.path.join(d, "current.gguf"), os.path.join(d, "finetuned.gguf")
                serve.COMPLETION_GGUF, serve.BASE_GGUF = os.path.join(d, "30b.gguf"), os.path.join(d, "base.gguf")
                for f in ("30b.gguf", "base.gguf", "a.gguf", "b.gguf"):
                    open(os.path.join(d, f), "w").close()
                self.assertEqual(serve.init(), os.path.join(d, "30b.gguf"))  # the 30B by default
                with self.assertRaises(SystemExit):
                    serve.use("7b")  # nothing fine-tuned yet
                serve.set_finetuned(os.path.join(d, "a.gguf"))
                serve.use("7b")
                self.assertTrue(serve.follows_finetuned())
                serve.set_finetuned(os.path.join(d, "b.gguf"))  # a better 7B: followed
                self.assertEqual(serve.current_model(), os.path.join(d, "b.gguf"))
                serve.use("30b")
                self.assertFalse(serve.follows_finetuned())
                cmd = serve.completion_command("llama-server", "m.gguf")
                self.assertEqual(cmd[cmd.index("-c") + 1], "32768")  # not the 30B's 256K
            finally:
                serve.CURRENT, serve.FINETUNED, serve.COMPLETION_GGUF, serve.BASE_GGUF = saved

    def test_round_keeps_better_7b_and_compares_with_30b(self):
        from fimdata import auto, judge_server, serve, servers, tidy
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "llama-server")
            with open(fake, "w") as f:
                f.write(FAKE_LLAMA.replace("#!PYTHON", "#!" + sys.executable))
            os.chmod(fake, 0o755)
            jdir = os.path.join(d, "judge")
            os.makedirs(jdir)
            open(os.path.join(jdir, "q-UD-IQ4_XS.gguf"), "w").close()
            base7 = os.path.join(d, "base7.gguf")
            daily = os.path.join(d, "30b.gguf")
            for p in (base7, daily):
                open(p, "w").close()

            # Every third place you typed your own code ("x = 1"); elsewhere you kept the
            # 30B's suggestion ("k"), so on those the 30B is right by definition.
            records = []
            for i in range(30):
                own = i % 3 == 0
                records.append({"completion_id": f"c{i}", "timestamp": i, "filepath": os.path.join(d, f"f{i % 4}.ts"),
                                "outcome": "rejected_typed_other" if own else "accepted_kept",
                                "final_reason": "settled", "completion": "k", "final": "x = 1" if own else "k",
                                "prompt": "<|fim_prefix|>a<|fim_suffix|>b<|fim_middle|>",
                                "infill": {"input_prefix": "own" if own else "acc", "input_suffix": "b",
                                           "prompt": "", "input_extra": []}})
            # both answers are still in each file's newest text in the logs
            newest = {os.path.join(d, f"f{i}.ts"): (99, "a\n  k\nx  =  1\nb\n") for i in range(4)}

            def fake_collect(self, latest=None):
                if latest is not None:
                    latest.update(newest)
                return [dict(r) for r in records]
            trained = []

            def fake_train(self):
                out = os.path.join(self.dir, "model")
                os.makedirs(out)
                path = os.path.join(out, f"new{len(trained)}.gguf")
                open(path, "w").close()
                trained.append(path)
                return path

            saved = (servers.find_llama_server, judge_server.find_llama_server, judge_server.MODEL_DIR,
                     serve.CURRENT, serve.FINETUNED, serve.COMPLETION_GGUF, serve.RUN_DIR, serve.PORT,
                     auto.Round.collect, auto.Round.train, os.environ.get("FAKE_ANSWERS"))
            servers.find_llama_server = judge_server.find_llama_server = lambda: fake
            judge_server.MODEL_DIR = jdir
            serve.CURRENT, serve.FINETUNED = os.path.join(d, "current.gguf"), os.path.join(d, "finetuned.gguf")
            serve.COMPLETION_GGUF, serve.RUN_DIR, serve.PORT = daily, os.path.join(d, "run"), servers.free_port()
            auto.Round.collect = fake_collect
            auto.Round.train = fake_train
            argv = ["--auto-dir", os.path.join(d, "auto"), "--baseline", base7, "--min-valid", "3",
                    "--min-new", "10", "--valid", "0.5"]

            def report():
                with open(os.path.join(d, "auto", "history.jsonl")) as f:
                    return json.loads(f.readlines()[-1])
            try:
                os.environ["FAKE_ANSWERS"] = json.dumps({
                    "base7.gguf": "y", "30b.gguf": "k",
                    "new0.gguf": "x = 1",                    # learned your own code
                    "new1.gguf": "z",                        # worse
                    "new2.gguf": {"acc": "k", "own": "x = 1"},  # better than new0
                })
                serve.init()
                serve.start()
                tidy_argv = ["--auto-dir", os.path.join(d, "auto")]
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(auto.main(argv), 0)  # nothing tidied yet: waits
                    self.assertEqual(report()["result"], "waiting")
                    self.assertEqual(tidy.main(tidy_argv), 0)  # judges here, with the 30B stopped meanwhile
                    self.assertTrue(serve.running())
                    self.assertEqual(auto.main(argv), 0)
                    r = report()
                    self.assertEqual(r["result"], "improved")
                    self.assertIn("fine-tuned 7B is closer", r["advice"])  # on your own code, 1.0 vs 0.0
                    self.assertEqual(serve.finetuned(), os.path.realpath(trained[0]))
                    self.assertEqual(serve.current_model(), daily)  # your choice: still the 30B
                    self.assertTrue(serve.running())  # started again
                    self.assertEqual(auto.main(argv), 0)  # no new records: waits
                    self.assertEqual(report()["result"], "waiting")
                    self.assertEqual(auto.main(argv + ["--force"]), 0)  # worse 7B: deleted
                    self.assertEqual(report()["result"], "kept_old")
                    self.assertFalse(os.path.exists(trained[1]))
                    serve.use("7b")  # you switch to the fine-tuned 7B ...
                    self.assertEqual(auto.main(argv + ["--force"]), 0)
                    self.assertEqual(report()["result"], "improved")
                self.assertEqual(serve.current_model(), os.path.realpath(trained[2]))  # ... and follow it
                self.assertTrue(serve.running())
                self.assertTrue(os.path.exists(trained[0]))  # kept as the previous 7B
                with open(os.path.join(d, "auto", "judge-cache.jsonl")) as f:
                    self.assertEqual(len(f.readlines()), 10)  # judged once, reused later
                with open(os.path.join(d, "auto", "same-cache.jsonl")) as f:
                    keys = [json.loads(x)["key"] for x in f]
                self.assertEqual(len(keys), len(set(keys)))  # each differing answer asked once
                self.assertGreater(len(keys), 0)
            finally:
                serve.stop()
                (servers.find_llama_server, judge_server.find_llama_server, judge_server.MODEL_DIR,
                 serve.CURRENT, serve.FINETUNED, serve.COMPLETION_GGUF, serve.RUN_DIR, serve.PORT,
                 auto.Round.collect, auto.Round.train, fa) = saved
                if fa is None:
                    os.environ.pop("FAKE_ANSWERS", None)
                else:
                    os.environ["FAKE_ANSWERS"] = fa


class TidyTests(unittest.TestCase):
    def test_newest_text_comes_from_the_latest_log(self):
        with tempfile.TemporaryDirectory() as d:
            def log(name, events):
                with open(os.path.join(d, name), "w") as fh:
                    fh.write(json.dumps({"type": "session", "t": 0, "version": 2}) + "\n")
                    for ev in events:
                        fh.write(json.dumps(ev) + "\n")
            log("edits-2.jsonl", [  # a later session: the file was changed outside, then edited
                {"type": "open", "t": 50, "file": "/p/a.ts", "text": "let x = 3;\n"},
                {"type": "change", "t": 60, "file": "/p/a.ts", "reason": None,
                 "changes": [{"offset": 8, "length": 1, "text": "4"}]}])
            log("edits-1.jsonl", [
                {"type": "open", "t": 1, "file": "/p/a.ts", "text": "let x = 1;\n"},
                {"type": "change", "t": 2, "file": "/p/a.ts", "reason": None,
                 "changes": [{"offset": 8, "length": 1, "text": "2"}]},
                {"type": "open", "t": 3, "file": "/p/b.ts", "text": "b\n"}])
            latest = {}
            collect.collect(d, latest=latest)
            self.assertEqual(latest["/p/a.ts"], (60, "let x = 4;\n"))
            self.assertEqual(latest["/p/b.ts"], (3, "b\n"))

    def test_the_judge_model_decides_on_changed_records(self):
        from fimdata import tidy
        key = lambda r: r["completion_id"]
        inf = {"input_prefix": "function f() {\n", "input_suffix": "\n}\n"}
        recs = [{"completion_id": "a", "logged_file": "/p/x.ts", "final": "  return a +\n b;", "infill": inf},
                {"completion_id": "b", "logged_file": "/p/x.ts", "final": "return b + a;", "infill": inf},
                {"completion_id": "c", "logged_file": "/p/x.ts", "final": "// TODO: add b", "infill": inf},
                {"completion_id": "d", "logged_file": "/p/x.ts", "final": "", "infill": inf},
                {"completion_id": "e", "logged_file": "/p/never.ts", "final": "x", "infill": inf},
                {"completion_id": "f", "logged_file": "/p/x.ts", "final": "throw 1;", "infill": inf}]
        latest = {"/p/x.ts": (9, "function f() {\n  return a + b;\n}\n")}
        answers = {"return b + a;": '{"keep": false, "reason": "same code, other style"}',
                   "// TODO: add b": '{"keep": true, "reason": "TODO done"}',
                   "throw 1;": "no idea"}
        asked = []

        def chat(msgs):
            wrote = msgs[1]["content"].split("=== WHAT THE DEVELOPER WROTE ===\n")[1].split("\n=== CODE AFTER")[0]
            asked.append(wrote)
            return answers[wrote]
        kept, changed = tidy.check(recs, None, key, latest)
        self.assertEqual([r["completion_id"] for r in kept], ["a", "d", "e"])  # still there, empty, unknown
        self.assertEqual([r["completion_id"] for r in changed], ["b", "c", "f"])
        self.assertIn("=== THE SAME FILE NOW ===\nfunction f()", tidy.messages(changed[0], latest["/p/x.ts"][1])[1]["content"])
        verdicts = tidy.decide(changed, latest, chat)
        state, kept, newly = tidy.new_state(None, key, kept, changed, verdicts)
        self.assertEqual([r["completion_id"] for r in kept], ["a", "d", "e", "c"])
        self.assertEqual((state["dropped"], state["kept_changed"], newly), (["b"], ["c"], 1))  # f waits
        self.assertEqual(asked, ["return b + a;", "// TODO: add b", "throw 1;", "throw 1;"])  # unparsed: asked twice

        asked.clear()
        latest["/p/x.ts"] = (10, latest["/p/x.ts"][1] + "return b + a;\n")  # b coming back doesn't bring it back
        kept, changed = tidy.check(recs, state, key, latest)
        self.assertEqual([r["completion_id"] for r in kept], ["a", "c", "d", "e"])  # c not asked again
        self.assertEqual([r["completion_id"] for r in changed], ["f"])
        state, kept, _ = tidy.new_state(state, key, kept, changed, {})  # no judge model: f still waits
        self.assertEqual([r["completion_id"] for r in tidy.tidied(recs, state, key)], ["a", "c", "d", "e"])
        self.assertEqual(tidy.tidied(recs, None, key), [])

    def test_window_finds_the_spot_in_a_long_file(self):
        from fimdata import tidy
        text = "x\n" * 20000 + "  const total = sum(items);\n" + "y\n" * 20000
        rec = {"infill": {"input_prefix": "  const total = sum(items);\n", "input_suffix": ""}}
        w = tidy.window(text, rec, size=1000)
        self.assertEqual(len(w), 1000)
        self.assertIn("const total = sum(items);", w)
        self.assertIsNone(tidy.window(text, {"infill": {"input_prefix": "nothing like it here", "input_suffix": ""}}, 1000))
        self.assertEqual(tidy.window("short", rec), "short")


class CliTests(unittest.TestCase):
    def fim(self, *args):
        # through sh, as a copied folder may have lost the executable bit
        return subprocess.run(["sh", os.path.join(ROOT, "fim"), *args], capture_output=True, text=True)

    def test_help_lists_commands(self):
        r = self.fim("--help")
        self.assertEqual(r.returncode, 0)
        for cmd in ("serve", "tidy", "auto", "schedule", "collect", "judge", "export", "train", "evaluate"):
            self.assertIn(cmd, r.stdout)
        r = self.fim("serve", "--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("serve start", r.stdout)

    def test_collect_and_export_from_anywhere(self):
        s = Sim(BASE)
        sid = s.suggest(CUR, ["  return a + b;"])
        s.accept(sid, CUR)
        with tempfile.TemporaryDirectory() as d:
            s.write(d)
            out = os.path.join(d, "records.jsonl")
            r = subprocess.run(["sh", os.path.join(ROOT, "fim"), "collect", "--edits-dir", d, "-o", out],
                               capture_output=True, text=True, cwd="/")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["kept"], 1)
            r = self.fim("export", out, "-o", os.path.join(d, "train"), "--valid", "0")
            self.assertEqual(json.loads(r.stdout)["train"], 1)
            r = self.fim("collect", "--edits-dir", os.path.join(d, "none"), "-o", os.path.join(d, "x.jsonl"))
            self.assertIn("No FIM Local logs", r.stderr)


if __name__ == "__main__":
    unittest.main()
