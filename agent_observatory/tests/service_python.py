"""The interpreter a test starts a REAL suite service with (uvicorn app, ptyd daemon).

Added 2026-11-12. A test that spawns the observatory or ptyd as a child process must run it
on the packages the INSTALLER provides — the component venv that `suitectl install` builds
from that component's pinned requirements.txt — not on whatever the test runner's python
happens to carry. The gates run on the system python3 (docs/testing.md, "Running the
tests"), and a system python's packages are whatever was last pip-installed by hand: on
2026-11-11 a `pip install --user uvicorn` pulled uvicorn 0.54 (needs websockets>=13) next to
Debian's websockets 10.4, and every service these tests spawned died on import while the old
`import uvicorn, fastapi` probe still said yes.

So: the component's own venv first, then the running interpreter (a fresh checkout or CI has
no venvs; CI pip-installs the requirements into the runner instead). A candidate counts only
if it can import what the service needs AT STARTUP, including uvicorn's websocket protocol
module, which is where that breakage surfaced.

Sibling module (this directory has no __init__.py): ``from service_python import ...``.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

#: Imports a uvicorn-served component needs before it can answer a request. The websockets
#: auto-protocol module is what failed on 2026-11-11; plain `import uvicorn` does not load it.
SERVICE_PROBE = "import fastapi, uvicorn, uvicorn.protocols.websockets.auto"


def venv_python(component_dir: Path) -> Path:
    """The interpreter of ``<component_dir>/.venv`` as `suitectl install` lays it out."""
    if os.name == "nt":
        return component_dir / ".venv" / "Scripts" / "python.exe"
    return component_dir / ".venv" / "bin" / "python"


def can_serve(python: str, probe: str = SERVICE_PROBE) -> bool:
    try:
        return subprocess.run([python, "-c", probe], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                              timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def service_python(component_dir: Path, probe: str = SERVICE_PROBE) -> str | None:
    """The installer-built venv of ``component_dir`` if it can serve, else the running
    interpreter if it can, else None (the caller skips, naming why)."""
    for candidate in (str(venv_python(component_dir)), sys.executable):
        if candidate and os.path.exists(candidate) and can_serve(candidate, probe):
            return candidate
    return None
