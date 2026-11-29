"""The ONE place in :mod:`suite_control` that asks "which OS am I on?".

Train card **PLATFORM MODULE SAFETY** (2026-07-19, synthesis W4): an operating system
must be structurally incapable of loading another OS's code. Every capability is a
factory here; each factory imports its OS module *inside* the matching branch, so the
other OSes' modules are never imported — they are dead files on disk.

    caller (shared code — OS-blind)
             │
             ▼
    platform.make_process_backend()
             │
      ┌──────┼───────┐
      ▼      ▼       ▼
   linux  darwin   win32
      │      │       │
      ▼      ▼       ▼
   .posix  .posix  .windows
   (+.linux)

Rules (enforced by ``tests/test_platform_import_isolation.py``):

1. No module outside ``platform/`` may branch on ``sys.platform``/``os.name`` for
   executable behaviour. A one-line DATA probe (``Scripts/python.exe`` vs
   ``bin/python``) may stay shared; process control, PTY, sensing and desktop
   integration may not.
2. Platform imports are lazy, inside the branch.
3. OS folders may not import each other.
4. Nothing outside ``platform/`` may import ``platform.<os>.*`` directly.

The dispatch is decided ONCE at startup and cached — see :func:`current_os`.
"""

from __future__ import annotations

import functools
import sys
from pathlib import Path

from .base import CapabilityRow, DesktopIntegration, HostFlavor, ProcessBackend

__all__ = [
    "CapabilityRow",
    "DesktopIntegration",
    "HostFlavor",
    "ProcessBackend",
    "current_os",
    "detect_host_flavor",
    "is_posix",
    "installation_checks",
    "make_desktop_integration",
    "make_native_desktop_client",
    "make_process_backend",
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


def installation_checks(tiers) -> list[tuple[str, str]]:
    """Dispatch installation prerequisites without loading other OS modules."""
    if current_os() == "darwin":
        from .darwin.install import installation_checks as check
        return check(tiers)
    return []


def tcp_listener_pids(port: int) -> set[int]:
    """Changed 2026-11-10: keep macOS unprivileged probing in its own module."""
    if current_os() == "darwin":
        from .darwin.listeners import tcp_listener_pids as probe
    else:
        from .base import tcp_listener_pids as probe
    return probe(port)


def make_native_desktop_client(root: Path):
    """The OS's native HologramChat desktop client installer, or None.

    Added 2026-11-11: macOS builds a native AppKit app as part of `suitectl install`.
    Linux returns None — its GTK client keeps its own `bin/heads install` flow.
    """
    if current_os() == "darwin":
        from .darwin.desktop_app import NativeDesktopClient
        # A suite root without the client's sources (e.g. a test fixture) has none to build.
        return NativeDesktopClient(root) if NativeDesktopClient.present(root) else None
    return None


def make_process_backend() -> ProcessBackend:
    """Detached spawn + verified process-tree termination for THIS OS."""
    if current_os() == "windows":
        from .windows.process import WindowsBackend
        return WindowsBackend()
    # Linux and macOS share the POSIX process-group implementation.
    from .posix.process import PosixBackend
    return PosixBackend()


def exclusive_file_lock(path: Path):
    """Cross-process exclusive lock on ``path`` (a context manager) for THIS OS."""
    if current_os() == "windows":
        from .windows.filelock import exclusive_lock
    else:
        from .posix.filelock import exclusive_lock
    return exclusive_lock(path)


def detect_host_flavor(root: Path | None = None) -> HostFlavor | None:
    """The running OS's sub-flavour, or ``None`` when it is a plain host.

    Today the only flavour is WSL — a Linux kernel hosted by Windows — so the probe is
    imported from ``linux/`` inside the Linux branch and never exists on darwin or
    win32. ``None`` means "nothing extra to say": callers must then behave exactly as
    they did before this seam existed (``doctor`` prints no extra section).

    ``root`` is the checkout root, used only to warn when it sits on a 9p Windows drive
    (``/mnt/c/…``). It is optional: a caller that does not know the root still gets the
    full capability truth, just without that one warning.
    """
    if current_os() != "linux":
        return None
    from .linux.wsl import detect
    return detect(root=root)


def make_desktop_integration() -> DesktopIntegration:
    """Launcher-entry generator for THIS OS.

    macOS (``.command``) and Windows (``.lnk``/``.bat``) generators get their folder
    homes in cards P5 and W5; until then those OSes get the unsupported base, which
    writes nothing and reports ``supported = False`` instead of emitting XDG
    ``.desktop`` files the OS cannot use.
    """
    if current_os() == "linux":
        from .linux.desktop import LinuxDesktopIntegration
        return LinuxDesktopIntegration()
    return DesktopIntegration()
