"""Linux ``/proc`` process sensing — the ONLY observatory module that reads ``/proc``.

Extracted verbatim from ``observatory/transcript.py`` (train card W4, 2026-07-19). Every
read is byte-for-byte the read transcript.py used to do inline, including the
``rindex(")")`` parsing of ``/proc/<pid>/stat`` and the cached ``btime``. STRICTLY
READ-ONLY: nothing here writes a file, runs a subprocess, or touches a terminal daemon.

``/proc`` is a Linux filesystem (macOS has no ``/proc``; Windows has none at all), which
is why this lives in ``linux/`` and not ``posix/``. Imported ONLY from
``observatory/platform/__init__.py``, inside the Linux branch — on any other OS the
dispatch hands back the psutil sensor (``platform/psutil_sense.py``), whose "I cannot
see" answers are exactly what these functions already returned when a read failed.
"""

from __future__ import annotations

import os
from typing import Optional

from ..base import ProcessSensor


class LinuxProcessSensor(ProcessSensor):
    name = "linux-proc"
    supported = True

    def __init__(self) -> None:
        self._btime: Optional[int] = None

    def read(self, pid, name) -> Optional[bytes]:
        try:
            with open("/proc/%s/%s" % (pid, name), "rb") as fh:   # "rb": read-only
                return fh.read()
        except OSError:
            return None

    def comm(self, pid) -> str:
        b = self.read(pid, "comm")
        return b.decode("utf-8", "replace").strip() if b else ""

    def cmdline(self, pid) -> str:
        b = self.read(pid, "cmdline")
        return b.replace(b"\x00", b" ").decode("utf-8", "replace").strip() if b else ""

    def ppid(self, pid) -> Optional[int]:
        b = self.read(pid, "stat")
        if not b:
            return None
        s = b.decode("utf-8", "replace")
        # `pid (comm) state ppid ...` — comm may contain spaces/parens, so split after
        # the LAST ')': the next two tokens are state and ppid.
        try:
            rest = s[s.rindex(")") + 1:].split()
            return int(rest[1])
        except (ValueError, IndexError):
            return None

    def boot_epoch(self) -> Optional[int]:
        """System boot time (epoch seconds) from /proc/stat `btime`. Cached; read-only."""
        if self._btime is None:
            try:
                for ln in open("/proc/stat"):                # "r": read-only
                    if ln.startswith("btime"):
                        self._btime = int(ln.split()[1]); break
            except (OSError, ValueError):
                return None
        return self._btime

    def start_time(self, pid) -> Optional[float]:
        """Wall-clock epoch seconds when `pid` started = btime + starttime/CLK_TCK.

        starttime is field 22 of /proc/<pid>/stat; comm (field 2) may hold spaces/parens, so we
        split after the LAST ')' — there state is rest[0] and starttime is rest[19]. Read-only."""
        bt = self.boot_epoch()
        b = self.read(pid, "stat")
        if bt is None or not b:
            return None
        s = b.decode("utf-8", "replace")
        try:
            rest = s[s.rindex(")") + 1:].split()
            return bt + int(rest[19]) / os.sysconf("SC_CLK_TCK")
        except (ValueError, IndexError, OSError):
            return None

    def cwd(self, pid) -> Optional[str]:
        try:
            return os.readlink("/proc/%s/cwd" % pid)
        except OSError:
            return None

    def environ(self, pid) -> dict:
        b = self.read(pid, "environ")
        if not b:
            return {}
        env = {}
        for chunk in b.split(b"\x00"):
            if b"=" in chunk:
                k, _, v = chunk.partition(b"=")
                env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
        return env

    def descendants(self, root_pid) -> list:
        """Every descendant PID of root_pid (one /proc scan, read-only)."""
        children: dict = {}
        try:
            pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
        except OSError:
            return []
        for p in pids:
            pp = self.ppid(p)
            if pp is not None:
                children.setdefault(pp, []).append(p)
        out, stack, seen = [], [root_pid], set()
        while stack:
            cur = stack.pop()
            for c in children.get(cur, []):
                if c in seen:
                    continue
                seen.add(c)
                out.append(c)
                stack.append(c)
        return out

    def cpu_seconds(self, pid) -> Optional[float]:
        """utime + stime of ``pid`` in seconds: fields 14 and 15 of /proc/<pid>/stat, which are
        rest[11] and rest[12] after the LAST ')' (comm may hold spaces/parens). Read-only."""
        b = self.read(pid, "stat")
        if not b:
            return None
        s = b.decode("utf-8", "replace")
        try:
            rest = s[s.rindex(")") + 1:].split()
            return (int(rest[11]) + int(rest[12])) / (os.sysconf("SC_CLK_TCK") or 100)
        except (ValueError, IndexError, OSError):
            return None

    def open_paths(self, pid) -> Optional[list]:
        """Every /proc/<pid>/fd symlink target, raw — a deleted-but-held file keeps its
        `` (deleted)`` suffix and sockets/pipes keep their ``socket:[…]`` form, so callers'
        own filters see exactly what the kernel reports. ``None`` when the fd dir is unreadable."""
        fd_dir = "/proc/%s/fd" % pid
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            return None
        out = []
        for fd in fds:
            try:
                out.append(os.readlink(os.path.join(fd_dir, fd)))
            except OSError:
                continue
        return out
