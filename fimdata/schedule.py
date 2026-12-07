"""Run `./fim auto` on a schedule with macOS launchd. Off until you install it.

    ./fim schedule install [--at 03:00] [--weekday 0-6] [-- auto options]
    ./fim schedule uninstall
    ./fim schedule status

The default is every night at 03:00. A round only trains when at least 200 new
records came in (./fim auto --min-new), so most nights it just checks and
stops. If the Mac is asleep at that time, launchd runs it when it wakes up;
caffeinate keeps the Mac awake while a round runs. Output goes to
out/auto/launchd.log. The job is a LaunchAgent in ~/Library/LaunchAgents and
runs as you, only while you are logged in.
"""

from __future__ import annotations

import argparse
import os
import plistlib
import subprocess
import sys
from typing import List, Optional

from .servers import ROOT

LABEL = "local.fim-data.auto-finetune"


def plist_path() -> str:
    return os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")


def build_plist(hour: int, minute: int, weekday: Optional[int], extra: List[str]) -> dict:
    when = {"Hour": hour, "Minute": minute}
    if weekday is not None:
        when["Weekday"] = weekday
    log = os.path.join(ROOT, "out", "auto", "launchd.log")
    return {
        "Label": LABEL,
        "ProgramArguments": ["/usr/bin/caffeinate", "-i", "/bin/sh", os.path.join(ROOT, "fim"), "auto", *extra],
        "WorkingDirectory": ROOT,
        "StartCalendarInterval": when,
        "StandardOutPath": log,
        "StandardErrorPath": log,
        # llama-server from Homebrew, if that's the one in use
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"},
    }


def _launchctl(*args: str) -> int:
    return subprocess.call(["launchctl", *args])


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    extra: List[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="fim schedule", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["install", "uninstall", "status", "print"])
    ap.add_argument("--at", default="03:00", help="time of day, HH:MM")
    ap.add_argument("--weekday", type=int, choices=range(7), default=None, help="0 = Sunday; default: every day")
    a = ap.parse_args(argv)
    hour, minute = (int(x) for x in a.at.split(":"))
    plist = build_plist(hour, minute, a.weekday, extra)
    path = plist_path()
    domain = f"gui/{os.getuid()}"

    if a.action == "print":
        sys.stdout.write(plistlib.dumps(plist).decode())
        return 0
    if sys.platform != "darwin":
        print("launchd is macOS only; use cron or a systemd timer to run `./fim auto`", file=sys.stderr)
        return 2
    if a.action == "install":
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.makedirs(os.path.join(ROOT, "out", "auto"), exist_ok=True)
        if os.path.exists(path):
            _launchctl("bootout", domain, path)
        with open(path, "wb") as f:
            plistlib.dump(plist, f)
        rc = _launchctl("bootstrap", domain, path)
        day = "every day" if a.weekday is None else f"on weekday {a.weekday}"
        print(f"installed: {day} at {a.at}, log in out/auto/launchd.log" if rc == 0 else "launchctl failed")
        return rc
    if a.action == "uninstall":
        if os.path.exists(path):
            _launchctl("bootout", domain, path)
            os.remove(path)
            print("removed")
        else:
            print("not installed")
        return 0
    if not os.path.exists(path):
        print("not installed")
        return 0
    return _launchctl("print", f"{domain}/{LABEL}")


if __name__ == "__main__":
    sys.exit(main())
