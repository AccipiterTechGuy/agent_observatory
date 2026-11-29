#!/usr/bin/env bash
# Run the unit tests (always) + the E2E suite. If ptyd/web aren't up, start them
# for the duration of the E2E run and tear them back down. Leaves nothing running
# that it started.
set -uo pipefail
cd "$(dirname "$0")"
PY=./.venv/bin/python

echo "==================== UNIT ===================="
$PY tests/test_session.py || exit 1
$PY tests/test_manager.py || exit 1
$PY tests/test_write_drain.py || exit 1   # long-message drain + snapshot render guard

echo "==================== E2E ====================="
STARTED=0
if ! curl -sf "http://127.0.0.1:${WEB_PORT:-8121}/api/health" >/dev/null 2>&1; then
  echo "(services down — starting them for the E2E run)"
  ./start_ptyd.sh && ./start_web.sh && sleep 1.2
  STARTED=1
fi

$PY tests/test_e2e.py
rc=$?

if [[ "$STARTED" == "1" ]]; then
  echo "(stopping the services this script started)"
  ./teardown.sh >/dev/null 2>&1
fi
exit $rc
