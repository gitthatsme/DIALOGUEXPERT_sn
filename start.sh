#!/usr/bin/env bash
# Запуск SkyNet Review на Linux и macOS: создаёт .venv, ставит зависимости из requirements.txt, запускает сервер.
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONUTF8=1
PY="${PYTHON:-python3}"
PORT="${PORT:-8000}"
command -v "$PY" >/dev/null 2>&1 || { echo "Python 3.10+ не найден (задайте PYTHON=/путь/к/python3)"; exit 1; }
[ -x .venv/bin/python ] || "$PY" -m venv .venv
.venv/bin/python -m pip install -q -r requirements.txt
echo "SkyNet Review: http://127.0.0.1:${PORT}   (остановить: Ctrl+C)"
exec .venv/bin/python -m uvicorn --app-dir backend server:app --host 127.0.0.1 --port "$PORT"
