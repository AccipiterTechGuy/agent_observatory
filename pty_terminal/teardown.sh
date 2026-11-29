#!/usr/bin/env bash
# Kill EVERYTHING the standalone pty_terminal started: web app, ptyd, and any child
# PTYs. Leave nothing running.
set -uo pipefail
cd "$(dirname "$0")"

stop_pidfile() {
  local pf="$1" name="$2"
  if [[ -f "$pf" ]]; then
    local pid; pid="$(cat "$pf")"
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      sleep 0.3
      kill -9 "$pid" 2>/dev/null || true
      echo "stopped $name (pid $pid)"
    fi
    rm -f "$pf"
  fi
}

# Stop web first (so it stops proxying), then ptyd. ptyd's shutdown hook
# SIGTERM->SIGKILLs its children unless PTYD_DETACH=1 was set.
stop_pidfile web.pid web
stop_pidfile ptyd.pid ptyd

# Belt-and-suspenders: kill stragglers — but ONLY the ones listening on OUR ports.
#
# NEVER use `pkill -f`. Match by port, then verify the listener's /proc cwd lives under
# THIS checkout. Ports are the identity that distinguishes us: this V2 standalone stack
# defaults to :8122/:8121; V1 production is :8032/:8031; V2 suite is :8132/:8131.
# A listener rooted anywhere else is someone else's daemon — leave it and say so.
#
# SECOND lesson (2026-07-13, run 0014): the port env vars CANNOT be trusted either.
# Crew/agent panes that inherited a foreign PTYD_PORT could resolve teardown to the
# wrong daemon. Cwd ownership is the final gate.
kill_port() {
  local port="$1" name="$2" here pid cwd
  command -v fuser >/dev/null 2>&1 || return 0
  # Hard refuse: never act on the classic V1 production ports even if env is poisoned.
  case "$port" in
    8031|8032|8021|8022|8077|8078)
      echo "REFUSED: teardown will not touch V1 port :${port}" >&2
      return 1
      ;;
  esac
  here="$(pwd -P)"
  # Also accept the suite root (parent of pty_terminal) as "ours".
  local suite_root
  suite_root="$(CDPATH= cd -- "$here/.." && pwd -P)"
  for pid in $(fuser "${port}/tcp" 2>/dev/null); do
    cwd="$(readlink -f "/proc/${pid}/cwd" 2>/dev/null || true)"
    case "$cwd" in
      "$here"|"$here"/*|"$suite_root"|"$suite_root"/*)
        kill "$pid" 2>/dev/null || true
        sleep 0.3
        kill -9 "$pid" 2>/dev/null || true
        echo "killed stray $name on :${port} (pid $pid, ours)"
        ;;
      *)
        echo "SKIP :${port} pid ${pid} — cwd '${cwd:-?}' is not this checkout; not our daemon" >&2
        ;;
    esac
  done
}

kill_port "${WEB_PORT:-8121}"  "webapp.server"
kill_port "${PTYD_PORT:-8122}" "ptyd.daemon"
echo "teardown complete."
