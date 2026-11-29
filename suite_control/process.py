"""Verified process identity handling — OS-neutral.

The OS backends themselves moved to ``suite_control/platform/`` (train card W4,
2026-07-19): ``PosixBackend`` → ``platform/posix/process.py``, ``WindowsBackend`` →
``platform/windows/process.py``, and the "which OS?" decision now lives in the single
dispatch point ``platform/__init__.py``. Everything left in this module is pure psutil
and imports identically on every OS.

``ProcessBackend`` and :func:`platform_backend` are re-exported here so the historical
``suite_control.process.<name>`` spelling keeps working; new code should call
``suite_control.platform.make_process_backend()``.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import psutil

from .platform import ProcessBackend, make_process_backend, tcp_listener_pids


@dataclass(frozen=True, slots=True)
class ProcessIdentity:
    service: str
    pid: int
    create_time: float
    cwd: str
    cmdline: tuple[str, ...]
    port: int

    @classmethod
    def from_process(cls, service: str, process: psutil.Process, port: int) -> "ProcessIdentity":
        return cls(service, process.pid, process.create_time(), process.cwd(),
                   tuple(process.cmdline()), port)

    @classmethod
    def read(cls, path: Path) -> "ProcessIdentity | None":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return cls(
                str(raw["service"]), int(raw["pid"]), float(raw["create_time"]),
                str(raw["cwd"]), tuple(str(x) for x in raw["cmdline"]), int(raw["port"]),
            )
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps({
            "version": 1, "service": self.service, "pid": self.pid,
            "create_time": self.create_time, "cwd": self.cwd,
            "cmdline": list(self.cmdline), "port": self.port,
        }, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temp, path)


class ListenerProbeError(RuntimeError):
    """The OS refused the listener-ownership probe.

    An empty result is a meaningful claim that a port has no discoverable
    listener.  Permission failures are not that claim: callers must surface
    this typed unknown and use an independent bind check before deciding that
    a port is safe to use.
    """

    def __init__(self, port: int, cause: BaseException) -> None:
        self.port = port
        self.cause = cause
        super().__init__(
            f"cannot inspect listeners on port {port}: {type(cause).__name__}: {cause}"
        )


def identity_matches(identity: ProcessIdentity, service: str, cwd: Path) -> psutil.Process | None:
    """Return the process only when PID, birth time, cmdline and cwd still match."""
    if identity.service != service:
        return None
    try:
        process = psutil.Process(identity.pid)
        if abs(process.create_time() - identity.create_time) > 0.01:
            return None
        if Path(process.cwd()).resolve() != cwd.resolve():
            return None
        if tuple(process.cmdline()) != identity.cmdline:
            return None
        return process
    except (psutil.Error, OSError):
        return None


def listener_processes(port: int) -> list[psutil.Process]:
    found: dict[int, psutil.Process] = {}
    try:
        pids = tcp_listener_pids(port)
    except (psutil.Error, OSError, subprocess.SubprocessError) as exc:
        raise ListenerProbeError(port, exc) from exc
    for pid in pids:
        try:
            found[pid] = psutil.Process(pid)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except (psutil.Error, OSError) as exc:
            raise ListenerProbeError(port, exc) from exc
    return list(found.values())


def process_looks_owned(process: psutil.Process, cwd: Path, command_markers: Sequence[str]) -> bool:
    """Strict ownership check for a legacy/manual listener without our pidfile."""
    try:
        # Reading birth time before and after the other identity fields closes the
        # PID-reuse window for port-discovered processes that have no pidfile yet.
        birth = process.create_time()
        actual_cwd = Path(process.cwd()).resolve()
        expected_cwd = cwd.resolve()
        if actual_cwd != expected_cwd:
            return False
        cmdline = "\0".join(process.cmdline())
        current = psutil.Process(process.pid)
        return (abs(current.create_time() - birth) <= 0.01
                and bool(command_markers)
                and all(marker in cmdline for marker in command_markers))
    except (psutil.Error, OSError):
        return False


def platform_backend() -> ProcessBackend:
    """Backwards-compatible alias for ``suite_control.platform.make_process_backend``."""
    return make_process_backend()


__all__ = [
    "ListenerProbeError", "ProcessBackend", "ProcessIdentity", "identity_matches", "listener_processes",
    "platform_backend", "process_looks_owned",
]
