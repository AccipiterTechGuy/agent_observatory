"""Windows exclusive file lock (``msvcrt.locking`` on byte 0) — see
``platform.exclusive_file_lock``. Expected-ok-untested until the Windows port proves it."""
from __future__ import annotations

import contextlib
import msvcrt
from pathlib import Path


@contextlib.contextmanager
def exclusive_lock(path: Path):
    with open(path, "a+") as fh:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
