"""The psutil process sensor (macOS/Windows) answers what the Linux /proc sensor answers.

``observatory/platform/psutil_sense.py`` is what the train's CPU-activity signal, the agent
identification and the chat-history held-file walk run on off Linux. Nothing on this box can
run macOS, so the proof is a contract: on Linux both sensors read the SAME live processes and
must agree; the psutil-only half (degraded answers, the held-file walk, a real tree) runs on
every OS, including the macOS and Windows CI lanes.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

import psutil
import pytest

from observatory.platform.base import ProcessSensor
from observatory.platform.psutil_sense import PsutilProcessSensor

_ON_LINUX = sys.platform.startswith("linux")


@pytest.fixture()
def tree():
    """A real two-level tree: a python root blocked in wait() on a sleeping python child."""
    code = ("import subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']).wait()")
    proc = subprocess.Popen([sys.executable, "-c", code], cwd=os.path.dirname(sys.executable),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 10
    while not psutil.Process(proc.pid).children() and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        yield proc.pid
    finally:
        kids = psutil.Process(proc.pid).children(recursive=True)
        for kid in kids:
            kid.kill()
        proc.kill()
        proc.wait()
        psutil.wait_procs(kids, timeout=5)


@pytest.fixture()
def dead_pid():
    """A pid with no process behind it. Not a child we just reaped: on Windows a waited Popen
    still holds the process HANDLE, so psutil keeps reading its name — the pid is only free once
    nothing holds it. A number above every live pid, stepped until psutil confirms it is free."""
    pid = max(psutil.pids()) + 4096
    while psutil.pid_exists(pid):
        pid += 4
    return pid


def test_psutil_sensor_reads_a_live_tree(tree):
    s = PsutilProcessSensor()
    assert s.supported is True
    kids = s.descendants(tree)
    # One level here; a Windows venv launcher would add one more, so check the links instead.
    assert kids, "the sleeping child is not seen"
    assert all(s.ppid(k) in {tree, *kids} for k in kids)
    assert "python" in s.comm(tree).lower()
    assert not s.comm(tree).lower().endswith(".exe"), "the agent table matches bare names"
    assert "subprocess.Popen" in s.cmdline(tree)
    assert os.path.samefile(s.cwd(tree), os.path.dirname(sys.executable))
    assert abs(s.start_time(tree) - psutil.Process(tree).create_time()) < 1e-6
    # The child was spawned with os.environ as it is NOW; this process's own OS-level
    # environment is the one it STARTED with, which an earlier test file may have outgrown.
    assert s.environ(tree).get("PATH") == os.environ.get("PATH")
    assert s.cpu_seconds(tree) is not None and s.cpu_seconds(tree) >= 0


def test_psutil_sensor_sees_a_file_this_process_holds(tmp_path):
    held = tmp_path / "held.jsonl"
    held.write_text("{}\n", encoding="utf-8")
    with open(held, "r", encoding="utf-8"):
        paths = PsutilProcessSensor().open_paths(os.getpid())
        assert paths is not None
        assert any(os.path.samefile(p, held) for p in paths if os.path.exists(p)), paths


def test_psutil_sensor_degrades_like_a_failed_proc_read(dead_pid):
    """A gone pid answers exactly what the base sensor (and a failed /proc read) answers."""
    pid, s, base = dead_pid, PsutilProcessSensor(), ProcessSensor()
    for name in ("read", "comm", "cmdline", "ppid", "start_time", "cwd", "environ",
                 "descendants", "cpu_seconds", "open_paths"):
        args = (pid, "stat") if name == "read" else (pid,)
        assert getattr(s, name)(*args) == getattr(base, name)(*args), name
    assert s.comm("not-a-pid") == "" and s.descendants(None) == []


@pytest.mark.skipif(not _ON_LINUX, reason="the /proc sensor exists only on Linux")
def test_both_sensors_agree_on_the_same_live_processes(tree, tmp_path, dead_pid):
    from observatory.platform.linux.proc_sense import LinuxProcessSensor

    lin, ps = LinuxProcessSensor(), PsutilProcessSensor()
    for pid in (tree, os.getpid()):
        assert lin.comm(pid) == ps.comm(pid)
        assert lin.cmdline(pid) == ps.cmdline(pid)
        assert lin.ppid(pid) == ps.ppid(pid)
        assert lin.cwd(pid) == ps.cwd(pid)
        assert lin.environ(pid) == ps.environ(pid)
        assert abs(lin.start_time(pid) - ps.start_time(pid)) < 0.05
    assert sorted(lin.descendants(tree)) == sorted(ps.descendants(tree))

    # CPU: burn a little in THIS process, then both must read the same cumulative figure
    # (they sample a moment apart, so allow a few clock ticks).
    end = time.process_time() + 0.2
    while time.process_time() < end:
        pass
    a, b = lin.cpu_seconds(os.getpid()), ps.cpu_seconds(os.getpid())
    assert a is not None and b is not None and abs(a - b) < 0.1, (a, b)

    held = tmp_path / "held.jsonl"
    held.write_text("{}\n", encoding="utf-8")
    with open(held, "r", encoding="utf-8"):
        assert str(held) in lin.open_paths(os.getpid())
        assert str(held) in ps.open_paths(os.getpid())

    assert lin.cpu_seconds(dead_pid) is None and lin.open_paths(dead_pid) is None
