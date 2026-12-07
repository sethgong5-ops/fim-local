"""Start and stop llama-server processes on this machine (127.0.0.1 only)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import time
import urllib.request
from typing import List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOST = "127.0.0.1"
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy


def find_llama_server() -> Optional[str]:
    local = os.path.join(ROOT, "bin", "llama-server")
    if os.access(local, os.X_OK):
        return local
    return shutil.which("llama-server")


def free_port() -> int:
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def is_up(port: int) -> bool:
    try:
        with _OPENER.open(f"http://{HOST}:{port}/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def wait_ready(port: int, proc: Optional[subprocess.Popen] = None, timeout: float = 600) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        if is_up(port):
            return True
        time.sleep(1)
    return False


def post(port: int, path: str, body: dict, timeout: float = 300) -> dict:
    req = urllib.request.Request(f"http://{HOST}:{port}{path}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with _OPENER.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def stop(proc: subprocess.Popen, timeout: float = 30) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


class Server:
    """`with Server(cmd, port) as s:` starts llama-server and stops it on exit."""

    def __init__(self, cmd: List[str], port: int, log_path: Optional[str] = None, timeout: float = 600):
        self.cmd, self.port, self.log_path, self.timeout = cmd, port, log_path, timeout
        self.proc: Optional[subprocess.Popen] = None

    def __enter__(self):
        out = open(self.log_path, "ab") if self.log_path else subprocess.DEVNULL
        try:
            self.proc = subprocess.Popen(self.cmd, stdout=out, stderr=subprocess.STDOUT)
        finally:
            if self.log_path:
                out.close()
        if not wait_ready(self.port, self.proc, self.timeout):
            stop(self.proc)
            raise RuntimeError(f"llama-server did not start: {' '.join(self.cmd)}"
                               + (f" (see {self.log_path})" if self.log_path else ""))
        return self

    def __exit__(self, *exc):
        if self.proc:
            stop(self.proc)
        return False


# ------------------------------------------------- background process by pid file

def pid_alive(pid: int) -> bool:
    try:  # reap it first if it is our own exited child, so it doesn't linger as a zombie
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_pid(pid_file: str) -> Optional[int]:
    try:
        with open(pid_file) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    return pid if pid_alive(pid) else None


def kill_pid(pid: int, timeout: float = 30) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.time() + timeout
    while time.time() < deadline and pid_alive(pid):
        time.sleep(0.2)
    if pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
