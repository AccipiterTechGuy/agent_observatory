#!/usr/bin/env bash
# Stop ONLY the web app (leave ptyd + its PTYs running). Used by the persistence
# test to prove sessions survive a web-app restart.
set -uo pipefail
cd "$(dirname "$0")"
for pf in web.pid; do
  if [[ -f "$pf" ]]; then
    pid="$(cat "$pf")"
    kill "$pid" 2>/dev/null || true
    sleep 0.3
    kill -9 "$pid" 2>/dev/null || true
    rm -f "$pf"
  fi
done
# Kill by PORT, not by cmdline pattern — and verify the listener is OURS first
# (same two lessons as teardown.sh: pkill -f reaches other checkouts' daemons, and
# inherited port env vars can point at production).
if command -v fuser >/dev/null 2>&1; then
  here="$(pwd -P)"
  port="${WEB_PORT:-8121}"
  case "$port" in
    8031|8032|8021|8022|8077|8078)
      echo "REFUSED: teardown_web_only will not touch V1 port :${port}" >&2
      exit 1
      ;;
  esac
  for pid in $(fuser "${port}/tcp" 2>/dev/null); do
    cwd="$(readlink -f "/proc/${pid}/cwd" 2>/dev/null || true)"
    case "$cwd" in
      "$here"|"$here"/*) kill "$pid" 2>/dev/null || true ;;
      *) echo "SKIP :${port} pid ${pid} — not this checkout's web" >&2 ;;
    esac
  done
fi
echo "web stopped (ptyd left running)"
