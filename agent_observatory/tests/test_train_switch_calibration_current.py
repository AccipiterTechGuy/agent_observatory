"""2026-10-08 captured screens and fail-closed calibration regressions."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import calibration_sims as sims
from conveyor_engine import calibration as calib
from conveyor_engine.calibration import guard
from conveyor_engine.calibration.parsers import claude_ultracode_toggle, parse_grok_window_picker

FIX = Path(__file__).parent / "fixtures/calibration"
AGENTS = ("claude", "codex", "qwen", "grok", "hermes", "kimi", "opencode", "antigravity")


def fx(name):
    return (FIX / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def no_sleeps(monkeypatch):
    monkeypatch.setattr(calib.probes.time, "sleep", lambda _: None)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    root = tmp_path / "train"
    root.mkdir()
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(root))
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", str(tmp_path / "scratch"))
    data = {"agents": {a: {"models": ["old-model", "delisted"], "efforts": ["high"],
                           "setup_template": ["unchanged"]} for a in AGENTS},
            "role_defaults": {"CO": {"agent": "codex", "model": "old-model", "effort": "high"}}}
    path = root / "agent_config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_current_claude_slider_and_separate_toggle():
    screen = fx("claude_effort_toggle_20261008.txt")
    assert claude_ultracode_toggle(screen)
    assert calib.parse_claude_effort_picker(screen) == ["low", "medium", "high", "xhigh", "max", "ultracode"]
    # The keyboard-hint prose is not an effort, and an unknown slider tier
    # remains a hard failure instead of being silently discarded.
    with pytest.raises(ValueError):
        calib.parse_claude_effort_picker(screen.replace("xhigh", "new-tier"))
    absent = screen.replace("Ultracode  off", "Feature  off").replace("Tab to toggle", "")
    assert calib.parse_claude_effort_picker(absent) == ["low", "medium", "high", "xhigh", "max"]


def test_current_grok_three_stages(cfg):
    t = sims.GrokPickerSim(fx("grok_model_20261008.txt"), fx("grok_effort_20261008.txt"),
                          fx("grok_window_20261008.txt"))
    result = calib.calibrate("grok", transport=t)
    assert result.ok and result.stored, result.error
    assert result.models == ["Grok 4.7", "Grok 4.7 Fast", "Grok 4.6", "Grok 4.5"]
    assert result.efforts == ["low", "medium", "high", "xhigh"]
    assert result.observed["context_windows"] == ["256k", "500k"]
    assert t.keys == ["enter", "enter", "escape"] and not t.committed
    assert t.closed == ["sim:grok"]


def test_grok_context_stage_cannot_be_mistaken_for_a_model_or_effort_list():
    screen = fx("grok_window_20261008.txt")
    assert parse_grok_window_picker(screen) == ["256k", "500k"]
    with pytest.raises(ValueError):
        calib.parse_grok_model_picker(screen)
    with pytest.raises(ValueError):
        calib.parse_grok_effort_picker(screen)


class AutocompleteQwen(sims.QwenPickerSim):
    """A submitting Enter consumes completion; exactly one more opens it."""

    def __init__(self):
        super().__init__()
        self.pending = None
        self.extra_enters = 0

    def send(self, handle, text, **kwargs):
        self.pending = text
        self.screen = "prompt"
        return {"ok": True}

    def send_key(self, handle, key):
        if key == "enter" and self.pending:
            command, self.pending = self.pending, None
            self.extra_enters += 1
            return super().send(handle, command)
        return super().send_key(handle, key)


def test_qwen_autocomplete_consumes_enter_on_both_commands(cfg):
    t = AutocompleteQwen()
    result = calib.calibrate("qwen", transport=t)
    assert result.ok and result.stored, result.error
    assert result.models == list(dict.fromkeys(sims.QWEN_25))
    assert result.efforts == ["low", "medium", "high", "xhigh", "max"]
    assert t.extra_enters == 2 and t.closed == ["sim:qwen"]


def test_qwen_current_captured_window_preserves_numbering():
    rows = calib.parse_qwen_model_picker(fx("qwen_model_20261008.txt"))
    assert sorted(rows) == list(range(25, 35))
    assert rows[34] == "MiniMax-M3"
    assert calib.qwen_cursor_row(fx("qwen_model_20261008.txt")) == 34
    assert calib.parse_qwen_effort_picker(fx("qwen_effort_20261008.txt")) == [
        "low", "medium", "high", "xhigh", "max"]


class HermesCaptured(sims._SimTransport):
    """Today's captured provider/model boxes, with clamped navigation + Cancel."""

    def __init__(self, cursor=1, close_all=False, notice=""):
        super().__init__()
        self.provider_screen = fx("hermes_provider_20261008.txt")
        self.names = [p["name"] for p in calib.parse_hermes_provider_picker(self.provider_screen)["providers"]]
        self.models = [fx("hermes_models_" + p + "_20261008.txt")
                       for p in ("moa", "minimax", "copilot", "anthropic")]
        self.cursor = cursor
        self.close_all = close_all
        self.stage = "prompt"
        self.notice = notice

    def send(self, handle, text, **kwargs):
        self.stage = "providers" if text.strip() == "/model" else "prompt"
        return {"ok": True}

    def send_key(self, handle, key):
        self.keys.append(key)
        if self.stage == "providers":
            if key in ("up", "down"):
                self.cursor = max(0, min(len(self.names), self.cursor + (1 if key == "down" else -1)))
            elif key == "enter" and self.cursor < len(self.names):
                self.stage = "models"
            elif key == "escape":
                self.stage = "prompt"
        elif key == "escape":
            self.stage = "prompt" if self.close_all else "providers"
        return {"ok": True}

    def read_tail(self, handle, lines=40):
        return self.notice + "\n" + self._surface(lines)

    def _surface(self, lines):
        if self.stage == "models":
            return "\n".join(self.models[self.cursor].splitlines()[-lines:])
        if self.stage == "providers":
            out = self.provider_screen.replace("❯", " ").splitlines()
            selected = self.names[self.cursor] if self.cursor < len(self.names) else "Cancel"
            for i, row in enumerate(out):
                if row.strip().startswith("│   " + selected):
                    out[i] = row.replace("│   ", "│ ❯ ", 1)
                    break
            return "\n".join(out[-lines:])
        return "ready"


