#!/bin/sh
# Run on a Mac with internet access; copy the folder to the machine that may
# not download anything, then run there:  sh scripts/setup.sh --offline DIR
#
#   scripts/make-offline-bundle.sh DIR [--model-dir PATH] [--python 3.12] [--no-judge]
#
# DIR gets: wheels/ (Python packages for macOS arm64), llama.cpp/ (source at the
# pinned tag), bin/llama-server (if cmake is installed),
# models/Qwen3-Coder-30B-A3B-Instruct-GGUF (the completion model, about 32.5 GB),
# models/Qwen2.5-Coder-7B (to fine-tune, about 15 GB), and models/Qwen4-35B-A3B-GGUF
# (the judge model, about 54 GB) unless --no-judge.
set -eu
cd "$(dirname "$0")/.."
. scripts/common.sh

[ $# -ge 1 ] || { sed -n '2,11p' "$0"; exit 1; }
OUT="$1"; shift
MODEL_DIR=""; NO_JUDGE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --model-dir) MODEL_DIR="$2"; shift 2 ;;
    --python) PYTHON_VERSION="$2"; shift 2 ;;
    --no-judge) NO_JUDGE=1; shift ;;
    *) die "unknown option $1" ;;
  esac
done
mkdir -p "$OUT/wheels" "$OUT/models"
HF_PY=""
hf_python() {  # a throwaway venv with huggingface_hub, made once
  [ -z "$HF_PY" ] || return 0
  HF_TMP="$(mktemp -d)"; "$py" -m venv "$HF_TMP/v"; "$HF_TMP/v/bin/pip" -q install huggingface_hub
  HF_PY="$HF_TMP/v/bin/python"
}
echo "$PYTHON_VERSION" > "$OUT/python-version"

say "Python packages for macOS arm64, Python $PYTHON_VERSION"
py="$(command -v python3)"
for req in requirements/train.txt requirements/convert.txt; do
  "$py" -m pip download -q --only-binary=:all: --platform macosx_14_0_arm64 \
      --python-version "$PYTHON_VERSION" -d "$OUT/wheels" -r "$req"
done

say "llama.cpp $LLAMA_CPP_TAG"
[ -d "$OUT/llama.cpp" ] || git clone -q --depth 1 --branch "$LLAMA_CPP_TAG" "$LLAMA_CPP_URL" "$OUT/llama.cpp"
if [ ! -x "$OUT/bin/llama-server" ]; then
  if build_llama_server "$OUT/llama.cpp" "$OUT/bin"; then echo "built bin/llama-server"
  else echo "cmake not found: llama-server not included (brew install cmake, then run again)"; fi
fi
rm -rf "$OUT/llama.cpp/build"

say "Completion model $COMPLETION_MODEL_REPO (about 32.5 GB)"
cdest="$OUT/models/$COMPLETION_MODEL_DIR_NAME"
if [ -f "$cdest/$COMPLETION_MODEL_FILE" ]; then echo "already there"
else hf_python; download_completion "$HF_PY" "$cdest"; fi
rm -rf "$cdest/.cache"

say "7B base model $BASE_MODEL_REPO"
dest="$OUT/models/$BASE_MODEL_DIR_NAME"
if [ -f "$dest/config.json" ]; then echo "already there"
elif [ -n "$MODEL_DIR" ]; then cp -R "$MODEL_DIR" "$dest"
else
  hf_python
  "$HF_PY" -c "import sys; from huggingface_hub import snapshot_download; snapshot_download(sys.argv[1], local_dir=sys.argv[2])" "$BASE_MODEL_REPO" "$dest"
fi
rm -rf "$dest/.cache"

if [ -z "$NO_JUDGE" ]; then
  say "Judge model $JUDGE_MODEL_REPO ($JUDGE_QUANT + engram $JUDGE_ENGRAM, about 54 GB)"
  jdest="$OUT/models/$JUDGE_MODEL_DIR_NAME"
  if has_judge "$jdest"; then echo "already there"
  else hf_python; download_judge "$HF_PY" "$jdest"; fi
  rm -rf "$jdest/.cache"
fi
[ -z "${HF_TMP:-}" ] || rm -rf "$HF_TMP"

say "Done: $(du -sh "$OUT" | cut -f1) in $OUT"
echo "The machine using it needs Python $PYTHON_VERSION (python3 --version)."
