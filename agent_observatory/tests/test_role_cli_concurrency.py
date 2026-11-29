"""Concurrency: appends through the Python role dispatcher are whole lines — among themselves,
and interleaved with a bash ``flock(1)`` writer (a run created before the portable-role-scripts
card still runs the bash dispatcher, and both must serialise on the same ``.train.lock``).

The interleave tests hold the lock DELIBERATELY across a split write (half a line, a pause, the
rest) while the other side keeps appending: if the two locks did not exclude each other, a line
would land inside the held one and the log would carry a torn line.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from conveyor_engine import runs
from observatory.platform import current_os, make_file_lock

RID = "2026-10-26_0911"
_ENTRY = re.compile(r"^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}\] (\S+) \((\w+)\): (.*)$")
FIX = Path(__file__).resolve().parent / "fixtures" / "bash_role_dispatchers"


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    return runs.prepare_run(RID, card_slug="concurrency", workspace=str(tmp_path / "ws"))


def _entries(d: Path) -> list:
    return [ln for ln in (d / "log.md").read_text(encoding="utf-8").split("\n")
            if ln and not ln.startswith("#")]


def _payload(tag: str, size: int = 6000) -> str:
    # Plain characters only: on Windows the launcher is a .cmd, and cmd.exe reads an unquoted
    # `<`/`>`/`|`/`&` in an argument as redirection. (Quoting is the caller's job there, as in any
    # shell; the payload's job is to be long, not to test cmd.exe's grammar.)
    return f"{tag}-" + "x" * size + f"-{tag}"


def test_n_processes_appending_at_once_give_n_whole_lines(run_dir):
    n = 24
    cli = str(run_dir / "bin" / "coder")
    with ThreadPoolExecutor(max_workers=n) as pool:
        rcs = list(pool.map(
            lambda i: subprocess.run([cli, "log", _payload(f"w{i}")], capture_output=True).returncode,
            range(n)))
    assert rcs == [0] * n
    lines = _entries(run_dir)
    assert len(lines) == n, f"{len(lines)} entries for {n} appends"
    seen = set()
    for ln in lines:
        m = _ENTRY.match(ln)
        assert m and m.group(1, 2) == ("Coder", "coder"), f"torn/garbled entry: {ln[:120]}…"
        tag = re.fullmatch(r"(w\d+)-x+-\1", m.group(3))
        assert tag and len(m.group(3)) == len(_payload(tag.group(1))), f"torn entry: {ln[:120]}…"
        seen.add(tag.group(1))
    assert seen == {f"w{i}" for i in range(n)}


_HOLD_S = 0.4


@pytest.mark.skipif(current_os() != "linux" or shutil.which("flock") is None
                    or shutil.which("bash") is None, reason="needs bash + flock(1)")
def test_a_bash_flock_holder_excludes_the_python_dispatcher(run_dir):
    """bash takes `flock 9` on .train.lock and writes ONE line in two halves with a pause
    between; the Python dispatcher's appends launched during that pause must all wait."""
    holder = subprocess.Popen(
        ["bash", "-c",
         '( flock 9; printf "[2026-10-26T09:00:00+00:00] Bash (coder): <bash>%s" "$2"; '
         'touch "$3"; sleep "$4"; printf "%s</bash>\\n" "$2" ) 9>>"$1/.train.lock" >> "$1/log.md"',
         "holder", str(run_dir), "y" * 3000, str(run_dir / ".held"), str(_HOLD_S)])
    deadline = time.monotonic() + 10
    while not (run_dir / ".held").exists():
        assert time.monotonic() < deadline, "the bash holder never took the lock"
        time.sleep(0.01)
    cli = str(run_dir / "bin" / "coder")
    with ThreadPoolExecutor(max_workers=8) as pool:
        rcs = list(pool.map(
            lambda i: subprocess.run([cli, "log", _payload(f"py{i}")]).returncode, range(8)))
    assert holder.wait(timeout=20) == 0
    assert rcs == [0] * 8
    lines = _entries(run_dir)
    assert len(lines) == 9
    assert lines[0] == "[2026-10-26T09:00:00+00:00] Bash (coder): <bash>" + "y" * 6000 + "</bash>", \
        "a Python append landed inside the bash holder's line — the locks do not exclude"
    for ln in lines[1:]:
        m = _ENTRY.match(ln)
        assert m and re.fullmatch(r"(py\d+)-x+-\1", m.group(3)), f"torn entry: {ln[:120]}…"