@pytest.mark.parametrize("cursor,close_all", [(1, False), (4, False), (3, True)])
def test_hermes_clamped_picker_reaches_providers_above_current_and_reads_53_rows(cfg, cursor, close_all):
    # Hermes has no effort axis: seed an honest old entry with [] for this walk.
    data = json.loads(cfg.read_text(encoding="utf-8"))
    data["agents"]["hermes"]["efforts"] = []
    cfg.write_text(json.dumps(data), encoding="utf-8")
    t = HermesCaptured(cursor, close_all)
    result = calib.calibrate("hermes", transport=t)
    assert result.ok and result.stored, result.error
    assert len(result.models) == 70
    details = result.observed["models_by_provider"]
    assert {p: len(models) for p, models in details.items()} == {
        "Mixture of Agents": 1, "MiniMax (minimax.io)": 3, "GitHub Copilot": 53, "Anthropic": 17}
    assert "up" in t.keys and t.closed == ["sim:hermes"]


def test_real_hermes_startup_notice_without_a_completed_walk_is_refused(cfg):
    before = cfg.read_bytes()
    result = calib.calibrate("hermes", transport=ScreenTransport(fx("hermes_update_20261008.txt")))
    assert not result.ok and "commits behind" in result.error
    assert not result.stored and cfg.read_bytes() == before


def hermes_notice():
    return next(line for line in fx("hermes_update_20261008.txt").splitlines()
                if "commits behind" in line)


def seed_hermes_no_effort(cfg):
    data = json.loads(cfg.read_text(encoding="utf-8"))
    data["agents"]["hermes"]["efforts"] = []
    cfg.write_text(json.dumps(data), encoding="utf-8")


