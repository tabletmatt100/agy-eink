#!/data/data/com.termux/files/usr/bin/bash
# Keeps the agy-eink HTTP/SSE bridge running in the background on port 8765.
# Safe to call repeatedly (e.g. from ~/.bashrc or ~/.termux/boot/).

export PATH="$HOME/.local/bin:$PATH"

PORT=8765
HOST="127.0.0.1"
SCRIPT="$HOME/agy-eink/bridge.py"
CACHE_DIR="$HOME/.cache"
PID_FILE="$CACHE_DIR/agy-eink-bridge.pid"
LOG_FILE="$CACHE_DIR/agy-eink-bridge.log"

mkdir -p "$CACHE_DIR"

is_running() {
  if [ -f "$PID_FILE" ]; then
    pid=$(cat "$PID_FILE" 2>/dev/null)
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
  fi
  python3 -c "import socket, sys; s = socket.socket(); s.settimeout(0.3); sys.exit(0 if s.connect_ex(('$HOST', $PORT)) == 0 else 1)" 2>/dev/null
}

start_bridge() {
  if is_running; then
    return 0
  fi
  python3 - "$SCRIPT" "$HOST" "$PORT" "$HOME" "$LOG_FILE" "$PID_FILE" <<'PY'
import subprocess, sys
script, host, port, cwd, log_file, pid_file = sys.argv[1:]
with open(log_file, "ab") as log, open("/dev/null", "rb") as devnull:
    p = subprocess.Popen(
        [sys.executable, script, "--host", host, "--port", port, "--cwd", cwd],
        stdin=devnull,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
    )
with open(pid_file, "w") as f:
    f.write(str(p.pid) + "\n")
PY
}

stop_bridge() {
  if [ -f "$PID_FILE" ]; then
    pid=$(cat "$PID_FILE" 2>/dev/null)
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null
    fi
    rm -f "$PID_FILE"
  fi
  pkill -f "agy-eink/bridge.py" 2>/dev/null || true
}

case "${1:-start}" in
  start)
    start_bridge
    ;;
  stop)
    stop_bridge
    echo "Stopped agy-eink bridge."
    ;;
  restart)
    stop_bridge
    sleep 0.3
    start_bridge
    echo "Restarted agy-eink bridge on http://$HOST:$PORT"
    ;;
  status)
    if is_running; then
      echo "Running on http://$HOST:$PORT (pid $(cat "$PID_FILE" 2>/dev/null || echo '?'))"
    else
      echo "Not running."
      exit 1
    fi
    ;;
  token)
    TOKEN_FILE="$CACHE_DIR/agy-eink-token"
    if [ ! -f "$TOKEN_FILE" ]; then
      python3 -c "import sys; sys.path.insert(0, '$HOME/agy-eink'); import bridge; print(bridge.load_or_create_token())" >/dev/null
    fi
    tok=$(cat "$TOKEN_FILE" 2>/dev/null)
    echo "Token: $tok"
    echo "Pair URL: https://tabletmatt100.github.io/agy-eink/#token=$tok"
    ;;
  *)
    echo "Usage: $0 {start|stop|restart|status|token}"
    exit 1
    ;;
esac
