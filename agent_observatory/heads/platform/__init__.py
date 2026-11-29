"""The ONE place in :mod:`heads` that asks "which OS is the desktop client on?".

Added 2026-11-10, restructured 2026-11-11 (macOS native HologramChat). Same rules as
``suite_control/platform`` (enforced by ``tests/test_platform_import_isolation.py``):
every OS module is imported lazily inside its branch, OS folders never import each
other, and shared code reaches them only through the functions below.

    Linux (and WSL2)  the GTK3/WebKit2GTK/GStreamer app in heads/*.py; GLib main loop
                      (``linux/``). Its launch path through bin/heads is unchanged.
    macOS             native AppKit/SwiftUI/WebKit/AVFoundation client built from
                      ``darwin/`` plus a private stdio bridge that reuses the shared
                      StationController / VoiceFlow / TalkClient. GTK is never loaded.
    native Windows    no desktop client (use WSL2); see ``windows/README.md``.
"""
from __future__ import annotations

import functools
import sys


@functools.lru_cache(maxsize=1)
def current_os() -> str:
    """"linux" | "darwin" | "windows". Anything else POSIX keeps the Linux client."""
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform in ("win32", "cygwin"):
        return "windows"
    return "linux"


def ui_dispatcher():
    """The object shared controller code schedules UI work on (GLib's API subset:
    ``idle_add``, ``timeout_add``, ``timeout_add_seconds``, ``source_remove``)."""
    os_name = current_os()
    if os_name == "darwin":
        from .darwin.dispatch import dispatcher
        return dispatcher
    if os_name == "windows":
        raise ImportError("HologramChat desktop is not available on native Windows; use WSL2")
    from .linux.desktop import ui_dispatcher as linux_dispatcher
    return linux_dispatcher()


def native_entry():
    """``main(argv) -> int`` of a native client that replaces the GTK app and
    heads.ctl on this OS, or None where the shared GTK app runs (Linux)."""
    if current_os() == "darwin":
        from .darwin.control import main
        return main
    return None


def native_status():
    """Status of the native client for the Observatory, or None (Linux GTK path)."""
    if current_os() == "darwin":
        from .darwin.control import status
        return status()
    return None


def install_timeout() -> int:
    """Seconds the Observatory waits for ``bin/heads install``. The Mac client is
    compiled from source; a cold Swift SDK module cache takes minutes on old Macs."""
    if current_os() == "darwin":
        from .darwin.control import INSTALL_TIMEOUT_S
        return INSTALL_TIMEOUT_S
    return 60
