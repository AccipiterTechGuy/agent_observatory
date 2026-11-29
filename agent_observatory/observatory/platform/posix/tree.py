"""POSIX process-tree stop — signal the process GROUP.

The POSIX half of :func:`observatory.platform.make_process_tree`. The Lab starts its inference
server with ``start_new_session=True``, so the server and every worker it forks share one process
group: ``killpg`` reaches all of them in one call. The group is looked up ONCE, when the tree is
built, so a ``kill`` after a ``terminate`` still reaches the workers of a leader that is already
gone. A pid with no readable group (already reaped) is signalled on its own. Exactly what
``llm_lab/server_ctl`` did inline before the seam: ``SIGTERM`` to ask, ``SIGKILL`` to force.
"""

from __future__ import annotations

import os
import signal

from ..base import ProcessTree


class PosixProcessTree(ProcessTree):
    name = "posix-killpg"

    def __init__(self, pid: int) -> None:
        self.pid = pid
        try:
            self.pgid = os.getpgid(pid)
        except OSError:
            self.pgid = None

    def _signal(self, sig: int) -> None:
        try:
            if self.pgid is not None:
                os.killpg(self.pgid, sig)
            else:
                os.kill(self.pid, sig)
        except OSError:
            pass

    def terminate(self) -> None:
        self._signal(signal.SIGTERM)

    def kill(self) -> None:
        self._signal(signal.SIGKILL)
