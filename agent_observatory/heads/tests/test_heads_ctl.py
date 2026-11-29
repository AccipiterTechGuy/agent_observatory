"""heads.ctl — the one-command restart from the repo (no installed copy), and the launcher.

Real processes, real flock: a stand-in "app" holds the same instance lock app.py's
SingleInstance takes, so stop/start/restart are graded on the mechanism they use live.
"""
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

OBS = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# a stand-in heads app: takes the instance lock like app.SingleInstance, writes its pid,
# quits cleanly on SIGTERM (like app.on_sig) — or ignores it with --stubborn. Every stand-in
# also appends its pid to FAKE_PIDS, and teardown kills ONLY those: a teardown that killed
# "whoever holds the lock" SIGKILLed a real running instance the day this file was written
# (an env change mid-test pointed the lookup at the operator's real state dir).
FAKE_APP = textwrap.dedent("""\
    import fcntl, os, signal, sys, time
    with open(os.environ["HEADS_TEST_FAKE_PIDS"], "a") as pf:
        pf.write(f"{os.getpid()}\\n")
    state = os.path.join(os.environ["XDG_STATE_HOME"], "desktop_head")
    os.makedirs(state, exist_ok=True)
    fh = open(os.path.join(state, "instance.lock"), "a+")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    fh.seek(0); fh.truncate(); fh.write(str(os.getpid())); fh.flush()
    with open(os.path.join(state, "argv.txt"), "w") as out:
        out.write(" ".join(sys.argv[1:]))
    if "--stubborn" in sys.argv:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    while True:
        time.sleep(0.1)
""")


