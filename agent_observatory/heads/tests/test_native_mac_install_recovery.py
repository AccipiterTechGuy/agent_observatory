"""The native Mac installer survives being killed, and repairs what a kill left behind.

MAC-029 (2026-11-11). `heads/platform/darwin/control.py::install` cleaned up only on an
exception. A SIGTERM (the suite installer's own timeout), a SIGHUP (the terminal closed
mid-compile) or a SIGKILL (the dashboard's install timeout) skipped that, leaving
`.hologramchat-build-*` and, if the kill fell inside the two-rename swap,
`.HologramChat.previous.app` — after which EVERY later install refused with "A previous
install backup exists; inspect or remove it".

Everything here runs against a temporary Applications folder (`HOLO_MAC_APP_DIR`) and a
temporary state folder; the Swift compiler, code signing, the self-test and LaunchServices
are replaced by stand-ins, so nothing is built, registered or installed on this Mac.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

if sys.platform != "darwin":
    # Skipped before ``fcntl`` is imported: it does not exist on Windows, and an import
    # error at collection is a red error, not a skip.
    pytest.skip("native Darwin implementation", allow_module_level=True)

import fcntl  # noqa: E402

OBS = Path(__file__).resolve().parents[2]


@pytest.fixture
def control(tmp_path, monkeypatch):
    monkeypatch.setenv("HOLO_MAC_APP_DIR", str(tmp_path / "Applications"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    from heads.platform.darwin import control as module
    (tmp_path / "Applications").mkdir()
    return module


def _bundle(path: Path, product: str, marker: str = "") -> Path:
    resources = path / "Contents" / "Resources"
    resources.mkdir(parents=True)
    (resources / "origin.json").write_text(json.dumps({"product": product, "marker": marker}),
                                           encoding="utf-8")
    return path


def _marker(app: Path) -> str:
    return json.loads((app / "Contents/Resources/origin.json").read_text(encoding="utf-8"))["marker"]


def _fake_toolchain(control, monkeypatch, calls: list):
    """Stand-ins for swiftc, codesign, the self-test and lsregister."""
    def compile_(argv, **kwargs):
        calls.append("compile")
        Path(argv[-1]).write_text("#!/bin/sh\n", encoding="utf-8")
        Path(argv[-1]).chmod(0o755)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def run(argv, timeout, out, what):
        calls.append(what)
        return SimpleNamespace(returncode=0, stdout="self-test passed\n", stderr="")

    monkeypatch.setattr(control.toolchain, "swiftc", lambda: "/usr/bin/false")
    monkeypatch.setattr(control.toolchain, "build_command",
                        lambda compiler, sources, binary, work: (["fake-swiftc", str(binary)], []))
    monkeypatch.setattr(control.toolchain, "describe", lambda compiler: {"swiftc": "stand-in"})
    monkeypatch.setattr(control.subprocess, "run", compile_)
    monkeypatch.setattr(control, "_run", run)
    monkeypatch.setattr(control, "running_pid", lambda: 0)
    monkeypatch.setattr(control, "url_handler_bundle", lambda: control.BUNDLE_ID)


def _leftovers(apps: Path) -> list[str]:
    return sorted(p.name for p in apps.iterdir() if p.name != "HologramChat.app")


# ------------------------------------------------------------------ recovery, in isolation
def test_a_backup_with_no_app_is_put_back(control, tmp_path):
    apps = tmp_path / "Applications"
    backup = _bundle(apps / ".HologramChat.previous.app", control.PRODUCT, "previous")
    (apps / ".hologramchat-build-dead1").mkdir()
    said: list[str] = []

    control._recover_interrupted_install(apps / "HologramChat.app", backup, said.append)

    assert _marker(apps / "HologramChat.app") == "previous"
    assert _leftovers(apps) == []
    assert any("put back" in line for line in said)
    assert any(".hologramchat-build-dead1" in line for line in said)


def test_an_obsolete_backup_beside_the_new_app_is_removed(control, tmp_path):
    apps = tmp_path / "Applications"
    app = _bundle(apps / "HologramChat.app", control.PRODUCT, "new")
    backup = _bundle(apps / ".HologramChat.previous.app", control.PRODUCT, "previous")

    control._recover_interrupted_install(app, backup, lambda line: None)

    assert _marker(app) == "new"
    assert _leftovers(apps) == []


@pytest.mark.parametrize("kind", ["unrelated", "no-origin", "symlink", "file"])
def test_a_backup_this_installer_did_not_make_is_never_touched(control, tmp_path, kind):
    apps = tmp_path / "Applications"
    backup = apps / ".HologramChat.previous.app"
    if kind == "unrelated":
        _bundle(backup, "somebody-elses-product", "theirs")
    elif kind == "no-origin":
        backup.mkdir()
        (backup / "user-data").write_text("preserve", encoding="utf-8")
    elif kind == "symlink":
        target = _bundle(tmp_path / "elsewhere.app", control.PRODUCT, "target")
        backup.symlink_to(target)
    else:
        backup.write_text("preserve", encoding="utf-8")
    before = sorted(str(p.relative_to(apps)) for p in apps.rglob("*"))

    with pytest.raises(RuntimeError, match="did not make"):
        control._recover_interrupted_install(apps / "HologramChat.app", backup, lambda line: None)

    assert sorted(str(p.relative_to(apps)) for p in apps.rglob("*")) == before
    assert not (apps / "HologramChat.app").exists()


def test_only_build_folders_are_swept_not_other_hidden_entries(control, tmp_path):
    apps = tmp_path / "Applications"
    (apps / ".hologramchat-build-dead1").mkdir()
    (apps / ".hologramchat-build-file").write_text("not a folder", encoding="utf-8")
    (apps / ".localized").write_text("", encoding="utf-8")
    (apps / "Other.app").mkdir()

    control._recover_interrupted_install(apps / "HologramChat.app",
                                         apps / ".HologramChat.previous.app", lambda line: None)

    assert _leftovers(apps) == [".hologramchat-build-file", ".localized", "Other.app"]


# ------------------------------------------------------------------ the whole install
def test_the_next_install_succeeds_after_a_kill_inside_the_swap(control, tmp_path, monkeypatch):
    """The reported wedge: backup present, no app. This used to refuse forever."""
    apps = tmp_path / "Applications"
    _bundle(apps / ".HologramChat.previous.app", control.PRODUCT, "previous")
    (apps / ".hologramchat-build-dead1" / "HologramChat.app").mkdir(parents=True)
    calls: list = []
    _fake_toolchain(control, monkeypatch, calls)
    said: list[str] = []

    report = control.install(out=said.append)

    app = apps / "HologramChat.app"
    origin = json.loads((app / "Contents/Resources/origin.json").read_text(encoding="utf-8"))
    assert origin["product"] == control.PRODUCT and origin["source_sha256"] == control.source_digest()
    assert (app / "Contents/MacOS/HologramChat").is_file()
    assert _leftovers(apps) == []                       # no backup, no build folder
    assert report["installed"] is True and report["was_running"] is False
    assert calls == ["compile", "ad-hoc code signing", "signature verification",
                     "native self-test", "LaunchServices registration"]
    assert any("put back" in line for line in said)


def test_a_failed_registration_still_restores_the_previous_app(control, tmp_path, monkeypatch):
    """The existing rollback is untouched by the new guard."""
    apps = tmp_path / "Applications"
    _bundle(apps / "HologramChat.app", control.PRODUCT, "previous")
    calls: list = []
    _fake_toolchain(control, monkeypatch, calls)

    def run(argv, timeout, out, what):
        calls.append(what)
        if what == "LaunchServices registration":
            raise RuntimeError("LaunchServices registration failed (exit 1)")
        return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")
    monkeypatch.setattr(control, "_run", run)

    with pytest.raises(RuntimeError, match="registration failed"):
        control.install(out=lambda line: None)

    assert _marker(apps / "HologramChat.app") == "previous"
    assert _leftovers(apps) == []
    assert calls[-1] == "LaunchServices re-registration"


def test_a_second_install_is_refused_while_one_runs(control, tmp_path, monkeypatch):
    calls: list = []
    _fake_toolchain(control, monkeypatch, calls)
    lock = Path(control.state_dir()) / "install.lock"
    lock.parent.mkdir(parents=True)
    with open(lock, "a+", encoding="utf-8") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="already running"):
            control.install(out=lambda line: None)
    assert calls == [] and _leftovers(tmp_path / "Applications") == []
    assert not (tmp_path / "Applications" / "HologramChat.app").exists()
    control.install(out=lambda line: None)              # the lock is free again
    assert (tmp_path / "Applications" / "HologramChat.app").is_dir()


def test_the_signal_handlers_are_put_back_after_an_install(control, monkeypatch):
    calls: list = []
    _fake_toolchain(control, monkeypatch, calls)
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
    control.install(out=lambda line: None)
    assert {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)} == before


# ------------------------------------------------------------------ real signals, real process
_CHILD = textwrap.dedent("""
    import json, os, sys
    from types import SimpleNamespace
    from heads.platform.darwin import control

    mode = sys.argv[1]
    control.toolchain.swiftc = lambda: "/usr/bin/false"
    control.toolchain.describe = lambda compiler: {}
    control.running_pid = lambda: 0
    control.url_handler_bundle = lambda: control.BUNDLE_ID

    def build_command(compiler, sources, binary, work):
        if mode == "compile":            # a REAL child that outlives us unless it is killed
            return (["/bin/sleep", "300"], [])
        binary.write_text("#!/bin/sh\\n"); binary.chmod(0o755)
        return (["/usr/bin/true"], [])
    control.toolchain.build_command = build_command

    def run(argv, timeout, out, what):
        if mode == "swap" and what == "LaunchServices registration":
            print("IN-SWAP", file=sys.stderr, flush=True)
            import time                  # the signal arrives here, inside the shielded swap
            time.sleep(float(os.environ.get("STANDIN_SWAP_SECONDS", "3")))
        return SimpleNamespace(returncode=0, stdout="ok\\n", stderr="")
    control._run = run
    raise SystemExit(control.main(["install"]))
