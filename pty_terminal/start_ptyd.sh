#!/usr/bin/env sh
exec python3 "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/suitectl.py" --ptyd-port "${PTYD_PORT:-8122}" --ptyd-pidfile pty_terminal/ptyd.pid --ptyd-logfile pty_terminal/ptyd.log start ptyd "$@"
