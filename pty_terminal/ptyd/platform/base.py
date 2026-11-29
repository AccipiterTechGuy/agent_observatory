"""OS-neutral PTY backend surface.

Lives in the ``platform/`` package ROOT (loaded on every OS): pure stdlib typing, no
``fcntl``/``termios``/``pty``/``pywinpty``. The OS folders implement it — ``posix/``
for Linux/macOS and ``windows/`` for native ConPTY.
"""

from __future__ import annotations

from typing import Any, Callable

# waitpid() sentinel: the child exists but has not exited yet. Distinct from an exit
# code of 0 and from None, both of which are meaningful elsewhere in the session.
NOT_EXITED = object()


class PtyBackend:
    """The primitives one PTY-backed child needs. Implemented per OS.

    Deliberately primitive: deadlines, retry loops, exception handling and the
    reader-deregister/close ordering all stay in ``ptyd/session.py``. A backend method
    is one syscall, so swapping backends cannot change session behaviour.
    """

    name = "generic"
    default_kill_signal = 15  # SIGTERM's number; POSIX overrides with signal.SIGTERM
    # The manager uses this for force-removal and shutdown.  It is deliberately
    # a backend capability rather than a direct signal.SIGKILL reference: native
    # Windows Python does not expose SIGKILL, while ConPTY maps this value to its
    # Job Object termination primitive.
    force_kill_signal = 9
    # POSIX masters are selector-compatible fds. Windows ConPTY uses blocking
    # kernel pipe handles and the session's thread reader bridge instead.
    asyncio_fd = True
    blocking_write = False

    def spawn(self, argv: list[str], cwd: str, env: dict[str, str]) -> tuple[int, Any]:
        """Start a child on a new PTY. Returns ``(pid, master_endpoint)``."""
        raise NotImplementedError

    def set_nonblocking(self, fd: Any) -> None:
        raise NotImplementedError

    def set_winsize(self, fd: Any, rows: int, cols: int) -> None:
        raise NotImplementedError

    def read(self, fd: Any, size: int) -> bytes:
        raise NotImplementedError

    def write(self, fd: Any, data) -> int:
        raise NotImplementedError

    def cancel_write(self, fd: Any) -> None:
        """Cancel a blocking native write, if this backend supports it.

        POSIX writes are selector-driven and never need this hook.  Backends
        whose write primitive runs in a worker thread must override it so a
        timed-out caller can wait for that worker before releasing the session
        write lock.
        """
        return None

    def wait_writable(self, fd: Any, timeout: float) -> None:
        raise NotImplementedError

    def close(self, fd: Any) -> None:
        raise NotImplementedError

    def kill(self, pid: int, sig: int) -> None:
        raise NotImplementedError

    def waitpid(self, pid: int) -> int | None:
        """Exit code, :data:`NOT_EXITED` if still running, or ``-1`` if undecodable."""
        raise NotImplementedError

    def start_reader(self, endpoint: Any, on_data: Callable[[bytes], None],
                     on_eof: Callable[[], None]) -> None:
        """Start a non-fd reader for a backend such as Windows ConPTY."""
        raise NotImplementedError

    def stop_reader(self, endpoint: Any) -> None:
        """Stop a reader started by :meth:`start_reader` before closing it."""
        return None
