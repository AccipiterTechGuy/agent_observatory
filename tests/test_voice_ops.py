"""suite_control.voice_ops — speaking-engine readiness + the allowlisted sound-operation door.

Card 2026-10-30 (B1-B6): truthful states (installed is more than a directory), the one
operation that fits each state, tracked jobs that never stack, targeted service steps only,
and the legacy Chatterbox environment reported/protected — never adopted or deleted.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from suite_control import voice_ops
from suite_control.config import load_config
from suite_control.services import venv_python


def _config(root: Path, **env):
    return load_config(root, environ={"PATH": os.environ.get("PATH", ""), **env})


def _venv(path: Path) -> None:
    py = venv_python(path)
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("")


def _manifest(root: Path, components: dict, assets: dict) -> None:
    (root / ".suite_manifest.json").write_text(json.dumps(
        {"manifest_version": 1, "components": components, "assets": assets}), encoding="utf-8")


def _kokoro_installed(root: Path) -> None:
    _venv(root / "agent_observatory" / "voice" / ".venv")
    model = root / "models" / "kokoro-v1.0.onnx"
    voices = root / "models" / "voices-v1.0.bin"
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_bytes(b"x" * 10)
    voices.write_bytes(b"y" * 5)
    _manifest(root, {"voice": {"tier": "voice", "python_version": "3.12.3",
                               "last_smoke": {"ok": True, "boot": True}}},
              {"kokoro-onnx:kokoro-v1.0.onnx": {"path": str(model), "bytes": 10},
               "kokoro-onnx:voices-v1.0.bin": {"path": str(voices), "bytes": 5}})


@pytest.fixture
def service_state(monkeypatch):
    states = {"sidecar": {"state": "stopped"}, "chatterbox": {"state": "stopped"},
              "vtt": {"state": "stopped"}}

    def fake_state(self, spec):
        return dict({"healthy": False, "owned": False, "pid": None, "reason": ""},
                    **states[spec.name])
    monkeypatch.setattr("suite_control.manager.SuiteManager.state", fake_state)
    monkeypatch.setattr(voice_ops, "_get_json", lambda url, timeout=1.5: None)
    monkeypatch.setattr(voice_ops, "LEGACY_CHATTERBOX_VENV", Path("/nonexistent/legacy-venv"))
    return states


def test_nothing_installed_offers_install_and_says_what_it_needs(tmp_path, service_state):
    r = voice_ops.readiness("chatterbox", _config(tmp_path))
    assert r["state"] == "not-installed" and r["actions"] == ["install"]
    assert "GB" in r["needs"] and "GPU" in r["needs"]


def test_a_bare_directory_is_not_an_install(tmp_path, service_state):
    _venv(tmp_path / "agent_observatory" / "voice" / ".venv")       # pip may have "worked"
    r = voice_ops.readiness("kokoro", _config(tmp_path))
    assert r["state"] == "not-installed"
    assert any("no validated install" in d for d in r["detail"])


def test_missing_or_changed_model_files_offer_repair(tmp_path, service_state):
    _kokoro_installed(tmp_path)
    (tmp_path / "models" / "voices-v1.0.bin").write_bytes(b"short")    # same size: fine
    assert voice_ops.readiness("kokoro", _config(tmp_path))["state"] == "stopped"
    (tmp_path / "models" / "voices-v1.0.bin").write_bytes(b"truncated!")
    r = voice_ops.readiness("kokoro", _config(tmp_path))
    assert r["state"] == "assets-corrupt" and r["actions"] == ["repair"]
    (tmp_path / "models" / "kokoro-v1.0.onnx").unlink()
    r = voice_ops.readiness("kokoro", _config(tmp_path))
    assert r["state"] == "assets-missing" and r["actions"] == ["repair"]


def test_installed_stopped_starts_and_running_restarts(tmp_path, service_state, monkeypatch):
    _kokoro_installed(tmp_path)
    r = voice_ops.readiness("kokoro", _config(tmp_path))
    assert r["state"] == "stopped" and r["actions"][0] == "start"
    service_state["sidecar"] = {"state": "running", "healthy": True}
    monkeypatch.setattr(voice_ops, "_get_json", lambda url, timeout=1.5: {"ok": True,
                                                                           "kokoro": True})
    r = voice_ops.readiness("kokoro", _config(tmp_path))
    assert r["state"] == "ready" and r["actions"] == ["restart"]
    assert "speech-to-text" in r["shared_role"]          # the sidecar's shared role is explained
    monkeypatch.setattr(voice_ops, "_get_json", lambda url, timeout=1.5: {"ok": True,
                                                                           "kokoro": False})
    r = voice_ops.readiness("kokoro", _config(tmp_path))
    assert r["state"] == "failed" and r["actions"] == ["restart", "repair"]


def test_a_port_held_by_someone_else_offers_no_kill(tmp_path, service_state):
    _kokoro_installed(tmp_path)
    service_state["sidecar"] = {"state": "collision", "reason": "port 8178 listened by pid(s) 9"}
    r = voice_ops.readiness("kokoro", _config(tmp_path))
    assert r["state"] == "failed" and r["actions"] == []
    assert any("never kill" in d for d in r["detail"])


def test_legacy_chatterbox_is_reported_and_validatable_never_used(tmp_path, service_state,
                                                                  monkeypatch):
    legacy = tmp_path / "home" / ".venvs" / "chatterbox-tts"
    _venv(legacy)
    monkeypatch.setattr(voice_ops, "LEGACY_CHATTERBOX_VENV", legacy)
    r = voice_ops.readiness("chatterbox", _config(tmp_path))
    assert r["legacy"]["present"] and not r["legacy"]["in_use"]
    assert r["actions"] == ["install", "validate-legacy"]
    assert r["runtime"]["venv"] != str(legacy)


def test_installing_over_the_legacy_env_is_refused(tmp_path, service_state, monkeypatch):
    """CHATTERBOX_VENV pointed at the legacy env + install would promote a new env OVER it
    (EnvPromotion replaces the active path) — the door refuses instead of deleting it."""
    legacy = tmp_path / "home" / ".venvs" / "chatterbox-tts"
    _venv(legacy)
    monkeypatch.setattr(voice_ops, "LEGACY_CHATTERBOX_VENV", legacy)
    config = _config(tmp_path, CHATTERBOX_VENV=str(legacy))
    assert voice_ops.legacy_chatterbox(config)["in_use"]
    for action in ("install", "repair"):
        with pytest.raises(RuntimeError, match="REPLACE it"):
            voice_ops.request("chatterbox", action, config)


def test_the_allowlist_is_the_whole_surface(tmp_path, service_state):
    config = _config(tmp_path)
    for engine, action in (("espeak", "start"), ("kokoro", "rm"), ("kokoro", "stop"),
                           ("kokoro", "../../bin/sh"), ("kokoro", "validate-legacy")):
        with pytest.raises((ValueError, RuntimeError)):
            voice_ops.request(engine, action, config)


def test_steps_target_exactly_one_service_and_never_the_suite():
    for engine, spec in voice_ops.ENGINES.items():
        for action in ("install", "repair", "start", "restart"):
            for was_running in (False, True):
                steps = voice_ops._operation_steps(engine, action, was_running=was_running,
                                                   start_after=False)
                for step in steps:
                    assert step[0] == "suitectl"
                    if step[1] in ("start", "stop", "restart"):
                        assert step[2:] == [spec["service"]], step
                    else:
                        assert step[1:] == ["install", "--tier", spec["tier"]], step
    # a running service is stopped for its install and brought back after
    assert voice_ops._operation_steps("kokoro", "repair", was_running=True,
                                      start_after=False) == [
        ["suitectl", "stop", "sidecar"], ["suitectl", "install", "--tier", "voice"],
        ["suitectl", "start", "sidecar"]]
    assert voice_ops._operation_steps("chatterbox", "install", was_running=False,
                                      start_after=False) == [
        ["suitectl", "install", "--tier", "gpu-tts"]]


def test_start_refuses_a_missing_install(tmp_path, service_state):
    with pytest.raises(RuntimeError, match="Install"):
        voice_ops.request("kokoro", "start", _config(tmp_path))


class _Popen:
    calls: list = []

    def __init__(self, argv, **kw):
        _Popen.calls.append((argv, kw))
        self.pid = os.getpid()      # alive


def test_a_job_is_tracked_and_a_repeat_joins_it_instead_of_stacking(tmp_path, service_state,
                                                                      monkeypatch):
    _kokoro_installed(tmp_path)
    _Popen.calls = []
    import types
    monkeypatch.setattr(voice_ops, "subprocess", types.SimpleNamespace(
        Popen=_Popen, DEVNULL=voice_ops.subprocess.DEVNULL, STDOUT=voice_ops.subprocess.STDOUT))
    config = _config(tmp_path)
    job, created = voice_ops.request("kokoro", "start", config)
    assert created and job["state"] == "queued" and job["steps"] == ["suitectl start sidecar"]
    argv, kw = _Popen.calls[0]
    assert argv[1:] == ["-m", "suite_control.voice_ops", "run", job["id"]]
    assert kw["start_new_session"] is True and kw["cwd"] == str(tmp_path)
    again, created2 = voice_ops.request("kokoro", "start", config)
    assert not created2 and again["id"] == job["id"] and len(_Popen.calls) == 1
    with pytest.raises(RuntimeError, match="another sound operation"):
        voice_ops.request("chatterbox", "install", config)
    # the readiness view shows the running job
    r = voice_ops.readiness("kokoro", config, job=voice_ops.latest_job(tmp_path))
    assert r["state"] == "starting" and r["actions"] == []


def test_a_runner_that_never_starts_or_dies_is_reported_failed(tmp_path, monkeypatch):
    jdir = voice_ops.job_dir(tmp_path)
    jdir.mkdir(parents=True)
    old = {"id": "20260101-000000-aaaa", "engine": "kokoro", "action": "install",
           "state": "queued", "pid": None, "created_at": time.time() - 999,
           "steps": [], "log_path": str(jdir / "x.log")}
    voice_ops._write_job(tmp_path, old)
    assert voice_ops.read_job(tmp_path, old["id"])["state"] == "failed"
    dead = dict(old, id="20260101-000001-bbbb", state="running", pid=2 ** 22 + 12345)
    voice_ops._write_job(tmp_path, dead)
    j = voice_ops.read_job(tmp_path, dead["id"])
    assert j["state"] == "failed" and "died" in j["error"]
    assert voice_ops.active_job(tmp_path) is None


def test_bad_job_ids_never_become_paths(tmp_path):
    for bad in ("../x", "a/b", "", "x" * 80, "a b"):
        with pytest.raises(ValueError):
            voice_ops._job_path(tmp_path, bad)


def test_the_runner_records_each_step_and_stops_at_the_first_failure(tmp_path, monkeypatch):
    jdir = voice_ops.job_dir(tmp_path)
    jdir.mkdir(parents=True)
    job = {"id": "20260101-000002-cccc", "engine": "kokoro", "action": "repair",
           "steps": ["suitectl stop sidecar", "suitectl install --tier voice",
                     "suitectl start sidecar"], "step": 0, "state": "queued",
           "created_at": time.time(), "exit_codes": [], "log_path": str(jdir / "c.log"),
           "pid": None}
    voice_ops._write_job(tmp_path, job)
    ran = []

    class Done:
        def __init__(self, code): self.returncode = code

    def fake_run(argv, **kw):
        ran.append(argv[1:])
        return Done(1 if "install" in argv else 0)
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(run=fake_run))
    monkeypatch.setattr(voice_ops, "load_config", lambda root: _config(tmp_path))
    assert voice_ops._run_job(tmp_path, job["id"]) == 1
    assert ran == [[str(tmp_path / "suitectl.py"), "stop", "sidecar"],
                   [str(tmp_path / "suitectl.py"), "install", "--tier", "voice"]]
    done = voice_ops.read_job(tmp_path, job["id"])
    assert done["state"] == "failed" and done["exit_codes"] == [0, 1] and done["step"] == 2
    assert "step 2" in done["error"]
    assert "=== step 2/3" in done["log_tail"]


def test_cancel_signals_the_runner_group_and_records_recovery(tmp_path, monkeypatch):
    jdir = voice_ops.job_dir(tmp_path)
    jdir.mkdir(parents=True)
    job = {"id": "20260101-000003-dddd", "engine": "chatterbox", "action": "install",
           "steps": ["suitectl install --tier gpu-tts"], "step": 1, "state": "running",
           "created_at": time.time(), "exit_codes": [], "log_path": str(jdir / "d.log"),
           "pid": os.getpid()}
    voice_ops._write_job(tmp_path, job)
    killed = []
    monkeypatch.setattr(voice_ops.os, "killpg", lambda pid, sig: killed.append((pid, sig)))
    out = voice_ops.cancel(tmp_path, job["id"])
    assert killed == [(os.getpid(), voice_ops.signal.SIGTERM)]
    # the RUNNER records the outcome after its recovery; until then the job says so
    assert out["state"] == "cancelling"
    again = voice_ops.cancel(tmp_path, job["id"])          # idempotent, no second signal
    assert again["state"] == "cancelling" and len(killed) == 1


def test_readiness_never_writes(tmp_path, service_state):
    _kokoro_installed(tmp_path)
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    for e in voice_ops.ENGINES:
        voice_ops.readiness(e, _config(tmp_path))
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before


def test_the_observatory_route_module_holds_no_mutation(monkeypatch):
    """api/ is scanned read-only at import: the route file must only delegate."""
    src = (Path(__file__).resolve().parents[1] / "agent_observatory" / "api"
           / "voice_service.py").read_text(encoding="utf-8")
    for forbidden in ("subprocess", "Popen", "os.kill", "write_text", "open("):
        assert forbidden not in src, forbidden


def test_the_sidecar_dials_the_configured_chatterbox_port(tmp_path):
    """A non-default chatterbox_port used to leave the sidecar dialling :8095."""
    (tmp_path / "suite.local.toml").write_text("[ports]\nchatterbox=18295\n", encoding="utf-8")
    env = _config(tmp_path).service_environment()
    assert env["CHATTERBOX_URL"] == "http://127.0.0.1:18295"
    pinned = _config(tmp_path, CHATTERBOX_URL="http://10.0.0.5:9000").service_environment()
    assert pinned["CHATTERBOX_URL"] == "http://10.0.0.5:9000"


def test_the_installer_itself_refuses_to_replace_the_legacy_env(tmp_path, monkeypatch):
    """suitectl install --tier gpu-tts with CHATTERBOX_VENV=<legacy> would promote a new env
    over the operator's old one — refused before anything is staged, CLI or door."""
    from suite_control import install as install_mod
    legacy = tmp_path / "home" / ".venvs" / "chatterbox-tts"
    _venv(legacy)
    monkeypatch.setattr("suite_control.services.LEGACY_CHATTERBOX_VENV", legacy)
    config = _config(tmp_path, CHATTERBOX_VENV=str(legacy))

    class M:
        specs = {}
    inst = install_mod.Installer(config, manager=M(), output=lambda *_: None)
    comp = install_mod.component_table(config)["gpu-tts"]
    out = inst.install_tier([comp], offline=True, now="t")
    assert out[0].action == "refused" and "legacy Chatterbox environment" in out[0].detail
    assert venv_python(legacy).is_file()


