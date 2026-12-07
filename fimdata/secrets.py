"""Very conservative secret detection: a sample that trips any rule is dropped
(not redacted), so nothing half-cleaned ends up in training data."""

from __future__ import annotations

import fnmatch
import math
import re
from collections import Counter
from typing import Iterable, Optional

EXCLUDED_FILE_GLOBS = [
    "*.env", ".env", ".env.*", "*/.env", "*/.env.*",
    "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore", "*.jks",
    "*id_rsa*", "*id_ed25519*", "*secret*", "*credential*", "*.npmrc", "*.netrc",
]

_RULES = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}")),
    ("openai_like_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}")),
    ("url_with_password", re.compile(r"[a-z][a-z0-9+.\-]*://[^\s:/@]+:[^\s@/]{3,}@")),
    (
        "assigned_secret",
        re.compile(
            r"""(?ix)
            \b[\w.\-]*(password|passwd|pwd|secret|token|api[_\-]?key|access[_\-]?key|private[_\-]?key|client[_\-]?secret)[\w.\-]*
            \s*[:=]\s*
            ["'`]([^"'`\s]{8,})["'`]
            """
        ),
    ),
]

_LONG_TOKEN = re.compile(r"[A-Za-z0-9+/=_\-]{32,}")


def _entropy(s: str) -> float:
    counts = Counter(s)
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in counts.values())


def excluded_path(path: str) -> bool:
    low = path.lower()
    name = low.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(low, g) or fnmatch.fnmatch(name, g) for g in EXCLUDED_FILE_GLOBS)


def find_secret(texts: Iterable[str]) -> Optional[str]:
    """Return the name of the first rule that matches, or None."""
    for t in texts:
        if not t:
            continue
        for name, rx in _RULES:
            m = rx.search(t)
            if m:
                if name == "assigned_secret" and _looks_like_placeholder(m.group(2)):
                    continue
                return name
        for m in _LONG_TOKEN.finditer(t):
            tok = m.group(0)
            if _entropy(tok) >= 4.5 and any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok):
                return "high_entropy_string"
    return None


def _looks_like_placeholder(v: str) -> bool:
    low = v.lower()
    return (
        low.startswith(("process.env", "${", "<", "your", "xxx", "changeme", "example"))
        or set(low) <= set("x*.-_")
    )
