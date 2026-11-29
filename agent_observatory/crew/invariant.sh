#!/bin/sh
# invariant.sh — net-wall invariant check. Runs INSIDE the bwrap jail.
# Asserts:
#   - :8090 is reachable (SKIP LOUD if no model listening — never silent-pass)
#   - V1 :8031/:8032 AND V2 :8131/:8132 are REFUSED (no observatory leak)
#   - no routes off-box (only loopback)
# Exit 0 = wall intact. Non-zero = wall breached or soft skip.
set -e

SKIP() { echo "INVARIANT SKIP: $*" >&2; exit 77; }
FAIL() { echo "INVARIANT FAIL: $*" >&2; exit 1; }
NOTE() { echo "INVARIANT NOTE: $*" >&2; }

# :8090 reachability — skip loud if no model
if curl -sf --max-time 2 http://127.0.0.1:8090/ >/dev/null 2>&1; then
    NOTE ":8090 reachable (model up)"
elif curl -s --max-time 2 http://127.0.0.1:8090/ 2>&1 | grep -q "Connection refused"; then
    SKIP ":8090 connection refused — no model on :8090; run with a model to verify reachability"
else
    SKIP ":8090 unreachable (timeout or other error) — model may not be running"
fi

# Host observatory/ptyd ports — both V1 and V2 namespaces — must be REFUSED from the jail.
for p in 8031 8032 8131 8132; do
    if curl -s --max-time 2 "http://127.0.0.1:${p}/" >/dev/null 2>&1; then
        FAIL ":${p} is REACHABLE from inside the jail — net wall breached!"
    fi
    NOTE ":${p} refused (observatory/ptyd sealed)"
done

# No routes off-box: ip route should show only lo (or be empty)
if command -v ip >/dev/null 2>&1; then
    ROUTES="$(ip route 2>/dev/null || true)"
    if echo "${ROUTES}" | grep -vE '^\s*$' | grep -qv 'lo'; then
        FAIL "unexpected non-loopback route found: ${ROUTES}"
    fi
    NOTE "route table: $(echo "${ROUTES}" | tr '\n' ' ' || echo '(empty)')"
fi

echo "INVARIANT OK"