def test_chatterbox_start_check_imports_under_the_launch_env(tmp_path, monkeypatch):
    """`import chatterbox` writes a diffusers marker into HF_HUB_CACHE: the pre-start import
    check must use the same forced repo cache as the service, not an inherited one."""
    from suite_control import services
    _venv(tmp_path / "agent_observatory" / "head_animator" / "tts" / ".venv")
    config = _config(tmp_path, HF_HOME="/elsewhere/hf", HF_HUB_CACHE="/elsewhere/hf/hub")
    seen = {}

    class Done:
        returncode = 0

    def fake_run(argv, **kw):
        seen.update(kw.get("env") or {})
        return Done()
    monkeypatch.setattr(services.subprocess, "run", fake_run)
    services.service_specs(config)["chatterbox"].verify()
    assert seen["HF_HUB_CACHE"] == str(config.hf_cache / "hub")
    assert seen["HF_HUB_OFFLINE"] == "1"


def test_a_start_step_that_exits_0_over_a_dead_service_fails_the_job(tmp_path, monkeypatch):
    """suitectl only WARNs (exit 0) when an optional service dies during startup — the job
    must check the service really answers before it says "succeeded"."""
    import types
    jdir = voice_ops.job_dir(tmp_path)
    jdir.mkdir(parents=True)
    job = {"id": "20260101-000004-eeee", "engine": "chatterbox", "action": "start",
           "steps": ["suitectl start chatterbox"], "step": 0, "state": "queued",
           "created_at": time.time(), "exit_codes": [], "log_path": str(jdir / "e.log"),
           "pid": None}
    voice_ops._write_job(tmp_path, job)

    class Done:
        returncode = 0
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(run=lambda argv, **kw: Done()))
    monkeypatch.setattr(voice_ops, "load_config", lambda root: _config(tmp_path))
    monkeypatch.setattr(voice_ops, "_service_not_up",
                        lambda config, svc: f"{svc} is not running after the step — "
                                            "DeviceLoadError: CUDA out of memory")
    assert voice_ops._run_job(tmp_path, job["id"]) == 1
    done = voice_ops.read_job(tmp_path, job["id"])
    assert done["state"] == "failed" and "CUDA out of memory" in done["error"]