def test_passive_hermes_notice_allows_only_the_fully_read_normal_picker(cfg):
    seed_hermes_no_effort(cfg)
    before = json.loads(cfg.read_text(encoding="utf-8"))
    t = HermesCaptured(notice=hermes_notice())
    result = calib.calibrate("hermes", transport=t)
    assert result.ok and result.stored, result.error
    # Hermes' efforts are its own /reasoning levels (calibration/hermes_local.py), not read from a picker.
    from conveyor_engine.calibration import hermes_local
    assert len(result.models) == 70 and result.efforts == hermes_local.EFFORTS
    assert "12262 commits behind" in result.evidence  # warning remains visible
    assert t.closed == ["sim:hermes"]
    after = json.loads(cfg.read_text(encoding="utf-8"))
    assert after["role_defaults"] == before["role_defaults"]
    assert after["agents"]["hermes"]["models"] == result.models
    for agent in AGENTS:
        if agent != "hermes":
            assert after["agents"][agent] == before["agents"][agent]


@pytest.mark.parametrize("blocking", [
    "Update required before continuing.",
    "Update available! Press Enter to update or Esc to quit.",
    "Please upgrade to continue.",
    "OAuth provider managed:kimi-code requires login",
    "Quota exhausted", "Error: provider unavailable",
])
def test_blocking_or_degraded_message_still_refuses_beside_passive_notice_and_picker(cfg, blocking):
    seed_hermes_no_effort(cfg)
    before = cfg.read_bytes()
    t = HermesCaptured(notice=hermes_notice() + "\n" + blocking)
    result = calib.calibrate("hermes", transport=t)
    assert not result.ok and not result.stored and not result.calibrated_at
    assert cfg.read_bytes() == before and t.closed == ["sim:hermes"]


def test_passive_notice_cannot_exempt_a_failed_provider_walk(cfg):
    seed_hermes_no_effort(cfg)
    before = cfg.read_bytes()
    t = HermesCaptured(notice=hermes_notice())
    t.models[2] = t.models[2].replace("53 available", "54 available")
    result = calib.calibrate("hermes", transport=t)
    assert not result.ok and not result.stored and cfg.read_bytes() == before


def test_passive_notice_cannot_exempt_wholesale_effort_loss(cfg, monkeypatch):
    # This deliberately seeds a prior non-empty effort axis. A complete model
    # walk must not overwrite it, despite the passive update-notice exemption.
    # Hermes now always reports its fixed /reasoning levels, so a probe that read
    # none is simulated by emptying them.
    from conveyor_engine.calibration import hermes_local
    monkeypatch.setattr(hermes_local, "EFFORTS", [])
    before = cfg.read_bytes()
    result = calib.calibrate("hermes", transport=HermesCaptured(notice=hermes_notice()))
    assert not result.ok and "loss of efforts" in result.error
    assert not result.stored and cfg.read_bytes() == before


class ScreenTransport(sims._SimTransport):
    def __init__(self, screen):
        super().__init__()
        self.screen = screen

    def read_tail(self, handle, lines=40):
        return self.screen

    def send(self, *args, **kwargs):
        return {"ok": True}

    def send_key(self, *args, **kwargs):
        return {"ok": True}


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("screen,category", [
    ("OAuth provider managed:kimi-code requires login before it can be used.", "login/OAuth"),
    ("You've hit your usage limit. Try again after 23:00.", "quota/limit"),
    ("Update available! Press Enter to update or Esc to quit.", "update"),
    ("Error: provider failed (HTTP 500)", "error"),
    ("Please run /login to authenticate.", "login/OAuth"),
    ("Insufficient credits for this request.", "quota/limit"),
    ("Error connecting to API", "error"),
])
def test_every_agent_degraded_screen_refuses_without_any_write(cfg, agent, screen, category):
    before = cfg.read_bytes()
    t = ScreenTransport(screen)
    result = calib.calibrate(agent, transport=t)
    assert not result.ok and not result.stored and not result.calibrated_at
    assert category in result.error and result.evidence
    assert cfg.read_bytes() == before
    assert t.closed == [f"sim:{agent}"]


def test_actual_kimi_logged_out_screen_refuses_even_with_parseable_models(cfg):
    screen = fx("kimi_logged_out_20261008.txt")
    # Demonstrate why parser success alone was insufficient on the live CLI.
    assert calib.parse_kimi_model_surface(screen)["models"]
    before = cfg.read_bytes()
    result = calib.calibrate("kimi", transport=ScreenTransport(screen))
    assert not result.ok and "requires login" in result.error
    assert not result.stored and cfg.read_bytes() == before


