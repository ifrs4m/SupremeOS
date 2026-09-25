#!/usr/bin/env bash
# SUPREME-UB deploy / start script (Linux/macOS)
# Usage: ./start.sh            (or: ./start.sh --headless)
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f ".env" ]; then
  echo "[start] .env not found - copying .env.example as template"
  cp .env.example .env
  echo "[start] EDIT .env and set BOT_TOKEN + OWNER_ID before first run"
  exit 1
fi

if [ "${1:-}" = "--headless" ]; then
  export SUPREME_SKIP_BOT=true
fi

echo "[start] preflight check..."
python3 preflight.py

echo "[start] launching SUPREME-UB..."
exec python3 supreme.py