# ----------------------------------------------------------- AU rework #1 regressions
import threading
import types


def _fake_proc_module(run=None, popen=None):
    """``run`` fakes one step: the runner now spawns each step (Popen, under the jobs lock)
    and waits for it, so a fake step runs at spawn and its code comes back from wait()."""
    if run is not None and popen is None:
        def popen(argv, **kw):
            done = run(argv, **kw)
            code = getattr(done, "returncode", 0)
            return types.SimpleNamespace(pid=os.getpid(), wait=lambda: code)
    return types.SimpleNamespace(run=run, Popen=popen, DEVNULL=voice_ops.subprocess.DEVNULL,
                                 STDOUT=voice_ops.subprocess.STDOUT)


def test_simultaneous_requests_create_exactly_one_job(tmp_path, service_state, monkeypatch):
    """AU P1: two callers entering readiness before either wrote a job both spawned a runner."""
    _kokoro_installed(tmp_path)
    spawned = []
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(
        popen=lambda argv, **kw: spawned.append(argv) or types.SimpleNamespace(pid=os.getpid())))
    real = voice_ops.readiness
    gate = threading.Barrier(2, timeout=5)

    def slow_readiness(*a, **k):
        try:
            gate.wait()                 # both callers are inside readiness together (if allowed)
        except threading.BrokenBarrierError:
            pass
        time.sleep(0.2)
        return real(*a, **k)
    monkeypatch.setattr(voice_ops, "readiness", slow_readiness)
    config = _config(tmp_path)
    out = []

    def call():
        out.append(voice_ops.request("kokoro", "start", config))
    threads = [threading.Thread(target=call) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert sorted(c for _, c in out) == [False, True]
    assert len({j["id"] for j, _ in out}) == 1 and len(spawned) == 1


def _queued(tmp_path, steps, recovery=(), action="repair", was_running=True, engine="kokoro"):
    jdir = voice_ops.job_dir(tmp_path)
    jdir.mkdir(parents=True, exist_ok=True)
    job = {"id": "20260101-000009-" + uuid_hex(), "engine": engine, "action": action,
           "service": voice_ops.ENGINES[engine]["service"], "steps": list(steps),
           "recovery_steps": list(recovery), "was_running": was_running, "step": 0,
           "state": "queued", "created_at": time.time(), "exit_codes": [],
           "log_path": str(jdir / "q.log"), "pid": None}
    voice_ops._write_job(tmp_path, job)
    return job


def uuid_hex():
    import uuid
    return uuid.uuid4().hex[:8]


def test_a_job_cancelled_while_queued_never_runs(tmp_path, monkeypatch):
    """AU P1: cancel() saw pid=None, wrote cancelled, then the late runner installed anyway."""
    job = _queued(tmp_path, ["suitectl install --tier voice"])
    ran = []
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(
        run=lambda argv, **kw: ran.append(argv) or _Done(0)))
    monkeypatch.setattr(voice_ops, "load_config", lambda root: _config(tmp_path))
    out = voice_ops.cancel(tmp_path, job["id"])
    assert out["state"] == "cancelled" and "nothing was changed" in out["error"]
    assert voice_ops._run_job(tmp_path, job["id"]) == 2
    assert ran == [] and voice_ops.read_job(tmp_path, job["id"])["state"] == "cancelled"


