"""api.system — service self-control: restarting this very observatory.

Moved verbatim out of ``app.py`` (A6, architecture refactor), which re-exports
``_RESTART_SCRIPT`` and ``_fork_restart_observatory`` so those names stay reachable
under their original ``app.<name>`` spelling. Mount with::

    from api.system import system_router
    app.include_router(system_router)

The one category here is the process acting on ITSELF — the loopback-only ⟳ Restart
control behind ``POST /api/ui/restart``, which forks a detached child that re-execs
the fixed package launcher (``restart_observatory.sh``). It is the one route whose
effect is the death of the process serving it, which is exactly why it is its own
named module rather than a stray pair of functions in the middle of the pane API.

This module is INSIDE the startup self-check's scanned set (``api/`` is scanned since
A1) and stays green: fork/setsid/closerange/execv are process control, not filesystem
mutation — nothing here creates, writes, renames or removes a file.

DO NOT TOUCH (§6.7 of docs/archive/PLAN_ARCH_REFACTOR.md): the ``os.closerange(3, 256)`` and
the short pre-exec ``time.sleep`` in the child are WHY restart works at all. The child
must drop the inherited listening sockets before the launcher's port cleanup runs, or
the cleanup kills the restart child along with the uvicorn it is replacing.
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from observatory.platform import make_service_restarter

log = logging.getLogger("agent_observatory")

# The package root (the dir that holds ``app.py``). This file lives at
# ``<pkg_root>/api/system.py``, so two parents up is the package root — the same
# value as ``app._PKG_ROOT``, and the same launcher script app.py used to point at.
_PKG_ROOT = Path(__file__).resolve().parent.parent
_RESTART_SCRIPT = _PKG_ROOT / "restart_observatory.sh"

system_router = APIRouter()


def _fork_restart_observatory() -> int:
    """Start the fixed local restart script after this request can return.

    The fork/setsid/closerange/execv body moved verbatim to the POSIX platform folder
    (train card W4) — see ``observatory/platform/posix/restart.py`` for why the
    closerange and the pre-exec sleep are load-bearing. This module no longer imports
    ``os.fork`` at all, so it imports on win32; a win32 implementation is card W5's job
    and until then the dispatch reports the capability unsupported.
    """
    return make_service_restarter().restart(_RESTART_SCRIPT)


@system_router.post("/api/ui/restart")
async def api_ui_restart():
    """Restart this loopback-only UI via the fixed package launcher."""
    try:
        if not _RESTART_SCRIPT.is_file():
            return JSONResponse(
                {"ok": False, "error": f"restart script missing: {_RESTART_SCRIPT}"},
                status_code=500,
            )
        restarter = make_service_restarter()
        if not restarter.supported:
            return JSONResponse(
                {"ok": False, "error": f"restart unsupported on this OS ({restarter.name})"},
                status_code=501,
            )
        child_pid = _fork_restart_observatory()
    except Exception as exc:  # never crash the server on a restart request
        log.warning("/api/ui/restart crashed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    log.info("UI restart requested; child pid=%s script=%s", child_pid, _RESTART_SCRIPT)
    return JSONResponse({"ok": True, "restarting": True, "pid": child_pid})
