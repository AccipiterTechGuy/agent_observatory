#!/bin/sh
# probe.sh — jail readiness probe. Runs INSIDE the bwrap jail at spawn time.
# Exit 0 = all tools present and working. Non-zero = first failure, message on stderr.
set -e

die() { echo "PROBE FAIL: $*" >&2; exit 1; }

# Python + basic stdlib
python3 -c "import sys; assert sys.version_info >= (3,8)" \
    || die "python3 missing or too old"

# pip
pip --version >/dev/null 2>&1 || die "pip not found"

# pytest
pytest --version >/dev/null 2>&1 || die "pytest not found"

# git binary
git --version >/dev/null 2>&1 || die "git not found"

# git commit works (env identity, no gitconfig needed)
_TMP="$(mktemp -d)"
git init -q "${_TMP}"
echo "hi" > "${_TMP}/f.txt"
git -C "${_TMP}" add f.txt
git -C "${_TMP}" commit -q -m "probe" || die "git commit failed (identity env missing?)"
rm -rf "${_TMP}"

# rg (preferred) or fall back to grep with a loud note
if command -v rg >/dev/null 2>&1; then
    rg --version >/dev/null 2>&1 || die "rg found but --version failed"
else
    echo "PROBE NOTE: rg not in PATH — falling back to grep (toolbox not provisioned)" >&2
    grep --version >/dev/null 2>&1 || die "grep not found"
fi

# getpwuid resolves (synthetic /etc/passwd)
python3 -c "
import os, pwd, getpass
uid = os.geteuid()
pw = pwd.getpwuid(uid)
user = getpass.getuser()
assert user == 'soldier', f'getuser() returned {user!r} (not soldier)'
" || die "getpwuid/getuser failed (synthetic /etc/passwd missing?)"

# localhost resolves (synthetic /etc/hosts)
python3 -c "
import socket
results = socket.getaddrinfo('localhost', 80)
assert results, 'getaddrinfo(localhost) returned empty'
" || die "localhost does not resolve (synthetic /etc/hosts missing?)"

echo "PROBE OK"