class _Done:
    def __init__(self, code):
        self.returncode = code


def test_a_failed_repair_restores_the_service_that_was_running(tmp_path, monkeypatch):
    """AU P1: stop -> install(rc=1) broke out and left the sidecar (and STT) down."""
    steps = voice_ops._operation_steps("kokoro", "repair", was_running=True, start_after=False)
    rec = voice_ops._recovery_steps("kokoro", "repair", was_running=True)
    job = _queued(tmp_path, [" ".join(x) for x in steps], [" ".join(x) for x in rec])
    ran = []

    def run(argv, **kw):
        ran.append(argv[2:])
        return _Done(1 if argv[2:4] == ["install", "--tier"] else 0)
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(run=run))
    monkeypatch.setattr(voice_ops, "load_config", lambda root: _config(tmp_path))
    monkeypatch.setattr(voice_ops, "_service_not_up", lambda config, svc: "")
    assert voice_ops._run_job(tmp_path, job["id"]) != 0
    assert ran == [["stop", "sidecar"], ["install", "--tier", "voice"],
                   ["repair", "--tier", "voice", "--no-rebuild"], ["start", "sidecar"]]
    done = voice_ops.read_job(tmp_path, job["id"])
    assert done["state"] == "failed" and "running again" in done["error"]
    assert [r["exit"] for r in done["recovery"]] == [0, 0]


def test_a_failed_recovery_is_reported_not_hidden(tmp_path, monkeypatch):
    rec = voice_ops._recovery_steps("kokoro", "repair", was_running=True)
    job = _queued(tmp_path, ["suitectl install --tier voice"], [" ".join(x) for x in rec])
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(run=lambda argv, **kw: _Done(1)))
    monkeypatch.setattr(voice_ops, "load_config", lambda root: _config(tmp_path))
    voice_ops._run_job(tmp_path, job["id"])
    assert "RECOVERY FAILED" in voice_ops.read_job(tmp_path, job["id"])["error"]


def test_cancel_mid_install_recovers_and_restores(tmp_path, monkeypatch):
    """SIGTERM reaches the runner and its step: the runner stops the plan, runs the
    installer's transaction recovery and restarts the previously running service."""
    steps = voice_ops._operation_steps("chatterbox", "repair", was_running=True, start_after=False)
    rec = voice_ops._recovery_steps("chatterbox", "repair", was_running=True)
    job = _queued(tmp_path, [" ".join(x) for x in steps], [" ".join(x) for x in rec],
                  engine="chatterbox")
    handlers = {}
    monkeypatch.setattr(voice_ops.signal, "signal",
                        lambda sig, h: handlers.__setitem__(sig, h))
    ran = []

    def run(argv, **kw):
        ran.append(argv[2:])
        if argv[2:4] == ["install", "--tier"]:
            handlers[voice_ops.signal.SIGTERM](voice_ops.signal.SIGTERM, None)  # cancel arrives
            return _Done(-15)
        return _Done(0)
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(run=run))
    monkeypatch.setattr(voice_ops, "load_config", lambda root: _config(tmp_path))
    monkeypatch.setattr(voice_ops, "_service_not_up", lambda config, svc: "")
    voice_ops._run_job(tmp_path, job["id"])
    assert ran == [["stop", "chatterbox"], ["install", "--tier", "gpu-tts"],
                   ["repair", "--tier", "gpu-tts", "--no-rebuild"], ["start", "chatterbox"]]
    done = voice_ops.read_job(tmp_path, job["id"])
    assert done["state"] == "cancelled" and "running again" in done["error"]
    assert handlers[voice_ops.signal.SIGTERM] is voice_ops.signal.SIG_IGN  # recovery shielded


def test_start_and_validate_have_no_recovery_plan():
    assert voice_ops._recovery_steps("kokoro", "start", was_running=True) == []
    assert voice_ops._recovery_steps("chatterbox", "validate-legacy", was_running=False) == []
    assert voice_ops._recovery_steps("chatterbox", "install", was_running=False) == [
        ["suitectl", "repair", "--tier", "gpu-tts", "--no-rebuild"]]


def _cb_installed(root: Path) -> dict:
    """A gpu-tts install record with two real-looking HF snapshots (blobs + links)."""
    from suite_control.assets import _snapshot_fingerprint
    _venv(root / "agent_observatory" / "head_animator" / "tts" / ".venv")
    recs = {}
    for model, repo in (("original", "chatterbox"), ("turbo", "chatterbox-turbo")):
        repo_dir = root / "hf" / "hub" / f"models--ResembleAI--{repo}"
        snap = repo_dir / "snapshots" / "abc123"
        (repo_dir / "blobs").mkdir(parents=True)
        snap.mkdir(parents=True)
        blob = repo_dir / "blobs" / ("0" * 64)
        blob.write_bytes(b"w" * 100)
        (snap / "t3_cfg.safetensors").symlink_to(blob)
        (snap / "conds.pt").write_bytes(b"c" * 10)
        recs[f"chatterbox:{model}"] = {"path": str(snap), "fingerprint": _snapshot_fingerprint(snap)}
    _manifest(root, {"gpu-tts": {"tier": "gpu-tts", "last_smoke": {"ok": True}}}, recs)
    return recs


def test_chatterbox_snapshots_must_really_hold_weights(tmp_path, service_state):
    """AU P2: empty recorded snapshot dirs were 'assets ok' and offered Start."""
    recs = _cb_installed(tmp_path)
    assert voice_ops.readiness("chatterbox", _config(tmp_path))["state"] == "stopped"
    snap = Path(recs["chatterbox:turbo"]["path"])
    for f in snap.iterdir():
        f.unlink()                                          # emptied
    r = voice_ops.readiness("chatterbox", _config(tmp_path))
    assert r["state"] == "assets-missing" and r["actions"] == ["repair"]
    assert "no model weight file" in " ".join(r["detail"])


