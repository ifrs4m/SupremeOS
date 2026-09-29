#!/usr/bin/env bash
# SUPREME-UB deploy / start script (Linux/macOS)
#
# Usage:
#   ./start.sh                 normal start (auto sharding)
#   ./start.sh --headless      no management bot (SUPREME_SKIP_BOT=true)
#   ./start.sh --single        force one process (no supervisor, no shards)
#   ./start.sh --check         run preflight only, do not start
#
# Environment knobs (all optional — defaults are derived from CPU count):
#   SUPREME_MODE=auto|sharded|single   how many processes to run
#   SUPREME_SHARD_COUNT=N              hosted-bot shards   (default: from CPUs)
#   SUPREME_UB_SHARDS=N                userbot shards      (default: from CPUs)
#   SUPREME_HTTP_VERSION=1.1|2         Bot API HTTP version (default 1.1;
#                                      HTTP/2 measured 60x more CPU per call)
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f ".env" ]; then
  echo "[start] .env not found - copying .env.example as template"
  cp .env.example .env
  echo "[start] EDIT .env and set BOT_TOKEN + OWNER_ID before first run"
  exit 1
fi

PY="${PYTHON:-python3}"

for arg in "$@"; do
  case "$arg" in
    --headless) export SUPREME_SKIP_BOT=true ;;
    --single)   export SUPREME_MODE=single ;;
    --sharded)  export SUPREME_MODE=sharded ;;
    --check)    CHECK_ONLY=1 ;;
    *) echo "[start] unknown option: $arg"; exit 2 ;;
  esac
done

echo "[start] preflight check..."
if ! "$PY" preflight.py; then
  echo "[start] preflight FAILED - fix the issues above before starting"
  exit 1
fi

if [ "${CHECK_ONLY:-0}" = "1" ]; then
  echo "[start] --check: preflight passed, not starting"
  exit 0
fi

# Show the operator how many processes are about to exist. Under sharding a
# single "python supreme.py" becomes a supervisor plus one process per shard,
# and that is surprising if you are watching CPU or a process list.
echo "[start] resolved topology:"
"$PY" - <<'PYEOF' || true
import os
from shard.topology import default_shard_counts
mode = os.getenv("SUPREME_MODE", "auto").lower()
host, ub = default_shard_counts()
host = int(os.getenv("SUPREME_SHARD_COUNT") or 0) or host
ub = int(os.getenv("SUPREME_UB_SHARDS") or 0) or ub
try:
    cpus = len(os.sched_getaffinity(0))
except AttributeError:
    cpus = os.cpu_count() or 1
if mode == "single":
    print(f"[start]   mode=single  -> 1 process ({cpus} CPU visible)")
else:
    total = host + ub + 1
    print(f"[start]   mode={mode or 'auto':<8} -> {total} processes "
          f"({host} host + {ub} ub + 1 lead) on {cpus} CPU")
print(f"[start]   HTTP/{os.getenv('SUPREME_HTTP_VERSION') or '1.1'}")
PYEOF

echo "[start] launching SUPREME-UB..."
exec "$PY" supreme.py
