"""OS-neutral bases for the observatory's platform seam.

Lives in the ``platform/`` package ROOT (loaded on every OS): pure stdlib (``psutil`` is
imported where it is used, so the package itself imports on a bare interpreter — the
generated role scripts run it that way, see ``common/role_cli.py``), nothing from ``fcntl``/``termios``/``pty``/``winreg``, no ``/proc``. Every capability
here has a DEGRADED default that is safe to run anywhere — a capability the running OS
cannot provide reports itself unavailable instead of raising at import.
"""

from __future__ import annotations

import contextlib
from typing import Iterator, Optional


class FileLock:
    """Cross-process advisory lock on an ALREADY-OPEN file handle.

    The caller owns opening and closing the lock file — this capability only locks a
    descriptor. That split keeps the write-mode ``open()`` in the packages allowed to
    write (``crew/``) and out of ``observatory/``, which the startup self-check proves
    is a passive observer.

    The degraded default is a no-op context manager: on an OS with no advisory-lock
    implementation the caller still runs, it just isn't serialised across processes.
    ``supported`` says which one you got, so a caller that MUST serialise can refuse.
    """

    name = "none"
    supported = False

    @contextlib.contextmanager
    def hold(self, handle) -> Iterator[None]:
        yield


class PidProbe:
    """Stdlib-only "is ``pid`` running?" — for code that cannot import psutil (the generated
    role scripts' dispatcher runs on a bare interpreter). ``kill -0`` semantics: a process the
    caller may not signal/query counts as no. Prefer :func:`pid_alive` everywhere else.

    The degraded default defers to :func:`pid_alive` (needs psutil)."""

    name = "psutil"
    supported = False

    def alive(self, pid: int) -> bool:
        return pid_alive(pid)


class ProcessSensor:
    """Reads live process attributes (comm/cmdline/parent/cwd/environ/descendants).

    The degraded default answers "I cannot see" for everything — empty strings, ``None``,
    empty containers — which is exactly what the Linux ``/proc`` readers already returned
    when a read failed, so every caller's existing not-found path handles it.
    """

    name = "unavailable"
    supported = False

    def read(self, pid, name) -> Optional[bytes]:
        return None

    def comm(self, pid) -> str:
        return ""

    def cmdline(self, pid) -> str:
        return ""

    def ppid(self, pid) -> Optional[int]:
        return None

    def start_time(self, pid) -> Optional[float]:
        return None

    def cwd(self, pid) -> Optional[str]:
        return None

    def environ(self, pid) -> dict:
        return {}

    def descendants(self, root_pid) -> list:
        return []

    def cpu_seconds(self, pid) -> Optional[float]:
        """User + system CPU seconds ``pid`` itself has burned (children excluded)."""
        return None

    def open_paths(self, pid) -> Optional[list]:
        """Paths ``pid`` holds open, or ``None`` when its handles cannot be enumerated."""
        return None


class SharedReader:
    """Read a whole text file that another process may ATOMICALLY REPLACE meanwhile.

    The default is a plain read: POSIX renames over an open file freely. Windows refuses to
    replace a file any reader holds open unless the reader shared DELETE access, so it gets its
    own reader (``windows/shared_read.py``).
    """

    name = "plain"

    def read_text(self, path, encoding: str = "utf-8") -> str:
        with open(path, "r", encoding=encoding) as fh:
            return fh.read()


class ProcessTree:
    """Stop a process AND the processes it started — the Lab's inference servers fork workers.

    Built for one pid (:func:`observatory.platform.make_process_tree`). The default walks the tree
    with psutil (imported here, where it is used): ``terminate`` asks each process to exit,
    ``kill`` forces it. POSIX signals the process GROUP instead (``posix/tree.py``). A process
    already gone, or not ours to signal, is skipped — stopping never raises.
    """

    name = "psutil-tree"

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self._seen: dict = {}
        self._collect()

    def _collect(self) -> list:
        try:
            import psutil
            root = psutil.Process(self.pid)
            for proc in [root, *root.children(recursive=True)]:
                self._seen.setdefault(proc.pid, proc)
        except Exception:
            pass
        return list(self._seen.values())

    def _each(self, method: str) -> None:
        for proc in reversed(self._collect()):        # children before their parent
            try:
                getattr(proc, method)()
            except Exception:
                pass

    def terminate(self) -> None:
        self._each("terminate")

    def kill(self) -> None:
        self._each("kill")


class WatchBudgetProbe:
    """Read-only watcher-budget sensing with an honest cross-platform degrade.

    inotify and its per-user instance limit exist only on Linux.  macOS (kqueue/FSEvents) and
    native Windows (ReadDirectoryChangesW) therefore report ``unknown`` rather than inventing a
    comparable limit or importing Linux's ``/proc`` implementation.
    """

    name = "unavailable"
    supported = False

    def snapshot(self) -> dict:
        return {
            "status": "unknown",
            "platform": "unsupported",
            "used": None,
            "limit": None,
            "free": None,
        }


class ServiceRestarter:
    """Restarts the observatory process itself.

    The degraded default reports unsupported; the route answers with that instead of
    crashing. The real win32 implementation is card W5's job, not this card's.
    """

    name = "unsupported"
    supported = False

    def restart(self, script) -> int:
        raise NotImplementedError(
            "no self-restart implementation on this OS — see "
            "observatory/platform/windows/README.md (card W5)"
        )


def pid_alive(pid: int) -> bool:
    """Is ``pid`` a live process?

    Deliberately NOT per-OS: ``psutil`` answers this identically everywhere, so the
    honest seam has no branch. It replaces the ``os.kill(pid, 0)`` probe (POSIX-only,
    and a signal call to test liveness) and keeps its exact three outcomes — alive,
    dead, and "exists but owned by another user" (psutil sees the process either way).
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    import psutil

    try:
        process = psutil.Process(pid)
    except (psutil.NoSuchProcess, ValueError):
        return False
    except (psutil.Error, OSError):
        return False
    try:
        # A zombie still "exists" for the kernel but is not a live holder of anything;
        # os.kill(pid, 0) also succeeds on one, so this keeps the old answer.
        return process.status() != psutil.STATUS_DEAD
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, psutil.Error, OSError):
        return True   # exists (owned by another user) — not ours to reclaim
