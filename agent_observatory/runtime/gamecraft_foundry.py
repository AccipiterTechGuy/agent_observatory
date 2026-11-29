"""Public, read-only discovery seam for the separately packaged Gamecraft Foundry (the GCF tab).

The Foundry is an optional add-on in its own repository.  Like Space Hub, it is deliberately not a
Python plugin: its presence is one definite on-disk marker and its running product is reached over
loopback HTTP.  Nothing in this module imports or loads add-on code, and nothing here writes.

Flow diagram, page states and debugging steps: docs/architecture/gamecraft_foundry_tab.md
"""
from __future__ import annotations

import sys
from pathlib import Path


_PACKAGE_ROOT = Path(__file__).resolve().parent.parent
#: The Foundry's own display page.  A bare ``gamecraft_foundry/`` folder is NOT an install.
GAMECRAFT_FOUNDRY_MARKER = _PACKAGE_ROOT / "gamecraft_foundry" / "Gamecraft Foundry.dc.html"
#: The Foundry bridge (``foundryctl serve start``); its pages start at ``/home.html``.
GAMECRAFT_FOUNDRY_URL = "http://127.0.0.1:8099"
GAMECRAFT_FOUNDRY_HOME = GAMECRAFT_FOUNDRY_URL + "/home.html"


def gamecraft_foundry_present() -> bool:
    """Return current packaging state; deliberately re-check on every render/click."""
    try:
        return GAMECRAFT_FOUNDRY_MARKER.is_file()
    except OSError:
        return False


def gamecraft_foundry_start_command() -> str:
    """The command an operator types to start the bridge, from the Agent Observatory directory."""
    if sys.platform == "win32":
        return "python gamecraft_foundry\\foundryctl.py serve start"  # PowerShell and cmd
    return "python3 gamecraft_foundry/foundryctl.py serve start"
