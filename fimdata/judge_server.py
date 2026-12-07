"""Start the judge model (Qwen4-35B-A3B) on a loopback port.

    ./fim judge-server            start it on 127.0.0.1:8080 (Ctrl-C stops it)
    ./fim judge-server --print    only print the llama-server command

`./fim auto` and `./fim judge --serve` start and stop it themselves; this
command is for trying it by hand or reading its errors.

It looks for the GGUF that scripts/setup.sh put in models/Qwen4-35B-A3B-GGUF:
the chosen quant (split files are found by llama-server from the first one) and
the engram table, which stays on disk and is read on demand. Thinking is off,
because the judge only answers with a short JSON verdict.

The server listens on 127.0.0.1 only, whatever you pass, so nothing on the
network can reach it.
"""

from __future__ import annotations

import argparse
import glob
import os
import subprocess
import sys
from typing import List, Optional

from .servers import HOST, ROOT, find_llama_server, wait_ready  # noqa: F401 (wait_ready used by `judge --serve`)

MODEL_DIR = os.path.join(ROOT, "models", "Qwen4-35B-A3B-GGUF")
TEMPLATE = os.path.join(ROOT, ".cache", "llama.cpp", "models", "templates", "Qwen4-35B-A3B.jinja")
ALIAS = "qwen4-judge"


def find_model(model_dir: str, quant: str) -> Optional[str]:
    """First file of the chosen quant (single file, or -00001-of-000NN)."""
    files = sorted(glob.glob(os.path.join(model_dir, f"*{quant}*.gguf")) +
                   glob.glob(os.path.join(model_dir, "*", f"*{quant}*.gguf")))
    files = [f for f in files if "mmproj" not in os.path.basename(f)]
    if not files:
        return None
    firsts = [f for f in files if "-00001-of-" in f]
    return (firsts or files)[0]


def find_engram(model_dir: str, engram: str) -> Optional[str]:
    files = sorted(glob.glob(os.path.join(model_dir, "engram", f"*{engram}*")))
    return files[0] if files else None


def build_command(server: str, model: str, engram: Optional[str], port: int, ctx: int,
                  template: Optional[str] = None) -> List[str]:
    cmd = [server, "-m", model]
    if engram:
        cmd += ["--ple", engram]
    if template:
        cmd += ["--chat-template-file", template]
    cmd += [
        "--host", HOST, "--port", str(port), "--alias", ALIAS,
        "-np", "1", "-c", str(ctx),
        # keep the engram (per-layer embeddings) on disk, read on demand (unsloth's settings)
        "--load-mode", "mmap", "--lazy-mode", "on", "-ot", "per_layer_token_embd=CPU",
        "--reasoning", "off",
        # Qwen's recommended non-thinking sampling; the judge request sets temperature 0 anyway
        "--temp", "0.7", "--top-p", "0.8", "--top-k", "20", "--min-p", "0", "--presence-penalty", "1.5",
    ]
    return cmd


def resolve(a) -> List[str]:
    model = find_model(a.model_dir, a.quant)
    if not model:
        raise SystemExit(f"No {a.quant} GGUF in {a.model_dir}. Run scripts/setup.sh "
                         f"(or JUDGE_QUANT={a.quant} scripts/setup.sh), or pass --model-dir.")
    engram = find_engram(a.model_dir, a.engram)
    if not engram:
        print(f"warning: no engram/*{a.engram}* in {a.model_dir}; starting without --ple", file=sys.stderr)
    server = a.llama_server or find_llama_server()
    if not server:
        raise SystemExit("llama-server not found: run scripts/setup.sh")
    template = TEMPLATE if os.path.isfile(TEMPLATE) else None
    return build_command(server, model, engram, a.port, a.ctx, template)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="fim judge-server", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model-dir", default=MODEL_DIR)
    ap.add_argument("--quant", default=os.environ.get("JUDGE_QUANT", "UD-IQ4_XS"))
    ap.add_argument("--engram", default=os.environ.get("JUDGE_ENGRAM", "Q8_0"))
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--ctx", type=int, default=16384, help="context per request (the judge prompt is about 5k tokens)")
    ap.add_argument("--llama-server", default=None, help="path to llama-server (default: bin/, then PATH)")
    ap.add_argument("--print", action="store_true", help="print the command and exit")
    return ap


def main(argv=None) -> int:
    a = parser().parse_args(argv)
    cmd = resolve(a)
    if a.print:
        print(" ".join(cmd))
        return 0
    print(" ".join(cmd), file=sys.stderr)
    return subprocess.call(cmd)


if __name__ == "__main__":
    sys.exit(main())
