"""The Windows audit's fixes (2026-11-01), proven on the host we have.

* The atomic rename goes through ``common.platform.make_file_replacer``: plain ``os.replace`` on
  POSIX — a real PermissionError raises at once, no stall — and on Windows a POSIX-semantics
  rename (``SetFileInformationByHandle(FileRenameInfoEx)``) that replaces a file its share-DELETE
  readers hold open. Windows' kernel calls cannot run here, so its control flow (retry while
  held, legacy fallback) and its ``FILE_RENAME_INFO`` buffer are asserted directly; Windows CI's
  ``test_concurrent_readers_never_see_an_empty_registry`` is the end-to-end proof.
* The Lab's stop goes through ``observatory.platform.make_process_tree``: the server AND the
  workers it forked stop — its process group on POSIX, a psutil walk of its children elsewhere.
  The psutil walk is the Windows implementation and runs on any OS, so it is exercised here.
* A CLI's output is UTF-8 even when piped under a cp1252 locale (``common.stdio``).
"""
from __future__ import annotations

import ast
import ctypes
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from common import atomic
from common.platform import FileReplacer, make_file_replacer
from common.platform.windows import replace as winrep
from observatory.platform import ProcessTree, make_process_tree, pid_alive

_ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- the rename
def test_this_host_renames_with_os_replace():
    if os.name == "nt":
        pytest.skip("POSIX row")
    assert make_file_replacer().name == "os-replace"


def test_a_posix_permission_error_raises_at_once(monkeypatch, tmp_path):
    """The Windows retry used to run on every OS: a real EACCES stalled ~2.9 s before raising."""
    if os.name == "nt":
        pytest.skip("POSIX row")
    calls = []

    def _refuse(src, dst):
        calls.append(1)
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "replace", _refuse)
    t0 = time.monotonic()
    with pytest.raises(PermissionError):
        atomic.replace(tmp_path / "a", tmp_path / "b")
    assert calls == [1] and time.monotonic() - t0 < 0.5


@pytest.fixture
def win(monkeypatch):
    """WindowsFileReplacer with its kernel call and the legacy rename recorded, sleeps skipped."""
    seen = {"posix": [], "legacy": [], "sleeps": []}
    monkeypatch.setattr(winrep.time, "sleep", lambda s: seen["sleeps"].append(s))
    monkeypatch.setattr(winrep.os, "replace", lambda s, d: seen["legacy"].append((s, d)))
    return winrep.WindowsFileReplacer(), seen, monkeypatch


def test_windows_posix_rename_lands_without_the_legacy_call(win):
    rep, seen, mp = win
    mp.setattr(winrep, "posix_rename", lambda s, d: seen["posix"].append((s, d)))
    rep.replace("a.tmp", "a")
    assert seen == {"posix": [("a.tmp", "a")], "legacy": [], "sleeps": []}


def test_windows_retries_while_a_plain_reader_holds_the_target(win):
    rep, seen, mp = win
    outcomes = [PermissionError(13, "held"), PermissionError(13, "held"), None]

    def _posix(s, d):
        err = outcomes.pop(0)
        if err:
            raise err
        seen["posix"].append((s, d))

    mp.setattr(winrep, "posix_rename", _posix)
    rep.replace("a.tmp", "a")
    assert seen["posix"] == [("a.tmp", "a")] and seen["legacy"] == []
    assert seen["sleeps"] == list(winrep._BACKOFF_S[:2])


def test_windows_gives_up_with_the_legacy_renames_own_error_after_the_backoff(win):
    rep, seen, mp = win
    calls = []

    def _held(s, d):
        calls.append("posix")
        raise PermissionError(13, "held")

    def _legacy(s, d):
        calls.append("legacy")
        raise PermissionError(5, "Access is denied")

    mp.setattr(winrep, "posix_rename", _held)
    mp.setattr(winrep.os, "replace", _legacy)
    with pytest.raises(PermissionError, match="Access is denied"):
        rep.replace("a.tmp", "a")
    assert seen["sleeps"] == list(winrep._BACKOFF_S)
    assert calls == ["posix"] * len(winrep._BACKOFF_S) + ["legacy"]


