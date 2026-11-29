"""The Windows halves of the portable role scripts, checkable on any host.

* ``observatory/platform/windows/locking.py`` — driven against a fake ``msvcrt`` that records
  every call, so the lock protocol (byte 0, non-blocking retry, unlock) is asserted on Linux
  and macOS too; real Windows CI additionally runs the dispatcher end to end.
* ``bin/<role>.cmd`` — what :func:`common.role_cli.write_launcher` writes for Windows.
* :func:`common.role_cli.role_command` — the command a briefing names on each OS.
"""
from __future__ import annotations

import io
import os
import sys
import types

import pytest

from common import role_cli
import observatory.platform as obs


class _FakeMsvcrt(types.ModuleType):
    LK_NBLCK, LK_UNLCK = 2, 0

    def __init__(self, busy: int) -> None:
        super().__init__("msvcrt")
        self.busy = busy
        self.calls = []

    def locking(self, fd, mode, nbytes):
        self.calls.append((os.lseek(fd, 0, os.SEEK_CUR), mode, nbytes))
        if mode == self.LK_NBLCK and self.busy:
            self.busy -= 1
            raise OSError(36, "Resource deadlock avoided")


def test_windows_lock_takes_byte_zero_retries_while_busy_and_unlocks(tmp_path, monkeypatch):
    from observatory.platform.windows.locking import WindowsFileLock   # pure Python on any host
    fake = _FakeMsvcrt(busy=3)
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    lock = WindowsFileLock()
    assert lock.supported and lock.name == "windows-msvcrt"
    with open(tmp_path / ".train.lock", "a", encoding="utf-8") as fh:
        fh.write("some bytes so an append handle sits past byte 0")
        fh.flush()
        with lock.hold(fh):
            assert fake.calls[-1] == (0, fake.LK_NBLCK, 1)
        assert fake.calls[-1] == (0, fake.LK_UNLCK, 1)
    assert [c[1] for c in fake.calls] == [fake.LK_NBLCK] * 4 + [fake.LK_UNLCK]
    assert all(c[0] == 0 and c[2] == 1 for c in fake.calls), "every call must lock the SAME byte"


def test_windows_lock_releases_when_the_body_raises(tmp_path, monkeypatch):
    from observatory.platform.windows.locking import WindowsFileLock
    fake = _FakeMsvcrt(busy=0)
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    with open(tmp_path / ".crew.lock", "a", encoding="utf-8") as fh:
        with pytest.raises(RuntimeError):
            with WindowsFileLock().hold(fh):
                raise RuntimeError("boom")
    assert fake.calls[-1][1] == fake.LK_UNLCK


def test_make_file_lock_dispatches_the_real_windows_lock(monkeypatch):
    for cached in (obs.current_os, obs.make_file_lock):
        cached.cache_clear()
    monkeypatch.setattr(sys, "platform", "win32")
    try:
        assert obs.make_file_lock().name == "windows-msvcrt"
        assert obs.make_file_lock().supported is True
    finally:
        monkeypatch.undo()
        for cached in (obs.current_os, obs.make_file_lock):
            cached.cache_clear()


def test_windows_launchers_get_a_cmd_twin(tmp_path):
    script = tmp_path / "bin" / "lib" / "role_cli.py"
    (tmp_path / "bin").mkdir()
    role_cli.write_launcher(
        tmp_path / "bin" / "coder", script=script, kind="train", os_name="windows",
        python=r"C:\obs\.venv\Scripts\python.exe",
        flags=(("--obs-root", r"C:\obs"), ("--dir", r"C:\runs\r1"), ("--role", "coder"),
               ("--name", "Coder 100%")))
    cmd = (tmp_path / "bin" / "coder.cmd").read_bytes()
    assert cmd == (
        b'@"C:\\obs\\.venv\\Scripts\\python.exe" -I -B "' + str(script).encode() + b'" train '
        b'--obs-root "C:\\obs" --dir "C:\\runs\\r1" --role "coder" --name "Coder 100%%" %*\r\n'
        b"@exit /b %ERRORLEVEL%\r\n")
    # the POSIX launcher is written on Windows too (Git Bash / WSL users), byte-shaped as on Linux
    assert (tmp_path / "bin" / "coder").read_text(encoding="utf-8").startswith("#!/bin/sh\nexec ")


