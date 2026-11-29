"""A kill that lands right after a spawn must not signal ptyd's own process group.

MAC-032 (2026-11-11). ``PosixPtyBackend.kill`` signals the child's whole process GROUP so a
closed pane takes its worker processes with it. ``pty.fork()`` however returns in the parent
before the child has run ``setsid()``; until then the child is still in the PARENT's group.
On macOS 14 that was true for ~2 ms after every single fork (300 of 300), so
``spawn`` → ``kill`` in quick succession ran ``killpg(<ptyd's own group>)``: the whole
``pty_terminal/tests`` run died of SIGTERM/SIGKILL, and a live ptyd would have taken every pane
with it.

The guard is switched on for macOS only, at the platform dispatch point; Linux keeps the
exact call sequence it always had (pinned below, with the syscalls replaced by recorders so
no real signal is sent).
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_PTY_ROOT = Path(__file__).resolve().parents[1]
if str(_PTY_ROOT) not in sys.path:
    sys.path.insert(0, str(_PTY_ROOT))

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")


def _recording_backend(monkeypatch, *, guard: bool, child_group: int):
    from ptyd.platform.posix import pty_backend as module
    calls: list[tuple] = []
    monkeypatch.setattr(module.os, "getpgid", lambda pid: child_group)
    monkeypatch.setattr(module.os, "killpg", lambda pgid, sig: calls.append(("killpg", pgid, sig)))
    monkeypatch.setattr(module.os, "kill", lambda pid, sig: calls.append(("kill", pid, sig)))
    return module.PosixPtyBackend(never_signal_own_group=guard), calls


def test_with_the_guard_a_child_still_in_our_group_is_signalled_alone(monkeypatch):
    backend, calls = _recording_backend(monkeypatch, guard=True, child_group=os.getpgrp())
    backend.kill(4242, signal.SIGTERM)
    assert calls == [("kill", 4242, signal.SIGTERM)]


def test_with_the_guard_a_child_leading_its_own_group_still_loses_the_whole_group(monkeypatch):
    backend, calls = _recording_backend(monkeypatch, guard=True, child_group=4242)
    backend.kill(4242, signal.SIGKILL)
    assert calls == [("killpg", 4242, signal.SIGKILL)]


@pytest.mark.parametrize("child_group", ["own", 4242])
def test_without_the_guard_the_historical_call_sequence_is_unchanged(monkeypatch, child_group):
    """Linux's path: always ``killpg(getpgid(pid))`` — whatever group that is."""
    group = os.getpgrp() if child_group == "own" else child_group
    backend, calls = _recording_backend(monkeypatch, guard=False, child_group=group)
    backend.kill(4242, signal.SIGTERM)
    assert calls == [("killpg", group, signal.SIGTERM)]


def test_the_default_construction_has_the_guard_off():
    from ptyd.platform.posix.pty_backend import PosixPtyBackend
    assert PosixPtyBackend().never_signal_own_group is False


@pytest.mark.parametrize("os_name,expected", [("darwin", True), ("linux", False)])
def test_the_dispatch_turns_the_guard_on_for_macos_only(monkeypatch, os_name, expected):
    from ptyd import platform as seam
    monkeypatch.setattr(seam, "current_os", lambda: os_name)
    backend = seam.make_pty_backend.__wrapped__()        # past the once-per-process cache
    assert backend.never_signal_own_group is expected


def test_a_vanished_child_is_still_not_an_error_with_the_guard(monkeypatch):
    from ptyd.platform.posix import pty_backend as module

    def gone(*args):
        raise ProcessLookupError()
    monkeypatch.setattr(module.os, "getpgid", gone)
    monkeypatch.setattr(module.os, "kill", gone)
    module.PosixPtyBackend(never_signal_own_group=True).kill(4242, signal.SIGTERM)


_SPAWN_THEN_KILL = textwrap.dedent("""
    import os, signal, sys, time
    sys.path.insert(0, sys.argv[1])
    from ptyd.platform import make_pty_backend
    backend = make_pty_backend()
    for sig in (signal.SIGTERM, signal.SIGKILL) * 25:
        pid, fd = backend.spawn(["/bin/sleep", "30"], os.getcwd(), dict(os.environ))
        backend.kill(pid, sig)                      # at once: the child has not setsid()ed yet
        deadline = time.monotonic() + 10
        while backend.waitpid(pid) is backend_not_exited():
            if time.monotonic() > deadline:
                raise SystemExit(f"child {pid} survived {sig!r}")
            time.sleep(0.005)
        backend.close(fd)
    print("SURVIVED 50 spawn-then-kill rounds")
""").replace("backend_not_exited()", "__import__('ptyd.platform', fromlist=['NOT_EXITED']).NOT_EXITED")


@pytest.mark.skipif(sys.platform != "darwin",
                    reason="the guard is on for macOS only; Linux keeps its historical path")
def test_spawn_then_immediate_kill_does_not_take_the_caller_down():
    """The real thing, in a child that leads its OWN session — so if the kill does reach the
    caller's group (the defect), only that child dies and the test reports it."""
    done = subprocess.run([sys.executable, "-c", _SPAWN_THEN_KILL, str(_PTY_ROOT)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          stdin=subprocess.DEVNULL, start_new_session=True, timeout=180)
    assert done.returncode == 0, (
        f"the caller was killed by {signal.Signals(-done.returncode).name}"
        if done.returncode < 0 else done.stdout + done.stderr)
    assert "SURVIVED 50 spawn-then-kill rounds" in done.stdout
