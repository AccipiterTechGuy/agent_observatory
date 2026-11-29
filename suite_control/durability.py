"""Shared filesystem-durability primitives for the installer's records.

The write-ahead journals (txn.py) and the installation manifest (manifest.py)
both follow the same bar: an atomic ``os.replace`` is not enough, because without
an fsync of the file AND of its parent directory the bytes — or the rename itself —
can still be lost on power failure, which is exactly the case those records exist
for.  The platform probe lives here once so the two modules can never disagree
about what the host supports.
"""

from __future__ import annotations

import os
from pathlib import Path

# Whether the platform can fsync a directory fd to make a rename itself durable. On
# POSIX this is available; on Windows there is no directory-fsync, so callers fall
# back to best-effort — their transaction + recovery pass carry crash-safety there.
DIR_FSYNC_SUPPORTED = hasattr(os, "O_DIRECTORY")


def fsync_parent_dir(path: Path) -> None:
    """Fsync ``path``'s parent directory so a completed rename survives power loss.

    A no-op where the platform has no directory-fsync (Windows).  Where it IS
    supported, a failure raises ``OSError`` rather than passing quietly: the caller
    is about to treat the rename as durable (dropping backups, or reporting the
    record written), and an unproven rename must not license that.
    """
    if not DIR_FSYNC_SUPPORTED:
        return
    dir_fd = os.open(Path(path).parent, os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
