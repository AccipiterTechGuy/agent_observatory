"""The platform seam for code that WRITES — what ``observatory/platform/`` may not hold.

``observatory/platform/`` is the observatory's one OS dispatch, but everything under
``observatory/`` is scanned by the startup self-check (``runtime/guard.py``) and must never
mutate a file. A capability whose whole job is a filesystem mutation — the atomic rename at the
end of every write — therefore lives here, beside the writers in ``common/``, with the same rules
(``tests/test_platform_import_isolation.py``): OS folders with READMEs, lazy imports inside the
branch, no cross-OS imports, no reach-in. It asks no OS question of its own: the answer is
:func:`observatory.platform.current_os`'s.

Capabilities:

* :func:`make_file_replacer` — the atomic rename (``os.replace``; on Windows a POSIX-semantics
                               rename that goes through while share-delete readers hold the file)
"""

from __future__ import annotations

import functools

from .base import FileReplacer

__all__ = ["FileReplacer", "make_file_replacer"]


@functools.lru_cache(maxsize=1)
def make_file_replacer() -> FileReplacer:
    """The atomic rename for THIS OS: ``os.replace`` on POSIX; on Windows a POSIX-semantics
    rename that replaces a file its share-delete readers hold open (``windows/replace.py``)."""
    from observatory.platform import current_os
    if current_os() == "windows":
        from .windows.replace import WindowsFileReplacer
        return WindowsFileReplacer()
    return FileReplacer()
