"""POSIX advisory file locking — the ONLY observatory module that imports ``fcntl``.

Extracted from ``crew/manifest.py:with_lock`` (train card W4, 2026-07-19): the same
``flock(LOCK_EX)`` / ``flock(LOCK_UN)`` pair, in the same order. Imported ONLY from
``observatory/platform/__init__.py``, inside the POSIX branch.

SCOPE — the capability is the LOCK, never the file. The caller opens (and closes) the
lock file and hands over an already-open handle. That is not incidental: this module
lives under ``observatory/``, which the startup self-check (``runtime/guard.py``)
scans and refuses to start if it performs any filesystem MUTATION — and opening a lock
file is a write-mode open. ``crew/`` is the designated writer package and stays the
one that opens the file. Locking a descriptor mutates nothing, so it belongs here.
"""

from __future__ import annotations

import contextlib
import fcntl
from typing import Iterator

from ..base import FileLock


class PosixFileLock(FileLock):
    name = "posix-flock"
    supported = True

    @contextlib.contextmanager
    def hold(self, handle) -> Iterator[None]:
        """Hold an exclusive advisory lock on an ALREADY-OPEN file handle."""
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
