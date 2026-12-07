# Shared settings for setup.sh and make-offline-bundle.sh.
LLAMA_CPP_TAG="v1.1.1"
LLAMA_CPP_URL="https://github.com/ggml-org/llama.cpp"
PYTHON_VERSION="3.12"

# The model that completes your code day to day (not fine-tuned): the GGUF behind
# llama.cpp's --fim-qwen-30b-default preset, about 32.5 GB. fimdata/serve.py looks
# for it at models/$COMPLETION_MODEL_DIR_NAME/$COMPLETION_MODEL_FILE.
COMPLETION_MODEL_REPO="ggml-org/Qwen3-Coder-30B-A3B-Instruct-Q8_0-GGUF"
COMPLETION_MODEL_FILE="qwen3-coder-30b-a3b-instruct-q8_0.gguf"
COMPLETION_MODEL_DIR_NAME="Qwen3-Coder-30B-A3B-Instruct-GGUF"

# The model that gets fine-tuned on your records (Hugging Face format, for MLX).
BASE_MODEL_REPO="Qwen/Qwen2.5-Coder-7B"
BASE_MODEL_DIR_NAME="Qwen2.5-Coder-7B"

# Judge model for `./fim judge` and `./fim auto` (the optional cleaning step), served by a
# second llama-server on 127.0.0.1:8080. Qwen4-35B-A3B needs llama.cpp v1.1.1+.
JUDGE_MODEL_REPO="unsloth/Qwen4-35B-A3B-GGUF"
JUDGE_MODEL_DIR_NAME="Qwen4-35B-A3B-GGUF"
JUDGE_QUANT="${JUDGE_QUANT:-UD-IQ4_XS}"   # about 32 GB; UD-Q3_K_XL is about 31 GB
JUDGE_ENGRAM="${JUDGE_ENGRAM:-Q8_0}"      # n-gram table, read from disk on demand; about 22 GB

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

# Build llama-server from a llama.cpp checkout, statically, so the binary can be copied.
build_llama_server() {
  src="$1"; dest="$2"
  command -v cmake >/dev/null || return 1
  cmake -S "$src" -B "$src/build" -DBUILD_SHARED_LIBS=OFF -DLLAMA_CURL=OFF \
        -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DCMAKE_BUILD_TYPE=Release >/dev/null &&
  cmake --build "$src/build" --target llama-server -j "$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4)" >/dev/null &&
  mkdir -p "$dest" && cp "$src/build/bin/llama-server" "$dest/"
}

# download_completion PYTHON DEST: the one GGUF file of the completion model
download_completion() {
  "$1" -c 'import sys
from huggingface_hub import hf_hub_download
hf_hub_download(sys.argv[1], sys.argv[2], local_dir=sys.argv[3])' \
    "$COMPLETION_MODEL_REPO" "$COMPLETION_MODEL_FILE" "$2"
}

# download_judge PYTHON DEST: only the chosen quant and engram file, no vision files.
download_judge() {
  "$1" -c 'import sys
from huggingface_hub import snapshot_download
snapshot_download(sys.argv[1], local_dir=sys.argv[2],
                  allow_patterns=["*%s*.gguf" % sys.argv[3], "engram/*%s*" % sys.argv[4]])' \
    "$JUDGE_MODEL_REPO" "$2" "$JUDGE_QUANT" "$JUDGE_ENGRAM"
}

# has_judge DIR: the chosen quant is already in DIR (top level or one folder down)
has_judge() {
  for f in "$1"/*"$JUDGE_QUANT"*.gguf "$1"/*/*"$JUDGE_QUANT"*.gguf; do
    [ -f "$f" ] && return 0
  done
  return 1
}
