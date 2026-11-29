"""Pane-source regressions for Grok, OpenCode, and Hermes calibration."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import calibration_sims as sims

from conveyor_engine import calibration as calib
from conveyor_engine import panes

_FIX = Path(__file__).parent / "fixtures" / "calibration"


def _fx(name: str) -> str:
    return (_FIX / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _no_real_probe_sleeps(monkeypatch):
    """Same neutralisation as the sibling module — see test_train_switch_calibration.py.

    The probes pace a live TUI with real wall-clock sleeps; every capture here is a fixture
    string, so the screen is already settled and the pauses are pure cost. Patched at the
    ``time`` module the probes imported so bare literal sleeps are covered too, and so a sleep
    added to a probe later cannot silently re-inflate this file.
    """
    monkeypatch.setattr(calib.probes.time, "sleep", lambda _s: None)


@pytest.fixture
def store(tmp_path, monkeypatch):
    root = tmp_path / "train"
    root.mkdir()
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(root))
    cfg = {"_comment": "unchanged", "agents": {
        "grok": {"setup_template": ["/model {model}"], "models": ["old-grok"], "efforts": ["old"]},
        "opencode": {"setup_template": [], "models": ["old-open"], "efforts": []},
        "hermes": {"setup_template": [], "models": ["old-hermes"], "efforts": []},
    }, "role_defaults": {}}
    (root / "agent_config.json").write_text(json.dumps(cfg), encoding="utf-8")
    import train_store
    return train_store


class PickerTransport:
    def __init__(self, runtime: str, command: str, screen: str):
        self.runtime, self.command, self.screen = runtime, command, screen
        self.current = ""
        self.closed = []

    def spawn(self, *, role, runtime, cwd):
        return panes.PaneHandle(role, runtime, f"pane:{runtime}", cwd)

    def wait_ready(self, handle, **kwargs):
        return True

    def send(self, handle, text, **kwargs):
        self.current = self.screen if text.strip() == self.command else ""
        return {"ok": True, "sent": True}

    def send_key(self, handle, key):
        if key == "escape":
            self.current = ""
        return {"ok": True}

    def read_tail(self, handle, lines=40):
        return self.current

    def close(self, handle):
        self.closed.append(handle.session_id)
        return {"ok": True}


@pytest.mark.parametrize("agent,command,fixture,expected", [
    ("grok", "/model", "grok_model_picker.txt", "Grok Build"),
    ("opencode", "/models", "opencode_model_dialog.txt", "Big Pickle"),
])
def test_seed_old_is_replaced_from_picker(store, monkeypatch, agent, command, fixture, expected):
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = PickerTransport(agent, command, _fx(fixture))
    if agent == "grok":
        t = sims.GrokPickerSim(_fx(fixture), _fx("grok_effort_picker.txt"))
    r = calib.calibrate(agent, transport=t)
    assert r.ok and r.stored and expected in r.models
    raw = json.loads(store._agent_config_file().read_text(encoding="utf-8"))
    assert raw["agents"][agent]["models"] == r.models
    assert not any(model.startswith("old-") for model in r.models)
    assert t.closed == [f"sim:{agent}" if agent == "grok" else f"pane:{agent}"]


@pytest.mark.parametrize("agent,command", [("grok", "/model"), ("opencode", "/models")])
def test_unstructured_capture_stores_nothing(store, monkeypatch, agent, command):
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = store._agent_config_file().read_bytes()
    t = PickerTransport(agent, command, "plausible prose but no picker")
    r = calib.calibrate(agent, transport=t)
    assert not r.ok and not r.stored and not r.calibrated_at and r.evidence
    assert store._agent_config_file().read_bytes() == before
    assert t.closed == [f"pane:{agent}"]


def test_store_false_proof_never_mutates_committed_config(monkeypatch):
    path = Path(__file__).parent.parent / "train" / "agent_config.json"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    t = sims.GrokPickerSim(_fx("grok_model_picker.txt"), _fx("grok_effort_picker.txt"))
    r = calib.calibrate("grok", transport=t, store=False)
    assert r.ok and not r.stored
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_catalog_identifiers_are_never_redacted_but_free_text_is():
    r = calib.CalibrationResult(agent="opencode")
    r.models = ["sk-telecom/model-v1", "provider/token:transformer-v1"]
    r.evidence = "Authorization: Bearer secret-token-123456"
    r.note = "api_key=sk-live-secret-123456"
    assert r.models == ["sk-telecom/model-v1", "provider/token:transformer-v1"]
    assert "secret-token" not in r.evidence and "sk-live-secret" not in r.note


def test_observed_mutation_is_rescrubbed_at_storage_boundary(store):
    observed = {"providers": {"Big Pickle": ["OpenCode Zen"]}}
    r = calib.CalibrationResult(agent="opencode", models=["Big Pickle"], efforts=[], observed=observed)
    r.observed["late"] = "api_key=sk-late-secret-123456"
    assert "sk-late-secret" not in json.dumps(r.to_dict())
    store.write_agent_calibration("opencode", models=r.models, observed=r.scrubbed_observed())
    assert "sk-late-secret" not in store._agent_config_file().read_text(encoding="utf-8")


def test_committed_comment_records_live_pane_truths_and_no_false_premises():
    cfg = json.loads((Path(__file__).parent.parent / "train" / "agent_config.json").read_text(encoding="utf-8"))
    comment = cfg["_comment"]
    assert "Grok and opencode are now PANE-PROBED" in comment
    assert "fully pty-readable" in comment and "display names are valid model arguments" in comment
    assert "unreadable alt-screen" not in comment and "models_cache" not in comment
    assert "INFORMATIONAL until separate departure picker navigation" in comment
    assert cfg["agents"]["opencode"]["setup_template"] == []
