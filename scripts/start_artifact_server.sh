#!/bin/bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TCODE_ROOT="$(dirname "$SCRIPT_DIR")"
PROJECT_ROOT="$(dirname "$TCODE_ROOT")"
source "$TCODE_ROOT/scripts/load_tcode_env.sh"
load_tcode_env "$TCODE_ROOT" "mcp_host.env" || exit 1

PYTHON_BIN="${PYTHON_BIN:-python3}"
LOG_DIR="${LOG_DIR:-$TCODE_ROOT/runs/mcp_logs}"
PID_DIR="${PID_DIR:-$TCODE_ROOT/runs/mcp_pids}"
PID_FILE="$PID_DIR/artifact-server.pid"
LOG_FILE="$LOG_DIR/artifact-server.log"
mkdir -p "$LOG_DIR" "$PID_DIR"

source "$SCRIPT_DIR/service_lifecycle.sh"

service_preflight() {
    if ! PYTHONPATH="$PROJECT_ROOT:${PYTHONPATH:-}" "$PYTHON_BIN" -c "import fastapi, uvicorn, multipart" >/dev/null 2>&1; then
        echo "[error] artifact-server requires fastapi, uvicorn and python-multipart: $PYTHON_BIN" >&2
        return 1
    fi
}

PORT="${TMCP_ARTIFACT_PORT:-10120}"
service_health() {
    "$PYTHON_BIN" -c '
import os
import sys
from urllib.request import Request, urlopen

token = os.environ.get("TMCP_ARTIFACT_API_TOKEN") or os.environ.get("TMCP_SERVICE_API_TOKEN", "")
request = Request(sys.argv[1], headers={"X-Artifact-Token": token} if token else {})
with urlopen(request, timeout=1):
    pass
' "http://127.0.0.1:$PORT/health"
}

if [ "$#" -gt 2 ]; then service_usage; fi
run_service artifact-server "port=$PORT" "${1:-start}" "${2:-}" \
    env "PYTHONPATH=$PROJECT_ROOT:${PYTHONPATH:-}" "$PYTHON_BIN" -m tmcp.artifact_server
