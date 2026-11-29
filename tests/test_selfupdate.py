"""suite_control.selfupdate tests (train card: observatory self-update).

Two things live here that ``tests/test_gitpull.py`` cannot cover on its own:

1. **The idle gate** — reused against the REAL train-run lock (``conveyor_engine.runlock``)
   and crew manifest, exactly the primitives ``agent_observatory/api/train.py``'s own
   landing gate checks, but pointed at throwaway dirs via the SAME env-var/monkeypatch
   seams ``agent_observatory/tests/test_train_stop.py`` uses — never the live run lock.
2. **``run_update`` orchestration** — the fetch/preflight/ff/deps/assets/restart sequencing,
   proven with the real git layer (a fixture remote, same as test_gitpull.py) but the
   EXPENSIVE parts (a real venv build, a real service restart) swapped for monkeypatched
   stand-ins — exactly how ``tests/test_installer.py`` itself avoids heavy I/O.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from suite_control import gitpull, selfupdate
from suite_control.config import load_config

REPO_ROOT = Path(__file__).resolve().parents[1]
_OBS_DIR = str(REPO_ROOT / "agent_observatory")
if _OBS_DIR not in sys.path:
    sys.path.insert(0, _OBS_DIR)

from observatory import config as obs_config              # noqa: E402
from conveyor_engine import runlock                        # noqa: E402
from crew import manifest as crew_manifest                 # noqa: E402
from crew.models import CrewState, DONE, FORMING, RUNNING   # noqa: E402

pytestmark = pytest.mark.skipif(
    subprocess.run(["git", "--version"], capture_output=True).returncode != 0,
    reason="git not on PATH",
)


def _git(args: list[str], cwd: Path, **kwargs) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, **kwargs)
    assert result.returncode == 0, f"git {args} failed: {result.stderr}"
    return result


@pytest.fixture
def gate_env(tmp_path, monkeypatch):
    """Isolate BOTH lock primitives the idle gate checks — never the live repo's real ones."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    monkeypatch.setattr(obs_config, "CREW_RUNS_DIR", str(tmp_path / "crew_runs"))
    assert runlock.peek() is None
    return tmp_path


# ============================================================ idle gate
def test_idle_gate_clear_by_default(gate_env):
    assert selfupdate.idle_gate(REPO_ROOT) is None


def test_idle_gate_blocks_on_active_train_run(gate_env):
    assert runlock.acquire("run-1") is True
    try:
        reason = selfupdate.idle_gate(REPO_ROOT)
        assert reason is not None
        assert "run-1" in reason
        assert "train run is active" in reason
    finally:
        runlock.release("run-1")
    assert selfupdate.idle_gate(REPO_ROOT) is None  # released -> clear again


def test_idle_gate_ignores_stale_train_lock(gate_env):
    """A lock held by a dead pid is free — same staleness rule runlock itself guarantees."""
    lock_path = runlock.lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text('{"pid": 999999999, "run_id": "dead", "started": 0}', encoding="utf-8")
    assert selfupdate.idle_gate(REPO_ROOT) is None


def _write_crew(crew_id: str, status: str) -> None:
    state = CrewState(crew_id=crew_id, engine="A", preset="S5", goal="test crew",
                       order=["CO"], members={}, status=status)
    crew_manifest.init_crew(state)
    crew_manifest.write_crew_md(state)


def test_idle_gate_blocks_on_active_crew(gate_env):
    _write_crew("c1", RUNNING)
    reason = selfupdate.idle_gate(REPO_ROOT)
    assert reason is not None
    assert "c1" in reason and "running" in reason


def test_idle_gate_ignores_done_crew(gate_env):
    _write_crew("c2", DONE)
    assert selfupdate.idle_gate(REPO_ROOT) is None


def test_idle_gate_blocks_on_forming_crew(gate_env):
    _write_crew("c3", FORMING)
    reason = selfupdate.idle_gate(REPO_ROOT)
    assert reason is not None and "c3" in reason


