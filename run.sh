#!/usr/bin/env sh
# iBOT FOREX AI launcher.
# Creates the Python virtualenv on first run, builds the frontend if needed,
# and starts the FastAPI server (which also serves the built web UI).
#
# Usage:   sh run.sh            (then open http://127.0.0.1:8000)
# Env:     HOST (default 0.0.0.0), PORT (default 8000), PYTHON (default python3)
# Extra arguments are passed to uvicorn, e.g.:  sh run.sh --reload
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PY=${PYTHON:-python3}
VENV="$ROOT/.venv"

if [ ! -x "$VENV/bin/python" ]; then
  echo "[run] creating virtualenv in $VENV"
  "$PY" -m venv "$VENV"
  "$VENV/bin/python" -m pip install --upgrade pip
  "$VENV/bin/python" -m pip install -r "$ROOT/backend/requirements.txt"
fi

if [ ! -f "$ROOT/frontend/dist/index.html" ]; then
  if command -v npm >/dev/null 2>&1; then
    echo "[run] building frontend (first run only)"
    (
      cd "$ROOT/frontend"
      if [ ! -d node_modules ]; then npm install; fi
      npm run build
    )
  else
    echo "[run] WARNING: frontend not built and npm not found; only the API will be available." >&2
  fi
fi

HOST=${HOST:-0.0.0.0}
PORT=${PORT:-8000}
echo "[run] starting iBOT FOREX AI on http://$HOST:$PORT"
cd "$ROOT/backend"
exec "$VENV/bin/python" -m uvicorn app.main:app --host "$HOST" --port "$PORT" "$@"