def test_windows_last_attempt_lands_where_only_the_legacy_rename_can(win):
    rep, seen, mp = win
    mp.setattr(winrep, "posix_rename", lambda s, d: (_ for _ in ()).throw(PermissionError(5, "x")))
    rep.replace("a.tmp", "a")
    assert seen["legacy"] == [("a.tmp", "a")]


def test_windows_falls_back_to_the_legacy_rename_where_posix_semantics_is_missing(win):
    """FAT/exFAT, some network shares, Windows < 1709: ERROR_INVALID_PARAMETER and friends."""
    rep, seen, mp = win

    def _unsupported(s, d):
        raise OSError(22, "The parameter is incorrect")

    mp.setattr(winrep, "posix_rename", _unsupported)
    rep.replace("a.tmp", "a")
    assert seen["legacy"] == [("a.tmp", "a")] and seen["sleeps"] == []


def test_the_rename_info_buffer_names_the_full_target_path(tmp_path):
    dst = str(tmp_path / "registry.yaml")
    buf, size = winrep.rename_info(dst)
    info = winrep._RenameInfo.from_buffer(buf)
    name = os.path.abspath(dst).encode("utf-16-le")
    assert info.Flags == 0x1 | 0x2              # REPLACE_IF_EXISTS | POSIX_SEMANTICS
    assert not info.RootDirectory
    assert info.FileNameLength == len(name)
    off = winrep._RenameInfo.FileName.offset
    assert bytes(buf)[off:off + len(name)] == name
    assert bytes(buf)[off + len(name):off + len(name) + 2] == b"\0\0"   # NUL-terminated
    assert size == off + len(name) + 2 >= ctypes.sizeof(winrep._RenameInfo)


def test_the_default_replacer_is_os_replace(tmp_path):
    (tmp_path / "a").write_text("new", encoding="utf-8")
    (tmp_path / "b").write_text("old", encoding="utf-8")
    FileReplacer().replace(tmp_path / "a", tmp_path / "b")
    assert (tmp_path / "b").read_text(encoding="utf-8") == "new"
    assert not (tmp_path / "a").exists()


# --------------------------------------------------------------------------- the head catalog
def test_head_saves_go_through_the_atomic_rename(monkeypatch, tmp_path):
    """A raw ``os.replace`` refuses on Windows while anything holds the target open."""
    from head_animator import heads

    root = tmp_path / "heads"
    (root / "h1").mkdir(parents=True)
    (root / "h1" / "head.json").write_text('{"name": "H1"}', encoding="utf-8")
    monkeypatch.setattr(heads, "HEADS", str(root))
    monkeypatch.setattr(heads, "TARGET_ASSIGNMENTS_FILE", str(root / "target_assignments.json"))
    landed = []
    real = atomic.replace
    monkeypatch.setattr(atomic, "replace",
                        lambda s, d: (landed.append(os.path.basename(d)), real(s, d))[1])

    heads.upload_head_asset("h1", "preview", b"\x89PNG", "p.png")

    assert (root / "h1" / "preview.png").read_bytes() == b"\x89PNG"
    assert landed == ["preview.png", "head.json"]