# ============================================================ run_update orchestration
def _commit(cwd: Path, filename: str, content: str, message: str) -> None:
    (cwd / filename).write_text(content, encoding="utf-8")
    _git(["add", filename], cwd)
    _git(["commit", "-m", message], cwd)


@pytest.fixture
def update_repo(tmp_path):
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git(["init", "--quiet", "--bare", "-b", "main", str(origin)], tmp_path)
    _git(["clone", "--quiet", str(origin), str(work)], tmp_path)
    _git(["config", "user.email", "test@example.com"], work)
    _git(["config", "user.name", "Test"], work)
    # Same fixture note as test_gitpull.py: gitignore the status-cache/progress dir gitpull
    # and selfupdate write under `root` itself, plus the installer manifest, so neither
    # ever registers as untracked "dirty".
    ignore = ".suite_install_logs/\n.suite_manifest.json\n"
    (work / ".gitignore").write_text(ignore, encoding="utf-8")
    _commit(work, ".gitignore", ignore, "initial")
    _git(["push", "--quiet", "origin", "main"], work)
    return work, origin


class _FakeManager:
    """Records every lifecycle call, in order, in ``events`` (the fake installer adds its
    ``update`` calls there too, so a test can check what was stopped BEFORE the rebuild)."""

    def __init__(self, restart_ok=True, stop_ok=True):
        self.restart_ok = restart_ok
        self.stop_ok = stop_ok
        self.restart_calls = []
        self.events = []

    def restart(self, names):
        self.restart_calls.append(list(names))
        self.events.append(("restart", list(names)))
        return self.restart_ok

    def stop(self, names):
        self.events.append(("stop", list(names)))
        return self.stop_ok

    def start(self, names):
        self.events.append(("start", list(names)))
        return True


_CORE_SERVICES = {"core": ["observatory", "ptyd"], "voice": ["sidecar"], "voice-in": ["vtt"]}


def _installed(*items):
    """A REAL InstallResult (its ok/core_ok grading is what run_update relies on) holding
    ``(key, tier, action)`` component outcomes; ``explicit`` as the installer sets it when it
    is handed named tiers, which run_update always does now."""
    from suite_control.install import ComponentResult, InstallResult
    return InstallResult(explicit=True, components=[
        ComponentResult(key, tier, action in {"installed", "updated"}, action, f"{key} {action}")
        for key, tier, action in items])


def _fake_installer(monkeypatch, *, plan=None, result=None):
    """Stand in for the installer: ``plan`` is what resync_plan reports, ``result`` is what
    update returns. Services per tier follow the real component table (_CORE_SERVICES)."""
    class _Fake:
        update_calls = []

        def __init__(self, cfg, *, manager, output):
            self.manager = manager
            self.output = output

        def resync_plan(self):
            return dict(plan or {})

        def services_for(self, tiers):
            return [svc for tier in tiers for svc in _CORE_SERVICES.get(tier, [])]

        def update(self, tiers, offline=False, strict=False):
            _Fake.update_calls.append(list(tiers))
            self.manager.events.append(("update", list(tiers)))
            self.output("dependency re-sync stub ran")
            return result if result is not None else _installed(
                ("ptyd", "core", "updated"), ("observatory", "core", "updated"))

    monkeypatch.setattr("suite_control.install.Installer", _Fake)
    return _Fake


def _push_upstream_commit(origin: Path, tmp_path: Path, *, filename: str, message: str) -> None:
    other = tmp_path / f"other-{filename}"
    _git(["clone", "--quiet", str(origin), str(other)], tmp_path)
    _git(["config", "user.email", "test@example.com"], other)
    _git(["config", "user.name", "Test"], other)
    _commit(other, filename, "x\n", message)
    _git(["push", "--quiet", "origin", "HEAD:main"], other)


