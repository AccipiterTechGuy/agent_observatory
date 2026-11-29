"""'Start voice with the suite' (operator ruling 2026-10-18): the Settings switch decides what a plain
start / an observatory restart brings up; the installer installs everything and ASKS about the
GPU voice."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

import suitectl
from suite_control.config import load_config
from suite_control.install import Installer
from suite_control.services import chatterbox_venv, enabled_order, start_voice_setting, venv_python


def _config(root: Path, settings: str | None = None, monkeypatch=None):
    path = root / "operator_settings.yaml"
    if settings is not None:
        path.write_text(settings, encoding="utf-8")
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(path))
    return load_config(root, environ={"PATH": os.environ.get("PATH", "")})


# ---- the switch
def test_voice_starts_by_default_and_without_a_settings_file(tmp_path, monkeypatch):
    cfg = _config(tmp_path, None, monkeypatch)
    assert start_voice_setting(cfg) is True
    assert enabled_order(cfg)[:2] == ["ptyd", "observatory"] and "sidecar" in enabled_order(cfg)


@pytest.mark.parametrize("text", ["suite: {start_voice: true}\n", "suite: {}\n", "other: 1\n",
                                  ": : not yaml [\n", "suite: {start_voice: 'false'}\n"])
def test_anything_but_an_explicit_false_keeps_voice_on(tmp_path, monkeypatch, text):
    assert start_voice_setting(_config(tmp_path, text, monkeypatch)) is True


def test_the_switch_off_starts_only_the_dashboard_and_terminals(tmp_path, monkeypatch):
    cfg = _config(tmp_path, "suite:\n  start_voice: false\n", monkeypatch)
    assert enabled_order(cfg) == ["ptyd", "observatory"]


def test_an_installed_gpu_voice_starts_with_the_suite(tmp_path, monkeypatch):
    cfg = _config(tmp_path, None, monkeypatch)
    assert "chatterbox" not in enabled_order(cfg)
    py = venv_python(chatterbox_venv(cfg))
    py.parent.mkdir(parents=True)
    py.write_text("")
    assert enabled_order(cfg)[-1] == "chatterbox"


# ---- the installer installs everything; the GPU voice only when asked for
def test_default_install_is_everything_but_the_gpu_voice(tmp_path, monkeypatch):
    inst = Installer(_config(tmp_path, None, monkeypatch), output=lambda *_: None)
    keys = [c.key for c in inst.select(None)]
    assert set(keys) == {"ptyd", "observatory", "voice", "voice-in", "lab"}
    assert "gpu-tts" in [c.key for c in inst.select(None, with_gpu_tts=True)]


def test_gpu_voice_question(monkeypatch, capsys):
    assert suitectl._want_gpu_voice("yes") is True
    assert suitectl._want_gpu_voice("no") is False
    # not a terminal: never asks, never installs
    monkeypatch.setattr(suitectl.sys.stdin, "isatty", lambda: False, raising=False)
    assert suitectl._want_gpu_voice("ask", ask=lambda q: pytest.fail("asked")) is False


@pytest.mark.parametrize("answer,gpu,want", [("y", False, True), ("n", True, False),
                                             ("", True, True), ("", False, False)])
def test_gpu_voice_question_at_a_terminal(monkeypatch, answer, gpu, want):
    class Tty:
        def isatty(self):
            return True
        def write(self, *_):
            pass
        def flush(self):
            pass
    monkeypatch.setattr(suitectl.sys, "stdin", Tty())
    monkeypatch.setattr(suitectl.sys, "stdout", Tty())
    monkeypatch.setattr(suitectl.shutil, "which", lambda name: "/usr/bin/nvidia-smi" if gpu else None)
    assert suitectl._want_gpu_voice("ask", ask=lambda q: answer) is want


# ---- restart --bring-up
def test_restart_bring_up_starts_the_rest_detached_after_the_restart(monkeypatch):
    calls = []

    class FakeManager:
        config = None
        def __init__(self, config):
            pass
        def restart(self, names):
            calls.append(("restart", list(names)))
            return True
    monkeypatch.setattr(suitectl, "SuiteManager", FakeManager)
    monkeypatch.setattr(suitectl, "_config", lambda args: None)
    monkeypatch.setattr(suitectl, "_bring_up_detached", lambda config: calls.append(("bring-up",)))
    assert suitectl.main(["restart", "observatory", "--bring-up"]) == 0
    assert calls == [("restart", ["observatory"]), ("bring-up",)]
    calls.clear()
    assert suitectl.main(["restart", "observatory"]) == 0
    assert calls == [("restart", ["observatory"])]                        # unchanged without the flag


def test_bring_up_spawns_a_detached_plain_start(tmp_path, monkeypatch):
    seen = {}

    class FakePopen:
        def __init__(self, argv, **kw):
            seen["argv"], seen["kw"] = argv, kw
    monkeypatch.setattr(suitectl.subprocess, "Popen", FakePopen)
    cfg = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    suitectl._bring_up_detached(cfg)
    assert seen["argv"][-1] == "start" and seen["kw"].get("start_new_session") is True
    assert (tmp_path / "launcher.log").exists()


def test_a_still_starting_service_is_not_launched_twice(tmp_path, monkeypatch):
    from suite_control.manager import SuiteManager
    out = []
    mgr = SuiteManager(load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")}),
                       output=out.append)
    monkeypatch.setattr(mgr, "state", lambda spec: {"state": "starting", "healthy": False})
    launched = []
    monkeypatch.setattr(mgr.backend, "spawn", lambda *a, **k: launched.append(a), raising=False)
    mgr.start(["sidecar"])
    assert any("still starting" in line for line in out) and not launched


# ---- the switch without PyYAML on the host
@pytest.mark.parametrize("text,want", [
    ("suite:\n  start_voice: false\n", False),
    ("crew: {a: 1}\nsuite:\n  start_voice: true\n", True),
    ("suite: {start_voice: false}\n", False),
    ("other:\n  start_voice: false\nsuite:\n  x: 1\n", True),
    ("", True),
    ("suite:\n  start_voice: False\n", False),
    ("suite:\n    start_voice: no  # quiet\r\n", False),
    ("'suite':\n  start_voice: off\n", False),
])
def test_switch_is_read_without_pyyaml(text, want):
    from suite_control.services import _start_voice_from_text
    assert _start_voice_from_text(text) is want


# ---- installer: disk shortfall drops extras, an installed GPU voice stays in sync
def test_disk_shortfall_skips_gpu_voice_and_lab_not_core(tmp_path, monkeypatch):
    inst = Installer(_config(tmp_path, None, monkeypatch), output=lambda *_: None)
    seen = []

    def fake_preflight(tiers):
        seen.append(sorted(set(tiers)))
        short = "lab" in tiers or "gpu-tts" in tiers
        return [("error", "insufficient disk: 1 GiB free") if short else ("ok", "disk ok")]
    monkeypatch.setattr(inst, "preflight", fake_preflight)
    monkeypatch.setattr(inst, "recover_interrupted", lambda: None)
    staged = []
    monkeypatch.setattr(inst, "install_component", lambda comp, **k: staged.append(comp.tier) or
                        type("R", (), {"ok": True, "skipped": False, "key": comp.key, "tier": comp.tier,
                                       "error": "", "message": ""})(), raising=False)
    inst.install(None, with_gpu_tts=True)
    assert "gpu-tts" in seen[0] and "lab" in seen[0]
    assert "gpu-tts" not in seen[-1] and "lab" not in seen[-1] and "core" in seen[-1]


def test_an_installed_gpu_voice_stays_in_the_default_set(tmp_path, monkeypatch):
    cfg = _config(tmp_path, None, monkeypatch)
    inst = Installer(cfg, output=lambda *_: None)
    assert "gpu-tts" not in [c.key for c in inst.select(None)]
    py = venv_python(chatterbox_venv(cfg))
    py.parent.mkdir(parents=True)
    py.write_text("")
    assert "gpu-tts" in [c.key for c in inst.select(None)]


def test_lab_is_not_replaced_under_a_running_proxy(tmp_path, monkeypatch):
    from suite_control import install as inst_mod
    inst = Installer(_config(tmp_path, None, monkeypatch), output=lambda *_: None)
    monkeypatch.setattr(inst_mod, "_process_running_from", lambda venv: 4242)
    assert "4242" in inst._service_blocking(inst.components["lab"])
    monkeypatch.setattr(inst_mod, "_process_running_from", lambda venv: None)
    assert inst._service_blocking(inst.components["lab"]) is None


def test_the_restart_script_brings_the_suite_up():
    root = Path(__file__).resolve().parents[1]
    line = (root / "agent_observatory" / "restart_observatory.sh").read_text().splitlines()[1]
    assert "restart observatory --bring-up" in line
