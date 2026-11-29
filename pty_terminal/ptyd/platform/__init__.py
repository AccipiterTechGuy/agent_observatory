"""The ONE place in :mod:`ptyd` that asks "which OS am I on?".

Train card **PLATFORM MODULE SAFETY** (2026-07-19, synthesis W4). ``ptyd/session.py``
owns the session API — the ring buffer, subscribers, the write-drain deadline contract,
the reap/deregister ordering — and is now OS-blind: it calls
:func:`make_pty_backend` once and talks to primitives. The POSIX implementation
(``pty.fork``/``fcntl``/``termios``) lives in ``platform/posix/``; the native
kernel32 ConPTY implementation lives in ``platform/windows/``. On Windows the
dispatch imports only that backend, so POSIX modules are never loaded.

Rules (enforced by ``tests/test_platform_import_isolation.py``):

1. No module outside ``platform/`` may branch on ``sys.platform``/``os.name``.
2. Platform imports are lazy, inside the branch.
3. OS folders may not import each other.
4. Nothing outside ``platform/`` may import ``platform.<os>.*`` directly.
"""

from __future__ import annotations

import functools
import sys

from .base import NOT_EXITED, PtyBackend

__all__ = ["NOT_EXITED", "PtyBackend", "current_os", "make_pty_backend"]


@functools.lru_cache(maxsize=1)
def current_os() -> str:
    """``"linux"`` / ``"darwin"`` / ``"windows"`` — the single OS decision."""
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


@functools.lru_cache(maxsize=1)
def make_pty_backend() -> PtyBackend:
    """The PTY backend for THIS OS. Decided once, at first use."""
    if current_os() == "windows":
        from .windows.conpty_backend import ConPTYBackend
        return ConPTYBackend()
    # Linux and macOS share pty.fork() and every primitive in the POSIX backend.
    from .posix.pty_backend import PosixPtyBackend
    # One guard is switched on for macOS only (MAC-032, 2026-11-11): right after pty.fork()
    # the child is still in ptyd's own process group, and a kill that lands in that window
    # would signal ptyd itself. Measured on macOS; Linux keeps its historical kill path
    # untouched until the same guard has been proven there.
    return PosixPtyBackend(never_signal_own_group=current_os() == "darwin")
