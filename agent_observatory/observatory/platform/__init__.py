"""The ONE place in the observatory that asks "which OS am I on?".

Train card **PLATFORM MODULE SAFETY** (2026-07-19, synthesis W4). Every OS-specific
capability the observatory (and its siblings ``crew/``, ``conveyor_engine/``, ``api/``)
needs is a factory here; each factory imports its OS module *inside* the matching
branch, so the other OSes' modules are never imported.

Deliberately at ``observatory/platform/`` and NOT ``agent_observatory/platform/``: the
package root is on ``sys.path`` (``app.py`` puts it there), so a top-level ``platform``
package would SHADOW the stdlib ``platform`` module for the whole application — which
``observatory/voice_status.py``, ``head_animator/tts/platform_support.py`` and
``suite_control`` all depend on.

Capabilities:

* :func:`make_file_lock`        — advisory cross-process locking (POSIX ``flock``,
                                  Windows ``msvcrt.locking``)
* :func:`make_process_sensor`   — live process attributes (Linux ``/proc``; psutil on
                                  macOS and Windows)
* :func:`make_watch_budget_probe` — inotify instance use/limit (Linux ``/proc``)
* :func:`make_service_restarter`— restart this observatory (POSIX ``fork``+``execv``)
* :func:`make_shared_reader`    — whole-file reads a replace may land under (Windows
                                  ``FILE_SHARE_DELETE``)
* :func:`make_process_tree`     — stop a process and its children (POSIX ``killpg``; psutil
                                  tree elsewhere)
* :func:`make_pid_probe`        — stdlib-only liveness (``kill -0`` on POSIX, ``OpenProcess``
                                  on Windows) for code that cannot import psutil
* :func:`pid_alive`             — liveness; no OS branch needed (psutil), re-exported
                                  here so callers have ONE place to look

Rules (enforced by ``tests/test_platform_import_isolation.py``):

1. No module outside ``platform/`` may branch on ``sys.platform``/``os.name`` for
   executable behaviour.
2. Platform imports are lazy, inside the branch.
3. OS folders may not import each other.
4. Nothing outside ``platform/`` may import ``platform.<os>.*`` directly.
"""

from __future__ import annotations

import functools
import sys

from .base import (FileLock, PidProbe, ProcessSensor, ProcessTree, ServiceRestarter,
                   SharedReader, WatchBudgetProbe, pid_alive)

__all__ = [
    "FileLock",
    "PidProbe",
    "ProcessSensor",
    "ProcessTree",
    "ServiceRestarter",
    "SharedReader",
    "WatchBudgetProbe",
    "current_os",
    "is_posix",
    "make_file_lock",
    "make_pid_probe",
    "make_process_sensor",
    "make_process_tree",
    "make_service_restarter",
    "make_shared_reader",
    "make_watch_budget_probe",
    "pid_alive",
]


@functools.lru_cache(maxsize=1)
def current_os() -> str:
    """``"linux"`` / ``"darwin"`` / ``"windows"`` — the single OS decision."""
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def is_posix() -> bool:
    """True on Linux and macOS — i.e. the OSes that load ``platform/posix/``."""
    return current_os() != "windows"


@functools.lru_cache(maxsize=1)
def make_file_lock() -> FileLock:
    """Advisory cross-process file lock for THIS OS.

    POSIX takes ``flock(LOCK_EX)`` — the very lock ``flock(1)`` takes, so a Python holder and
    a bash ``flock 9`` holder of the same file exclude each other. Windows locks byte 0 with
    ``msvcrt.locking`` (``windows/locking.py``).
    """
    if is_posix():
        from .posix.locking import PosixFileLock
        return PosixFileLock()
    from .windows.locking import WindowsFileLock
    return WindowsFileLock()


@functools.lru_cache(maxsize=1)
def make_pid_probe() -> PidProbe:
    """Stdlib-only process liveness for THIS OS (``kill -0`` / ``OpenProcess``) — what the
    generated role scripts' ``landing-check`` asks, on an interpreter that may have no psutil."""
    if is_posix():
        from .posix.liveness import PosixPidProbe
        return PosixPidProbe()
    from .windows.liveness import WindowsPidProbe
    return WindowsPidProbe()


@functools.lru_cache(maxsize=1)
def make_process_sensor() -> ProcessSensor:
    """Live-process attribute reader for THIS OS.

    ``/proc`` is Linux-only, so macOS and Windows read the same attributes through
    psutil (``psutil_sense.py``, shared by both, in the package root). Each of its
    answers degrades to the same "not found" value a failed ``/proc`` read returns, so
    callers' not-found paths are unchanged. Linux keeps its ``/proc`` reader.
    """
    if current_os() == "linux":
        from .linux.proc_sense import LinuxProcessSensor
        return LinuxProcessSensor()
    from .psutil_sense import PsutilProcessSensor
    return PsutilProcessSensor()


@functools.lru_cache(maxsize=1)
def make_watch_budget_probe() -> WatchBudgetProbe:
    """Linux inotify budget reader; an ``unknown`` probe on macOS/Windows."""
    if current_os() == "linux":
        from .linux.watch_budget import LinuxWatchBudgetProbe
        return LinuxWatchBudgetProbe()
    return WatchBudgetProbe()


@functools.lru_cache(maxsize=1)
def make_shared_reader() -> SharedReader:
    """Whole-file text reads that never block another process's atomic replace: a plain read on
    POSIX; on Windows an open that shares DELETE access (``windows/shared_read.py``)."""
    if current_os() == "windows":
        from .windows.shared_read import WindowsSharedReader
        return WindowsSharedReader()
    return SharedReader()


def make_process_tree(pid: int) -> ProcessTree:
    """Stop ``pid`` and what it started: POSIX signals its process group (``posix/tree.py``),
    other OSes walk its children with psutil."""
    if is_posix():
        from .posix.tree import PosixProcessTree
        return PosixProcessTree(pid)
    return ProcessTree(pid)


@functools.lru_cache(maxsize=1)
def make_service_restarter() -> ServiceRestarter:
    """Self-restart implementation for THIS OS (unsupported off POSIX until W5)."""
    if is_posix():
        from .posix.restart import PosixServiceRestarter
        return PosixServiceRestarter()
    return ServiceRestarter()
