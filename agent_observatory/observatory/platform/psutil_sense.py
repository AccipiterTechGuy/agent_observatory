"""psutil process sensing — the macOS and Windows :class:`ProcessSensor`.

Lives in the ``platform/`` package ROOT, not in an OS folder: psutil is the same API on
every OS, so this one module serves both ``darwin`` and ``windows`` and neither folder has
to import the other. Linux keeps its ``/proc`` reader (``linux/proc_sense.py``) — the
answers there are pinned byte-for-byte by the tests that shipped with it.

Every method keeps the base class's "I cannot see" answer on failure: a process that is
gone (``NoSuchProcess``), owned by another user (``AccessDenied`` — macOS refuses
``cwd``/``environ``/``open_files`` across users) or a zombie degrades to the same empty
value a failed ``/proc`` read returns on Linux. STRICTLY READ-ONLY.
"""

from __future__ import annotations

from typing import Optional

import psutil

from .base import ProcessSensor

#: RuntimeError: psutil on macOS raises it bare when a ``proc_pidinfo`` call fails with
#: errno 0 for a pid that still exists (behind ``open_files``/``cwd``/``cpu_times``).
_FAILED = (psutil.Error, OSError, ValueError, RuntimeError)


def _proc(pid) -> Optional[psutil.Process]:
    try:
        return psutil.Process(int(pid))
    except (TypeError,) + _FAILED:
        return None


class PsutilProcessSensor(ProcessSensor):
    name = "psutil"
    supported = True

    def comm(self, pid) -> str:
        """The program name, without Windows' ``.exe`` — the agent table matches
        ``claude``/``node``/``python3``, which is what Linux's comm says."""
        p = _proc(pid)
        try:
            name = p.name() if p else ""
        except _FAILED:
            return ""
        return name[:-4] if name.lower().endswith(".exe") else name

    def cmdline(self, pid) -> str:
        p = _proc(pid)
        try:
            return " ".join(p.cmdline()).strip() if p else ""
        except _FAILED:
            return ""

    def ppid(self, pid) -> Optional[int]:
        p = _proc(pid)
        try:
            return p.ppid() if p else None
        except _FAILED:
            return None

    def start_time(self, pid) -> Optional[float]:
        p = _proc(pid)
        try:
            return p.create_time() if p else None
        except _FAILED:
            return None

    def cwd(self, pid) -> Optional[str]:
        p = _proc(pid)
        try:
            return (p.cwd() or None) if p else None
        except _FAILED:
            return None

    def environ(self, pid) -> dict:
        p = _proc(pid)
        try:
            return dict(p.environ()) if p else {}
        except _FAILED:
            return {}

    def descendants(self, root_pid) -> list:
        p = _proc(root_pid)
        try:
            return [c.pid for c in p.children(recursive=True)] if p else []
        except _FAILED:
            return []

    def cpu_seconds(self, pid) -> Optional[float]:
        p = _proc(pid)
        try:
            if p is None:
                return None
            t = p.cpu_times()
            return t.user + t.system
        except _FAILED:
            return None

    def open_paths(self, pid) -> Optional[list]:
        """Regular files only. On Windows psutil snapshots every handle on the system and
        resolves each in a thread with a timeout, so this is the costly call here — callers
        poll it only while a pane is still unbound."""
        p = _proc(pid)
        try:
            return [f.path for f in p.open_files()] if p else None
        except _FAILED:
            return None
