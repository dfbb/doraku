#!/usr/bin/env bash
# Build a standalone, stdlib-only Python zipapp bundle (doraku-widget.pyz) for macOS/Linux/Windows hosts.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
OUT_PATH="${1:-$REPO_ROOT/dist/doraku-widget.pyz}"
mkdir -p "$(dirname "$OUT_PATH")"

PYTHON_BIN="python3"
if [ -x "$REPO_ROOT/3rd/runtime/venv/bin/python" ]; then
  PYTHON_BIN="$REPO_ROOT/3rd/runtime/venv/bin/python"
fi

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$STAGE/doraku/widget"
printf '"""Doraku standalone widget package namespace."""\n' > "$STAGE/doraku/__init__.py"
cp "$REPO_ROOT"/src/doraku/widget/*.py "$STAGE/doraku/widget/"
cat > "$STAGE/__main__.py" <<'EOF'
import sys
from doraku.widget.cli import main

if __name__ == "__main__":
    sys.exit(main())
EOF

"$PYTHON_BIN" -m zipapp "$STAGE" -o "$OUT_PATH" -p "/usr/bin/env python3"
chmod +x "$OUT_PATH"
echo "Built standalone Doraku Widget bundle: $OUT_PATH"