def test_truncated_or_dangling_snapshot_files_are_caught(tmp_path, service_state):
    recs = _cb_installed(tmp_path)
    snap = Path(recs["chatterbox:original"]["path"])
    (snap / "conds.pt").write_bytes(b"c")                  # truncated
    r = voice_ops.readiness("chatterbox", _config(tmp_path))
    assert r["state"] == "assets-corrupt" and "fingerprint" in " ".join(r["detail"])
    (snap / "conds.pt").write_bytes(b"c" * 10)
    (snap / "t3_cfg.safetensors").resolve().unlink()       # blob gone -> dangling link
    r = voice_ops.readiness("chatterbox", _config(tmp_path))
    assert r["state"] == "assets-missing" and "dangling" in " ".join(r["detail"])


def test_stt_readiness_reports_the_real_engine_and_the_fallback(tmp_path, service_state, monkeypatch):
    """AU P2 (A0.2): the STT controls showed a preference, never what can actually run."""
    service_state["vtt"] = {"state": "running", "healthy": True}
    service_state["sidecar"] = {"state": "running", "healthy": True}
    model = tmp_path / "parakeet"
    (model).mkdir()
    (model / "encoder.int8.onnx").write_bytes(b"x")
    _manifest(tmp_path, {}, {"parakeet:tdt-0.6b-v3-int8": {"path": str(model)}})
    r = voice_ops.stt_readiness(_config(tmp_path), requested="nemotron")
    assert r["engines"]["parakeet"]["available"] and not r["engines"]["nemotron"]["available"]
    # measured: VTT answers an uninstalled, explicitly requested Nemotron with ok:false — it does
    # NOT fall back, so the honest report is "recordings will fail", not "Parakeet instead"
    assert r["effective"] == "" and "will FAIL" in r["note"] and "Parakeet" in r["note"]
    assert ".venv_nemo" in r["engines"]["nemotron"]["detail"]
    # Nemotron VERIFIED (the serving interpreter has torch + NeMo + CUDA, the checkpoint is a
    # NeMo archive) -> it is what the next recording gets
    _venv(tmp_path / "video_transformation_to_text" / ".venv_nemo")
    ck = tmp_path / "nemo-model"
    ck.mkdir()
    (ck / "nemotron.nemo").write_bytes(b"n")
    monkeypatch.setattr(voice_ops, "_nemotron_runtime",
                        lambda py, ckpt, *a: {"status": "ok", "why": "", "probe": {}})
    r = voice_ops.stt_readiness(_config(tmp_path, VTT_NEMOTRON_DIR=str(ck)), requested="nemotron")
    assert r["effective"] == "nemotron" and r["note"] == ""
    assert r["serving_python"].endswith(str(Path(".venv_nemo") / "bin" / "python")) \
        or ".venv_nemo" in r["serving_python"]
    # service down -> nothing is "available", said plainly
    service_state["vtt"] = {"state": "stopped"}
    r = voice_ops.stt_readiness(_config(tmp_path), requested="")
    assert r["effective"] == "" and "VTT stopped" in r["note"]


# ----------------------------------------------------------- AU rework #2 regressions
import subprocess
import sys
import tarfile

REPO = Path(__file__).resolve().parents[1]
# a scratch suitectl.py: logs its argv, and an install waits (so a Cancel can land during it).
# It never touches a service.
_SCRATCH_SUITECTL = (
    "import sys, time\nfrom pathlib import Path\n"
    "p = Path(__file__).parent\n"
    "with (p / 'commands').open('a') as f:\n    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
    "if sys.argv[1] == 'install':\n    time.sleep(30)\n")
# the real runner, in its own session like request() starts it; HOOK marks the moment just
# before the locked check-and-spawn, and waits there until the test says go
_RUNNER = """import sys, time
from pathlib import Path
from suite_control import voice_ops
root, job_id, hook = Path(sys.argv[1]), sys.argv[2], sys.argv[3] == "1"
real = voice_ops._dispatch_step
def dispatch(*a, **k):
    if hook and not (root / "go").exists():
        (root / "at-dispatch").touch()
        while not (root / "go").exists():
            time.sleep(0.01)
    return real(*a, **k)
voice_ops._dispatch_step = dispatch
sys.exit(voice_ops._run_job(root, job_id))
"""


def _scratch_runner(tmp_path, job_id, hook):
    (tmp_path / "suitectl.py").write_text(_SCRATCH_SUITECTL)
    return subprocess.Popen([sys.executable, "-c", _RUNNER, str(tmp_path), job_id,
                             "1" if hook else "0"],
                            env=dict(os.environ, PYTHONPATH=str(REPO)), start_new_session=True)


