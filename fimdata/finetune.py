"""One command from exported samples to a GGUF file llama-server can load.

    ./fim train --data out/train

Runs, in order, skipping steps whose output already exists (use --force to redo):
1. train:   train_mlx.py (LoRA, loss on the middle only)       -> <out>/adapters
2. fuse:    mlx_lm fuse, the adapter merged into the base model  -> <out>/fused
3. convert: llama.cpp's convert_hf_to_gguf.py                    -> <out>/<name>.gguf
then prints the llama-server command to use it.

Everything runs on this machine. The base model and llama.cpp's converter are
looked up where scripts/setup.sh puts them (models/Qwen2.5-Coder-7B and
.cache/llama.cpp); pass --model / --llama-cpp to use other copies. Options this
script does not know are passed to mlx_lm.lora unchanged (e.g. --iters 1200).
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODEL = ROOT / "models" / "Qwen2.5-Coder-7B"
DEFAULT_LLAMA_CPP = ROOT / ".cache" / "llama.cpp"
# mlx-lm needs transformers 5, llama.cpp's converter pins transformers 4, so
# scripts/setup.sh gives the converter a virtualenv of its own.
DEFAULT_CONVERT_PYTHON = ROOT / ".venv-convert" / "bin" / "python"
# Fine-tuning does not change the tokenizer: the converter gets the base model's
# own files rather than the ones re-saved by the (newer) transformers in mlx-lm.
TOKENIZER_FILES = ("tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt",
                   "special_tokens_map.json", "added_tokens.json", "generation_config.json")

# Defaults sized for a 7B bf16 model on a Mac with 32 GB or more; all can be overridden.
LORA_DEFAULTS = {
    "--fine-tune-type": "lora",
    "--num-layers": "16",
    "--batch-size": "2",
    "--iters": "600",
    "--learning-rate": "1e-5",
    "--max-seq-length": "4096",
    "--steps-per-eval": "100",
    "--save-every": "100",
}


def _has(args: List[str], flag: str) -> bool:
    return any(a == flag or a.startswith(flag + "=") for a in args)


def _run(cmd: List[str], dry: bool) -> None:
    print("$ " + " ".join(shlex.quote(c) for c in cmd), flush=True)
    if not dry:
        subprocess.run(cmd, check=True)


def copy_base_tokenizer(model: Path, fused: Path, dry: bool) -> None:
    for f in TOKENIZER_FILES:
        src = Path(model) / f
        if src.exists():
            print(f"copy {src} -> {fused / f}")
            if not dry:
                shutil.copyfile(src, fused / f)


def build_steps(a: argparse.Namespace, lora_args: List[str]) -> List[tuple]:
    out = Path(a.out)
    adapters, fused = out / "adapters", out / "fused"
    gguf = out / f"{a.name}-{a.outtype}.gguf"
    py = sys.executable
    train = [py, "-m", "fimdata.train_mlx", "--model", str(a.model), "--train", "--data", str(a.data),
             "--adapter-path", str(adapters),
             "--infill-n-batch", str(a.n_batch), "--infill-n-ctx", str(a.n_ctx), "--infill-n-predict", str(a.n_predict)]
    for k, v in LORA_DEFAULTS.items():
        if not _has(lora_args, k):
            train += [k, v]
    if not a.no_grad_checkpoint and not _has(lora_args, "--grad-checkpoint"):
        train.append("--grad-checkpoint")
    train += lora_args
    fuse = [py, "-m", "mlx_lm", "fuse", "--model", str(a.model), "--adapter-path", str(adapters),
            "--save-path", str(fused)]
    if a.dequantize:
        fuse.append("--dequantize")
    convert_py = a.convert_python or (str(DEFAULT_CONVERT_PYTHON) if DEFAULT_CONVERT_PYTHON.exists() else py)
    convert = [convert_py, str(Path(a.llama_cpp) / "convert_hf_to_gguf.py"), str(fused),
               "--outtype", a.outtype, "--outfile", str(gguf)]
    return [
        ("train", adapters / "adapters.safetensors", train),
        ("fuse", fused / "config.json", fuse),
        ("convert", gguf, convert),
    ]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="fim train", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default="out/train", help="folder with train.jsonl / valid.jsonl from `./fim export`")
    ap.add_argument("--model", default=str(DEFAULT_MODEL), help="base model folder (Hugging Face format)")
    ap.add_argument("--out", default="out/model", help="where adapters, the fused model and the GGUF go")
    ap.add_argument("--name", default="qwen2.5-coder-7b-fim", help="file name of the GGUF, without extension")
    ap.add_argument("--outtype", default="q8_0", choices=["q8_0", "bf16", "f16", "f32"])
    ap.add_argument("--llama-cpp", default=str(DEFAULT_LLAMA_CPP), help="llama.cpp source folder (for its converter)")
    ap.add_argument("--convert-python", default=None, help="Python to run the converter with (default: this one)")
    ap.add_argument("--n-batch", type=int, default=1024, help="llama-server -b (prompt cut the same way)")
    ap.add_argument("--n-ctx", type=int, default=32768, help="llama-server context size")
    ap.add_argument("--n-predict", type=int, default=128, help="llama.vscode n_predict")
    ap.add_argument("--dequantize", action="store_true", help="base model is quantized; fuse to full precision")
    ap.add_argument("--no-grad-checkpoint", action="store_true")
    ap.add_argument("--only", choices=["train", "fuse", "convert"], help="run one step only")
    ap.add_argument("--force", action="store_true", help="redo steps whose output already exists")
    ap.add_argument("--dry-run", action="store_true", help="print the commands without running them")
    a, lora_args = ap.parse_known_args(argv)

    problems = []
    if not (Path(a.model) / "config.json").exists():
        problems.append(f"no base model at {a.model} (run scripts/setup.sh, or pass --model)")
    if not (Path(a.data) / "train.jsonl").exists():
        problems.append(f"no {a.data}/train.jsonl (run `./fim export` first)")
    if not (Path(a.llama_cpp) / "convert_hf_to_gguf.py").exists():
        problems.append(f"no convert_hf_to_gguf.py in {a.llama_cpp} (run scripts/setup.sh, or pass --llama-cpp)")
    if problems and not a.dry_run:
        for p in problems:
            print("fim train: " + p, file=sys.stderr)
        return 2

    os.makedirs(a.out, exist_ok=True)
    for name, done_marker, cmd in build_steps(a, lora_args):
        if a.only and name != a.only:
            continue
        if done_marker.exists() and not a.force and not a.only:
            print(f"[{name}] already done ({done_marker}); --force to redo")
            continue
        print(f"[{name}]", flush=True)
        if name == "convert":
            copy_base_tokenizer(Path(a.model), Path(a.out) / "fused", a.dry_run)
        _run(cmd, a.dry_run)

    gguf = Path(a.out) / f"{a.name}-{a.outtype}.gguf"
    print("\nDone. Try it in place of the current model:\n"
          f"  ./fim serve use {shlex.quote(str(gguf.resolve()))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
