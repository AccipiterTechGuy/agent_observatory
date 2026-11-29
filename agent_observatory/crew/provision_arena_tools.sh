#!/usr/bin/env bash
# provision_arena_tools.sh — build the offline wheelhouse + ripgrep toolbox for jailed soldiers.
#
# Run ONCE on the HOST (never inside the jail). Idempotent: re-running is safe.
# Output lands under CREW_RUNS_DIR/_provision (gitignored, outside repo + /home).
#   - _provision/wheelhouse/  → pip wheels, bound ro at /wheelhouse in the jail
#   - _provision/toolbox/     → static binaries (rg), bound ro at /opt/arena-tools
#
# To add a project's own deps:
#   pip download --dest "$WHEELHOUSE" <pkg1> <pkg2> ...
# Then in the jail: pip install --no-index --find-links=/wheelhouse <pkg>
# Or rely on PIP_NO_INDEX + PIP_FIND_LINKS already set in wavefront_jail_env().
#
# Usage:
#   bash agent_observatory/crew/provision_arena_tools.sh
#   CREW_RUNS_DIR=/custom/path bash agent_observatory/crew/provision_arena_tools.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Default CREW_RUNS_DIR: two levels up from this script → suite root, then crew_runs.
SUITE_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
CREW_RUNS_DIR="${OBSERVATORY_CREW_RUNS_DIR:-${SUITE_ROOT}/crew_runs}"
PROV_DIR="${CREW_RUNS_DIR}/_provision"
WHEELHOUSE="${PROV_DIR}/wheelhouse"
TOOLBOX="${PROV_DIR}/toolbox"

echo "[provision] CREW_RUNS_DIR = ${CREW_RUNS_DIR}"
echo "[provision] PROV_DIR      = ${PROV_DIR}"

mkdir -p "${WHEELHOUSE}" "${TOOLBOX}"

# --- wheelhouse: core tools every jailed soldier might need --------------------------
echo "[provision] downloading wheels into ${WHEELHOUSE} ..."
pip download --quiet --dest "${WHEELHOUSE}" pip setuptools wheel pytest
echo "[provision] wheelhouse contents:"
ls -1 "${WHEELHOUSE}"

# --- toolbox: ripgrep static binary --------------------------------------------------
# apt-get download (no sudo) + dpkg-deb -x to extract without installing.
echo "[provision] downloading ripgrep deb ..."
TMP_DEB="$(mktemp -d)"
trap 'rm -rf "${TMP_DEB}"' EXIT

if apt-get download ripgrep 2>/dev/null; then
    RG_DEB="$(ls ripgrep_*.deb 2>/dev/null | head -1)"
    if [ -n "${RG_DEB}" ]; then
        mv "${RG_DEB}" "${TMP_DEB}/"
        dpkg-deb -x "${TMP_DEB}/${RG_DEB}" "${TMP_DEB}/extracted"
        RG_BIN="$(find "${TMP_DEB}/extracted" -name 'rg' -type f | head -1)"
        if [ -n "${RG_BIN}" ]; then
            cp "${RG_BIN}" "${TOOLBOX}/rg"
            chmod 0755 "${TOOLBOX}/rg"
            echo "[provision] installed rg → ${TOOLBOX}/rg"
        else
            echo "[provision] WARNING: rg binary not found in extracted deb" >&2
        fi
    else
        echo "[provision] WARNING: no ripgrep deb found after apt-get download" >&2
    fi
else
    echo "[provision] WARNING: apt-get download ripgrep failed — toolbox will not have rg" >&2
fi

echo "[provision] toolbox contents:"
ls -1 "${TOOLBOX}"
echo "[provision] done."
