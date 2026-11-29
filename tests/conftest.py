"""Root-suite session setup (added 2026-11-11, MAC-026).

`suitectl.py` re-executes itself on `<checkout>/.suite-controller/bin/python` when that
controller venv exists (setup.sh creates it on hosts whose Python has no psutil — every
macOS install). Several tests here run `suitectl.py` as a real subprocess with
`sys.executable`; without the switch below those children silently left the test interpreter
for the PRODUCTION controller, so the same test gave different answers in an installed
checkout (controller: Python 3.13) and in a clean worktree or clone (the test interpreter).
`tests/test_installer.py::test_cli_install_explicit_missing_tier_exits_nonzero` passed on the
Mac for that reason alone.

The switch is inherited by every child the tests start (they pass `os.environ` on), and it
is set before collection so module-level helpers see it too.
`tests/test_suitectl_controller_reexec.py` covers both settings of it.
"""
from __future__ import annotations

import os

os.environ["SUITECTL_NO_CONTROLLER_REEXEC"] = "1"