def test_run_update_refuses_when_gate_blocks(update_repo, gate_env, monkeypatch):
    work, origin = update_repo
    _push_upstream_commit(origin, gate_env, filename="b.txt", message="second")
    head_before = _git(["rev-parse", "HEAD"], work).stdout.strip()
    assert runlock.acquire("blocker") is True
    try:
        config = load_config(work)
        manager = _FakeManager()
        result = selfupdate.run_update(config, manager=manager, output=lambda *_: None)
        assert result.refused is True
        assert result.ok is False
        assert "train run is active" in result.reason
        assert manager.restart_calls == []  # never reached — nothing was touched
        assert result.steps == [{"step": "gate", "ok": False, "message": result.reason,
                                  "at": result.steps[0]["at"]}]
        # gate-blocked BEFORE even the fetch step — no git call of any kind was made
        assert _git(["rev-parse", "HEAD"], work).stdout.strip() == head_before
        assert not (work / "b.txt").exists()
    finally:
        runlock.release("blocker")


def test_run_update_refuses_on_dirty_tree_without_touching_repo(update_repo, gate_env):
    work, origin = update_repo
    _push_upstream_commit(origin, gate_env, filename="b.txt", message="second")
    (work / "a.txt").write_text("dirty\n", encoding="utf-8")
    config = load_config(work)
    manager = _FakeManager()

    result = selfupdate.run_update(config, manager=manager, output=lambda *_: None)

    assert result.refused is True
    assert "dirty" in result.reason
    assert manager.restart_calls == []
    assert gitpull.is_dirty(work)  # still dirty — nothing was stashed/reset


def test_run_update_pulls_resyncs_and_restarts(update_repo, gate_env, monkeypatch):
    work, origin = update_repo
    _push_upstream_commit(origin, gate_env, filename="b.txt", message="second")
    config = load_config(work)
    manager = _FakeManager(restart_ok=True)
    _fake_installer(monkeypatch, plan={"core": ["observatory: dependency lock fingerprint mismatch"]})

    result = selfupdate.run_update(config, manager=manager, output=lambda *_: None)

    assert result.refused is False
    assert result.ok is True
    assert manager.restart_calls == [[]]
    assert gitpull.compute_status(work).commits_behind == 0
    step_names = [s["step"] for s in result.steps]
    assert step_names == ["gate", "fetch", "preflight", "ff", "deps", "assets", "restart"]
    assert all(s["ok"] for s in result.steps)
    # the installer refuses to replace a live env: the services on the rebuilt tier stop
    # BEFORE the rebuild, and the restart brings the whole suite back
    assert manager.events == [("stop", ["observatory", "ptyd"]), ("update", ["core"]),
                              ("restart", [])]
    assert result.steps[4]["message"] == "re-synced core"

    progress = selfupdate.read_progress(work)
    assert progress["running"] is False
    assert progress["ok"] is True


def test_run_update_after_a_code_only_pull_rebuilds_nothing_and_restarts(
        update_repo, gate_env, monkeypatch):
    """The usual pull changes code, not requirements. Every env still matches, so nothing is
    stopped early or rebuilt (the old step rebuilt every default tier — and, with the suite
    up, refused) and the update goes straight to the restart."""
    work, origin = update_repo
    _push_upstream_commit(origin, gate_env, filename="b.txt", message="second")
    manager = _FakeManager(restart_ok=True)
    fake = _fake_installer(monkeypatch, plan={})

    result = selfupdate.run_update(load_config(work), manager=manager, output=lambda *_: None)

    assert result.ok is True
    assert fake.update_calls == []
    assert manager.events == [("restart", [])]
    deps = next(s for s in result.steps if s["step"] == "deps")
    assert deps["ok"] is True and "nothing to rebuild" in deps["message"]


