#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="${FUSION_HARNESS_DIR:-$HOME/.fusion-harness}"
SOCKET="${FUSION_HARNESS_SOCKET:-${FUSION_HOME:-$HOME/.fusion}/run/harness.sock}"
DB="${FUSION_HARNESS_LEDGER:-$DATA_DIR/usage.db}"
LOG_DIR="$DATA_DIR/log"
PIDFILE="$DATA_DIR/harness.pid"
LOGFILE="$LOG_DIR/harness.log"
PYTHON="${FUSION_HARNESS_PYTHON:-/Users/dahai/fusion/.venv/bin/python}"

mkdir -p "$DATA_DIR" "$LOG_DIR" "$(dirname "$SOCKET")"

socket_answering() {
    "$PYTHON" - "$SOCKET" <<'PY'
import socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(1)
try:
    s.connect(sys.argv[1])
except OSError:
    sys.exit(1)
finally:
    s.close()
sys.exit(0)
PY
}

running_pid() {
    [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null && cat "$PIDFILE"
}

start() {
    if socket_answering; then
        echo "harness: already serving on $SOCKET"
        return 0
    fi
    echo "harness: starting on $SOCKET (ledger $DB)"
    nohup "$PYTHON" -m fusion_harness.daemon \
        --socket "$SOCKET" --ledger "$DB" \
        >> "$LOGFILE" 2>&1 &
    echo $! > "$PIDFILE"
    for _ in $(seq 1 30); do
        if socket_answering; then
            echo "harness: started (pid $(cat "$PIDFILE"), log $LOGFILE)"
            return 0
        fi
        if ! kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
            echo "harness: daemon exited during startup; see $LOGFILE"
            return 1
        fi
        sleep 0.5
    done
    echo "harness: socket never became ready; see $LOGFILE"
    return 1
}

stop() {
    local pid
    pid="$(running_pid || true)"
    if [ -n "$pid" ]; then
        kill -TERM "$pid"
        for _ in $(seq 1 20); do
            kill -0 "$pid" 2>/dev/null || break
            sleep 0.25
        done
        rm -f "$PIDFILE"
        echo "harness: stopped (pid $pid)"
    else
        echo "harness: no pidfile or process not running"
    fi
    rm -f "$PIDFILE"
}

status() {
    local pid
    pid="$(running_pid || true)"
    if socket_answering; then
        echo "harness: running (pid ${pid:-unknown}, socket $SOCKET, ledger $DB)"
    else
        echo "harness: stopped"
        return 1
    fi
}

case "${1:-status}" in
    start) start ;;
    stop) stop ;;
    status) status ;;
    restart) stop; start ;;
    log) tail -n "${2:-50}" -f "$LOGFILE" ;;
    *) echo "usage: $0 {start|stop|status|restart|log [n]}"; exit 1 ;;
esac
