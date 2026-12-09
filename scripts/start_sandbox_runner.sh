#!/bin/bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

# TCODE_SANDBOX_RUNNER_ENV_FILE 仍可兼容使用，但新部署统一使用 TCODE_ENV_FILE。
# shellcheck source=scripts/load_tcode_env.sh
source "$PROJECT_DIR/scripts/load_tcode_env.sh"
load_tcode_env "$PROJECT_DIR" || exit 1

PYTHON_BIN="${PYTHON_BIN:-python3}"
HOST="${TCODE_SANDBOX_RUNNER_HOST:-127.0.0.1}"
PORT="${TCODE_SANDBOX_RUNNER_PORT:-19091}"
SERVICE_LOG_DIR="${TCODE_SANDBOX_RUNNER_SERVICE_LOG_DIR:-$PROJECT_DIR/runs/sandbox_runner}"
SERVICE_PID_DIR="${TCODE_SANDBOX_RUNNER_SERVICE_PID_DIR:-$PROJECT_DIR/runs/sandbox_runner}"
PID_FILE="$SERVICE_PID_DIR/sandbox-runner.pid"
LOG_FILE="$SERVICE_LOG_DIR/sandbox-runner.log"
mkdir -p "$SERVICE_LOG_DIR" "$SERVICE_PID_DIR"

prepare_local_runner_token() {
    local require_token auto_create token_file token_dir temp_file
    require_token="$(printf '%s' "${TCODE_SANDBOX_RUNNER_REQUIRE_TOKEN:-true}" | tr '[:upper:]' '[:lower:]')"
    auto_create="$(printf '%s' "${TCODE_SANDBOX_AUTO_CREATE_TOKEN:-false}" | tr '[:upper:]' '[:lower:]')"
    token_file="${TCODE_SANDBOX_RUNNER_TOKEN_FILE:-}"

    case "$require_token" in
        1|true|yes|on) ;;
        *) return 0 ;;
    esac
    if [ -n "${TCODE_SANDBOX_RUNNER_TOKEN:-}" ]; then
        return 0
    fi
    case "$auto_create" in
        1|true|yes|on) ;;
        *) return 0 ;;
    esac
    if [ -z "$token_file" ]; then
        echo "TCODE_SANDBOX_RUNNER_TOKEN_FILE is required for local token creation." >&2
        exit 1
    fi
    if [ -s "$token_file" ]; then
        chmod 600 "$token_file"
        return 0
    fi

    token_dir="$(dirname "$token_file")"
    mkdir -p "$token_dir"
    chmod 700 "$token_dir"
    temp_file="${token_file}.tmp.$$"
    # Limit the token in a subshell.  Changing the parent shell's umask here
    # would leak into uvicorn and make host/container job-control paths too
    # restrictive for the fixed container uid.
    (umask 077; "$PYTHON_BIN" -c 'import secrets; print(secrets.token_hex(32))' > "$temp_file")
    chmod 600 "$temp_file"
    mv "$temp_file" "$token_file"
    echo "Created local sandbox runner token: $token_file"
}

source "$SCRIPT_DIR/service_lifecycle.sh"

service_preflight() {
    if [ "$HOST" != "127.0.0.1" ] && [ "$HOST" != "::1" ]; then
        echo "Refusing to expose sandbox runner on non-loopback host: $HOST" >&2
        return 1
    fi
    if ! "$PYTHON_BIN" -c "import uvicorn, tcode_agent.runtime.sandbox.runner_app" >/dev/null 2>&1; then
        echo "[error] sandbox-runner requires uvicorn and tcode runtime: $PYTHON_BIN" >&2
        return 1
    fi
    prepare_local_runner_token
}

service_health() {
    local health_host=127.0.0.1
    if [ "$HOST" = ::1 ]; then health_host='[::1]'; fi
    "$PYTHON_BIN" -c '
import sys
from urllib.request import urlopen

with urlopen(sys.argv[1], timeout=1):
    pass
' "http://$health_host:$PORT/health"
}

if [ "$#" -gt 2 ]; then service_usage; fi
run_service sandbox-runner "host=$HOST, port=$PORT" "${1:-start}" "${2:-}" \
    "$PYTHON_BIN" -m uvicorn tcode_agent.runtime.sandbox.runner_app:create_runner_app \
    --factory --host "$HOST" --port "$PORT" --workers 1