def test_run_update_rebuilds_exactly_the_tiers_the_operator_named(update_repo, gate_env,
                                                                  monkeypatch):
    work, origin = update_repo
    _push_upstream_commit(origin, gate_env, filename="b.txt", message="second")
    manager = _FakeManager(restart_ok=True)
    # the plan would say core; an explicit --tier voice is what gets rebuilt, and only its
    # service stops early
    fake = _fake_installer(monkeypatch, plan={"core": ["ptyd: missing venv interpreter"]},
                           result=_installed(("voice", "voice", "updated")))

    result = selfupdate.run_update(load_config(work), manager=manager, tiers=["voice"],
                                   output=lambda *_: None)

    assert result.ok is True
    assert fake.update_calls == [["voice"]]
    assert manager.events == [("stop", ["sidecar"]), ("update", ["voice"]), ("restart", [])]


def test_run_update_keeps_an_auto_picked_optional_tier_best_effort(update_repo, gate_env,
                                                                   monkeypatch):
    """A stale optional tier that fails to rebuild (rolled back by the installer) does not fail
    the update, as in a default install; the step says which tier missed."""
    work, origin = update_repo
    _push_upstream_commit(origin, gate_env, filename="b.txt", message="second")
    manager = _FakeManager(restart_ok=True)
    _fake_installer(monkeypatch, plan={"voice": ["voice: dependency lock fingerprint mismatch"]},
                    result=_installed(("voice", "voice", "rolled-back")))

    result = selfupdate.run_update(load_config(work), manager=manager, output=lambda *_: None)

    assert result.ok is True
    deps = next(s for s in result.steps if s["step"] == "deps")
    assert deps["ok"] is True
    assert "optional voice did not rebuild" in deps["message"]
    assert manager.events[-1] == ("restart", [])


def test_run_update_that_cannot_stop_a_service_rebuilds_nothing(update_repo, gate_env,
                                                                monkeypatch):
    work, origin = update_repo
    _push_upstream_commit(origin, gate_env, filename="b.txt", message="second")
    manager = _FakeManager(restart_ok=True, stop_ok=False)
    fake = _fake_installer(monkeypatch, plan={"core": ["observatory: dependency lock fingerprint mismatch"]})

    result = selfupdate.run_update(load_config(work), manager=manager, output=lambda *_: None)

    assert result.ok is False
    assert fake.update_calls == []
    # whatever did stop comes straight back on its old env; no full restart
    assert manager.events == [("stop", ["observatory", "ptyd"]),
                              ("start", ["observatory", "ptyd"])]
    assert "could not stop" in result.steps[-1]["message"]


# XDG `.desktop` launchers exist on Linux only (suite_control/platform/linux/desktop.py). On
# macOS/Windows the seam hands back the unsupported integration, which writes nothing — so the
# refresh below cannot be asserted there (MAC-021: it failed on macOS). The off-Linux contract
# is `test_run_update_off_linux_reports_no_launchers_and_writes_none`.
@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="Linux-only: XDG .desktop launcher refresh (the off-Linux contract is "
                           "test_run_update_off_linux_reports_no_launchers_and_writes_none)")
def test_run_update_discovers_desktop_dir_from_manifest(update_repo, gate_env, monkeypatch):
    """The button-driven UI path (POST /api/update/run) has no CLI flag to carry a
    --desktop-dir, so a launcher generated once via `suitectl repair --desktop-dir` must
    keep getting refreshed on every later self-update WITHOUT the caller re-specifying it."""
    from suite_control.manifest import Manifest
    from suite_control.manager import SuiteManager
    # The launcher BASENAME comes from the port/identity module, never a literal. This test
    # asserted "Agent-Observatory.desktop" — V1's name — and has been failing since the V2
    # isolation commit (200910c) renamed it, which `tests/test_v2_isolation.py::
    # test_desktop_generation_uses_v2_names_not_v1` requires: a shared desktop dir must never
    # let this checkout overwrite V1's launchers. Reading the constant means the next rename
    # cannot split the two files apart again.
    from suite_control.ports import DESKTOP_START

    work, origin = update_repo
    _push_upstream_commit(origin, gate_env, filename="b.txt", message="second")
    config = load_config(work)
    desktop_dir = gate_env / "applications"

    # simulate a PRIOR `suitectl repair --desktop-dir <desktop_dir>` run: real desktop-file
    # generation + the manifest record it now leaves behind (suite_control/manager.py).
    real_manager = SuiteManager(config, output=lambda *_: None)
    real_manager.repair(desktop_dir=desktop_dir)
    assert (desktop_dir / DESKTOP_START).exists()
    assert Manifest.load(work).desktop_dir() == str(desktop_dir.resolve())

    # blow away the generated file to prove run_update REGENERATES it, not just no-ops
    (desktop_dir / DESKTOP_START).unlink()

    _fake_installer(monkeypatch, plan={})
    manager = _FakeManager(restart_ok=True)

    result = selfupdate.run_update(config, manager=manager, output=lambda *_: None)

    assert result.ok is True
    assets_step = next(s for s in result.steps if s["step"] == "assets")
    assert assets_step["ok"] is True
    assert "refreshed" in assets_step["message"]
    assert (desktop_dir / DESKTOP_START).exists()  # regenerated, discovered automatically