def test_posix_launchers_get_no_cmd_twin(tmp_path):
    (tmp_path / "bin").mkdir()
    for os_name in ("linux", "darwin"):
        role_cli.write_launcher(tmp_path / "bin" / "coder", script="/x/role_cli.py", kind="crew",
                                os_name=os_name, python="/usr/bin/python3")
        assert not (tmp_path / "bin" / "coder.cmd").exists()


@pytest.mark.parametrize("os_name,expected", [
    ("linux", "/srv/runs/r1/bin/coder"),
    ("darwin", "/srv/runs/r1/bin/coder"),
    ("windows", "/srv/runs/r1\\bin\\coder.cmd"),
])
def test_role_command_names_the_command_for_the_os(monkeypatch, os_name, expected):
    monkeypatch.setattr(obs, "current_os", lambda: os_name)
    assert role_cli.role_command("/srv/runs/r1", "coder") == expected


def test_dispatcher_writes_bytes_not_console_text(monkeypatch):
    """stdout/stderr go out as UTF-8 bytes whatever the console encoding (cp1252 on Windows
    could not encode the em dash the messages carry)."""
    out = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(buffer=out))
    role_cli._out("HOLD — x\n")
    assert out.getvalue() == "HOLD — x\n".encode("utf-8")


# ---- the briefings name the command that works on the run's OS -------------------------------

def _ctx(run_dir: str):
    return types.SimpleNamespace(run_id="2026-10-26_0001", run_dir=run_dir, workspace="/ws")


@pytest.mark.parametrize("os_name", ["linux", "darwin", "windows"])
def test_train_prompts_and_landing_name_the_os_command(monkeypatch, os_name):
    from conveyor_engine import briefings
    monkeypatch.setattr(obs, "current_os", lambda: os_name)
    ctx = _ctx("/r")
    su = "/r\\bin\\supervisor.cmd" if os_name == "windows" else "/r/bin/supervisor"
    co = "/r\\bin\\coder.cmd" if os_name == "windows" else "/r/bin/coder"
    assert f"`{co} join`" in briefings.bootstrap_pointer("CO", ctx)
    assert f"`{co} status`" in briefings.turn_prompt("CO", ctx)
    assert f"`{su} blocker-real" in briefings.adjudication_prompt(ctx, "x")
    block = briefings.landing_block(True, True, run_dir="/r")
    for sub in ("landing-check", "queue-restart", "landed"):
        assert f"`{su} {sub}`" in block
    if os_name != "windows":
        assert ".cmd" not in block and "\\" not in block


@pytest.mark.parametrize("os_name", ["linux", "windows"])
def test_crew_command_names_the_os_command(monkeypatch, os_name):
    from crew import roles
    monkeypatch.setattr(obs, "current_os", lambda: os_name)
    want = "/c\\bin\\coder.cmd" if os_name == "windows" else "/c/bin/coder"
    assert roles.crew_cmd("/c", "CO") == want


def test_linux_landing_text_is_byte_identical_to_before(monkeypatch):
    """The Linux text of the generated landing lines did not move a byte."""
    from conveyor_engine import briefings
    monkeypatch.setattr(obs, "current_os", lambda: "linux")
    block = briefings.landing_block(True, True, run_dir="/srv/r")
    assert "- RESTART GUARD — run `/srv/r/bin/supervisor landing-check` BEFORE the\n" in block
    assert "  running), DO NOT restart — QUEUE it: `/srv/r/bin/supervisor queue-restart`.\n" in block
    assert "  `/srv/r/bin/supervisor landed`. The next queued card is HELD on the rails while\n" in block


@pytest.mark.parametrize("fake_platform,name", [
    ("win32", "windows-openprocess"), ("darwin", "posix-kill0"), ("linux", "posix-kill0"),
])
def test_make_pid_probe_dispatches_a_stdlib_probe_per_os(monkeypatch, fake_platform, name):
    for cached in (obs.current_os, obs.make_pid_probe):
        cached.cache_clear()
    monkeypatch.setattr(sys, "platform", fake_platform)
    try:
        probe = obs.make_pid_probe()
        assert probe.name == name and probe.supported is True
    finally:
        monkeypatch.undo()
        for cached in (obs.current_os, obs.make_pid_probe):
            cached.cache_clear()


def test_posix_pid_probe_answers_like_kill_0():
    if obs.current_os() == "windows":
        pytest.skip("POSIX probe")
    import subprocess
    probe = obs.make_pid_probe()
    assert probe.alive(os.getpid()) is True
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    assert probe.alive(p.pid) is False
