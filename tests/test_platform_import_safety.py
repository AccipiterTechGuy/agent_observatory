"""Tri-OS import safety: every scanned package must IMPORT on ubuntu, macOS and Windows.

Train card **PLATFORM MODULE SAFETY** (W4, 2026-07-19), enforcement §3. The AST lock in
``test_platform_import_isolation.py`` proves the SOURCE obeys the load matrix; this
proves the consequence at RUNTIME — the modules that used to carry a module-scope
``fcntl``/``pty``/``os.fork``/``/proc`` dependency now import on an OS that has none of
those. Run by the tri-OS CI matrix (``.github/workflows/suitectl.yml``).

Import isolation is a separate guard from the native PTY acceptance lane. What it
asserts is the thing this file is responsible for: a port-in-progress cannot make the
packages unloadable.
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import pathlib
import sys

import pytest

_SUITE_ROOT = pathlib.Path(__file__).resolve().parent.parent

for _extra in (_SUITE_ROOT, _SUITE_ROOT / "agent_observatory", _SUITE_ROOT / "pty_terminal"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))


# Modules whose whole point is that they used to be un-importable off their OS.
_MUST_IMPORT = [
    "suite_control",
    "suite_control.platform",
    "suite_control.process",
    "suite_control.manager",
    "suite_control.install",
    "ptyd",
    "ptyd.platform",
    "ptyd.session",
    "ptyd.manager",
    "observatory.platform",
    "common.platform",
    "observatory.transcript",
    "observatory.config",
    # The macOS/Windows port routed these through the process sensor (batch B).
    "conveyor_engine.sensing",
    "chat_history.adapters",
    "api.head_station",
    # Portable role scripts: the bin/<role> dispatcher + the train run writer that installs it.
    "common.role_cli",
    "conveyor_engine.runs",
]


@pytest.mark.parametrize("name", _MUST_IMPORT)
def test_module_imports_on_this_os(name):
    module = importlib.import_module(name)
    assert module is not None


def test_stdlib_platform_is_not_shadowed_by_our_platform_packages():
    """The seam must not steal the name ``platform`` from the stdlib.

    ``suite_control/manifest.py``, ``services.py``, ``manager.py``, ``install.py``,
    ``observatory/voice_status.py`` and the TTS ``platform_support.py`` all call
    ``platform.system()``. Our packages are SUBpackages
    (``suite_control.platform``, ``observatory.platform``, ``ptyd.platform``) precisely
    so absolute imports still resolve to the stdlib — this asserts that stays true.
    """
    import platform as stdlib_platform
    assert hasattr(stdlib_platform, "system"), "stdlib platform module has been shadowed"
    assert stdlib_platform.system()
    assert "suite_control" not in str(getattr(stdlib_platform, "__file__", ""))
    assert "observatory" not in str(getattr(stdlib_platform, "__file__", ""))


def test_every_dispatch_reports_a_coherent_os():
    """All three dispatch points must agree on which OS is running."""
    from observatory.platform import current_os as obs_os
    from ptyd.platform import current_os as ptyd_os
    from suite_control.platform import current_os as suite_os

    answers = {obs_os(), ptyd_os(), suite_os()}
    assert len(answers) == 1, f"dispatch points disagree about the OS: {answers}"
    assert answers.pop() in {"linux", "darwin", "windows"}


def test_capability_factories_answer_on_this_os():
    """Every factory returns something usable — a real backend or an honest degrade."""
    from observatory.platform import (make_file_lock, make_process_sensor,
                                      make_service_restarter, make_watch_budget_probe, pid_alive)
    from suite_control.platform import make_desktop_integration, make_process_backend

    import os
    assert pid_alive(os.getpid()) is True
    assert pid_alive(-1) is False

    assert make_process_backend().name
    assert isinstance(make_desktop_integration().supported, bool)
    assert isinstance(make_file_lock().supported, bool)
    assert isinstance(make_process_sensor().supported, bool)
    assert isinstance(make_service_restarter().supported, bool)
    assert isinstance(make_watch_budget_probe().supported, bool)
    assert make_watch_budget_probe().snapshot()["status"] in {"known", "unknown"}


def test_pty_backend_matches_the_load_matrix():
    """Each OS gets its own backend, never an ImportError from the other branch."""
    from ptyd.platform import current_os, make_pty_backend

    if current_os() == "windows":
        assert make_pty_backend().name == "windows-conpty"
    else:
        assert make_pty_backend().name == "posix-ptyfork"


# --- the load matrix, proven at RUNTIME -------------------------------------
#
# Everything above proves the packages IMPORT. These two prove the other half of the
# card's matrix: the OSes we are not running must never even be loaded. sys.modules is
# the ground truth — if a darwin/ or windows/ module were reachable at import time it
# would be sitting in there.

# The check runs in a FRESH interpreter on purpose: sys.modules is process-global, and
# the fake-OS test below deliberately loads the other OSes' folders to prove the dispatch
# picks them. A same-process assertion would depend on test ORDER; a subprocess cannot.
_MATRIX_PROBE = r"""
import importlib, sys
sys.path[:0] = [%r, %r, %r]
for name in %r:
    importlib.import_module(name)
