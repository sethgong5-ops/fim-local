"""Optional LLM pass: keep the misses that the context could have prevented.

For every record where the model's suggestion was not what you ended up with
(accepted_edited, rejected_typed_other), a local model is asked
whether the code you wrote could reasonably be inferred from the context the
completion model was given. Records judged "not inferable" (the needed info was
simply not in the prompt) are marked so `export --require-inferable` drops them.

`./fim auto` also asks it, after the comparison, whether an answer that differs
from your code does the same thing written differently (`judge_same`), so such
answers count as right.

The default model is Qwen4-35B-A3B, served by a second llama-server on
127.0.0.1:8080 (scripts/setup.sh downloads it; `judge --serve` or
`./fim judge-server` starts it). Ollama (http://127.0.0.1:11434/v1)
or any other OpenAI-compatible local server works too.

Only localhost endpoints are allowed by default and no proxy is used, so the
code never leaves the machine.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
import urllib.request
from typing import Callable, Dict, Optional

from .collect import EOT, FIM_MIDDLE, FIM_PREFIX, FIM_SUFFIX

JUDGED_OUTCOMES = {"accepted_edited", "rejected_typed_other"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}

SYSTEM = (
    "You review training data for a code autocomplete model. You get the exact context "
    "the model saw, the model's suggestion, and what the developer actually wrote at the "
    "cursor. Decide whether a careful developer who could see ONLY this context could "
    "reasonably have written the developer's code (same intent and the same names, APIs "
    "and values, minor formatting aside). Answer with JSON only: "
    '{"inferable": true|false, "reason": "<one short sentence>"}'
)


SAME_SYSTEM = (
    "You compare two pieces of code for the same spot in a file. You get the code around "
    "the cursor, what the developer wrote there, and what a completion model suggested. "
    "Decide whether the suggestion does exactly the same thing as the developer's code in "
    "this context, only written differently (another equivalent expression, order of "
    "independent statements, quote style, spacing). Different names, values, behaviour, "
    "or missing or extra work means false. Answer with JSON only: "
    '{"same": true|false, "reason": "<one short sentence>"}'
)


def same_messages(infill: dict, answer: str, wanted: str, max_chars: int = 8000) -> list:
    half = max_chars // 2
    before = (infill.get("input_prefix") or "")[-half:]
    after = (infill.get("input_suffix") or "")[:half]
    user = (
        "=== CODE BEFORE CURSOR ===\n" + before +
        "\n=== CODE AFTER CURSOR ===\n" + after +
        "\n=== DEVELOPER WROTE ===\n" + wanted +
        "\n=== MODEL SUGGESTED ===\n" + answer +
        "\n=== END ===\nDoes the suggestion do exactly the same as the developer's code?"
    )
    return [{"role": "system", "content": SAME_SYSTEM}, {"role": "user", "content": user}]


def parse_same(text: str) -> Optional[bool]:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    m = re.search(r"\{.*\}", text, flags=re.S)
    if not m:
        return None
    try:
        v = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return v["same"] if isinstance(v.get("same"), bool) else None


def same_key(infill: dict, answer: str, wanted: str) -> str:
    h = hashlib.sha1()
    for part in (infill.get("input_prefix") or "", infill.get("input_suffix") or "", wanted, answer):
        h.update(part.encode("utf-8") + b"\0")
    return h.hexdigest()


def judge_same(items, chat: Callable[[list], str], cache: Optional[Dict[str, bool]] = None) -> Dict[str, bool]:
    """items: (infill, answer, wanted). Returns {same_key: verdict} for the ones asked or
    cached; one that could not be parsed is left out and counts as different."""
    cache = cache if cache is not None else {}
    out: Dict[str, bool] = {}
    for infill, answer, wanted in items:
        k = same_key(infill, answer, wanted)
        if k in out:
            continue
        if k in cache:
            out[k] = cache[k]
            continue
        for _ in range(2):
            v = parse_same(chat(same_messages(infill, answer, wanted)))
            if v is not None:
                out[k] = cache[k] = v
                break
    return out


def _context_from_prompt(prompt: str, max_chars: int) -> (str, str):
    body = prompt
    if body.startswith(FIM_PREFIX):
        body = body[len(FIM_PREFIX):]
    if body.endswith(FIM_MIDDLE):
        body = body[: -len(FIM_MIDDLE)]
    before, _, after = body.partition(FIM_SUFFIX)
    half = max_chars // 2
    return before[-(max_chars - min(len(after), half)):], after[:half]


def build_messages(rec: dict, max_chars: int = 12000) -> list:
    before, after = _context_from_prompt(rec["prompt"], max_chars)
    user = (
        "=== CONTEXT BEFORE CURSOR ===\n" + before +
        "\n=== CONTEXT AFTER CURSOR ===\n" + after +
        "\n=== MODEL SUGGESTION ===\n" + rec["completion"] +
        "\n=== DEVELOPER WROTE ===\n" + rec["final"] +
        "\n=== END ===\nIs the developer's code inferable from the context alone?"
    )
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def parse_verdict(text: str) -> Optional[dict]:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    m = re.search(r"\{.*\}", text, flags=re.S)
    if not m:
        return None
    try:
        v = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(v.get("inferable"), bool):
        return None
    return {"inferable": v["inferable"], "reason": str(v.get("reason", ""))[:300]}


def check_endpoint(endpoint: str, allow_remote: bool) -> None:
    host = urllib.parse.urlparse(endpoint).hostname or ""
    if host not in LOCAL_HOSTS and not allow_remote:
        raise SystemExit(
            f"Refusing to send code to {host!r}: only localhost endpoints are allowed. "
            "Pass --allow-remote only if you are sure the code may leave this machine."
        )


def http_chat(endpoint: str, model: str, timeout: float = 120) -> Callable[[list], str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy
    url = endpoint.rstrip("/") + "/chat/completions"

    def call(messages: list) -> str:
        body = json.dumps({
            "model": model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": 200,
            # a short verdict, no thinking (Qwen templates; other servers ignore it)
            "chat_template_kwargs": {"enable_thinking": False},
        }).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        return data["choices"][0]["message"]["content"]

    return call


def judge_records(records, chat: Callable[[list], str], log: Callable[[str], None] = print):
    counts: Dict[str, int] = {"judged": 0, "inferable": 0, "not_inferable": 0, "unparsed": 0, "skipped": 0,
                              "already_judged": 0}
    for rec in records:
        if rec.get("outcome") not in JUDGED_OUTCOMES:
            counts["skipped"] += 1
            yield rec
            continue
        if rec.get("judge"):  # a verdict from an earlier run (./fim auto keeps them)
            counts["already_judged"] += 1
            yield rec
            continue
        verdict = None
        for _ in range(2):
            verdict = parse_verdict(chat(build_messages(rec)))
            if verdict:
                break
        rec = dict(rec)
        rec["judge"] = verdict
        counts["judged"] += 1
        if verdict is None:
            counts["unparsed"] += 1
        elif verdict["inferable"]:
            counts["inferable"] += 1
        else:
            counts["not_inferable"] += 1
        yield rec
    log(json.dumps(counts, ensure_ascii=False))


__all__ = ["judge_records", "http_chat", "check_endpoint", "build_messages", "parse_verdict",
           "judge_same", "same_messages", "parse_same", "same_key", "EOT"]