def _wait_for(pred, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _commands(tmp_path):
    p = tmp_path / "commands"
    return p.read_text().splitlines() if p.exists() else []


def test_a_cancel_just_before_dispatch_launches_nothing_real_process(tmp_path):
    """AU rework #2 P1: Cancel landed between the runner's flag check and the child's spawn;
    the runner then launched the install anyway. Real runner, real SIGTERM, scratch suitectl."""
    job = _queued(tmp_path, ["suitectl install --tier voice"],
                  ["suitectl repair --tier voice --no-rebuild"], action="install",
                  was_running=False)
    proc = _scratch_runner(tmp_path, job["id"], hook=True)
    try:
        assert _wait_for(lambda: (tmp_path / "at-dispatch").exists())
        assert _commands(tmp_path) == []                       # no child exists yet
        out = voice_ops.cancel(tmp_path, job["id"])
        assert out["state"] == "cancelling"
        (tmp_path / "go").touch()
        proc.wait(timeout=15)
    finally:
        proc.kill()
    done = voice_ops.read_job(tmp_path, job["id"])
    assert _commands(tmp_path) == []                           # no install, nothing to recover
    assert done["state"] == "cancelled" and "nothing was changed" in done["error"]
    assert done["recovery"] is None


def test_a_cancel_during_the_step_stops_it_and_recovers_real_process(tmp_path):
    job = _queued(tmp_path, ["suitectl install --tier voice"],
                  ["suitectl repair --tier voice --no-rebuild"], action="install",
                  was_running=False)
    proc = _scratch_runner(tmp_path, job["id"], hook=False)
    try:
        assert _wait_for(lambda: _commands(tmp_path) == ["install --tier voice"])
        t0 = time.monotonic()
        voice_ops.cancel(tmp_path, job["id"])
        proc.wait(timeout=15)
        assert time.monotonic() - t0 < 10                      # the 30 s install was stopped
    finally:
        proc.kill()
    done = voice_ops.read_job(tmp_path, job["id"])
    assert _commands(tmp_path) == ["install --tier voice", "repair --tier voice --no-rebuild"]
    assert done["state"] == "cancelled" and done["recovery"][0]["exit"] == 0


def test_an_expired_reservation_never_runs_after_its_replacement(tmp_path, service_state,
                                                                monkeypatch):
    """AU rework #2 P1: read_job SHOWED a 30 s old queued job failed, a replacement was
    reserved, then the old runner arrived late and ran its raw queued record."""
    _kokoro_installed(tmp_path)
    old = _queued(tmp_path, ["suitectl start sidecar"], action="start", was_running=False)
    voice_ops._write_job(tmp_path, dict(old, created_at=time.time() - 30))
    assert voice_ops.read_job(tmp_path, old["id"])["state"] == "failed"
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(
        popen=lambda argv, **kw: types.SimpleNamespace(pid=os.getpid())))
    new, created = voice_ops.request("kokoro", "start", _config(tmp_path))
    assert created
    # the expiry was PERSISTED by the writer, not just shown
    assert voice_ops._load_job(tmp_path, old["id"])["state"] == "failed"
    ran = []
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(
        run=lambda argv, **kw: ran.append(argv[2:]) or _Done(0)))
    monkeypatch.setattr(voice_ops, "load_config", lambda root: _config(tmp_path))
    monkeypatch.setattr(voice_ops, "_service_not_up", lambda config, svc: "")
    assert voice_ops._run_job(tmp_path, old["id"]) == 2 and ran == []
    assert voice_ops.read_job(tmp_path, old["id"])["state"] == "failed"
    assert voice_ops._run_job(tmp_path, new["id"]) == 0 and ran == [["start", "sidecar"]]


def test_a_late_runner_expires_its_own_reservation_and_a_superseded_one_refuses(tmp_path,
                                                                              monkeypatch):
    ran = []
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(
        run=lambda argv, **kw: ran.append(argv[2:]) or _Done(0)))
    monkeypatch.setattr(voice_ops, "load_config", lambda root: _config(tmp_path))
    late = _queued(tmp_path, ["suitectl start sidecar"], action="start")
    voice_ops._write_job(tmp_path, dict(late, created_at=time.time() - 30))
    assert voice_ops._run_job(tmp_path, late["id"]) == 2
    assert voice_ops._load_job(tmp_path, late["id"])["error"] == "the job runner never started"
    live = _queued(tmp_path, ["suitectl install --tier voice"], action="install")
    voice_ops._write_job(tmp_path, dict(live, state="running", pid=os.getpid()))
    other = _queued(tmp_path, ["suitectl start sidecar"], action="start")
    assert voice_ops._run_job(tmp_path, other["id"]) == 2 and ran == []
    assert "superseded" in voice_ops._load_job(tmp_path, other["id"])["error"]


def test_cancelling_and_recovery_stay_visible_until_the_job_ends(tmp_path, service_state):
    """AU rework #2 P2: a live cancelling repair over a stopped target read 'stopped' and
    offered Start/Repair, which the door then refused."""
    _kokoro_installed(tmp_path)
    config = _config(tmp_path)
    base = {"id": "live-cancel", "engine": "kokoro", "action": "repair", "pid": os.getpid(),
            "steps": ["suitectl stop sidecar", "suitectl install --tier voice",
                      "suitectl start sidecar"], "step": 2,
            "recovery_steps": ["suitectl repair --tier voice --no-rebuild",
                               "suitectl start sidecar"]}
    r = voice_ops.readiness("kokoro", config, job=dict(base, state="cancelling"))
    assert r["state"] == "cancelling" and r["actions"] == []
    assert "cancel requested" in " ".join(r["detail"])
    r = voice_ops.readiness("kokoro", config,
                            job=dict(base, state="cancelling", phase="recovery", recovery_step=2))
    assert r["state"] == "recovering" and r["actions"] == []
    assert "was cancelled" in " ".join(r["detail"])
    r = voice_ops.readiness("kokoro", config,
                            job=dict(base, state="running", phase="recovery", recovery_step=1))
    assert r["state"] == "recovering" and "failed" in " ".join(r["detail"])
    r = voice_ops.readiness("kokoro", config, job=dict(base, state="running"))
    assert r["state"] == "repairing" and r["actions"] == ["cancel"]


def test_the_runner_publishes_its_recovery_phase(tmp_path, monkeypatch):
    rec = voice_ops._recovery_steps("kokoro", "repair", was_running=True)
    job = _queued(tmp_path, ["suitectl install --tier voice"], [" ".join(x) for x in rec])
    seen = []

    def run(argv, **kw):
        cur = voice_ops._load_job(tmp_path, job["id"])
        seen.append((argv[2], cur.get("phase"), cur.get("recovery_step")))
        return _Done(1 if argv[2] == "install" else 0)
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(run=run))
    monkeypatch.setattr(voice_ops, "load_config", lambda root: _config(tmp_path))
    monkeypatch.setattr(voice_ops, "_service_not_up", lambda config, svc: "")
    voice_ops._run_job(tmp_path, job["id"])
    assert seen == [("install", None, None), ("repair", "recovery", 1), ("start", "recovery", 2)]


def _nemo_archive(path: Path, with_config=True):
    src = path.parent / "member"
    src.write_text("x")
    with tarfile.open(path, "w") as tar:
        tar.add(src, arcname="./model_weights.ckpt")
        if with_config:
            tar.add(src, arcname="./model_config.yaml")


def test_a_nemo_checkpoint_must_be_a_nemo_archive(tmp_path):
    good, noconf, junk = tmp_path / "a.nemo", tmp_path / "b.nemo", tmp_path / "c.nemo"
    _nemo_archive(good)
    _nemo_archive(noconf, with_config=False)
    junk.write_bytes(b"not-a-nemo-model")
    assert voice_ops._check_nemo_archive(good) == ""
    assert "model_config.yaml" in voice_ops._check_nemo_archive(noconf)
    assert "not a NeMo archive" in voice_ops._check_nemo_archive(junk)


