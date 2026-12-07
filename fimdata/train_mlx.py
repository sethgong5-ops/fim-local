"""Fine-tune with mlx_lm.lora on FIM samples, with loss only on the middle.

    python3 -m fimdata.train_mlx --model <base model> --train --data out/train [mlx_lm.lora options]
    (`./fim train` runs this for you, then fuses and converts to GGUF)

Why not plain `mlx_lm.lora`:
- the "text" format trains on every token, so the model also learns to
  reproduce the prefix and suffix, not only to fill the hole;
- the "completions" format (prompt/completion + --mask-prompt) wraps each sample
  in the model's chat template, which breaks the raw <|fim_prefix|>... format
  the editor sends at completion time.

So this script keeps every option of mlx_lm.lora and only swaps the dataset
loader: it reads {"infill", "fim_middle"} lines (written by `./fim export`),
tokenizes them without any template, and tells the trainer to start the loss
where the middle starts. The field names are deliberately not
"prompt"/"completion", so plain mlx_lm.lora refuses these files instead of
silently wrapping them in a chat template.

"infill" is the request FIM Local sent; it is turned into tokens the way
llama-server's /infill does it (format_prompt_infill in tools/server): each piece
tokenized on its own, prefix cut to 3/4 of n_batch from the left, suffix to the
rest of n_batch/4, other files' chunks to what is left of n_ctx. Pass the same
numbers your llama-server uses:
    --infill-n-batch 1024 --infill-n-ctx 32768 --infill-n-predict 128
(the --fim-qwen-7b-default preset and llama.vscode's default n_predict).

Samples longer than --max-seq-length are cut by dropping other files' chunks
first (oldest first, as the server would with a smaller context); samples still
too long are skipped (mlx-lm cuts from the end, which would cut exactly the
part being trained). The count is printed.
Needs mlx-lm on the Mac; nothing here talks to the network.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import List, Optional, Tuple

INFILL_KEY = "infill"
MIDDLE_KEY = "fim_middle"


class InfillParams:
    def __init__(self, n_batch: int = 1024, n_ctx: int = 32768, n_predict: int = 128):
        self.n_batch, self.n_ctx, self.n_predict = n_batch, n_ctx, n_predict


def _hf(tok):
    """The Hugging Face tokenizer: mlx-lm's TokenizerWrapper keeps it in ._tokenizer,
    but a Hugging Face tokenizer's own ._tokenizer is the low-level one."""
    if hasattr(tok, "convert_tokens_to_ids"):
        return tok
    return getattr(tok, "_tokenizer", tok)


def _plain(tok, text: str) -> List[int]:
    """Tokenize without turning "<|...|>" text into special tokens, like the server
    (common_tokenize(..., parse_special=false))."""
    if not text:
        return []
    enc = _hf(tok)
    try:
        return list(enc.encode(text, add_special_tokens=False, split_special_tokens=True))
    except TypeError:
        return list(enc.encode(text, add_special_tokens=False))


def _special(tok, s: str) -> int:
    enc = _hf(tok)
    i = enc.convert_tokens_to_ids(s)
    if i is None or (getattr(enc, "unk_token_id", None) is not None and i == enc.unk_token_id):
        raise ValueError(f"tokenizer has no {s} token; is this a Qwen2.5-Coder model?")
    return i