@pytest.mark.skipif(sys.platform.startswith("linux"),
                    reason="off-Linux contract; Linux refreshes real launchers "
                           "(test_run_update_discovers_desktop_dir_from_manifest)")
def test_run_update_off_linux_reports_no_launchers_and_writes_none(update_repo, gate_env,
                                                                    monkeypatch):
    """The macOS/Windows half of the test above: the same repair -> self-update path, on an OS
    with no launcher generator.

    `repair --desktop-dir` must say so instead of writing XDG files the OS cannot use, must
    not record a launcher directory it never filled, and a later self-update — given the
    directory explicitly or not — must still succeed, name the reason and leave the
    directory empty."""
    from suite_control.manifest import Manifest
    from suite_control.manager import SuiteManager
    from suite_control.ports import DESKTOP_START

    work, origin = update_repo
    _push_upstream_commit(origin, gate_env, filename="b.txt", message="second")
    config = load_config(work)
    desktop_dir = gate_env / "applications"

    actions = SuiteManager(config, output=lambda *_: None).repair(desktop_dir=desktop_dir)
    assert any(action.startswith("no desktop integration on this OS") for action in actions), actions
    assert not any(action.startswith("generated ") for action in actions), actions
    assert not (desktop_dir / DESKTOP_START).exists()
    assert Manifest.load(work).desktop_dir() is None       # nothing generated -> nothing recorded

    _fake_installer(monkeypatch, plan={})

    # The explicit CLI path (`suitectl update --desktop-dir …`): still no launcher, still ok.
    result = selfupdate.run_update(config, manager=_FakeManager(restart_ok=True),
                                   desktop_dir=desktop_dir, output=lambda *_: None)

    assert result.ok is True
    assets_step = next(s for s in result.steps if s["step"] == "assets")
    assert assets_step["ok"] is True
    assert "no desktop integration on this OS" in assets_step["message"]
    assert "refreshed" not in assets_step["message"]
    assert not desktop_dir.exists() or not any(desktop_dir.iterdir())


def test_run_update_deps_failure_stops_before_restart(update_repo, gate_env, monkeypatch):
    work, origin = update_repo
    _push_upstream_commit(origin, gate_env, filename="b.txt", message="second")
    config = load_config(work)
    manager = _FakeManager(restart_ok=True)
    _fake_installer(monkeypatch, plan={"core": ["observatory: dependency lock fingerprint mismatch"]},
                    result=_installed(("ptyd", "core", "rolled-back"),
                                      ("observatory", "core", "rolled-back")))

    result = selfupdate.run_update(config, manager=manager, output=lambda *_: None)

    assert result.ok is False
    assert result.refused is False
    assert manager.restart_calls == []  # deps failed -> the full restart never runs
    # ...but the services stopped for the rebuild come back on the rolled-back envs, so the
    # dashboard is up to show the failure
    assert manager.events == [("stop", ["observatory", "ptyd"]), ("update", ["core"]),
                              ("start", ["observatory", "ptyd"])]
    assert [s["step"] for s in result.steps][-2:] == ["deps", "restart"]
    assert result.steps[-2]["ok"] is False
    assert "rolled-back environments" in result.steps[-1]["message"]
    # the pull itself already happened and is NOT rolled back — that's the installer's job,
    # proven separately in test_installer.py; run_update only sequences, never re-implements it
    assert gitpull.compute_status(work).commits_behind == 0


