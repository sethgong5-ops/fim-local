"""FIM Local for Neovim (lua/fim_local): runs only where nvim 0.10+ is installed."""

import http.server
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest

from fimdata import collect
from fimdata.sources import find_edit_logs, read_edit_log

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NVIM = shutil.which("nvim")


def nvim_ok():
    if not NVIM:
        return False
    out = subprocess.run([NVIM, "--version"], capture_output=True, text=True, timeout=30).stdout
    m = re.match(r"NVIM v(\d+)\.(\d+)", out)
    return bool(m) and (int(m.group(1)), int(m.group(2))) >= (0, 10)


@unittest.skipUnless(nvim_ok(), "needs Neovim 0.10 or newer")
class NvimTests(unittest.TestCase):
    def run_nvim(self, *args):
        out = subprocess.run([NVIM, "--headless", "--clean", "-l", *args], cwd=ROOT,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        return out.stdout + out.stderr

    def test_core(self):
        self.assertIn("0 failed", self.run_nvim("tests/nvim/core_spec.lua"))

    def test_suggest_accept_and_log(self):
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, body))
                if body.get("n_predict") == 0:
                    obj = {"content": ""}
                else:
                    obj = [{"content": "return 1", "completion_probabilities": [
                        {"token": "return", "logprob": -0.01}, {"token": " 1", "logprob": -0.05}]}]
                data = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "f.py")
            with open(src, "w") as fh:
                fh.write("def f():\n    \n")
            logs = os.path.join(d, "logs")
            try:
                out = self.run_nvim("tests/nvim/e2e.lua", logs, f"http://127.0.0.1:{srv.server_port}", src)
            finally:
                srv.shutdown()
                srv.server_close()

            asks = [(p, b) for p, b in seen if b.get("n_predict")]
            self.assertTrue(asks, "no completion request reached the server.\nNeovim said:\n" + out +
                            "\nRequests seen:\n" + json.dumps(seen, ensure_ascii=False)[:4000])
            path, req = asks[0]
            self.assertEqual(path, "/infill")
            self.assertEqual(req["n_probs"], 1)
            self.assertEqual(req["input_extra"], [])
            self.assertEqual(req["prompt"], "")

            files = find_edit_logs(logs)
            self.assertEqual(len(files), 1)
            events = read_edit_log(files[0])
            types = [e.type for e in events]
            for t in ("open", "change", "suggest", "accept", "save", "close"):
                self.assertIn(t, types)
            sug = next(e for e in events if e.type == "suggest")
            self.assertEqual(sug.data["shown"], ["return 1"])
            acc = next(e for e in events if e.type == "accept")
            self.assertEqual((acc.data["kind"], acc.data["index"], acc.data["text"]), ("full", 0, "return 1"))

            # Replaying the logged edits (UTF-16 offsets) gives the file as saved.
            doc = next(e.text for e in events if e.type == "open")
            astral = True
            for e in events:
                if e.type == "change":
                    s = collect.utf16_to_index(doc, e.offset, astral)
                    end = collect.utf16_to_index(doc, e.offset + e.length, astral)
                    doc = doc[:s] + e.text + doc[end:]
                elif e.type == "suggest":
                    self.assertEqual(collect.utf16_to_index(doc, e.offset, astral), doc.index("    \n") + 4)
            with open(src, encoding="utf-8") as fh:
                self.assertEqual(doc, fh.read())
            self.assertEqual(doc, "# x😀 def f():\n    return 1\n    return 1\n")


if __name__ == "__main__":
    unittest.main()
