#!/usr/bin/env bash
# Bound the suite's nohup-style logs (2026-06-11 incident: a crash-looping loop
# callback wrote 296 GB into ptyd_suite.log at ~4.4 MB/s before /home hit 100%).
# Any covered log over CAP bytes keeps its last 10 MB as <name>.last.log for
# forensics and is truncated in place (writers append via >>, so writes continue
# correctly at the new EOF). Cron: hourly.
set -u
# Resolve the suite root from THIS script's location (…/agent_observatory_v1/scripts/) so
# the worktree copy caps the WORKTREE's logs, never the live main tree's — a fixed absolute
# path would truncate production logs from any checkout (2026-06-11 incident territory).
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd -P)"
SUITE_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
CAP=${CAP:-2147483648}   # 2 GiB
KEEP=${KEEP:-10485760}   # forensic tail kept on rotation: 10 MiB
# Sibling-repo logs to also cap (the ~/agent_early_build predecessor). Colon-separated and
# overridable so decommissioning that repo needs no edit here; set empty to skip them.
EXTRA_LOG_PATHS="${EXTRA_LOG_PATHS:-${HOME}/agent_early_build/pty_terminal/ptyd.log:${HOME}/agent_early_build/pty_terminal/web.log}"
LOGS=( "${SUITE_ROOT}/ptyd_suite.log" "${SUITE_ROOT}/obs_suite.log" )
IFS=':' read -r -a _extra <<< "${EXTRA_LOG_PATHS}"
for _e in "${_extra[@]}"; do [ -n "$_e" ] && LOGS+=( "$_e" ); done
for f in "${LOGS[@]}"
do
  [ -f "$f" ] || continue
  sz=$(stat -c%s "$f" 2>/dev/null || echo 0)
  if [ "$sz" -gt "$CAP" ]; then
    tail -c "$KEEP" "$f" > "${f%.log}.last.log" 2>/dev/null || true
    truncate -s 0 "$f"
    logger -t cap_suite_logs "truncated $f (was $sz bytes)" 2>/dev/null || true
  fi
done
