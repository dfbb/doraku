#!/usr/bin/env bash
# Wrapper that injects isolated 3rd/runtime binaries ahead of host PATH and invokes doraku.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
RUNTIME_DIR="$REPO_ROOT/3rd/runtime"

export PATH="$RUNTIME_DIR/venv/bin:$RUNTIME_DIR/node/bin:$RUNTIME_DIR/pi/node_modules/.bin:$RUNTIME_DIR/bin:$PATH"
export DORAKU_RUNTIME_BIN_DIR="$RUNTIME_DIR"

exec "$RUNTIME_DIR/venv/bin/doraku" "$@"
