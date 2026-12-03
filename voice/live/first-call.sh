#!/usr/bin/env bash
set -euo pipefail
umask 077

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
export VOICE_HOME
VOICE_HOME=$(realpath -m "${VOICE_HOME:-$HOME/voice}")
live="$VOICE_HOME/live"
bin="$VOICE_HOME/llamacpp/bin"
venv="$VOICE_HOME/venv-first-call"
commit=b4c0e00a4fcc0287d0bb32fd7cb0d8b286af73ed # llama.cpp b12428

fail() { printf 'first-call: %s\n' "$*" >&2; exit 1; }

download() {
  local url=$1 hash=$2 path=$3
  if [[ -f $path ]] && printf '%s  %s\n' "$hash" "$path" | sha256sum --check --status; then return; fi
  rm -f -- "$path.part"
  curl --fail --location --silent --show-error --retry 3 --output "$path.part" "$url"
  printf '%s  %s\n' "$hash" "$path.part" | sha256sum --check --status ||
    fail "SHA-256 mismatch for ${path##*/}"
  mv -f -- "$path.part" "$path"
}

gpu_arch() {
  local gpu capability memory
  gpu=$(nvidia-smi -i 0 --query-gpu=compute_cap,memory.total --format=csv,noheader,nounits) ||
    fail "an NVIDIA GPU and working driver are required"
  IFS=, read -r capability memory <<< "$gpu"
  capability=${capability/./}
  memory=${memory// /}
  [[ $capability =~ ^[0-9]+$ && $memory =~ ^[0-9]+$ ]] ||
    fail "could not read GPU capability and VRAM"
  (( capability >= 75 && memory >= 15000 )) ||
    fail "GPU 0 must have at least 15,000 MiB VRAM and CUDA compute capability 7.5"
  printf '%s\n' "$capability"
}

install_voice() {
  local arch cache source nvcc
  for tool in curl sha256sum cmake g++ tar python3 nvidia-smi; do
    command -v "$tool" >/dev/null || fail "install $tool before running install"
  done
  arch=$(gpu_arch)
  nvcc=${CUDACXX:-$(command -v nvcc || true)}
  nvcc=${nvcc:-/usr/local/cuda-12.8/bin/nvcc}
  [[ -x $nvcc ]] || fail "install CUDA Toolkit 12.8 or set CUDACXX to its nvcc"
  "$nvcc" --version | grep -q 'release 12\.8,' || fail "CUDA Toolkit 12.8 is required"
  python3 -c 'import sys; assert sys.version_info >= (3, 12)' ||
    fail "put Python 3.12 or newer on PATH"
  cache="$VOICE_HOME/cache"
  mkdir -p "$cache" "$VOICE_HOME/gguf"
  download "https://codeload.github.com/ggml-org/llama.cpp/tar.gz/$commit" \
    89bb54d634c2fff3444560b5bbdca607615a77edc4e74d1b9d13835a889b0abc "$cache/llama-$commit.tar.gz"
  download 'https://huggingface.co/LiquidAI/LFM3-Audio-2B-GGUF/resolve/39670cb5c42e9c4bfe046519ba7ffbe47f9552ad/LFM3-Audio-2B-Q4_K_M.gguf' \
    9a773289bd321ed879cd3a76545f6aca506e403851a45fb315420aee45625be2 "$VOICE_HOME/gguf/LFM3-Audio-2B-Q4_K_M.gguf"
  download 'https://huggingface.co/LiquidAI/LFM3-Audio-2B-GGUF/resolve/39670cb5c42e9c4bfe046519ba7ffbe47f9552ad/mmproj-LFM3-Audio-2B-Q8_0.gguf' \
    2b6648b1fd48af16aa0877b0592b144d15070783673e038a379fdbc51d40e365 "$VOICE_HOME/gguf/mmproj-LFM3-Audio-2B-Q8_0.gguf"
  download 'https://huggingface.co/LiquidAI/d1-2B-GGUF/resolve/4a181094d1b6addfaa3a0956f78e7ab2aa406a0c/d1-2B-Q4_K_M.gguf' \
    adca5789ad30ae6027e8e936749bb9f19673097492ab26fa1c5b69643ca50b4b "$VOICE_HOME/gguf/d1-2B-Q4_K_M.gguf"

  python3 -m venv "$venv"
  "$venv/bin/python" -m pip install --only-binary=:all: \
    -r voice/live/requirements-client.txt mcp-server-time==2026.11.11

  source="$cache/llama.cpp-$commit"
  tar -xzf "$cache/llama-$commit.tar.gz" -C "$cache"
  cmake -S "$source" -B "$source/build" -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=ON \
    -DCMAKE_CUDA_COMPILER="$nvcc" -DCMAKE_CUDA_ARCHITECTURES="$arch" \
    -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_USE_PREBUILT_UI=OFF
  cmake --build "$source/build" --config Release --target llama-server --parallel "${VOICE_BUILD_JOBS:-4}"
  mkdir -p "$bin"
  cp -a "$source/build/bin/." "$bin/"
  "$bin/llama-server" --version
  printf 'Voice runtime installed in %s\n' "$VOICE_HOME"
}

run_voice() {
  local origin=${1:-}
  [[ $# == 1 && -n $origin ]] || fail "usage: $0 start T3_BROWSER_ORIGIN"
  [[ -x $bin/llama-server && -x $venv/bin/python ]] || fail "run install first"
  local token=${VOICE_T3_TOKEN_FILE:-$VOICE_HOME/t3-fork-home/t3-seam-token}
  [[ -s $token ]] || fail "enroll the voice server with T3 first; token file not found: $token"
  export PATH="$venv/bin:$PATH" VOICE_MCP_TIME=mcp-server-time VOICE_AGENT=off
  export VOICE_T3_TOKEN_FILE="$token"
  export VOICE_T3_ORIGIN="${VOICE_T3_ORIGIN:-http://127.0.0.1:${VOICE_FORK_PORT:-3779}}"
  unset VOICE_D1_URL
  local port=${VOICE_LIVE_PORT:-8770}
  printf 'Voice server address: ws://127.0.0.1:%s\nVoice server secret file (keep private): %s/secret\n' "$port" "$live"
  exec "$venv/bin/python" -m voice.live.server --host 127.0.0.1 --port "$port" \
    --t3 on --decider d1 --local-text off --eou silence --allow-origin "$origin"
}

[[ $(uname -s) == Linux && $(uname -m) == x86_64 ]] || fail "Linux x86_64 is required"
command -v flock >/dev/null || fail "flock is required (util-linux)"
mkdir -p "$live"
mode=${1:-}
if (( $# > 0 )); then shift; fi
case "$mode" in
  install)
    [[ $# == 0 ]] || fail "usage: $0 install"
    exec 9>"$live/first-call.lock"
    flock -n 9 || fail "voice setup or server is already running"
    install_voice
    ;;
  start)
    exec 9>"$live/first-call.lock"
    flock -n 9 || fail "voice setup or server is already running"
    run_voice "$@"
    ;;
  *)
    fail "usage: $0 {install|start T3_BROWSER_ORIGIN}; stop a foreground server with Ctrl+C"
    ;;
esac
