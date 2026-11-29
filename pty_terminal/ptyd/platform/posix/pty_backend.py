"""POSIX PTY primitives — the ONLY ptyd module that imports ``fcntl``/``termios``/``pty``.

Extracted verbatim from ``ptyd/session.py`` (train card W4, 2026-07-19). This is a
MECHANICAL move: every call below is the exact syscall ``session.py`` used to make
inline, in the same order, with the same arguments. All control flow — deadlines,
retry loops, exception handling, the reap/deregister ordering — deliberately stayed in
``session.py``, because that is where the behaviour lives and this card must not change
it. This module is imported ONLY from ``ptyd/platform/__init__.py``, inside the POSIX
branch; the native ConPTY backend beside it in ``platform/windows/`` implements the
same surface without loading any POSIX module.
"""

from __future__ import annotations

import fcntl
import os
import pty
import select
import signal
import struct
import termios

from ..base import NOT_EXITED, PtyBackend


class PosixPtyBackend(PtyBackend):
    """``pty.fork`` + master-fd I/O, as ptyd has always done it on Linux/macOS."""

    name = "posix-ptyfork"
    default_kill_signal = signal.SIGTERM
    force_kill_signal = signal.SIGKILL

    def __init__(self, *, never_signal_own_group: bool = False) -> None:
        # Added 2026-11-11 (MAC-032). OFF by default: with it off, kill() below makes exactly
        # the calls it always made, so Linux is unchanged. The dispatch point
        # (platform/__init__.py) turns it on for macOS, where the hazard was measured.
        self.never_signal_own_group = never_signal_own_group

    # ---- spawn -----------------------------------------------------------

    def spawn(self, argv: list[str], cwd: str, env: dict[str, str]) -> tuple[int, int]:
        """Fork a child attached to a new PTY and exec argv. Returns (pid, master_fd).

        The child branch never returns: it execs, or writes the failure to the PTY and
        ``_exit(127)`` — exactly as ``PtySession.start`` did inline.
        """
        pid, master_fd = pty.fork()
        if pid == 0:
            # ---- child ----
            try:
                os.chdir(cwd)
            except Exception:
                pass
            try:
                os.execvpe(argv[0], argv, env)
            except Exception:
                # Exec failed; make the failure visible on the PTY then bail.
                os.write(2, f"pty_terminal: exec failed: {argv!r}\n".encode())
                os._exit(127)
        # ---- parent ----
        return pid, master_fd

    # ---- fd setup --------------------------------------------------------

    def set_nonblocking(self, fd: int) -> None:
        """Non-blocking master so the asyncio read callback never stalls the loop."""
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

    def set_winsize(self, fd: int, rows: int, cols: int) -> None:
        """ioctl TIOCSWINSZ on the PTY master; the kernel propagates to the slave."""
        rows = max(1, int(rows))
        cols = max(1, int(cols))
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)

    # ---- I/O -------------------------------------------------------------

    def read(self, fd: int, size: int) -> bytes:
        return os.read(fd, size)

    def write(self, fd: int, data) -> int:
        return os.write(fd, data)

    def wait_writable(self, fd: int, timeout: float) -> None:
        """Block until the master accepts more bytes (the sync ``write()`` path)."""
        select.select([], [fd], [], timeout)

    def close(self, fd: int) -> None:
        os.close(fd)

    # ---- child lifecycle -------------------------------------------------

    def kill(self, pid: int, sig: int) -> None:
        # Signal the whole PROCESS GROUP, not just the leader. ``pty.fork()`` ``setsid()``s the
        # child, so it LEADS its own group (pgid == pid) and no other session or ptyd itself is in
        # that group — a group-kill is scoped to exactly this pane's tree. A CLI that spawns worker
        # children (kimi-code, node/electron trees) leaves those children ALIVE when only the leader
        # pid is signalled: they re-parent to a subreaper and outlive the closed pane (the
        # "closed panel stays alive" leak, 2026-07-21). ``killpg`` reaps the leader AND its
        # descendants. Fall back to the bare pid if the group is already gone (a raced exit) so a
        # plain single-process child is still reaped; a vanished process is not an error.
        #
        # The one exception (MAC-032): ``pty.fork()`` returns in the parent BEFORE the child has
        # run ``setsid()``. Until it has, ``getpgid(pid)`` is still OUR group — measured on
        # macOS 14 for ~2 ms after every fork (300 of 300) — and a ``killpg`` then signals ptyd
        # itself and every pane it owns. A child that has not left our group has no tree of its
        # own yet, so signalling it alone loses nothing.
        try:
            pgid = os.getpgid(pid)
            if self.never_signal_own_group and pgid == os.getpgrp():
                os.kill(pid, sig)
                return
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass

    def waitpid(self, pid: int) -> int | None:
        """Non-blocking waitpid, decoding the POSIX wait status.

        Returns the exit code, ``NOT_EXITED`` while the child is still running, or
        ``-1`` for "gone/undecodable" — the same three outcomes ``PtySession.reap``
        derived inline. ``ChildProcessError`` stays the caller's to handle so the
        reap ordering is untouched.
        """
        wpid, status = os.waitpid(pid, os.WNOHANG)
        if wpid == 0:
            return NOT_EXITED
        if os.WIFEXITED(status):
            return os.WEXITSTATUS(status)
        if os.WIFSIGNALED(status):
            return -os.WTERMSIG(status)
        return -1
