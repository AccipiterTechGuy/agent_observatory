"""POSIX self-restart — fork a detached child that re-execs the package launcher.

Extracted verbatim from ``api/system.py:_fork_restart_observatory`` (train card W4,
2026-07-19). Imported ONLY from ``observatory/platform/__init__.py``, inside the POSIX
branch: ``os.fork``/``os.setsid`` do not exist on Windows, so the module must never
even be imported there.

DO NOT TOUCH (§6.7 of docs/archive/PLAN_ARCH_REFACTOR.md, carried over with the code):
the ``os.closerange(3, 256)`` and the short pre-exec ``time.sleep`` in the child are WHY
restart works at all. The child must drop the inherited listening sockets before the
launcher's port cleanup runs, or the cleanup kills the restart child along with the
uvicorn it is replacing.
"""

from __future__ import annotations

import os
import time

from ..base import ServiceRestarter


class PosixServiceRestarter(ServiceRestarter):
    name = "posix-fork"
    supported = True

    def restart(self, script) -> int:
        """Start the fixed local restart script after this request can return."""
        pid = os.fork()
        if pid == 0:
            try:
                os.setsid()
                os.closerange(3, 256)
                time.sleep(0.4)
                os.execv("/bin/bash", ["bash", str(script)])
            except BaseException:
                os._exit(127)
        return int(pid)
