"""Windows advisory file locking — ``msvcrt.locking`` on one byte at offset 0.

The Windows half of :func:`observatory.platform.make_file_lock` (portable role scripts card,
2026-10-26). Same contract as ``posix/locking.py``: the caller opens (and closes) the lock
file and hands over an already-open handle; this module only locks the descriptor, so it
mutates nothing (``runtime/guard.py`` keeps ``observatory/`` a passive observer).

Every holder locks the SAME region (byte 0), so two processes holding the same lock file
exclude each other exactly like two ``flock(LOCK_EX)`` holders on POSIX. ``msvcrt`` is
imported inside :meth:`hold`, not at module scope: the dispatch tests fake Windows on a
Linux host and must still be able to import (and build) this class there.
"""

from __future__ import annotations

import contextlib
import os
import time
from typing import Iterator

from ..base import FileLock

#: Poll interval while another process holds the region. ``LK_LOCK`` would block too, but
#: it gives up (``OSError``) after 10 one-second retries; a writer must wait, never fail.
_RETRY_S = 0.02


class WindowsFileLock(FileLock):
    name = "windows-msvcrt"
    supported = True

    @contextlib.contextmanager
    def hold(self, handle) -> Iterator[None]:
        """Hold an exclusive lock on byte 0 of an ALREADY-OPEN file handle."""
        import msvcrt

        fd = handle.fileno()
        while True:
            # msvcrt.locking locks from the CURRENT position, and an append-mode handle may
            # sit at EOF; every holder must lock the same byte. Locking past EOF is allowed.
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(_RETRY_S)
        try:
            yield
        finally:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
