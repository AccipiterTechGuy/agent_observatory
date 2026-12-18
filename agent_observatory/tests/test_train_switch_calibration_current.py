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


# ---- 2026-12-18 universal calibration fixes ------------------------------------------------------
# Live CALIBRATE 2026-12-18 failed four agents on code, not on the CLIs: antigravity 1.5.32 drew
# Orchestrator controls the row parser counted as models; hermes' local-router aliases made a
# complete walk look partial; grok's sign-in prompt sat above the rows the probe read; codex's
# failure did not say a Hooks dialog covered the picker.
#
# Their two live screens live in fixtures/calibration_popup_gaps/, NOT fixtures/calibration/: the
# pop-up guard's sweep (test_popup_guard.py) requires every screen there to be a catalogued menu,
# and the guard does not yet recognise these two (it reads the antigravity 1.5.32 picker as an
# unknown pop-up and the codex Hooks dialog as no pop-up). That is a pop-up-guard gap, recorded
# rather than hidden by loosening that sweep.
GAPS = Path(__file__).parent / "fixtures/calibration_popup_gaps"


def gap(name):
    return (GAPS / name).read_text(encoding="utf-8")

def test_antigravity_1_5_32_controls_under_the_list_are_not_models():
    from conveyor_engine import panes
    rows = panes.agy_picker_rows(gap("antigravity_1.5.32_model_orchestrator.txt"))
    assert [n for n, _c in rows] == ["Gemini 4 Neon", "Gemini 4 Carbon", "Gemini 4 Hydrogen",
                                     "Orchestrator", "Claude Opus 5.5", "Claude Sonnet 5.5"]
    assert [n for n, c in rows if c] == ["Orchestrator"]


def test_calibrate_antigravity_1_5_32_walk_stores_the_six_rows(cfg):
    t = sims.AgyPickerSim(sims.AGY_ROWS_1_5_32, cursor=0, unselectable=(),
                          planners=sims.AGY_PLANNERS_1_5_32,
                          planner_hint=sims.AGY_PLANNER_HINT_1_5_32)
    result = calib.calibrate("antigravity", transport=t)
    assert result.ok and result.stored, result.error
    assert result.models == list(sims.AGY_ROWS_1_5_32)
    assert result.efforts_by_model["Orchestrator"] == []
    assert t.committed is None and "enter" not in t.keys


_AGY_HEAD = ("Switch Model\n\n  Search:\n          " + "─" * 20 + "\n\n"
             "  Gemini 4 Neon     (current)\n> Orchestrator\n  Claude Opus 5.5\n")
_AGY_FOOT = "\nKeyboard: ↑/↓ Navigate  enter Select  esc Go Back\n"


@pytest.mark.parametrize("control", [
    "▸ Reviewer  ◂ [Gemini 4 Neon] ▸      1 of 3",                    # a control never named in the hint
    "  Critic       Gemini 4 Hydrogen     1 of 3",                     # column layout, no glyphs
    "  Budget  ●━━━━━━━◉───────○    high",                             # a bare slider
    "  Mode [fast]",                                                    # a bracketed value
    "  Note · something about the highlighted row",                    # a detail line
])
def test_antigravity_any_control_shaped_line_ends_the_rows(control):
    from conveyor_engine import panes
    for gap in ("", "\n"):                                              # with or without a blank line
        rows = panes.agy_picker_rows(_AGY_HEAD + gap + control + "\n  Claude Sonnet 5.5" + _AGY_FOOT)
        assert [n for n, _c in rows] == ["Gemini 4 Neon", "Orchestrator", "Claude Opus 5.5"]


def test_antigravity_a_blank_line_ends_the_rows_and_a_non_name_first_line_gives_none():
    from conveyor_engine import panes
    rows = panes.agy_picker_rows(_AGY_HEAD + "\n  Claude Sonnet 5.5" + _AGY_FOOT)
    assert [n for n, _c in rows] == ["Gemini 4 Neon", "Orchestrator", "Claude Opus 5.5"]
    odd = "Switch Model\n  Search:\n  ▸ Planner ◂ [x] ▸\n  Gemini 4 Neon" + _AGY_FOOT
    assert panes.agy_picker_rows(odd) == []                            # fail closed, never junk


