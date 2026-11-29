"""POSIX stdlib process liveness — exactly ``kill -0 <pid>``'s answer.

The generated role scripts' ``landing-check`` asked ``kill -0 "$pid"`` of each lane's engine
pid. The Python dispatcher that replaced them runs on a bare interpreter (a jailed soldier's,
with no site-packages), so it cannot use the psutil-backed :func:`..base.pid_alive`; this is
the same probe the bash did, signal 0 and all: success means alive, ESRCH and EPERM both mean
"no" (``kill -0`` fails on a process owned by another user too).
"""

from __future__ import annotations

import os

from ..base import PidProbe


class PosixPidProbe(PidProbe):
    name = "posix-kill0"
    supported = True

    def alive(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