def test_degraded_frame_beyond_evidence_clip_still_refuses(cfg):
    screen = "valid prose\n" * 1000 + "Error: hidden after 8K"
    result = calib.calibrate("kimi", transport=ScreenTransport(screen))
    assert not result.ok and "error" in result.error


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("axis", ["models", "efforts"])
def test_wholesale_list_loss_refuses_whole_result(cfg, monkeypatch, agent, axis):
    before = cfg.read_bytes()
    def probe(*_):
        result = calib.CalibrationResult(agent=agent, models=["new-model"], efforts=["low"])
        setattr(result, axis, [])
        return result
    monkeypatch.setitem(calib.probes._PANE_PROBES, agent, probe)
    t = ScreenTransport("ready")
    result = calib.calibrate(agent, transport=t)
    assert not result.ok and f"loss of {axis}" in result.error
    assert not result.stored and not result.calibrated_at
    assert cfg.read_bytes() == before and t.closed == [f"sim:{agent}"]


def test_nonempty_shrink_stores_and_preserves_other_agents_and_defaults(cfg, monkeypatch):
    before = json.loads(cfg.read_text(encoding="utf-8"))
    monkeypatch.setitem(calib.probes._PANE_PROBES, "claude", lambda *_:
                        calib.CalibrationResult(agent="claude", models=["old-model"], efforts=["low"]))
    result = calib.calibrate("claude", transport=ScreenTransport("ready"))
    assert result.ok and result.stored
    after = json.loads(cfg.read_text(encoding="utf-8"))
    assert after["agents"]["claude"]["models"] == ["old-model"]
    assert after["role_defaults"] == before["role_defaults"]
    for a in AGENTS:
        if a != "claude":
            assert after["agents"][a] == before["agents"][a]


@pytest.mark.parametrize("screen", [
    "API Key: MINIMAX_API_KEY", "500k   500000 tokens", "Low   Fastest responses",
    "Select a model: error-correcting-model", "Auto-update disabled", "Explain this error and how to fix it",
])
def test_catalog_prose_and_hints_are_not_degraded_screens(screen):
    assert guard.degraded_reason(screen) == ""


#: Hermes 0.22.2's welcome-box banner (live 2026-11-19): only "⚠ update available" on the line.
HERMES_0_22_2_NOTICE = "│" + " " * 36 + "⚠ update available" + " " * 24 + "│"


def test_hermes_0_22_2_boxed_update_banner_is_passive(cfg):
    """The operator's CALIBRATE of hermes stored nothing on 2026-11-19: the guard knew only the
    older "N commits behind -- run hermes update" banner and read this one as an update dialog."""
    seed_hermes_no_effort(cfg)
    t = HermesCaptured(notice=HERMES_0_22_2_NOTICE)
    result = calib.calibrate("hermes", transport=t)
    assert result.ok and result.stored, result.error
    assert "⚠ update available" in result.evidence            # the warning stays visible


@pytest.mark.parametrize("blocking", [
    "Update available! Press Enter to update or Esc to quit.",
    "│   ⚠ update available — press Enter to install   │",   # not the bare banner line
    "Update required before continuing.",
])
def test_hermes_0_22_2_banner_never_excuses_a_real_update_dialog(cfg, blocking):
    seed_hermes_no_effort(cfg)
    before = cfg.read_bytes()
    t = HermesCaptured(notice=HERMES_0_22_2_NOTICE + "\n" + blocking)
    result = calib.calibrate("hermes", transport=t)
    assert not result.ok and not result.stored and cfg.read_bytes() == before


def test_hermes_0_22_2_banner_cannot_exempt_a_failed_provider_walk(cfg):
    seed_hermes_no_effort(cfg)
    before = cfg.read_bytes()
    t = HermesCaptured(notice=HERMES_0_22_2_NOTICE)
    t.models[2] = t.models[2].replace("53 available", "54 available")
    result = calib.calibrate("hermes", transport=t)
    assert not result.ok and not result.stored and cfg.read_bytes() == before
