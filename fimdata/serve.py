"""Run the completion model for FIM Local in the background, on 127.0.0.1:8012.

    ./fim serve start           start llama-server with out/current.gguf
    ./fim serve stop
    ./fim serve restart
    ./fim serve status
    ./fim serve init            choose the first model: the 30B (setup does this)
    ./fim serve use 30b         complete with Qwen3-Coder-30B-A3B (the default)
    ./fim serve use 7b          complete with your fine-tuned 7B, and keep following
                                it: each better 7B from `./fim auto` is used from then on
    ./fim serve use PATH.gguf   complete with any other GGUF file

Which model completes your code is your choice: `./fim auto` trains the 7B and
reports how it compares, but changes out/current.gguf only if you chose `use 7b`.
It stops this server while the judge model and training need the memory, and
starts it again afterwards. A llama-server you started yourself is never touched.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from typing import List, Optional

from . import servers

OUT = os.path.join(servers.ROOT, "out")
RUN_DIR = os.path.join(OUT, "run")
CURRENT = os.path.join(OUT, "current.gguf")
# out/finetuned.gguf points to the best fine-tuned 7B so far; `./fim auto` moves it
FINETUNED = os.path.join(OUT, "finetuned.gguf")
PORT = 8012
# The model that completes your code day to day; scripts/setup.sh downloads it.
COMPLETION_GGUF = os.path.join(servers.ROOT, "models", "Qwen3-Coder-30B-A3B-Instruct-GGUF",
                               "qwen3-coder-30b-a3b-instruct-q8_0.gguf")
# The model that gets fine-tuned, and its untrained GGUF (what the first round compares against).
BASE_HF = os.path.join(servers.ROOT, "models", "Qwen2.5-Coder-7B")
BASE_GGUF = os.path.join(OUT, "models", "qwen2.5-coder-7b-base-q8_0.gguf")
CONVERT_PY = os.path.join(servers.ROOT, ".venv-convert", "bin", "python")
CONVERTER = os.path.join(servers.ROOT, ".cache", "llama.cpp", "convert_hf_to_gguf.py")
# Context per server. The same for every model, so a prompt is cut the same way for
# each (and as train_mlx.py cuts it). With -c 0 the 30B would reserve its full 256K
# context, about 25 GB of KV cache; 32768 keeps that near 3 GB.
N_CTX = 32768


def pid_file() -> str:
    return os.path.join(RUN_DIR, "completion.pid")


def completion_command(server: str, model: str, port: int = PORT, n_batch: int = 1024) -> List[str]:
    # llama.cpp's --fim-qwen-7b-default and --fim-qwen-30b-default presets, with a local file
    return [server, "-m", model, "--host", servers.HOST, "--port", str(port),
            "-b", str(n_batch), "-ub", str(n_batch), "-c", str(N_CTX), "--cache-reuse", "256"]


def running() -> Optional[int]:
    return servers.read_pid(pid_file())


def _link(link: str, target: str) -> None:
    os.makedirs(os.path.dirname(link), exist_ok=True)
    tmp = link + ".tmp"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    os.symlink(target, tmp)
    os.replace(tmp, link)  # atomic switch


def base_gguf() -> str:
    """The untrained 7B as GGUF, converted once (about a minute)."""
    if not os.path.exists(BASE_GGUF):
        if not (os.path.exists(CONVERT_PY) and os.path.exists(CONVERTER) and os.path.isdir(BASE_HF)):
            raise SystemExit(f"No 7B base model in {BASE_HF}: run scripts/setup.sh first")
        os.makedirs(os.path.dirname(BASE_GGUF), exist_ok=True)
        print(f"converting {BASE_HF} to {BASE_GGUF} (once)", file=sys.stderr)
        subprocess.run([CONVERT_PY, CONVERTER, BASE_HF, "--outtype", "q8_0", "--outfile", BASE_GGUF], check=True)
    return BASE_GGUF


def finetuned() -> Optional[str]:
    return os.path.realpath(FINETUNED) if os.path.exists(FINETUNED) else None


def set_finetuned(path: str) -> str:
    _link(FINETUNED, os.path.abspath(path))
    return os.path.realpath(FINETUNED)


def resolve(name: str) -> str:
    """30b, 7b or a path -> what out/current.gguf should point to."""
    if name.lower() == "30b":
        if not os.path.isfile(COMPLETION_GGUF):
            raise SystemExit(f"no 30B model at {COMPLETION_GGUF}: run scripts/setup.sh")
        return COMPLETION_GGUF
    if name.lower() == "7b":
        if not os.path.exists(FINETUNED):
            raise SystemExit("no fine-tuned 7B yet: `./fim auto` makes one once you have coded a while")
        return FINETUNED  # the link itself, so the server follows each better 7B
    path = os.path.abspath(os.path.expanduser(name))
    if not os.path.isfile(path):
        raise SystemExit(f"no such file: {path}")
    return path


def use(name: str) -> str:
    _link(CURRENT, resolve(name))
    return os.path.realpath(CURRENT)


def current_model() -> Optional[str]:
    return os.path.realpath(CURRENT) if os.path.exists(CURRENT) else None


def follows_finetuned() -> bool:
    try:
        return os.path.abspath(os.readlink(CURRENT)) == os.path.abspath(FINETUNED)
    except OSError:
        return False


def describe(path: Optional[str]) -> str:
    if not path:
        return "(none chosen)"
    if os.path.realpath(path) == os.path.realpath(COMPLETION_GGUF):
        return f"Qwen3-Coder-30B-A3B ({path})"
    if follows_finetuned():
        return f"your fine-tuned 7B, following each better one ({path})"
    return path


def init(baseline: Optional[str] = None) -> str:
    """Make sure a model is chosen: `baseline` if given, else the 30B, else the 7B base
    (when setup ran with --no-completion)."""
    cur = current_model()
    if cur:
        return cur
    if baseline:
        return use(baseline)
    if os.path.isfile(COMPLETION_GGUF):
        return use(COMPLETION_GGUF)
    return use(base_gguf())


def start(port: Optional[int] = None, wait: bool = True) -> int:
    port = port or PORT
    pid = running()
    if pid:
        return pid
    model = current_model() or init()
    if servers.is_up(port):
        raise SystemExit(f"Something else already answers on {servers.HOST}:{port}; stop it first.")
    server = servers.find_llama_server()
    if not server:
        raise SystemExit("llama-server not found: run scripts/setup.sh")
    os.makedirs(RUN_DIR, exist_ok=True)
    with open(os.path.join(RUN_DIR, "completion.log"), "ab") as log:
        proc = subprocess.Popen(completion_command(server, model, port), stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    with open(pid_file(), "w") as f:
        f.write(str(proc.pid))
    if wait and not servers.wait_ready(port, proc, timeout=300):
        servers.stop(proc)
        raise SystemExit(f"llama-server did not start; see {os.path.join(RUN_DIR, 'completion.log')}")
    return proc.pid


def stop() -> bool:
    pid = running()
    if not pid:
        return False
    servers.kill_pid(pid)
    try:
        os.unlink(pid_file())
    except OSError:
        pass
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="fim serve", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["start", "stop", "restart", "status", "init", "use"])
    ap.add_argument("model", nargs="?", help="for `use`: 30b, 7b or a GGUF path")
    ap.add_argument("--port", type=int, default=None, help=f"default {PORT}")
    a = ap.parse_args(argv)
    if a.action == "use":
        if not a.model:
            ap.error("use needs 30b, 7b or a path")
        use(a.model)
        print(f"completing with {describe(current_model())}")
        if running():
            stop()
            print(f"restarted, pid {start(a.port)}")
        return 0
    if a.action == "init":
        init()
        print(f"completing with {describe(current_model())}")
        return 0
    if a.action == "stop":
        print("stopped" if stop() else "not running")
        return 0
    if a.action == "restart":
        stop()
    if a.action in ("start", "restart"):
        pid = start(a.port)
        print(f"serving {describe(current_model())} on http://{servers.HOST}:{a.port or PORT}, pid {pid}")
        return 0
    pid = running()
    print(f"model: {describe(current_model())}\n"
          f"fine-tuned 7B: {finetuned() or '(none yet)'}\n"
          f"server: {'running, pid %d' % pid if pid else 'not running'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