@pytest.mark.skipif(current_os() != "linux" or shutil.which("flock") is None
                    or shutil.which("bash") is None, reason="needs bash + flock(1)")
def test_a_python_holder_excludes_the_old_bash_dispatcher(run_dir, tmp_path):
    """The reverse: Python holds .train.lock through make_file_lock() across a split write while
    the OLD bash dispatcher (an in-flight run's bin/train) appends — every bash line waits."""
    old = tmp_path / "old_train"
    old.write_text((FIX / "train_dispatcher.bash").read_text(encoding="utf-8")
                   .replace("__OBS_ROOT__", "/nonexistent"), encoding="utf-8")
    old.chmod(0o755)
    head = "[2026-10-26T09:00:00+00:00] Py (coder): <py>"
    with open(run_dir / ".train.lock", "a", encoding="utf-8") as lk:
        with make_file_lock().hold(lk):
            with open(run_dir / "log.md", "a", encoding="utf-8") as fh:
                fh.write(head)
                fh.flush()
                writers = [subprocess.Popen([str(old), "--dir", str(run_dir), "--role", "coder",
                                             "--name", "Bash", "log", _payload(f"sh{i}")])
                           for i in range(8)]
                time.sleep(_HOLD_S)
                assert all(w.poll() is None for w in writers), \
                    "a bash append finished while Python held the lock — the locks do not exclude"
                fh.write("z" * 4000 + "</py>\n")
    assert [w.wait(timeout=20) for w in writers] == [0] * 8
    lines = _entries(run_dir)
    assert len(lines) == 9
    assert lines[0] == head + "z" * 4000 + "</py>"
    for ln in lines[1:]:
        m = _ENTRY.match(ln)
        assert m and re.fullmatch(r"(sh\d+)-x+-\1", m.group(3)), f"torn entry: {ln[:120]}…"


def test_python_and_bash_dispatchers_racing_give_whole_lines(run_dir, tmp_path):
    """Both dispatchers hammering the same run at once (no deliberate hold): every line whole."""
    if current_os() != "linux" or not shutil.which("flock") or not shutil.which("bash"):
        pytest.skip("needs bash + flock(1)")
    old = tmp_path / "old_train"
    old.write_text((FIX / "train_dispatcher.bash").read_text(encoding="utf-8")
                   .replace("__OBS_ROOT__", "/nonexistent"), encoding="utf-8")
    old.chmod(0o755)
    new_cli = str(run_dir / "bin" / "coder")

    def one(i: int) -> int:
        argv = ([new_cli, "log", _payload(f"p{i}", 9000)] if i % 2 else
                [str(old), "--dir", str(run_dir), "--role", "coder", "--name", "Coder",
                 "log", _payload(f"p{i}", 9000)])
        return subprocess.run(argv).returncode
    with ThreadPoolExecutor(max_workers=16) as pool:
        assert list(pool.map(one, range(32))) == [0] * 32
    lines = _entries(run_dir)
    assert len(lines) == 32
    assert {re.fullmatch(r"(p\d+)-x+-\1", _ENTRY.match(ln).group(3)).group(1) for ln in lines} \
        == {f"p{i}" for i in range(32)}


def test_sys_executable_is_what_the_launchers_run(run_dir):
    assert f'"{sys.executable}" -I -B ' in (run_dir / "bin" / "coder").read_text(encoding="utf-8")