def _hermes_config(tmp_path, monkeypatch, aliases=("local", "local-small")):
    path = tmp_path / "hermes.yaml"
    lines = ["providers:", "  local-llm:", "    api: http://127.0.0.1:8700/v1", "model_aliases:"]
    for a in aliases:
        lines += [f"  {a}:", "    model: strata-qwen38", "    provider: local-llm"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("OBSERVATORY_HERMES_CONFIG", str(path))


@pytest.mark.parametrize("notice", [HERMES_0_22_2_NOTICE, "COMMITS"])
def test_hermes_local_aliases_with_passive_banner_store(cfg, tmp_path, monkeypatch, notice):
    _hermes_config(tmp_path, monkeypatch)
    seed_hermes_no_effort(cfg)
    t = HermesCaptured(notice=hermes_notice() if notice == "COMMITS" else notice)
    result = calib.calibrate("hermes", transport=t)
    assert result.ok and result.stored, result.error
    assert result.models[:2] == ["local", "local-small"] and len(result.models) == 72
    assert result.observed["local_aliases"] == ["local", "local-small"]


def test_hermes_completeness_accepts_only_the_recorded_aliases(cfg, tmp_path, monkeypatch):
    _hermes_config(tmp_path, monkeypatch)
    result = calib.calibrate("hermes", transport=HermesCaptured(), store=False)
    assert result.ok and guard._hermes_surface_complete(result)
    import copy
    extra = copy.deepcopy(result)
    extra.models = ["not-recorded", *extra.models]                    # a name nobody vouched for
    assert not guard._hermes_surface_complete(extra)
    short = copy.deepcopy(result)
    short.models = short.models[:-1]                                   # a provider row missing
    assert not guard._hermes_surface_complete(short)
    for bad in ("local", [1, 2], [""]):                                # malformed provenance
        odd = copy.deepcopy(result)
        odd.observed["local_aliases"] = bad
        assert not guard._hermes_surface_complete(odd)


class Recording(ScreenTransport):
    """ScreenTransport that RECORDS what is typed and pressed (ScreenTransport drops both)."""

    def __init__(self, screen):
        super().__init__(screen)
        self.sent = []

    def send(self, handle, text, **kwargs):
        self.sent.append(text)
        return {"ok": True}

    def send_key(self, handle, key):
        self.keys.append(key)
        return {"ok": True}


class TallScreen(Recording):
    """A tall pane: the bottom rows (what a probe reads) differ from the whole screen. ``later``:
    the whole screen once the probe has typed something (a prompt drawn after boot)."""

    def __init__(self, bottom, whole, later=None):
        super().__init__(bottom)
        self.whole, self.later = whole, later
        self.typed = False
        self.whole_reads = 0

    def send(self, handle, text, **kwargs):
        self.typed = True
        return super().send(handle, text, **kwargs)

    def read_tail(self, handle, lines=40):
        if lines is None:
            self.whole_reads += 1
            return self.later if (self.typed and self.later is not None) else self.whole
        return self.screen


GROK_SIGN_IN_BOTTOM = "\n" * 60 + " " * 140 + "ctrl+q  quit"
GROK_CONNECTING = "/tmp/train-calibration-scratch\nConnecting…\n" + GROK_SIGN_IN_BOTTOM
GROK_SIGN_IN_WHOLE = ("/tmp/train-calibration-scratch\n\n" + "⠀⣀⣀⡀" * 10
                      + "     Approve in your browser to finish signing in. ABCD-EFGH\n"
                      + GROK_SIGN_IN_BOTTOM)


def test_grok_sign_in_at_boot_is_named(cfg):
    """Live 2026-12-18: the boot read saw this whole screen, but the login words did not know a
    device-code sign-in, so the probe ran on and failed as 'completion hint not found'."""
    before = cfg.read_bytes()
    t = TallScreen(GROK_SIGN_IN_BOTTOM, GROK_SIGN_IN_WHOLE)
    result = calib.calibrate("grok", transport=t)
    assert not result.ok and not result.stored and cfg.read_bytes() == before
    assert result.error.startswith("degraded login/OAuth screen: Approve in your browser")
    assert t.closed == ["sim:grok"]


@pytest.mark.parametrize("agent", AGENTS)
def test_any_failed_probe_rereads_the_whole_screen_for_a_sign_in(agent):
    """Any agent: a probe that failed on its bottom rows gets the WHOLE screen checked, so a
    sign-in drawn above those rows becomes the error; the probe's own error is kept after it."""
    t = TallScreen(GROK_SIGN_IN_BOTTOM, GROK_SIGN_IN_WHOLE)
    g = guard.GuardedTransport(t, agent)
    failed = calib.CalibrationResult(agent=agent, error="picker header not found", evidence="E")
    out = g.explain_failure(None, failed)
    assert out.error == ("degraded login/OAuth screen: Approve in your browser to finish signing in "
                         "(whole screen read after the probe failed: picker header not found)")
    assert "finish signing in" in out.evidence and out.evidence.rstrip().endswith("E")
    assert t.whole_reads == 1 and t.keys == [] and t.sent == []       # read only, nothing pressed
    assert "ABCD-EFGH" not in out.evidence and "[code]" in out.evidence   # one-time code masked


def test_a_clean_whole_screen_names_the_frame_the_probe_failed_on():
    t = TallScreen("", "nothing wrong here")
    g = guard.GuardedTransport(t, "codex")
    g.read_tail(None, lines=40)                                        # the probe's last frame…
    g.last_screen = "\n" * 5 + "Some Dialog\n  body\n  esc close"   # …as it was drawn
    out = g.explain_failure(None, calib.CalibrationResult(agent="codex", error="parse failed"))
    assert out.error == "parse failed; the screen it failed on showed 'Some Dialog' … 'esc close'"


def test_codex_hooks_dialog_over_the_picker_is_named_and_the_failure_path_adds_no_key(cfg):
    """The error names the dialog. The probe's own actions are unchanged (it types /model and
    presses Esc -- the dialog's own "esc close"); naming it only READS the screen."""
    before = cfg.read_bytes()
    t = Recording("\n" * 40 + gap("codex_hooks_review_20261218.txt"))
    result = calib.calibrate("codex", transport=t)
    assert not result.ok and not result.stored and cfg.read_bytes() == before
    assert "picker header" in result.error
    assert result.error.endswith("showed 'Hooks' … 't trust all · enter review · esc close'")
    assert t.sent == ["/model"] and t.keys == ["escape"]              # never "t" (trust all)


@pytest.mark.parametrize("line", [
    "Approve in your browser to finish signing in. ABCD-EFGH",
    "Authorize this device in the browser to sign in",
    "Confirm in your browser to log in",
    "Open the link above to complete signing in",
])
def test_device_code_sign_in_shapes_are_login_screens(line):
    assert guard.degraded_reason(line).startswith("degraded login/OAuth screen:")


@pytest.mark.parametrize("line", [
    "Welcome to the Antigravity CLI. You are currently not signed in.",  # agy shows it signed in too
    "Open the docs in your browser for more",
    "Approve edits automatically (shift+tab)",
    "finish signing the release notes",
    # ordinary sentences the first version of these words matched (audit 2026-12-18, O2)
    "Confirm in the browser preview that the page renders",
    "approve this in the browser extension settings",
    "Complete logging in progress",
    "Authorize in the browser",
    "The task will complete signing in 3 steps",
    "Auto-approve in your browser? no",
    "I'll confirm it in your browser shortly",
    "… complete logging in to the dashboard (docs)",
])
def test_ordinary_lines_are_not_sign_in_screens(line):
    assert guard.degraded_reason(line) == ""


def test_successful_probe_is_not_reread():
    t = TallScreen("", "Approve in your browser to finish signing in.")
    g = guard.GuardedTransport(t, "claude")
    ok = calib.CalibrationResult(agent="claude", models=["a"], efforts=["low"])
    assert g.explain_failure(None, ok) is ok and ok.ok and t.whole_reads == 0


def test_screen_ends_bounds_and_masks():
    assert guard.screen_ends("") == "" and guard.screen_ends("\n\n  \n") == ""
    assert guard.screen_ends("only line") == "'only line'"
    s = "banner\nuser.name@example.com (Pro)\n\n\n\nDialog title\n" + "x" * 300
    out = guard.screen_ends(s)
    assert out.startswith("'Dialog title' … 'xxx") and "@" not in guard.screen_ends("a@b.co\n\n\n\nz")
    assert len(out) < 230
