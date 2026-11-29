#!/usr/bin/env bash
# Start the web app (thin proxy + renderer) on 127.0.0.1:8121 (V2). Needs ptyd up.
set -euo pipefail
cd "$(dirname "$0")"
PIDFILE="web.pid"
LOG="web.log"

if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  echo "web already running (pid $(cat "$PIDFILE"))"; exit 0
fi

export WEB_HOST="${WEB_HOST:-127.0.0.1}"
export WEB_PORT="${WEB_PORT:-8121}"
export PTYD_HOST="${PTYD_HOST:-127.0.0.1}"
export PTYD_PORT="${PTYD_PORT:-8122}"
nohup ./.venv/bin/python -m webapp.server >"$LOG" 2>&1 &
echo $! > "$PIDFILE"
sleep 0.6
if kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  echo "web started (pid $(cat "$PIDFILE")) on ${WEB_HOST}:${WEB_PORT} — log: $LOG"
else
  echo "web failed to start; see $LOG"; tail -n 20 "$LOG"; exit 1
fi
