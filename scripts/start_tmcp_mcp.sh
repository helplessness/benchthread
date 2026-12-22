#!/bin/bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TCODE_ROOT="$(dirname "$SCRIPT_DIR")"
PROJECT_ROOT="$(dirname "$TCODE_ROOT")"
cd "$TCODE_ROOT"
ACTION="${1:-start}"
TARGET="${2:-all}"

# Keep the example standalone and fail before reading configuration or
# creating secrets if the operator's private registry isn't installed.
registry="$PROJECT_ROOT/tmcp/scripts/mcp_targets.sh"
if [[ "$TARGET" != community-predict && ! -f "$registry" ]]; then
    echo "[error] No operator registry installed. For the public example use $0 $ACTION community-predict." >&2
    exit 2
fi

# Artifact Server 与领域 MCP 默认使用 MCP 主机配置。
# 显式 TCODE_ENV_FILE 仍可为测试或特殊部署覆盖它。
# shellcheck source=scripts/load_tcode_env.sh
source "$TCODE_ROOT/scripts/load_tcode_env.sh"
if [ "$ACTION" = "issue-token" ]; then
    load_tcode_env "$TCODE_ROOT" "mcp_host.env" >&2 || exit 1
else
    load_tcode_env "$TCODE_ROOT" "mcp_host.env" || exit 1
fi

PYTHON_BIN="${PYTHON_BIN:-python3}"
LOG_DIR="${LOG_DIR:-$TCODE_ROOT/runs/mcp_logs}"
PID_DIR="${PID_DIR:-$TCODE_ROOT/runs/mcp_pids}"
TCODE_WORKDIR="${TCODE_WORKDIR:-$TCODE_ROOT}"

SERVERS=community-predict
SINGLE_TARGETS=""
module_for() { echo community-predict; }
port_for() { echo "${EXAMPLE_PORT:-10230}"; }
configure_service() { :; }
check_service() { :; }
usage() { echo "usage: $0 {start|stop|restart|status} community-predict" >&2; }

if [ "$TARGET" != community-predict ]; then
    # Only explicit management commands on paired installations.
    # shellcheck source=/dev/null
    source "$registry"
fi

# Resolve the portable TCode workspace scope after TCODE_WORKDIR is known.
# Protein Runs live below individual workspaces, so allowing the workdirs root
# also permits their nested .tcode/runs/protein directories without opening
# unrelated host paths. Explicit deployment overrides remain authoritative.
if [ -z "${TCODE_USER_WORKDIRS_ROOT:-}" ]; then
    TCODE_USER_WORKDIRS_ROOT="$TCODE_WORKDIR/workdirs"
