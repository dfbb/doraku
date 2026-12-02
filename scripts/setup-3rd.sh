#!/usr/bin/env bash
# Install all third-party runtimes and tools strictly inside <repo>/3rd/runtime/ (Linux only).
set -euo pipefail

if [ "$(uname -s)" != "Linux" ]; then
  echo "ERROR: Doraku backend and 3rd/runtime/ only support Linux. Use Docker on macOS." >&2
  exit 1
fi

ARCH="$(uname -m)"
case "$ARCH" in
  aarch64|arm64)
    UV_ARCH="aarch64-unknown-linux-gnu"
    NODE_ARCH="linux-arm64"
    ;;
  x86_64|amd64)
    UV_ARCH="x86_64-unknown-linux-gnu"
    NODE_ARCH="linux-x64"
    ;;
  *)
    echo "ERROR: Unsupported Linux architecture: $ARCH" >&2
    exit 1
    ;;
esac

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
RUNTIME_DIR="$REPO_ROOT/3rd/runtime"
UV_BIN_DIR="$RUNTIME_DIR/bin"
UV_CACHE="$RUNTIME_DIR/uv-cache"
UV_PY_DIR="$RUNTIME_DIR/python"
VENV_DIR="$RUNTIME_DIR/venv"
NODE_DIR="$RUNTIME_DIR/node"
PI_DIR="$RUNTIME_DIR/pi"
NPM_CACHE="$RUNTIME_DIR/npm-cache"
AR_HOME="$RUNTIME_DIR/agent-reach-home"
PI_CONFIG="$RUNTIME_DIR/pi-config"

mkdir -p "$UV_BIN_DIR" "$UV_CACHE" "$UV_PY_DIR" "$PI_DIR" "$NPM_CACHE" "$AR_HOME" "$PI_CONFIG"
chmod 0700 "$AR_HOME" "$PI_CONFIG"

export UV_CACHE_DIR="$UV_CACHE"
export UV_PYTHON_INSTALL_DIR="$UV_PY_DIR"
export UV_TOOL_DIR="$RUNTIME_DIR/uv-tools"
export UV_TOOL_BIN_DIR="$UV_BIN_DIR"
export XDG_CACHE_HOME="$RUNTIME_DIR/xdg-cache"
mkdir -p "$XDG_CACHE_HOME"

# 1. Install uv into 3rd/runtime/bin/
if [ ! -x "$UV_BIN_DIR/uv" ]; then
  echo "[setup-3rd] Installing uv into $UV_BIN_DIR ..."
  UV_TMP="$(mktemp -d)"
  trap 'rm -rf "$UV_TMP"' EXIT
  curl -fsSL "https://github.com/astral-sh/uv/releases/latest/download/uv-${UV_ARCH}.tar.gz" \
    | tar -xz -C "$UV_TMP"
  find "$UV_TMP" -maxdepth 2 -type f \( -name uv -o -name uvx \) -exec cp {} "$UV_BIN_DIR/" \;
  chmod +x "$UV_BIN_DIR/uv"
  [ -f "$UV_BIN_DIR/uvx" ] && chmod +x "$UV_BIN_DIR/uvx"
  rm -rf "$UV_TMP"
  trap - EXIT
fi

UV="$UV_BIN_DIR/uv"
echo "[setup-3rd] uv: $($UV --version)"

# 2. Install isolated Python 3.12 and create venv in 3rd/runtime/venv/
if [ ! -x "$VENV_DIR/bin/python" ]; then
  echo "[setup-3rd] Installing isolated Python 3.12 into $UV_PY_DIR ..."
  "$UV" python install 3.12
  echo "[setup-3rd] Creating venv at $VENV_DIR ..."
  "$UV" venv --python 3.12 "$VENV_DIR"
fi

# 3. Install Doraku + dev dependencies into 3rd/runtime/venv/
echo "[setup-3rd] Installing doraku[dev] into $VENV_DIR ..."
"$UV" pip install --python "$VENV_DIR/bin/python" -e "$REPO_ROOT[dev]"

# 4. Install Agent-Reach STRICTLY from local 3rd/refs/Agent-Reach (NEVER PyPI)
AR_SRC="$REPO_ROOT/3rd/refs/Agent-Reach"
if [ ! -d "$AR_SRC" ]; then
  echo "ERROR: Local Agent-Reach source missing at $AR_SRC. Clone it before setup." >&2
  exit 1
fi
echo "[setup-3rd] Installing Agent-Reach from local source $AR_SRC ..."
"$UV" pip install --python "$VENV_DIR/bin/python" -e "$AR_SRC"

# 5. Install isolated Node.js 22.19+ into 3rd/runtime/node/
if [ ! -x "$NODE_DIR/bin/node" ]; then
  echo "[setup-3rd] Resolving latest Node.js v22 LTS for $NODE_ARCH ..."
  NODE_TARBALL="$(curl -fsSL https://nodejs.org/dist/latest-v22.x/SHASUMS256.txt \
    | awk -v arch="$NODE_ARCH" '$2 ~ ("^node-v22\\.[0-9]+\\.[0-9]+-" arch "\\.tar\\.xz$") {print $2; exit}')"
  if [ -z "$NODE_TARBALL" ]; then
    echo "ERROR: Could not resolve Node.js v22 tarball for $NODE_ARCH" >&2
    exit 1
  fi
  echo "[setup-3rd] Downloading $NODE_TARBALL into $NODE_DIR ..."
  NODE_TMP="$(mktemp -d)"
  trap 'rm -rf "$NODE_TMP"' EXIT
  curl -fsSL "https://nodejs.org/dist/latest-v22.x/$NODE_TARBALL" \
    | tar -xJ --strip-components=1 -C "$NODE_TMP"
  rm -rf "$NODE_DIR"
  mkdir -p "$NODE_DIR"
  cp -a "$NODE_TMP/." "$NODE_DIR/"
  rm -rf "$NODE_TMP"
  trap - EXIT
fi
echo "[setup-3rd] node: $("$NODE_DIR/bin/node" --version)"

# 6. Install @earendil-works/pi-coding-agent with --ignore-scripts into 3rd/runtime/pi/
if [ ! -x "$PI_DIR/node_modules/.bin/pi" ]; then
  echo "[setup-3rd] Installing @earendil-works/pi-coding-agent (--ignore-scripts) into $PI_DIR ..."
  PATH="$NODE_DIR/bin:$PATH" "$NODE_DIR/bin/npm" install \
    --prefix "$PI_DIR" \
    --cache "$NPM_CACHE" \
    --ignore-scripts \
    --no-audit \
    --no-fund \
    @earendil-works/pi-coding-agent
fi

echo "[setup-3rd] Verification:"
echo "  pytest:      $("$VENV_DIR/bin/pytest" --version | head -n 1)"
echo "  agent-reach: $(command -v "$VENV_DIR/bin/agent-reach")"
echo "  node:        $("$NODE_DIR/bin/node" --version)"
echo "  pi:          $(command -v "$PI_DIR/node_modules/.bin/pi")"
echo "[setup-3rd] Done."
