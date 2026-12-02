#!/usr/bin/env bash
# Launch the Doraku Desktop Widget host (works on macOS/Linux/Windows Python 3.12+ without backend deps).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
BUNDLE="$REPO_ROOT/dist/doraku-widget.pyz"

if [ -f "$BUNDLE" ]; then
  exec python3 "$BUNDLE" "$@"
fi

if [ -x "$REPO_ROOT/3rd/runtime/venv/bin/doraku-widget" ]; then
  exec "$REPO_ROOT/3rd/runtime/venv/bin/doraku-widget" "$@"
fi

PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m doraku.widget.cli "$@"