def test_nemotron_is_reported_only_when_the_serving_interpreter_can_run_it(tmp_path,
                                                                          service_state):
    """AU rework #2 P2: any .venv_nemo/bin/python + any *.nemo + generic health read as
    available/effective. Now the interpreter VTT is served by is ASKED (this test's own
    interpreter has no NeMo), and the checkpoint must be an archive."""
    service_state["vtt"] = {"state": "running", "healthy": True}
    service_state["sidecar"] = {"state": "running", "healthy": True}
    py = venv_python(tmp_path / "video_transformation_to_text" / ".venv_nemo")
    py.parent.mkdir(parents=True)
    py.symlink_to(sys.executable)
    ck = tmp_path / "nemo-model"
    ck.mkdir()
    _nemo_archive(ck / "nemotron.nemo")
    voice_ops._nemo_probe_cache.clear()
    config = _config(tmp_path, VTT_NEMOTRON_DIR=str(ck))
    r = voice_ops.stt_readiness(config, requested="nemotron")
    assert r["engines"]["nemotron"]["status"] == "checking" and r["effective"] == ""
    assert "checking" in r["note"]
    assert _wait_for(lambda: voice_ops.stt_readiness(config, requested="nemotron")
                     ["engines"]["nemotron"]["status"] != "checking", timeout=60)
    r = voice_ops.stt_readiness(config, requested="nemotron")
    has_nemo = subprocess.run([sys.executable, "-c", "import importlib.util,sys;"
                               "sys.exit(importlib.util.find_spec('nemo') is None)"]).returncode == 0
    if not has_nemo:
        n = r["engines"]["nemotron"]
        assert n["status"] == "failed" and not n["available"] and not n["installed"]
        assert "NeMo" in n["detail"] and r["effective"] == "" and "will FAIL" in r["note"]
        assert r["serving_python"] == str(py)
    # a junk checkpoint fails on its own, whatever the interpreter has
    (ck / "nemotron.nemo").write_bytes(b"not-a-nemo-model")
    voice_ops._nemo_probe_cache.clear()
    voice_ops.stt_readiness(config, requested="nemotron")
    assert _wait_for(lambda: voice_ops.stt_readiness(config, requested="nemotron")
                     ["engines"]["nemotron"]["status"] == "failed", timeout=60)
    assert "not a NeMo archive" in voice_ops.stt_readiness(
        config, requested="nemotron")["engines"]["nemotron"]["detail"]


# ----------------------------------------------------------- AU rework #3 regressions
def _nemo_scratch(tmp_path):
    py = venv_python(tmp_path / "video_transformation_to_text" / ".venv_nemo")
    py.parent.mkdir(parents=True)
    py.symlink_to(sys.executable)
    ck = tmp_path / "nemo-model"
    ck.mkdir()
    _nemo_archive(ck / "nemotron.nemo")
    return py, ck


def test_the_vtt_service_is_spawned_with_vtt_launch_env(tmp_path, monkeypatch):
    """One source of truth: what SuiteManager.start hands VTT is vtt_launch_env — the same
    function the readiness probe runs under."""
    import dataclasses
    from suite_control import manager as manager_mod
    from suite_control.services import vtt_launch_env
    _nemo_scratch(tmp_path)
    config = _config(tmp_path, CUDA_VISIBLE_DEVICES="")
    seen = {}

    class Backend:
        def popen(self, argv, **kw):
            seen["env"] = kw["env"]
            raise OSError("test: not really spawning")
    m = manager_mod.SuiteManager(config, output=lambda *_: None)
    m.backend = Backend()
    m.specs["vtt"] = dataclasses.replace(m.specs["vtt"], verify=None)
    monkeypatch.setattr(manager_mod.SuiteManager, "state",
                        lambda self, spec: {"healthy": False, "state": "stopped"})
    m.start(["vtt"])
    assert seen["env"] == vtt_launch_env(config)
    assert seen["env"]["CUDA_VISIBLE_DEVICES"] == ""
    assert seen["env"]["PYTHONPATH"] == str(tmp_path / "video_transformation_to_text")


def test_the_nemotron_probe_runs_under_the_services_cpu_only_environment(tmp_path,
                                                                        service_state):
    """AU rework #3: the probe rebuilt a reduced env and dropped CUDA_VISIBLE_DEVICES=, so it
    reported cuda=true while the same interpreter under VTT's real environment sees none."""
    service_state["vtt"] = {"state": "running", "healthy": True}
    service_state["sidecar"] = {"state": "running", "healthy": True}
    _py, ck = _nemo_scratch(tmp_path)
    voice_ops._nemo_probe_cache.clear()
    config = _config(tmp_path, VTT_NEMOTRON_DIR=str(ck), CUDA_VISIBLE_DEVICES="")
    voice_ops.stt_readiness(config, requested="nemotron")
    assert _wait_for(lambda: voice_ops.stt_readiness(config, requested="nemotron")
                     ["engines"]["nemotron"]["status"] != "checking", timeout=60)
    runtime = voice_ops.stt_readiness(config, requested="nemotron")["engines"]["nemotron"]["runtime"]
    if runtime.get("torch") and runtime.get("torch_error") is None:
        assert runtime["cuda"] is False                     # what VTT itself would see


def test_probe_verdicts_are_keyed_by_the_launch_environment(tmp_path, service_state, monkeypatch):
    service_state["vtt"] = {"state": "running", "healthy": True}
    service_state["sidecar"] = {"state": "running", "healthy": True}
    _py, ck = _nemo_scratch(tmp_path)
    voice_ops._nemo_probe_cache.clear()
    calls = []

    def probe(python, cwd, env):
        calls.append(env.get("CUDA_VISIBLE_DEVICES"))
        hidden = env.get("CUDA_VISIBLE_DEVICES") == ""
        return {"torch": True, "nemo": True, "cuda": not hidden}
    monkeypatch.setattr(voice_ops, "_probe_nemo_runtime", probe)
    gpu = _config(tmp_path, VTT_NEMOTRON_DIR=str(ck))
    cpu = _config(tmp_path, VTT_NEMOTRON_DIR=str(ck), CUDA_VISIBLE_DEVICES="")

    def settled(cfg):
        assert _wait_for(lambda: voice_ops.stt_readiness(cfg, requested="nemotron")
                         ["engines"]["nemotron"]["status"] != "checking", timeout=10)
        return voice_ops.stt_readiness(cfg, requested="nemotron")
    r_gpu = settled(gpu)
    assert r_gpu["engines"]["nemotron"]["status"] == "available"
    assert r_gpu["effective"] == "nemotron"
    r_cpu = settled(cpu)                                    # NOT the cached GPU verdict
    n = r_cpu["engines"]["nemotron"]
    assert n["status"] == "failed" and r_cpu["effective"] == ""
    assert "CPU-only" in n["detail"] and "CUDA_VISIBLE_DEVICES" in n["detail"]
    assert calls == [None, ""]


