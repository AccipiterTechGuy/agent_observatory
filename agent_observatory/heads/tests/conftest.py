"""heads is a GTK + GStreamer desktop app (PyGObject ``gi``, python-xlib).

A machine without that stack — a hosted CI runner, a headless server, macOS and Windows
today — cannot run the tests that import it. Those tests SKIP there, naming the missing piece,
instead of failing or erroring at collection.

The conversion is deliberately narrow, so it can never hide a real failure on a machine that HAS
the stack: the error must name a top-level module (``gi``/``Xlib``) or a GI namespace heads uses,
AND an independent probe must confirm that piece is genuinely absent here. A typo'd submodule, a
wrong namespace version, or any teardown error is reported unchanged.
"""
from __future__ import annotations

import importlib.util
import re
import sys

import pytest

_MISSING_MODULE = re.compile(r"No module named '(gi|Xlib)'")
#: "Namespace Gst not available" — and NOT "... not available for version 9.0", which is a wrong
#: require_version() call on a machine that has the namespace.
_MISSING_NAMESPACE = re.compile(r"Namespace (\w+) not available(?! for version)")
#: The GI namespaces heads requires (grep require_version heads/*.py).
_HEADS_NAMESPACES = {"Gdk", "GdkPixbuf", "GdkX11", "Gst", "Gtk", "Keybinder", "WebKit2"}


def _namespace_absent(ns: str) -> bool:
    if importlib.util.find_spec("gi") is None:
        return True
    try:
        import gi
        return not gi.Repository.get_default().enumerate_versions(ns)
    except Exception:                           # noqa: BLE001 — cannot prove absence: no skip
        return False


#: What ``heads.platform.ui_dispatcher`` raises on native Windows, where HologramChat desktop is
#: not offered (WSL2 is). Matched only when this machine IS native Windows.
_NATIVE_WINDOWS = "HologramChat desktop is not available on native Windows"
_NATIVE_WINDOWS_PIECE = "native Windows"


def missing_desktop_stack(text: str):
    """The missing piece named in ``text`` (an error message or a child's stderr) when it is
    really absent on this machine, else None."""
    text = text or ""
    if _NATIVE_WINDOWS in text and sys.platform == "win32":
        return _NATIVE_WINDOWS_PIECE
    m = _MISSING_MODULE.search(text)
    if m and importlib.util.find_spec(m.group(1)) is None:
        return m.group(1)
    m = _MISSING_NAMESPACE.search(text)
    if m and m.group(1) in _HEADS_NAMESPACES and _namespace_absent(m.group(1)):
        return m.group(1)
    return None


@pytest.fixture()
def desktop_stack_gap():
    """:func:`missing_desktop_stack`, for a test that reads a CHILD process's stderr — the
    hooks below only see exceptions raised in the test process itself."""
    return missing_desktop_stack


def _reason(piece: str) -> str:
    if piece == _NATIVE_WINDOWS_PIECE:
        return "HologramChat desktop is not offered on native Windows (it runs under WSL2)"
    return f"needs the heads desktop stack: {piece} is not installed on this machine"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if call.when not in ("setup", "call") or call.excinfo is None or not rep.failed:
        return
    if not call.excinfo.errisinstance((ImportError, ValueError)):
        return
    piece = missing_desktop_stack(str(call.excinfo.value))
    if piece:
        rep.outcome = "skipped"
        rep.longrepr = (str(item.path), item.location[1] or 0, _reason(piece))


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    outcome = yield
    rep = outcome.get_result()
    if rep.failed:
        piece = missing_desktop_stack(str(rep.longrepr))
        if piece:
            rep.outcome = "skipped"
            rep.longrepr = (str(collector.path), 0, _reason(piece))


# heads' process control (heads/ctl.py: an fcntl instance lock, a POSIX ``bin/heads`` launcher,
# /proc reads for the running instance's argv) is Linux-only today. Off Linux exactly that file is
# skipped by name; every other heads test still runs there — most of the package is portable.
import sys as _sys

_CTL_REASON = ("heads/ctl.py controls a Linux desktop instance (fcntl lock, POSIX launcher, "
               "/proc) — not supported on this OS yet")


def pytest_collection_modifyitems(config, items):
    if _sys.platform.startswith("linux"):
        return
    skip = pytest.mark.skip(reason=_CTL_REASON)
    for item in items:
        if str(item.path).replace("\\", "/").endswith("/heads/tests/test_heads_ctl.py"):
            item.add_marker(skip)
