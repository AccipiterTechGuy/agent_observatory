#!/usr/bin/env bash
# setup.sh — one-time install for agent_observatory_v1.
# Thin wrapper over the cross-platform transactional installer (plan A2/D5): it
# delegates to `suitectl install`, which builds each component venv transactionally,
# fetches assets, and writes the installation manifest. Idempotent: re-running
# upgrades in place with rollback on failure. Run once after cloning, then
# ./start_suite.sh.
#
# Host prereqs (Linux): python3 >= 3.11, python3-venv, python3-pip, and a host
# copy of psutil (suitectl imports it before any component venv exists). This
# script bootstraps psutil when missing. Optional: git, bubblewrap (crew jail).
# Agent CLIs (claude/codex/…) are optional — only needed for those spawn kinds, and
# never installed implicitly. Pass --agents to install them (docs/agent-cli-install.md).
# Flags pass straight through, e.g.:  ./setup.sh --tier core
#                                     ./setup.sh --tier all
#                                     ./setup.sh --tier core --agents all
set -euo pipefail
cd "$(dirname "$0")"

# The host interpreter, remembered BEFORE the controller venv is put first on PATH, so a
# broken controller is never asked to rebuild itself (changed 2026-11-11).
HOST_PYTHON="$(command -v python3 || true)"
# Reuse the chosen controller interpreter on subsequent installs.
if [ -x "$PWD/.suite-controller/bin/python" ]; then
  export PATH="$PWD/.suite-controller/bin:$PATH"
fi

# --- Python floor ------------------------------------------------------------
if ! command -v python3 >/dev/null 2>&1; then
  echo "setup: python3 not found. On Debian/Ubuntu:" >&2
  echo "  sudo apt install -y python3 python3-venv python3-pip python3-psutil git" >&2
  exit 1
fi

python3 - <<'PY'
import sys
if sys.version_info < (3, 11):
    raise SystemExit(
        f"setup requires Python >= 3.11 (found {sys.version.split()[0]}; "
        "suitectl uses stdlib tomllib)"
    )
PY

# --- venv module (Ubuntu minimal ships python3 without ensurepip/venv) -------
if ! python3 -c "import venv" 2>/dev/null; then
  echo "setup: Python venv module missing (package python3-venv on Debian/Ubuntu)." >&2
  echo "  sudo apt install -y python3-venv python3-pip" >&2
  exit 1
fi

# Shared POSIX bootstrap, changed 2026-11-10: isolate controller dependencies
# when host Python is managed (uv/Homebrew/PEP 668). Never override its protection.
# Changed 2026-11-11: build it from the HOST interpreter into a fresh directory (--clear),
# check ensurepip first, and only keep it once psutil imports — a half-made venv used to be
# reused on the next run (and then asked to rebuild itself).
CONTROLLER_PYTHON=python3
if ! python3 -c "import psutil" 2>/dev/null; then
  if [ -z "$HOST_PYTHON" ] || ! "$HOST_PYTHON" -c "import ensurepip" 2>/dev/null; then
    echo "setup: cannot create the suite controller venv: this Python has no ensurepip." >&2
    echo "  Debian/Ubuntu: sudo apt install -y python3-venv python3-psutil" >&2
    echo "  macOS: use the uv Python 3.13 from README step 1" >&2
    exit 1
  fi
  echo "[setup] creating isolated suite controller (host psutil unavailable)…"
  "$HOST_PYTHON" -m venv --clear .suite-controller
  CONTROLLER_PYTHON="$PWD/.suite-controller/bin/python"
  if ! "$CONTROLLER_PYTHON" -m pip install 'psutil>=5.9' \
      || ! "$CONTROLLER_PYTHON" -c "import psutil" 2>/dev/null; then
    rm -rf .suite-controller
    echo "setup: could not install psutil into .suite-controller (see pip output above)." >&2
    exit 1
  fi
fi
exec "$CONTROLLER_PYTHON" suitectl.py install "$@"