# ============================================================ HUB-04: progress at spawn
def test_spawn_marks_the_run_running_before_the_helper_starts(tmp_path, monkeypatch):
    """Until the helper recorded its first step, the file held the PREVIOUS run's finished
    result, so the UI showed it (and re-enabled "Update now") mid-run."""
    selfupdate._write_progress(tmp_path, {"running": False, "ok": True, "steps": [{"step": "restart"}]})
    monkeypatch.setattr(selfupdate.os, "fork", lambda: 424242)          # parent branch only — nothing spawns
    monkeypatch.setattr(selfupdate, "_helper_alive", lambda pid: True)
    assert selfupdate.spawn_detached_update(tmp_path) == 424242
    progress = selfupdate.read_progress(tmp_path)
    assert progress["running"] is True and progress["steps"] == [] and progress["pid"] == 424242


def test_a_helper_that_died_before_starting_is_not_left_running(tmp_path):
    proc = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                          capture_output=True, text=True, check=True)
    dead = int(proc.stdout)                                               # exited and reaped
    selfupdate._write_progress(tmp_path, {"running": True, "steps": [], "pid": dead, "started_at": 1.0})
    progress = selfupdate.read_progress(tmp_path)
    assert progress["running"] is False and progress["ok"] is False
    assert "exited before it started" in progress["reason"]


def test_a_live_helper_keeps_its_running_record(tmp_path):
    import os
    selfupdate._write_progress(tmp_path, {"running": True, "steps": [], "pid": os.getpid()})
    assert selfupdate.read_progress(tmp_path)["running"] is True


# ============================================================ the real installer, suite up
# 2026-11-22 on the Intel Mac: with the suite running, `suitectl update` pulled, then the
# installer refused every core env ("refusing to mutate a live env") and nothing restarted —
# so the dashboard's Update button, which always runs with the suite up, could never work.
# These run the REAL installer (tiny offline venvs) against services that stay up until stopped.
class _LiveSuite(_FakeManager):
    """Services that stay 'running' until stopped; the real installer asks state() for each."""

    def __init__(self, running):
        super().__init__()
        self.running = set(running)
        self.specs = {name: SimpleNamespace(name=name) for name in running}

    def state(self, spec):
        up = spec.name in self.running
        return {"state": "running" if up else "stopped", "healthy": up}

    def stop(self, names):
        self.running -= set(names)
        return super().stop(names)

    def start(self, names):
        self.running |= set(names)
        return super().start(names)


def _tiny_component_table(envs: Path) -> dict:
    """The real component KEYS (the installer's default selection names them) over tiny envs
    that build offline, kept OUTSIDE the work tree (a file in it would make the pull refuse as
    dirty). A custom smoke stands in for booting the real ptyd / observatory."""
    from suite_control.install import Component
    envs.mkdir(parents=True, exist_ok=True)

    def comp(key, tier, service, optional):
        reqs = envs / f"{key}-requirements.txt"
        reqs.write_text("", encoding="utf-8")
        return Component(key, tier, service, envs / f"venv-{key}", reqs, (),
                         optional=optional, smoke=lambda python: None)

    return {"ptyd": comp("ptyd", "core", "ptyd", False),
            "observatory": comp("observatory", "core", "observatory", False),
            "voice": comp("voice", "voice", "sidecar", True),
            "voice-in": comp("voice-in", "voice-in", "vtt", True),
            "gpu-tts": comp("gpu-tts", "gpu-tts", "chatterbox", True),
            "lab": comp("lab", "lab", None, True)}