# ----------------------------------------------------------- Start, Stop and the selected engine
def _cb_ready(monkeypatch, service_state) -> None:
    service_state["chatterbox"] = {"state": "running", "healthy": True}
    monkeypatch.setattr(voice_ops, "_get_json",
                        lambda url, timeout=1.5: {"ok": True, "device": "cuda"})


def test_a_running_chatterbox_can_be_stopped_and_kokoro_never_can(tmp_path, service_state,
                                                                 monkeypatch):
    _cb_installed(tmp_path)
    config = _config(tmp_path)
    assert voice_ops.readiness("chatterbox", config)["actions"][:2] == ["start", "repair"]
    _cb_ready(monkeypatch, service_state)
    r = voice_ops.readiness("chatterbox", config)
    assert r["state"] == "ready" and r["actions"] == ["restart", "stop"] and r["device"] == "cuda"
    # the service answers but the engine is down: still stoppable
    monkeypatch.setattr(voice_ops, "_get_json", lambda url, timeout=1.5: {"ok": False})
    r = voice_ops.readiness("chatterbox", config)
    assert r["state"] == "failed" and r["actions"][:3] == ["restart", "repair", "stop"]
    # a load that never finishes, with no job running: Stop is the only way out
    service_state["chatterbox"] = {"state": "starting"}
    assert voice_ops.readiness("chatterbox", config)["actions"] == ["stop"]
    # Kokoro's service also runs speech-to-text, so it is never offered and never accepted
    _kokoro_installed(tmp_path)
    service_state["sidecar"] = {"state": "running", "healthy": True}
    monkeypatch.setattr(voice_ops, "_get_json", lambda url, timeout=1.5: {"ok": True, "kokoro": True})
    assert voice_ops.readiness("kokoro", _config(tmp_path))["actions"] == ["restart"]
    with pytest.raises(ValueError, match="speech-to-text"):
        voice_ops.request("kokoro", "stop", _config(tmp_path))


def test_stop_is_one_targeted_job_and_shows_while_it_runs(tmp_path, service_state, monkeypatch):
    _cb_installed(tmp_path)
    config = _config(tmp_path)
    _Popen.calls = []
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(popen=_Popen))
    with pytest.raises(RuntimeError, match="not running"):
        voice_ops.request("chatterbox", "stop", config)
    assert _Popen.calls == []
    _cb_ready(monkeypatch, service_state)
    job, created = voice_ops.request("chatterbox", "stop", config)
    assert created and job["steps"] == ["suitectl stop chatterbox"] and job["recovery_steps"] == []
    r = voice_ops.readiness("chatterbox", config, job=voice_ops.latest_job(tmp_path))
    assert r["state"] == "stopping" and r["actions"] == []
    with pytest.raises(RuntimeError, match="cannot be cancelled"):
        voice_ops.cancel(tmp_path, job["id"])


def test_installing_the_selected_engine_goes_on_to_start_it(tmp_path, service_state, monkeypatch):
    """Choosing an engine before it is installed never got to start it, so the install has to."""
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(popen=_Popen))

    def steps(root, action, selected):
        job, _ = voice_ops.request("chatterbox", action, _config(root), selected=selected)
        return job["steps"]

    install = "suitectl install --tier gpu-tts"
    start = "suitectl start chatterbox"
    assert steps(tmp_path / "a", "install", "chatterbox") == [install, start]
    assert steps(tmp_path / "b", "install", "kokoro") == [install]
    assert steps(tmp_path / "c", "install", "") == [install]
    # missing model files: the repair is what makes it runnable
    recs = _cb_installed(tmp_path / "d")
    for f in Path(recs["chatterbox:turbo"]["path"]).iterdir():
        f.unlink()
    assert steps(tmp_path / "d", "repair", "chatterbox") == [install, start]
    # installed and stopped on purpose: a repair must not bring it back and take the GPU again
    _cb_installed(tmp_path / "e")
    assert steps(tmp_path / "e", "repair", "chatterbox") == [install]


def test_the_install_stays_when_only_the_start_after_it_fails(tmp_path, monkeypatch):
    steps = ["suitectl install --tier gpu-tts", "suitectl start chatterbox"]
    rec = voice_ops._recovery_steps("chatterbox", "install", was_running=False)
    job = _queued(tmp_path, steps, [" ".join(x) for x in rec], action="install",
                  was_running=False, engine="chatterbox")
    ran = []

    def run(argv, **kw):
        ran.append(argv[2:])
        return _Done(0)
    monkeypatch.setattr(voice_ops, "subprocess", _fake_proc_module(run=run))
    monkeypatch.setattr(voice_ops, "load_config", lambda root: _config(tmp_path))
    monkeypatch.setattr(voice_ops, "_service_not_up",
                        lambda config, svc: f"{svc} is not running — Free the GPU")
    assert voice_ops._run_job(tmp_path, job["id"]) != 0
    assert ran == [["install", "--tier", "gpu-tts"], ["start", "chatterbox"]]      # no recovery
    done = voice_ops.read_job(tmp_path, job["id"])
    assert done["state"] == "failed" and done["recovery"] is None
    assert done["error"].startswith("installed, but it did not start")
    assert "Free the GPU" in done["error"] and "recovered" not in done["error"]


def test_a_failed_start_names_the_real_reason_not_uvicorns_closing_line(tmp_path, monkeypatch):
    """The Chatterbox log's last error line is always "Application startup failed"."""
    config = _config(tmp_path)
    from suite_control.manager import SuiteManager
    spec = SuiteManager(config, output=lambda *_: None).specs["chatterbox"]
    Path(spec.logfile).parent.mkdir(parents=True, exist_ok=True)
    oom = "CUDA out of memory. " + "Tried to allocate 20 MiB and so on. " * 18
    Path(spec.logfile).write_text(
        "torch.OutOfMemoryError: CUDA out of memory.\n"
        f"platform_support.DeviceLoadError: chatterbox model 'turbo' could not be loaded onto "
        f"cuda: {oom}The weights are installed. Free the GPU (another process may hold its "
        "memory).\n"
        "ERROR:    Application startup failed. Exiting.\n", encoding="utf-8")
    monkeypatch.setattr(SuiteManager, "state", lambda self, s: {"state": "stopped", "healthy": False})
    real_time = time.time
    ticks = iter(range(1000))
    monkeypatch.setattr(voice_ops.time, "time", lambda: real_time() + 10 * next(ticks))
    monkeypatch.setattr(voice_ops.time, "sleep", lambda s: None)
    why = voice_ops._service_not_up(config, "chatterbox")
    assert "DeviceLoadError" in why and "Free the GPU" in why
    assert "Application startup failed" not in why