def _in_the_head_folder(*argv):
    """Started the way ``python heads.py`` and switch_*_head.py start: from head_animator/, with
    nothing but that folder on the path."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run([sys.executable, *argv], cwd=str(_ROOT / "head_animator"), env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=60)


def test_the_head_cli_still_starts_from_its_own_folder():
    """``common`` is not importable from there: a bare import of it broke every head script."""
    out = _in_the_head_folder("heads.py", "list")
    assert out.returncode == 0, out.stderr


def test_a_head_script_can_save_from_its_own_folder(tmp_path):
    target = tmp_path / "saved.json"
    code = "import sys, heads; heads._write_json_file(sys.argv[1], {'a': 1})"
    out = _in_the_head_folder("-c", code, str(target))
    assert out.returncode == 0, out.stderr
    assert '"a": 1' in target.read_text(encoding="utf-8")


def test_a_head_script_still_means_this_file_not_the_heads_package():
    """The path it appends must not let the sibling ``heads/`` package take the name, so the name
    is looked up AFTER the file has run as a script, which is when the path changes."""
    code = ("import runpy; runpy.run_path('heads.py', run_name='__main__'); "
            "import heads; print(heads.__file__)")
    out = _in_the_head_folder("-c", code)
    assert out.returncode == 0, out.stderr
    assert Path(out.stdout.strip().splitlines()[-1]).name == "heads.py"


# --------------------------------------------------------------------------- the process tree
_FORK_A_WORKER = (
    "import subprocess, sys, time\n"
    "w = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print(w.pid, flush=True)\n"
    "time.sleep(60)\n")


def _server_with_a_worker():
    """A 'server' in its own session (as the Lab starts one) that forks one worker."""
    p = subprocess.Popen([sys.executable, "-c", _FORK_A_WORKER], stdout=subprocess.PIPE,
                         text=True, encoding="utf-8", start_new_session=True)
    worker = int(p.stdout.readline())
    return p, worker


def _gone(pid, within=5.0):
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("tree_kind", ["this-os", "psutil-walk"])
@pytest.mark.parametrize("how", ["terminate", "kill"])
def test_stopping_the_tree_stops_the_server_and_its_worker(tree_kind, how):
    p, worker = _server_with_a_worker()
    try:
        tree = make_process_tree(p.pid) if tree_kind == "this-os" else ProcessTree(p.pid)
        getattr(tree, how)()
        p.wait(timeout=5)
        assert _gone(worker), f"{tree.name}.{how}() left the worker running"
    finally:
        for pid in (worker, p.pid):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        p.stdout.close()


def test_stopping_a_finished_process_never_raises():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait(timeout=10)
    for tree in (make_process_tree(p.pid), ProcessTree(p.pid)):
        tree.terminate()
        tree.kill()


def test_the_lab_kill_stops_a_server_and_its_worker():
    from llm_lab import server_ctl

    p, worker = _server_with_a_worker()
    # _kill_pid stops an UNTRACKED server, which its own parent reaps; this one is our child, so
    # reap it as it dies (a zombie still counts as alive and would wait out the 8 s grace).
    reaper = threading.Thread(target=p.wait, daemon=True)
    reaper.start()
    try:
        t0 = time.monotonic()
        server_ctl._kill_pid(p.pid)
        reaper.join(timeout=10)
        assert _gone(worker)
        assert time.monotonic() - t0 < 5, "the polite stop was ignored and the kill had to wait"
    finally:
        for pid in (worker, p.pid):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        p.stdout.close()


# --------------------------------------------------------------------------- piped CLI output
def test_a_cli_prints_emoji_through_a_cp1252_pipe():
    """Windows pipes are cp1252 before Python 3.15: ``print("📁")`` raised UnicodeEncodeError."""
    code = "from common.stdio import utf8_stdio; utf8_stdio(); print('📁 → ⛔')"
    env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    out = subprocess.run([sys.executable, "-c", code], cwd=str(_ROOT), env=env,
                         capture_output=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.decode("utf-8").strip() == "📁 → ⛔"


@pytest.mark.parametrize("rel", ["train_cli.py", "crew/cli.py", "conveyor_engine/__main__.py"])
def test_every_cli_entry_point_makes_its_output_utf8(rel):
    tree = ast.parse((_ROOT / rel).read_text(encoding="utf-8"))
    guards = [n for n in tree.body if isinstance(n, ast.If)
              and "__main__" in ast.unparse(n.test)]
    assert guards, f"{rel} has no __main__ guard"
    body = ast.unparse(guards[0])
    assert "utf8_stdio()" in body and body.index("utf8_stdio()") < body.index("main()"), (
        f"{rel} must call common.stdio.utf8_stdio() before main()")
