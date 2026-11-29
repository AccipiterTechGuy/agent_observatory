"""Linux inotify instance-budget probe.

The kernel limit is per user, so the matching numerator is the count of that user's open
``anon_inode:inotify`` file descriptors.  This is the same read-only evidence operators collect
with ``find /proc/[0-9]*/fd -lname anon_inode:inotify``; filtering ``Uid:`` avoids charging other
users to this process.  Races with exiting processes are expected and skipped.  If the two
authoritative values cannot be read, the public shape degrades to ``unknown`` and a spawn still
proceeds.
"""

from __future__ import annotations

import os
from pathlib import Path

from ..base import WatchBudgetProbe


class LinuxWatchBudgetProbe(WatchBudgetProbe):
    name = "linux-inotify"
    supported = True

    def __init__(self, proc_root: str | Path = "/proc",
                 limit_path: str | Path = "/proc/sys/fs/inotify/max_user_instances",
                 uid: int | None = None) -> None:
        self._proc_root = Path(proc_root)
        self._limit_path = Path(limit_path)
        # The Linux implementation is imported only on Linux in production.  The fallback keeps
        # cross-OS import-matrix tests able to instantiate it on Windows without an ``os.getuid``
        # attribute; they never claim a real /proc measurement there.
        host_uid = getattr(os, "getuid", lambda: -1)()
        self._uid = host_uid if uid is None else int(uid)

    @staticmethod
    def _real_uid(status_path: Path) -> int | None:
        try:
            for line in status_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("Uid:"):
                    return int(line.split()[1])
        except (OSError, ValueError, IndexError):
            return None
        return None

    def _count_instances(self) -> int | None:
        used = 0
        try:
            processes = list(self._proc_root.iterdir())
        except OSError:
            return None
        for process in processes:
            if not process.name.isdigit() or self._real_uid(process / "status") != self._uid:
                continue
            try:
                fds = list((process / "fd").iterdir())
            except OSError:
                # Mirrors the operator's ``find ... 2>/dev/null`` evidence: an exited or
                # protected process contributes no readable descriptors, never a spawn crash.
                continue
            for fd in fds:
                try:
                    if os.readlink(fd) == "anon_inode:inotify":
                        used += 1
                except OSError:
                    continue                  # fd/process exited between list and readlink
        return used

    def snapshot(self) -> dict:
        try:
            limit = int(self._limit_path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            limit = 0
        used = self._count_instances()
        if limit < 1 or used is None:
            return super().snapshot() | {"platform": "linux"}
        return {
            "status": "known",
            "platform": "linux",
            "used": used,
            "limit": limit,
            "free": max(0, limit - used),
        }