def infill_tokens(tok, infill: dict, params: InfillParams, max_extra: Optional[int] = None) -> List[int]:
    """Port of llama-server's format_prompt_infill for a vocab with FIM repo/sep tokens."""
    rep, sep = _special(tok, "<|repo_name|>"), _special(tok, "<|file_sep|>")
    pre, suf, mid = _special(tok, "<|fim_prefix|>"), _special(tok, "<|fim_suffix|>"), _special(tok, "<|fim_middle|>")
    t_prefix = _plain(tok, infill.get("input_prefix") or "")
    t_suffix = _plain(tok, infill.get("input_suffix") or "")
    t_prompt = _plain(tok, infill.get("prompt") or "")
    extra = [rep] + _plain(tok, "myproject\n")
    for ch in infill.get("input_extra") or []:
        extra += [sep] + _plain(tok, (ch.get("filename") or "tmp") + "\n") + _plain(tok, ch.get("text") or "")
    extra += [sep] + _plain(tok, "filename\n")
    nb = params.n_batch
    n_prefix_take = min(len(t_prefix), 3 * (nb // 4))
    n_suffix_take = min(len(t_suffix), max(0, (nb // 4) - (2 + len(t_prompt))))
    n_extra_take = min(max(0, params.n_ctx - nb - 2 * params.n_predict), len(extra))
    if max_extra is not None:
        n_extra_take = min(n_extra_take, max_extra)
    t_prefix = t_prefix[len(t_prefix) - n_prefix_take:]
    t_suffix = t_suffix[:n_suffix_take]
    head = extra[len(extra) - n_extra_take:] if n_extra_take else []
    return head + [pre] + t_prefix + t_prompt + [suf] + t_suffix + [mid]


class FimDataset:
    """Same interface as mlx_lm's datasets: __getitem__ -> raw row, process(row) -> (tokens, offset)."""

    def __init__(self, rows: List[dict], tokenizer, max_seq_length: Optional[int] = None, name: str = "",
                 infill_params: Optional[InfillParams] = None):
        self.tokenizer = tokenizer
        self.params = infill_params or InfillParams()
        self.max_seq_length = max_seq_length
        self._data = []
        self._cache = {}  # id(row) -> (prompt tokens, middle tokens), already cut to fit
        self.skipped_long = 0
        self.cut_extra = 0
        for r in rows:
            p, m = self.encode(r)
            if max_seq_length and len(p) + len(m) > max_seq_length:
                p = self._fit(r, len(m))
                if p is not None:
                    self.cut_extra += 1
            if p is None or (max_seq_length and len(p) + len(m) > max_seq_length):
                self.skipped_long += 1
                continue
            self._data.append(r)
            self._cache[id(r)] = (p, m)
        if self.skipped_long or self.cut_extra:
            print(f"[fimdata] {name}: {self.cut_extra} samples cut to fit by dropping other files' chunks, "
                  f"{self.skipped_long} skipped as longer than max_seq_length={max_seq_length}", file=sys.stderr)

    def _fit(self, row: dict, n_middle: int) -> Optional[List[int]]:
        full = infill_tokens(self.tokenizer, row[INFILL_KEY], self.params, max_extra=0)
        room = self.max_seq_length - n_middle - len(full)
        if room < 0:
            return None
        return infill_tokens(self.tokenizer, row[INFILL_KEY], self.params, max_extra=room)

    def encode(self, row: dict) -> Tuple[List[int], List[int]]:
        enc = getattr(self.tokenizer, "_tokenizer", self.tokenizer)
        p = infill_tokens(self.tokenizer, row[INFILL_KEY], self.params)
        m = list(enc.encode(row[MIDDLE_KEY], add_special_tokens=False))
        return p, m

    def process(self, row: dict):
        p, m = self._cache.get(id(row)) or self.encode(row)
        # offset = first token that counts toward the loss (mlx-lm masks steps < offset)
        return (p + m, len(p))

    def __getitem__(self, idx: int):
        return self._data[idx]

    def __len__(self):
        return len(self._data)


def read_rows(path: Path) -> List[dict]:
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            if INFILL_KEY not in r or MIDDLE_KEY not in r:
                raise ValueError(f"{path}:{n}: expected {INFILL_KEY!r} and {MIDDLE_KEY!r}")
            rows.append(r)
    return rows


INFILL_PARAMS = InfillParams()


def load_fim_dataset(args, tokenizer):
    data = Path(args.data)
    max_len = getattr(args, "max_seq_length", None)
    out = []
    for split in ("train", "valid", "test"):
        out.append(FimDataset(read_rows(data / f"{split}.jsonl"), tokenizer, max_len, split, INFILL_PARAMS))
    train, valid, test = out
    if getattr(args, "train", False) and len(train) == 0:
        raise ValueError(f"no training samples in {data / 'train.jsonl'}")
    return train, valid, test


def main(argv: Optional[List[str]] = None) -> None:
    import mlx_lm.lora as lora  # imported here so the rest of fimdata works without mlx

    import argparse

    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--infill-n-batch", type=int, default=1024)
    ap.add_argument("--infill-n-ctx", type=int, default=32768)
    ap.add_argument("--infill-n-predict", type=int, default=128)
    ours, rest = ap.parse_known_args(argv)
    global INFILL_PARAMS
    INFILL_PARAMS = InfillParams(ours.infill_n_batch, ours.infill_n_ctx, ours.infill_n_predict)
    lora.load_dataset = load_fim_dataset
    sys.argv = [sys.argv[0]] + rest
    lora.main()


if __name__ == "__main__":
    main()
