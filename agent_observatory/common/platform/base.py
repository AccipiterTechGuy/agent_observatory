"""OS-neutral bases for the writers' platform seam (loaded on every OS, stdlib only)."""

from __future__ import annotations

import os


class FileReplacer:
    """Rename ``src`` over ``dst`` in one atomic step — the swap at the end of every atomic write.

    The default is ``os.replace``: POSIX renames over a file other processes hold open, and a
    PermissionError there is a real permission problem, raised at once. Windows refuses to
    replace a file any process holds open, so it gets its own (``windows/replace.py``).
    """

    name = "os-replace"

    def replace(self, src, dst) -> None:
        os.replace(src, dst)