elif [[ "$TCODE_USER_WORKDIRS_ROOT" != /* ]]; then
    TCODE_USER_WORKDIRS_ROOT="$TCODE_WORKDIR/$TCODE_USER_WORKDIRS_ROOT"
fi
export TCODE_USER_WORKDIRS_ROOT
if [ -z "${TMCP_ALLOWED_WORKSPACE_ROOTS:-}" ]; then
    TMCP_ALLOWED_WORKSPACE_ROOTS="$TCODE_USER_WORKDIRS_ROOT"
fi
export TMCP_ALLOWED_WORKSPACE_ROOTS
if [ -z "${TMCP_ISSUER_WORKSPACE_ROOTS:-}" ]; then
    TMCP_ISSUER_WORKSPACE_ROOTS="$(
        "$PYTHON_BIN" -c 'import json, sys; print(json.dumps({"tcode": sys.argv[1]}))' \
            "$TCODE_USER_WORKDIRS_ROOT"
    )"
fi
export TMCP_ISSUER_WORKSPACE_ROOTS

mkdir -p "$LOG_DIR" "$PID_DIR"

is_running() {
    local pid="$1"
    kill -0 "$pid" 2>/dev/null
}

start_server() {
    local name="$1"
    local module
    module="$(module_for "$name")"
    local python_bin="$PYTHON_BIN"
    local command=("$python_bin" -m "$module")
    local python_path="$PROJECT_ROOT:${PYTHONPATH:-}"
    configure_service
    if [ "$name" = "community-predict" ]; then
        command=("$python_bin" "$TCODE_ROOT/examples/third_party_mcp/remote_server.py")
        export EXAMPLE_HOST="${EXAMPLE_HOST:-0.0.0.0}"
        export EXAMPLE_PORT="${EXAMPLE_PORT:-10230}"
        export EXAMPLE_DATA_ROOT="${EXAMPLE_DATA_ROOT:-$TCODE_ROOT/runs/community-predict}"
    fi
    local pid_file="$PID_DIR/$name.pid"
    local log_file="$LOG_DIR/$name.log"

    if [ -f "$pid_file" ]; then
        local pid
        pid="$(cat "$pid_file")"
        if is_running "$pid"; then
            echo "[skip] $name already running (pid=$pid, port=$(port_for "$name"))"
            return 0
        fi
        rm -f "$pid_file"
    fi

    if ! PYTHONPATH="$python_path" "$python_bin" -c "import fastmcp" >/dev/null 2>&1; then
        echo "[error] fastmcp not found for $name in interpreter: $python_bin" >&2
        return 1
    fi
    check_service

    echo "[start] $name (module=$module, port=$(port_for "$name"), python=$python_bin)"
    PYTHONPATH="$python_path" TCODE_WORKDIR="$TCODE_WORKDIR" nohup "${command[@]}" >"$log_file" 2>&1 &
    local pid=$!
    echo "$pid" >"$pid_file"
    sleep 1

    if is_running "$pid"; then
        echo "  -> started pid=$pid log=$log_file"
    else
        echo "  -> failed to start, check log: $log_file"
        return 1
    fi
}

stop_server() {
    local name="$1"
    local pid_file="$PID_DIR/$name.pid"

    if [ ! -f "$pid_file" ]; then
        echo "[skip] $name not running (no pid file)"
        return 0
    fi

    local pid
    pid="$(cat "$pid_file")"
    if is_running "$pid"; then
        echo "[stop] $name (pid=$pid)"
        kill "$pid" 2>/dev/null || true
        sleep 1
        if is_running "$pid"; then
            echo "  -> force kill $pid"
            kill -9 "$pid" 2>/dev/null || true
        fi
    else
        echo "[skip] $name stale pid file (pid=$pid)"
    fi
    rm -f "$pid_file"
}

status_server() {
    local name="$1"
    local pid_file="$PID_DIR/$name.pid"
    local log_file="$LOG_DIR/$name.log"
    local port
    port="$(port_for "$name")"

    if [ -f "$pid_file" ]; then
        local pid
        pid="$(cat "$pid_file")"
        if is_running "$pid"; then
            echo "[up]   $name pid=$pid port=$port log=$log_file"
            return 0
        fi
    fi
    echo "[down] $name port=$port log=$log_file"
}

resolve_targets() {
    local target="$1"
    if [ "$target" = "all" ]; then
        echo "$SERVERS"
        return 0
    fi
    for s in $SERVERS $SINGLE_TARGETS; do
        if [ "$s" = "$target" ]; then
            echo "$target"
            return 0
        fi
    done

    echo "unknown target: $target" >&2
    exit 1
}

TARGETS="$(resolve_targets "$TARGET")"

case "$ACTION" in
    start)
        for s in $TARGETS; do
            start_server "$s"
        done
        ;;
    stop)
        for s in $TARGETS; do
            stop_server "$s"
        done
        ;;
    restart)
        for s in $TARGETS; do
            stop_server "$s"
        done
        for s in $TARGETS; do
            start_server "$s"
        done
        ;;
    status)
        for s in $TARGETS; do
            status_server "$s"
        done
        ;;
    *)
        usage
        exit 1
        ;;
esac