@pytest.fixture
def installed_core(update_repo, gate_env, monkeypatch):
    """A work tree whose core tier is really installed (fingerprints on record) and whose
    optional tiers never were — like this Mac's lab tier — with one new commit upstream."""
    from suite_control.install import Installer
    work, origin = update_repo
    table = _tiny_component_table(gate_env / "envs")
    monkeypatch.setattr("suite_control.install.component_table", lambda config: table)
    installer = Installer(load_config(work), manager=_LiveSuite([]), output=lambda *_: None)
    built = installer.install_tier([table["ptyd"], table["observatory"]], offline=True,
                                   now="2026-11-23T00:00:00+0000")
    assert all(item.ok for item in built), built
    installer.manifest.save(now="2026-11-23T00:00:00+0000")
    _push_upstream_commit(origin, gate_env, filename="b.txt", message="second")
    return work, table


def test_real_update_with_the_suite_up_and_current_envs_only_restarts(installed_core):
    work, _table = installed_core
    suite = _LiveSuite(["ptyd", "observatory", "sidecar", "vtt"])
    lines = []

    result = selfupdate.run_update(load_config(work), manager=suite, offline=True,
                                   output=lines.append)

    assert result.ok is True, lines
    assert suite.events == [("restart", [])]           # nothing stopped early, nothing rebuilt
    assert not any("lab" in line for line in lines)    # a never-installed optional tier is left alone
    assert gitpull.compute_status(work).commits_behind == 0


def test_real_update_with_the_suite_up_rebuilds_a_stale_env_instead_of_refusing(installed_core):
    from suite_control.install import Installer
    work, table = installed_core
    table["observatory"].requirements.write_text("# the pull changed these deps\n",
                                                 encoding="utf-8")
    suite = _LiveSuite(["ptyd", "observatory", "sidecar", "vtt"])
    lines = []

    result = selfupdate.run_update(load_config(work), manager=suite, offline=True,
                                   output=lines.append)

    assert result.ok is True, lines
    assert not any("refusing to mutate a live env" in line for line in lines), lines
    assert any("needs a rebuild — observatory: dependency lock fingerprint mismatch" in line
               for line in lines), lines
    # only the core services stopped early (sidecar and vtt kept running), then the restart
    assert suite.events == [("stop", ["observatory", "ptyd"]), ("restart", [])]
    assert [s["step"] for s in result.steps] == [
        "gate", "fetch", "preflight", "ff", "deps", "assets", "restart"]
    after = Installer(load_config(work), manager=suite, output=lambda *_: None)
    assert after.resync_plan() == {}                   # the new fingerprint is on record


# ============================================================ never from inside a pane
def test_inside_ptyd_pane_needs_the_pane_variable_and_a_controlling_terminal(monkeypatch):
    import os
    monkeypatch.delenv("PYTY_SESSION_ID", raising=False)
    assert selfupdate.inside_ptyd_pane() is False

    monkeypatch.setenv("PYTY_SESSION_ID", "abc123")
    opened = []

    def tty_open(path, flags):
        opened.append(path)
        return 99

    monkeypatch.setattr(os, "open", tty_open)
    monkeypatch.setattr(os, "close", lambda fd: None)
    assert selfupdate.inside_ptyd_pane() is True
    assert opened == ["/dev/tty"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sessions and /dev/tty")
def test_a_detached_process_carrying_the_pane_variable_is_not_a_pane():
    """The dashboard's updater runs setsid'ed, with no controlling terminal, and inherits
    PYTY_SESSION_ID when the suite was started from a pane. It must never be refused."""
    import os
    probe = subprocess.run(
        [sys.executable, "-c",
         "from suite_control import selfupdate; print(selfupdate.inside_ptyd_pane())"],
        cwd=str(REPO_ROOT), env={**os.environ, "PYTY_SESSION_ID": "abc123"},
        start_new_session=True, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == "False"