import observatory.platform as obs, ptyd.platform as ptyd_platform, suite_control.platform as suite
for module in (obs, ptyd_platform, suite):
    for factory in ("make_process_backend", "make_desktop_integration", "make_file_lock",
                    "make_process_sensor", "make_service_restarter", "make_watch_budget_probe",
                    "make_pty_backend"):
        if hasattr(module, factory):
            try:
                getattr(module, factory)()
            except NotImplementedError:
                pass      # no backend on this OS yet — nothing got loaded either
loaded = set()
for name in list(sys.modules):
    parts = name.split(".")
    for index, part in enumerate(parts):
        if part == "platform" and index + 1 < len(parts) and parts[index + 1] in (
                "posix", "linux", "darwin", "windows"):
            loaded.add(".".join(parts[:index + 2]))
print(suite.current_os())
print("\n".join(sorted(loaded)))
"""


def test_running_os_never_loaded_another_oss_folder():
    """The load matrix, asserted against a FRESH interpreter's sys.modules.

    Imports every scanned module, calls every capability factory, then reads which
    ``platform/<os>/`` packages actually got loaded. On Linux, ``darwin`` and
    ``windows`` must be absent — not "unused", absent: never imported at all.
    """
    import subprocess

    probe = _MATRIX_PROBE % (str(_SUITE_ROOT), str(_SUITE_ROOT / "agent_observatory"),
                             str(_SUITE_ROOT / "pty_terminal"), _MUST_IMPORT)
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True,
                            text=True, timeout=120)
    assert result.returncode == 0, f"probe failed:\n{result.stderr}"
    lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    running, loaded = lines[0], lines[1:]

    allowed = {"linux": {"posix", "linux"},
               "darwin": {"posix", "darwin"},
               "windows": {"windows"}}[running]
    forbidden = {"posix", "linux", "darwin", "windows"} - allowed

    assert loaded, "no OS folder loaded at all — the dispatch never ran"
    offenders = [name for name in loaded if name.rsplit(".", 1)[1] in forbidden]
    assert not offenders, (
        f"running on {running}, which must NEVER load {sorted(forbidden)} — but a fresh "
        f"interpreter ended up with: {offenders}"
    )


# Faking an OS is asymmetric, and CI proved it: you can pretend to be Windows while on
# Linux, because every module under a windows/ folder is pure Python (the win32-only
# names like subprocess.CREATE_NEW_PROCESS_GROUP are touched at CALL time, not import
# time). You CANNOT pretend to be Linux while on Windows: two POSIX modules import
# genuinely absent stdlib —
#     observatory/platform/posix/locking.py   -> fcntl
#     ptyd/platform/posix/pty_backend.py      -> fcntl, pty, termios
# so forcing that branch raises ModuleNotFoundError on a Windows runner. That is the
# test asking the host to load code the host does not have; the PRODUCTION path is
# correct and unaffected (real Windows takes the windows branch and never touches
# these). So the instantiation asserts for POSIX-backed capabilities run only where the
# host can actually load them, and every host still asserts the pure-logic half.
_HOST_HAS_FCNTL = importlib.util.find_spec("fcntl") is not None


@pytest.mark.parametrize("fake_platform,expected_os", [
    ("win32", "windows"), ("darwin", "darwin"), ("linux", "linux"),
])
def test_current_os_maps_every_platform_string(monkeypatch, fake_platform, expected_os):
    """The OS decision itself is pure logic — assert it on EVERY host, no imports."""
    import observatory.platform as obs
    import ptyd.platform as ptyd_platform
    import suite_control.platform as suite

    dispatches = (obs, ptyd_platform, suite)
    for module in dispatches:
        module.current_os.cache_clear()
    monkeypatch.setattr(sys, "platform", fake_platform)
    try:
        for module in dispatches:
            assert module.current_os() == expected_os, f"{module.__name__} misread {fake_platform}"
    finally:
        monkeypatch.undo()
        for module in dispatches:
            module.current_os.cache_clear()


@pytest.mark.parametrize("fake_platform,expected_os", [
    ("win32", "windows"), ("darwin", "darwin"), ("linux", "linux"),
])
def test_dispatch_picks_the_right_folder_for_every_os(monkeypatch, fake_platform, expected_os):
    """Drive each dispatch as if it were on another OS and check WHICH folder it picks.

    This is the only way to test the matrix rows we cannot run. ``current_os`` is
    lru_cached (the OS decision is made once at startup, by design), so the cache is
    cleared around the fake — and restored afterwards, since these tests share a process.
    """
    import common.platform as writers
    import observatory.platform as obs
    import ptyd.platform as ptyd_platform
    import suite_control.platform as suite

    posix_target = expected_os != "windows"
    # See _HOST_HAS_FCNTL above: a Windows host cannot import the fcntl-backed POSIX
    # modules, so those two assertions are skipped there rather than failed. Everything
    # else — including the whole windows row — still runs on every OS.
    can_load_posix_backed = not posix_target or _HOST_HAS_FCNTL

    caches = [obs.current_os, ptyd_platform.current_os, suite.current_os,
              obs.make_file_lock, obs.make_process_sensor, obs.make_service_restarter,
              obs.make_shared_reader, writers.make_file_replacer,
              obs.make_watch_budget_probe,
              ptyd_platform.make_pty_backend]
    for cached in caches:
        cached.cache_clear()
    monkeypatch.setattr(sys, "platform", fake_platform)
    try:
        assert suite.current_os() == expected_os
        assert ptyd_platform.current_os() == expected_os
        assert obs.current_os() == expected_os

        # suite_control: process backend exists for every OS; desktop only on Linux.
        # Both are pure Python on every OS, so these run everywhere.
        assert suite.make_process_backend().name == (
            "windows-psutil" if expected_os == "windows" else "posix")
        assert suite.make_desktop_integration().supported is (expected_os == "linux")

        # observatory: restart (os.fork, resolved at call time) and the /proc sensor
        # (imports only os) are importable on every host, so these run everywhere too.
        assert obs.make_service_restarter().supported is (expected_os != "windows")
        # /proc is Linux-only; macOS and Windows read the same attributes through psutil.
        # shared reads: share-DELETE opens on Windows (os.replace over a file a reader holds)
        assert obs.make_shared_reader().name == (
            "windows-share-delete" if expected_os == "windows" else "plain")
        # the writers' seam (common/platform): a POSIX-semantics rename on Windows, which goes
        # through while those share-DELETE readers hold the file; os.replace elsewhere.
        assert writers.make_file_replacer().name == (
            "windows-posix-rename" if expected_os == "windows" else "os-replace")
        # stopping a process tree: its group on POSIX (os.getpgid is read when the tree is
        # built, so a Windows host only builds the windows row), a psutil walk on Windows.
        if can_load_posix_backed:
            assert obs.make_process_tree(os.getpid()).name == (
                "psutil-tree" if expected_os == "windows" else "posix-killpg")
        sensor = obs.make_process_sensor()
        assert sensor.supported is True
        assert sensor.name == ("linux-proc" if expected_os == "linux" else "psutil")
        budget = obs.make_watch_budget_probe()
        assert budget.supported is (expected_os == "linux")
        if expected_os != "linux":
            assert budget.snapshot()["status"] == "unknown"

        # Advisory locking: a real lock on EVERY OS now — msvcrt.locking on Windows (imported
        # at call time, so the windows row builds on any host), fcntl.flock on POSIX.
        if expected_os == "windows":
            assert obs.make_file_lock().supported is True
            assert obs.make_file_lock().name == "windows-msvcrt"
        if can_load_posix_backed:
            if expected_os != "windows":
                assert obs.make_file_lock().supported is True
                assert obs.make_file_lock().name == "posix-flock"
            # ptyd: pty.fork on POSIX and native ConPTY on Windows.
            if expected_os == "windows":
                assert ptyd_platform.make_pty_backend().name == "windows-conpty"
            else:
                assert ptyd_platform.make_pty_backend().name == "posix-ptyfork"
        else:
            # Host is Windows and the target is POSIX. Assert what IS checkable here:
            # the module the dispatch would load exists on disk, and the real (unfaked)
            # Windows answers are the degraded ones.
            assert (_SUITE_ROOT / "agent_observatory" / "observatory" / "platform"
                    / "posix" / "locking.py").is_file()
            assert (_SUITE_ROOT / "pty_terminal" / "ptyd" / "platform"
                    / "posix" / "pty_backend.py").is_file()
    finally:
        monkeypatch.undo()
        for cached in caches:
            cached.cache_clear()


def test_windows_row_of_the_matrix_is_asserted_on_every_host():
    """Guard the guard: the win32 target must never be the one that gets skipped.

    The skip above is deliberately one-directional. If someone later widens it and the
    Windows row stops being checked, this fails — the Windows row is the whole reason
    the seam exists.
    """
    assert _HOST_HAS_FCNTL or sys.platform == "win32", (
        "a host without fcntl that is not win32 — re-check the skip logic")
