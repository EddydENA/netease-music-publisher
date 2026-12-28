#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PYEXE=""
if command -v python3 >/dev/null 2>&1; then
  PYEXE="python3"
elif command -v python >/dev/null 2>&1; then
  PYEXE="python"
else
  echo "[ERROR] 未检测到 Python 3.10+"
  exit 1
fi

"$PYEXE" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"
if ! "$PYEXE" -m pip show playwright >/dev/null 2>&1; then
  "$PYEXE" -m pip install -r requirements.txt
fi
if ! "$PYEXE" -c "from playwright.sync_api import sync_playwright; p=sync_playwright().start(); b=p.chromium.launch(headless=True); b.close(); p.stop()" >/dev/null 2>&1; then
  "$PYEXE" -m playwright install chromium
fi

exec "$PYEXE" netease_gui.py