""")


def _spawn(tmp_path: Path, mode: str) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(OBS),
           "HOLO_MAC_APP_DIR": str(tmp_path / "Applications"),
           "XDG_STATE_HOME": str(tmp_path / "state"), "XDG_CONFIG_HOME": str(tmp_path / "config")}
    return subprocess.Popen([sys.executable, "-c", _CHILD, mode], env=env, cwd=str(tmp_path),
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")


def _wait_for(predicate, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _sleepers(build_dir_name: str) -> list[int]:
    """PIDs of the stand-in compiler (`/bin/sleep 300`) started from our build folder."""
    import psutil
    found = []
    for proc in psutil.process_iter(["pid", "cmdline", "ppid"]):
        try:
            if proc.info["cmdline"] == ["/bin/sleep", "300"] and proc.info["ppid"] in _OUR_CHILDREN:
                found.append(proc.info["pid"])
        except psutil.Error:
            continue
    return found


_OUR_CHILDREN: set[int] = set()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_termination_signal_mid_compile_cleans_up_and_kills_the_compiler(control, tmp_path, signum):
    import psutil
    apps = tmp_path / "Applications"
    _bundle(apps / "HologramChat.app", control.PRODUCT, "previous")
    child = _spawn(tmp_path, "compile")
    _OUR_CHILDREN.add(child.pid)
    try:
        assert _wait_for(lambda: any(apps.glob(".hologramchat-build-*"))), "the install never started"
        assert _wait_for(lambda: bool(_sleepers(""))), "the stand-in compiler never started"
        compilers = [psutil.Process(pid) for pid in _sleepers("")]
        child.send_signal(signum)
        stdout, stderr = child.communicate(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
        _OUR_CHILDREN.discard(child.pid)

    assert child.returncode == 1, stderr                     # an orderly refusal, not a signal death
    assert f"heads: install interrupted by {signal.Signals(signum).name}" in stderr
    assert _leftovers(apps) == []                            # the build folder is gone
    assert _marker(apps / "HologramChat.app") == "previous"  # ...and the app was not touched
    gone, alive = psutil.wait_procs(compilers, timeout=10)
    assert not alive, "the compiler was orphaned"


def test_a_termination_signal_inside_the_swap_does_not_abandon_it(control, tmp_path):
    apps = tmp_path / "Applications"
    _bundle(apps / "HologramChat.app", control.PRODUCT, "previous")
    child = _spawn(tmp_path, "swap")
    lines: list[str] = []
    try:
        for line in child.stderr:                            # wait until the swap has begun
            lines.append(line)
            if "IN-SWAP" in line:
                break
        child.send_signal(signal.SIGTERM)
        stdout, rest = child.communicate(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
    stderr = "".join(lines) + rest

    assert child.returncode == 0, stderr                     # the install completed
    assert json.loads(stdout)["installed"] is True
    origin = json.loads((apps / "HologramChat.app/Contents/Resources/origin.json")
                        .read_text(encoding="utf-8"))
    assert origin.get("source_sha256") == control.source_digest()     # the NEW app
    assert _leftovers(apps) == []                            # no backup left to wedge the next one
    assert "the replacement was completed first" in stderr


def test_the_suite_installer_reports_an_install_that_finished_during_its_timeout(control, tmp_path):
    """MAC-036, with the real installer code in a real child process.

    The suite installer's desktop step (`suite_control/platform/darwin/desktop_app.py`) stops
    the app installer when its time limit runs out. If that lands inside the swap, the app
    installer finishes the NEW install and exits 0 (the test above) — yet the step used to
    answer "timed out … (previous app, if any, kept)". It must report what happened.
    """
    suite_root = OBS.parent
    if str(suite_root) not in sys.path:
        sys.path.insert(0, str(suite_root))
    from suite_control.platform.darwin.desktop_app import NativeDesktopClient

    apps = tmp_path / "Applications"
    _bundle(apps / "HologramChat.app", control.PRODUCT, "previous")
    child_script = tmp_path / "standin_install.py"
    child_script.write_text(_CHILD, encoding="utf-8")
    launcher = tmp_path / "fake-suite" / "agent_observatory" / "bin" / "heads"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        export PYTHONPATH='{OBS}' HOLO_MAC_APP_DIR='{apps}'
        export XDG_STATE_HOME='{tmp_path / "state"}' XDG_CONFIG_HOME='{tmp_path / "config"}'
        export STANDIN_SWAP_SECONDS=12
        exec '{sys.executable}' '{child_script}' swap
        """), encoding="utf-8")
    launcher.chmod(0o755)
    seen: list[str] = []

    # The stand-in reaches the swap within a second or two and stays in it for 12 s; the
    # 5 s time limit therefore runs out INSIDE the swap.
    out = NativeDesktopClient(tmp_path / "fake-suite").install(seen.append, timeout=5,
                                                                stop_grace=60)

    assert any("IN-SWAP" in line for line in seen), seen       # the premise held
    origin = json.loads((apps / "HologramChat.app/Contents/Resources/origin.json")
                        .read_text(encoding="utf-8"))
    assert origin.get("source_sha256") == control.source_digest()      # the NEW app is in place
    assert _leftovers(apps) == []
    assert out["ok"] is True, out                              # ...and the step says so
    assert out["report"]["installed"] is True
    assert "the replacement was completed" in out["detail"]
    assert "kept" not in out["detail"]