@pytest.fixture
def ctl(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    (tmp_path / "Desktop").mkdir()                     # never the operator's real ~/Desktop
    monkeypatch.setenv("HEADS_DESKTOP_DIR", str(tmp_path / "Desktop"))
    fake_pids = tmp_path / "fake_pids"
    monkeypatch.setenv("HEADS_TEST_FAKE_PIDS", str(fake_pids))
    from heads import ctl as mod
    app = tmp_path / "fake_app.py"
    app.write_text(FAKE_APP, encoding="utf-8")
    launcher = tmp_path / "heads"
    launcher.write_text(f"#!/bin/sh\nexec {sys.executable} {app} \"$@\"\n", encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setattr(mod, "LAUNCHER", str(launcher))
    procs = []
    yield mod, app, procs
    for p in procs:
        if p.poll() is None:
            p.kill()
    for line in (fake_pids.read_text(encoding="utf-8").split() if fake_pids.exists() else []):
        try:
            os.kill(int(line), signal.SIGKILL)       # only processes this test started
        except ProcessLookupError:
            pass


def _spawn(app, procs, *args):
    p = subprocess.Popen([sys.executable, str(app), *args])
    procs.append(p)
    for _ in range(100):
        if os.path.exists(os.path.join(os.environ["XDG_STATE_HOME"], "desktop_head",
                                       "argv.txt")):
            break
        time.sleep(0.05)
    return p


def test_running_pid_reads_the_lock_holder_not_a_stale_file(ctl):
    mod, app, procs = ctl
    assert mod.running_pid() == 0
    p = _spawn(app, procs)
    assert mod.running_pid() == p.pid
    p.terminate(); p.wait(5)
    # the pid is still written in the file, but nobody holds the lock: not running
    assert mod.running_pid() == 0


def test_stop_sigterms_the_holder_and_waits_for_the_lock(ctl):
    mod, app, procs = ctl
    p = _spawn(app, procs)
    res = mod.stop(timeout=5)
    assert res == {"stopped": True, "was_running": True, "pid": p.pid, "forced": False}
    assert p.wait(5) == 0 and mod.running_pid() == 0
    assert mod.stop() == {"stopped": False, "was_running": False}


def test_stop_forces_a_process_that_ignores_sigterm(ctl):
    """A stuck instance must not keep the microphone: SIGKILL after the timeout."""
    mod, app, procs = ctl
    p = _spawn(app, procs, "--stubborn")
    res = mod.stop(timeout=0.6)
    assert res["stopped"] and res["forced"] and p.wait(5) == -signal.SIGKILL


def test_restart_starts_this_checkouts_launcher_in_the_same_mode_and_config(ctl, monkeypatch):
    mod, app, procs = ctl
    old = _spawn(app, procs, "--config", "/qa/cfg.json", "--station")
    os.unlink(os.path.join(os.environ["XDG_STATE_HOME"], "desktop_head", "argv.txt"))
    monkeypatch.setattr(mod, "_presentation", lambda pid: {"mode": "station"})
    res = mod.restart()
    assert res["ok"], res
    assert res["stop"]["pid"] == old.pid and res["start"]["pid"] != old.pid
    assert mod.running_pid() == res["start"]["pid"]
    argv = open(os.path.join(os.environ["XDG_STATE_HOME"], "desktop_head",
                             "argv.txt"), encoding="utf-8").read()
    assert argv == "--config /qa/cfg.json --station", "mode and --config carry over"
    launcher_out = os.path.join(os.environ["XDG_STATE_HOME"], "desktop_head", "launcher.out")
    assert os.path.exists(launcher_out)


def test_restart_when_nothing_runs_just_starts(ctl):
    mod, app, procs = ctl
    res = mod.restart("heads")
    assert res["ok"] and res["stop"] == {"stopped": False, "was_running": False}
    assert mod.running_pid() == res["start"]["pid"]


def test_start_reports_a_launcher_that_exits(ctl, tmp_path, monkeypatch):
    mod, app, procs = ctl
    bad = tmp_path / "bad"
    bad.write_text("#!/bin/sh\necho boom >&2\nexit 7\n", encoding="utf-8")
    bad.chmod(0o755)
    monkeypatch.setattr(mod, "LAUNCHER", str(bad))
    res = mod.start(timeout=5)
    assert res["started"] is False and res["exit_code"] == 7
    out = open(os.path.join(os.environ["XDG_STATE_HOME"], "desktop_head",
                            "launcher.out"), encoding="utf-8").read()
    assert "boom" in out


def test_config_arg_is_read_from_the_running_command_line():
    from heads.ctl import _config_arg
    assert _config_arg(["python3", "-m", "heads", "--config", "/a.json", "--station"]) == \
        ["--config", "/a.json"]
    assert _config_arg(["python3", "-m", "heads", "--config=/b.json"]) == ["--config", "/b.json"]
    assert _config_arg(["python3", "-m", "heads"]) == []


def test_retiring_the_legacy_copy_refuses_anything_but_an_unused_old_install(ctl, tmp_path,
                                                                             monkeypatch):
    mod, app, procs = ctl
    from heads import autostart
    monkeypatch.setattr(autostart, "install_url_handler", lambda launcher: {"entry": "x"})
    legacy = tmp_path / "holo-head-station"
    monkeypatch.setattr(mod, "LEGACY_COPY", str(legacy))
    (legacy / "notes").mkdir(parents=True)
    res = mod.install(retire_legacy_copy=True)
    assert res["legacy_copy"]["retired"] is False and legacy.exists(), \
        "a directory that is not the old install is never deleted"
    (legacy / "bin").mkdir()
    (legacy / "bin" / "desktop-head").write_text("#!/bin/sh\n", encoding="utf-8")
    (legacy / "desktop_head").mkdir()
    (legacy / "desktop_head" / "app.py").write_text("", encoding="utf-8")
    real_state = mod.legacy_copy_state
    monkeypatch.setattr(mod, "legacy_copy_state", lambda: {
        "path": str(legacy), "present": True, "looks_legacy": True, "in_use": True})
    assert mod.install(retire_legacy_copy=True)["legacy_copy"]["retired"] is False, \
        "never while the running instance still imports from it"
    monkeypatch.setattr(mod, "legacy_copy_state", real_state)
    res = mod.install(retire_legacy_copy=True)
    assert res["legacy_copy"]["retired"] is True and not legacy.exists()


def test_the_launcher_runs_only_this_checkouts_package(desktop_stack_gap):
    """bin/heads: system python, PYTHONPATH = this agent_observatory ONLY, -P so a caller's cwd
    cannot shadow the package, and the control verbs go to heads.ctl."""
    src = open(os.path.join(OBS, "bin", "heads"), encoding="utf-8").read()
    assert 'export PYTHONPATH="$OBS"' in src
    assert '-P -m heads "$@"' in src and "-P -m heads.ctl" in src
    for verb in ("restart", "start", "stop", "status", "install"):
        assert verb in src.split("case", 1)[1]
    assert os.access(os.path.join(OBS, "bin", "heads"), os.X_OK)
    # The launcher's OWN interpreter (system python, or PYTHON_BIN) must carry the desktop stack
    # for --selftest to mean anything. Probe that separately, so a launcher that regresses to an
    # interpreter without gi still FAILS here rather than skipping.
    py = os.environ.get("PYTHON_BIN") or "/usr/bin/python3"
    probe = subprocess.run(
        [py, "-c", "import gi, Xlib; gi.require_version('Gtk', '3.0'); "
                   "gi.require_version('Gst', '1.0')"],
        capture_output=True, text=True, timeout=60, encoding="utf-8") if os.path.exists(py) else None
    if probe is None or probe.returncode:
        piece = desktop_stack_gap(probe.stderr) if probe else py
        pytest.skip(f"{py} lacks the heads desktop stack ({piece or 'see its stderr'})")
    r = subprocess.run([os.path.join(OBS, "bin", "heads"), "--selftest"], capture_output=True,
                       text=True, timeout=120, env={**os.environ, "PYTHONPATH": "/nowhere"}, encoding="utf-8")
    assert r.returncode == 0 and "SELFTEST OK" in r.stdout, r.stdout[-800:] + r.stderr[-800:]


def test_no_installer_copy_remains():
    assert not os.path.exists(os.path.join(OBS, "heads", "install"))
    assert not os.path.exists(os.path.join(OBS, "heads", "bin"))
    assert not os.path.exists(os.path.join(os.path.dirname(OBS), "desktop_head"))


def test_early_end_breath_is_still_one_point_six_seconds():
    """2026-10-25: 0.6 s cut sentences mid-thought (parakeet ends most fragments with a full
    stop); the breath is 1.6 s."""
    from heads.audio import AudioEngine
    assert AudioEngine.EARLY_STT_SILENCE_S == 1.6


def test_install_puts_the_icon_and_a_trusted_desktop_shortcut_on_the_repo_launcher(ctl, tmp_path,
                                                                                    monkeypatch):
    """Lane 2 (2026-10-25) gave HologramChat the LumenCore face icon and a ~/Desktop shortcut in
    the retired install.sh; `bin/heads install` does both now, on THIS checkout's launcher."""
    mod, app, procs = ctl
    from heads import autostart
    monkeypatch.setattr(autostart, "install_url_handler", lambda launcher: {"entry": "x"})
    res = mod.install()
    shortcut = tmp_path / "Desktop" / "HologramChat.desktop"
    assert res["desktop_shortcut"] == str(shortcut)
    text = shortcut.read_text(encoding="utf-8")
    assert f"Exec={mod.LAUNCHER}\n" in text and f"TryExec={mod.LAUNCHER}\n" in text
    assert f"Icon={autostart.ICON_FILE}\n" in text and os.path.isfile(autostart.ICON_FILE)
    assert os.access(shortcut, os.X_OK)
    entry = open(res["desktop_entry"], encoding="utf-8").read()
    assert f"Icon={autostart.ICON_FILE}\n" in entry
