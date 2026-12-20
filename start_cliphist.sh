#!/bin/bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
RUN_PY="$APP_DIR/run.py"
PYTHON="$APP_DIR/.venv/bin/python"

if [[ ! -f "$RUN_PY" ]]; then
  echo "[ERROR] run.py not found: $RUN_PY" >&2
  exit 1
fi

if [[ ! -x "$PYTHON" ]]; then
  PYTHON="$(command -v python3 || true)"
fi

if [[ -z "${PYTHON}" ]]; then
  echo "[ERROR] Python not found. Create the project environment first:" >&2
  echo "        python3 -m venv \"$APP_DIR/.venv\"" >&2
  echo "        \"$APP_DIR/.venv/bin/python\" -m pip install -r \"$APP_DIR/requirements.txt\"" >&2
  exit 1
fi

cd "$APP_DIR"
nohup "$PYTHON" "$RUN_PY" >/dev/null 2>&1 &
echo "[OK] ClipHist started."
