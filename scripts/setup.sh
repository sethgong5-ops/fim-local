#!/bin/sh
# One-time setup on the Mac (Apple Silicon) that runs the models.
#
#   scripts/setup.sh                      download what is needed (Python packages,
#                                         llama.cpp's converter, the 30B completion
#                                         model, the 7B base model to fine-tune)
#   scripts/setup.sh --offline DIR        install from a folder made by
#                                         scripts/make-offline-bundle.sh; no network
#   scripts/setup.sh --completion-gguf PATH  use the 30B GGUF file already on disk
#   scripts/setup.sh --no-completion      skip the 30B (about 32.5 GB); the 7B completes
#   scripts/setup.sh --model-dir PATH     use a 7B base model already on disk
#   scripts/setup.sh --no-model           skip the 7B base model (no fine-tuning)
#   scripts/setup.sh --judge-dir PATH     use a Qwen4-35B-A3B GGUF folder already on disk
#   scripts/setup.sh --no-judge           skip the judge model (about 54 GB)
#
# Everything goes inside this folder: .venv (training), .venv-convert (GGUF
# conversion), .cache/llama.cpp, models/, bin/ (llama-server, if built here).
# JUDGE_QUANT=UD-Q3_K_XL scripts/setup.sh picks a smaller judge quant.
set -eu
cd "$(dirname "$0")/.."
. scripts/common.sh
chmod +x fim scripts/*.sh 2>/dev/null || true  # a copied folder can lose the executable bit

OFFLINE=""; MODEL_DIR=""; NO_MODEL=""; JUDGE_DIR=""; NO_JUDGE=""; COMPLETION_GGUF=""; NO_COMPLETION=""
while [ $# -gt 0 ]; do
  case "$1" in
    --offline) OFFLINE="$2"; shift 2 ;;
    --model-dir) MODEL_DIR="$2"; shift 2 ;;
    --no-model) NO_MODEL=1; shift ;;
    --completion-gguf) COMPLETION_GGUF="$2"; shift 2 ;;
    --no-completion) NO_COMPLETION=1; shift ;;
    --judge-dir) JUDGE_DIR="$2"; shift 2 ;;
    --no-judge) NO_JUDGE=1; shift ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) die "unknown option $1" ;;
  esac
done

[ "$(uname -s)" = Darwin ] && [ "$(uname -m)" = arm64 ] ||
  echo "warning: MLX training needs a Mac with Apple Silicon; continuing anyway" >&2

make_venv() {  # make_venv DIR
  if [ -x "$1/bin/python" ]; then return 0; fi
  if [ -z "$OFFLINE" ] && command -v uv >/dev/null; then
    uv venv -q -p "$PYTHON_VERSION" "$1"
  else
    py="$(command -v "python$PYTHON_VERSION" || command -v python3)" || die "python3 not found"
    "$py" -c 'import sys; sys.exit(not ((3,10) <= sys.version_info[:2] <= (3,13)))' ||
      die "need Python 3.10 to 3.13 ($py is $("$py" -V 2>&1)); install python$PYTHON_VERSION or uv"
    if [ -n "$OFFLINE" ] && [ -f "$OFFLINE/python-version" ]; then
      want="$(cat "$OFFLINE/python-version")"
      "$py" -c "import sys; sys.exit('%d.%d' % sys.version_info[:2] != '$want')" ||
        die "the bundle's packages are for Python $want; $py is $("$py" -V 2>&1)"
    fi
    "$py" -m venv "$1"
  fi
}

pip_install() {  # pip_install VENV REQFILE
  if [ -n "$OFFLINE" ]; then
    "$1/bin/python" -m pip install -q --no-index --find-links "$OFFLINE/wheels" -r "$2"
  elif command -v uv >/dev/null; then
    VIRTUAL_ENV="$1" uv pip install -q -r "$2"
  else
    "$1/bin/python" -m pip install -q -r "$2"
  fi
}

say "Python environment for training (.venv)"
make_venv .venv
pip_install .venv requirements/train.txt

say "Python environment for GGUF conversion (.venv-convert)"
make_venv .venv-convert
pip_install .venv-convert requirements/convert.txt

say "llama.cpp $LLAMA_CPP_TAG converter (.cache/llama.cpp)"
if [ ! -f .cache/llama.cpp/convert_hf_to_gguf.py ]; then
  mkdir -p .cache
  if [ -n "$OFFLINE" ]; then
    cp -R "$OFFLINE/llama.cpp" .cache/llama.cpp
  else
    git clone -q --depth 1 --branch "$LLAMA_CPP_TAG" "$LLAMA_CPP_URL" .cache/llama.cpp
  fi
fi

say "llama-server"
if [ -x bin/llama-server ] || command -v llama-server >/dev/null; then
  echo "found $( [ -x bin/llama-server ] && echo bin/llama-server || command -v llama-server )"
elif [ -n "$OFFLINE" ] && [ -x "$OFFLINE/bin/llama-server" ]; then
  mkdir -p bin && cp "$OFFLINE/bin/llama-server" bin/ && echo "copied to bin/llama-server"
elif build_llama_server .cache/llama.cpp bin; then
  echo "built bin/llama-server"
else
  echo "not found: install it with 'brew install llama.cpp', or install cmake and run this again"
fi

if [ -z "$NO_COMPLETION" ]; then
  say "Completion model (models/$COMPLETION_MODEL_DIR_NAME)"
  dest="models/$COMPLETION_MODEL_DIR_NAME"
  if [ -f "$dest/$COMPLETION_MODEL_FILE" ]; then
    echo "already there"
  elif [ -n "$COMPLETION_GGUF" ]; then
    [ -f "$COMPLETION_GGUF" ] || die "$COMPLETION_GGUF is not a file"
    mkdir -p "$dest" && ln -s "$(cd "$(dirname "$COMPLETION_GGUF")" && pwd)/$(basename "$COMPLETION_GGUF")" \
      "$dest/$COMPLETION_MODEL_FILE" && echo "linked $COMPLETION_GGUF"
  elif [ -n "$OFFLINE" ]; then
    [ -f "$OFFLINE/models/$COMPLETION_MODEL_DIR_NAME/$COMPLETION_MODEL_FILE" ] ||
      die "no models/$COMPLETION_MODEL_DIR_NAME/$COMPLETION_MODEL_FILE in $OFFLINE"
    mkdir -p "$dest" && cp "$OFFLINE/models/$COMPLETION_MODEL_DIR_NAME/$COMPLETION_MODEL_FILE" "$dest/"
  else
    echo "downloading $COMPLETION_MODEL_REPO (about 32.5 GB) ..."
    download_completion .venv/bin/python "$dest"
  fi
fi

if [ -z "$NO_MODEL" ]; then
  say "7B base model to fine-tune (models/$BASE_MODEL_DIR_NAME)"
  dest="models/$BASE_MODEL_DIR_NAME"
  if [ -f "$dest/config.json" ]; then
    echo "already there"
  elif [ -n "$MODEL_DIR" ]; then
    [ -f "$MODEL_DIR/config.json" ] || die "$MODEL_DIR has no config.json (need the Hugging Face folder, not a .gguf)"
    mkdir -p models && ln -s "$(cd "$MODEL_DIR" && pwd)" "$dest" && echo "linked $MODEL_DIR"
  elif [ -n "$OFFLINE" ]; then
    [ -d "$OFFLINE/models/$BASE_MODEL_DIR_NAME" ] || die "no models/$BASE_MODEL_DIR_NAME in $OFFLINE"
    mkdir -p models && cp -R "$OFFLINE/models/$BASE_MODEL_DIR_NAME" "$dest"
  else
    echo "downloading $BASE_MODEL_REPO (about 15 GB) ..."
    .venv/bin/python -c "import sys; from huggingface_hub import snapshot_download; snapshot_download(sys.argv[1], local_dir=sys.argv[2])" "$BASE_MODEL_REPO" "$dest"
  fi
fi

if [ -z "$NO_JUDGE" ]; then
  say "Judge model for cleaning data (models/$JUDGE_MODEL_DIR_NAME, $JUDGE_QUANT)"
  dest="models/$JUDGE_MODEL_DIR_NAME"
  if has_judge "$dest"; then
    echo "already there"
  elif [ -n "$JUDGE_DIR" ]; then
    [ -d "$JUDGE_DIR" ] || die "$JUDGE_DIR is not a folder"
    mkdir -p models && ln -s "$(cd "$JUDGE_DIR" && pwd)" "$dest" && echo "linked $JUDGE_DIR"
  elif [ -n "$OFFLINE" ]; then
    if [ -d "$OFFLINE/models/$JUDGE_MODEL_DIR_NAME" ]; then
      mkdir -p models && cp -R "$OFFLINE/models/$JUDGE_MODEL_DIR_NAME" "$dest"
    else
      echo "not in the bundle; skipped (the judge step is optional)"
    fi
  else
    echo "downloading $JUDGE_MODEL_REPO $JUDGE_QUANT + engram $JUDGE_ENGRAM (about 54 GB) ..."
    download_judge .venv/bin/python "$dest"
  fi
fi

if [ -z "$NO_MODEL" ]; then
  say "The 7B base model as GGUF (what the first fine-tuned 7B has to beat)"
  .venv/bin/python -c 'from fimdata import serve; print(serve.base_gguf())'
fi
if [ -z "$NO_COMPLETION" ] || [ -z "$NO_MODEL" ]; then
  say "Model that completes your code (out/current.gguf)"
  ./fim serve init
fi

say "Done"
echo "Next:  python3 scripts/build-vsix.py   then install out/fim-local-*.vsix in VS Code"
echo "       ./fim serve start               completion server for FIM Local"
echo "       ./fim auto                      a fine-tuning round, once you have coded a while"
