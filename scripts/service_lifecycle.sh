# Shared foreground and detached lifecycle. Entry scripts supply preflight,
# health check, command, and their own PID/log locations.

service_is_running() {
    [[ "$1" =~ ^([2-9]|[1-9][0-9]+)$ ]] && kill -0 "$1" 2>/dev/null
}

service_remove_pid() {
    if [ -f "$PID_FILE" ] && [ "$(<"$PID_FILE")" = "$1" ]; then
        rm -f "$PID_FILE"
    fi
}

service_terminate() {
    local pid="$1"
    if service_is_running "$pid"; then
        kill -TERM "$pid" 2>/dev/null || true
        sleep 1
    fi
    if service_is_running "$pid"; then
        kill -KILL "$pid" 2>/dev/null || true
    fi
    service_remove_pid "$pid"
}

service_stop() {
    if [ ! -f "$PID_FILE" ]; then
        echo "[skip] $service_name not running"
        return
    fi
    service_terminate "$(<"$PID_FILE")"
    echo "[stop] $service_name"
}

service_foreground_signal() {
    trap - INT TERM HUP
    kill -TERM "$1" 2>/dev/null || true
    wait "$1" 2>/dev/null || true
    service_remove_pid "$1"
    echo "[stop] $service_name"
    exit "$2"
}

service_start() {
    if [ -f "$PID_FILE" ] && service_is_running "$(<"$PID_FILE")"; then
        echo "[skip] $service_name already running (pid=$(<"$PID_FILE"), $service_address)"
        return
    fi
    rm -f "$PID_FILE"
    service_preflight || return $?

    local pid exit_code attempt
    if [ "$detached" = 1 ]; then
        echo "[start] $service_name in background ($service_address, python=$PYTHON_BIN)"
        nohup "$@" >"$LOG_FILE" 2>&1 &
    else
        echo "[start] $service_name in foreground ($service_address, python=$PYTHON_BIN)"
        echo "  -> press Ctrl+C to stop"
        "$@" &
    fi
    pid=$!
    if ! echo "$pid" >"$PID_FILE"; then
        service_terminate "$pid"
        wait "$pid" 2>/dev/null || true
        return 1
    fi

    if [ "$detached" = 1 ]; then
        for ((attempt=0; attempt<30; attempt++)); do
            if ! service_is_running "$pid"; then break; fi
            if service_health >/dev/null 2>&1 && service_is_running "$pid"; then
                echo "  -> started in background pid=$pid log=$LOG_FILE"
                return
            fi
            sleep 0.5
        done
        service_terminate "$pid"
        wait "$pid" 2>/dev/null || true
        echo "  -> failed to become ready, check log: $LOG_FILE" >&2
        return 1
    fi

    trap 'service_foreground_signal "$pid" 130' INT
    trap 'service_foreground_signal "$pid" 143' TERM
    trap 'service_foreground_signal "$pid" 129' HUP
    exit_code=0
    wait "$pid" || exit_code=$?
    trap - INT TERM HUP
    service_remove_pid "$pid"
    return "$exit_code"
}

service_usage() {
    echo "usage: $0 {start|restart} [-d|--detach] | {stop|status}" >&2
    return 1
}

run_service() {
    local service_name="$1" service_address="$2" action="$3" mode="$4"
    shift 4
    local detached=0
    case "$action" in
        -d|--detach) action=start; mode=-d ;;
    esac
    case "$mode" in
        '') ;;
        -d|--detach) detached=1 ;;
        *) service_usage; return 1 ;;
    esac
    case "$action" in
        start) service_start "$@" ;;
        stop) service_stop ;;
        restart) service_stop; service_start "$@" ;;
        status)
            if [ "$detached" = 1 ]; then service_usage; return 1; fi
            if [ -f "$PID_FILE" ] && service_is_running "$(<"$PID_FILE")"; then
                echo "[up] $service_name pid=$(<"$PID_FILE") $service_address log=$LOG_FILE"
            else
                echo "[down] $service_name $service_address log=$LOG_FILE"
            fi ;;
        *) service_usage ;;
    esac
}
