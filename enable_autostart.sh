#!/bin/bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON="$APP_DIR/.venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
  PYTHON="$(command -v python3)"
fi

cd "$APP_DIR"
if [[ "${1:-}" == "remove" || "${1:-}" == "uninstall" ]]; then
  "$PYTHON" - <<'PY'
from cliphist.autostart import set_autostart_enabled
set_autostart_enabled(False)
print("[OK] Auto-start disabled.")
PY
  exit 0
fi

"$PYTHON" - <<'PY'
from cliphist.autostart import set_autostart_enabled
set_autostart_enabled(True)
print("[OK] Auto-start enabled.")
PY
"$APP_DIR/start_cliphist.sh"
