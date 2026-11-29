"""Per-CLI SWITCH-SURFACE calibration: fixture parsers · orchestrator · config writer · API.

The point of this bite (2026-07-10: "calibration cli-own-specific since they all
different") is that EVERY coding-agent CLI has its OWN probe + its OWN fixture test. So the
parser tests below are one-per-CLI, each driven by a CAPTURED fixture screen under
``tests/fixtures/calibration/`` — real captures, not hand-written chrome.

A fixture proves a PARSER. It cannot prove a WALK, and the two probes added on 2026-07-11 are walks:
codex opens a second picker stage PER MODEL (the reasoning levels differ — only sol/terra offer
``ultra``), and qwen's ``/model`` is a 10-row window over 25 rows that must be scrolled until the
picker itself says where the list ends. Those are conversations with a live TUI, so they are driven
through the picker state machines in ``calibration_sims.py`` — which is also the only way to ask the
questions that matter ("what if the picker never scrolls?"), where the quiet lies hide.

Then: the HARD RULE (a parse failure stores NOTHING), the config writer (only the target agent
mutated, atomic, timestamps), and the ``POST /api/train/calibrate/{agent}`` route (unknown agent 4xx ·
run-lock-held refusal · happy path).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import calibration_sims as sims
from conveyor_engine import calibration as calib
from conveyor_engine import panes

_FIX = Path(__file__).resolve().parent / "fixtures" / "calibration"


def _fx(name: str) -> str:
    return (_FIX / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _no_real_probe_sleeps(monkeypatch):
    """Neutralise the probes' REAL settle sleeps for every test in this module.

    ``calibration/probes.py`` paces a live TUI walk with wall-clock sleeps — ``_PICKER_SETTLE_S``
    (1.5s), a 2.5s dialog wait, and several bare ``time.sleep(0.4)``/``(0.6)`` calls. Against a
    real pane those pauses are the point: they let the CLI finish painting before the next read.
    In here every capture is a FIXTURE STRING or a scripted sim — the screen is already settled,
    so the sleeps buy nothing and are paid in full on every run.

    They were the suite's second-largest cost after the arena LLM tests: this module and its
    ``_real_sources`` sibling held nine of the thirty slowest entries (9.4s, 6.4s, 6.4s, 6.3s,
    4.4s, 3.8s x3, 2.8s x3 …), roughly a minute of pure waiting.

    Patched at the ``time`` module the probes imported — not by zeroing each ``_*_SETTLE_S``
    constant — so the bare literal sleeps are covered too, and so a NEW sleep added to a probe
    later is automatically fast here instead of silently re-inflating this file. The two tests
    that already pin ``_PICKER_SETTLE_S``/``_CODEX_MOVE_SETTLE_S`` to 0 keep doing so; this makes
    that the default rather than the exception. Ordering and call counts are untouched — only the
    duration of each pause changes.
    """
    monkeypatch.setattr(calib.probes.time, "sleep", lambda _s: None)


# ============================================================ per-CLI PARSER tests (fixtures)
def test_claude_model_picker_parses_slugs():
    # LIVE fixture: header 'Select model', numbered rows; the 'Default (recommended)' meta-row dropped.
    assert calib.parse_claude_model_picker(_fx("claude_model.txt")) == ["sonnet", "fable", "opus", "haiku"]


def test_claude_effort_picker_is_a_horizontal_slider():
    # LIVE fixture: the real /effort surface is a slider — 'low medium high xhigh max' on ONE line.
    assert calib.parse_claude_effort_picker(_fx("claude_effort.txt")) == ["low", "medium", "high", "xhigh", "max"]


def test_claude_effort_picker_reads_the_ultracode_tier():
    """LIVE fixture (2026-07-28): claude grew a 6th slider position, `ultracode`.

    It broke calibration outright — the parser accepts only a row whose tokens ALL map into the
    closed effort vocabulary, so one unknown slug meant "slider row (all-effort tokens) not found"
    and NOTHING was stored. That strictness is the feature (it is what keeps a prose line from
    being read as efforts); the fix is to teach it the new tier, which is what this locks. The
    caption line under the slider — "xhigh + workflows" — must still be unreadable as an effort row.
    """
    assert calib.parse_claude_effort_picker(_fx("claude_effort_ultracode.txt")) == [
        "low", "medium", "high", "xhigh", "max", "ultracode"]


def test_codex_model_picker_parses_real_slugs():
    # LIVE fixture (2026-07-11): codex's picker renders the SLUGS, not display names — header
    # 'Select Model and Effort', numbered rows, '(current)' on the highlighted one.
    assert calib.parse_codex_model_picker(_fx("codex_model.txt")) == [
        "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5", "gpt-5.4", "gpt-5.4-mini"]


def test_codex_reasoning_picker_names_its_own_model():
    # Stage 2 is SELF-IDENTIFYING ('Select Reasoning Level for gpt-5.6-sol'), which is what lets the
    # probe file each effort list under the screen's OWN answer instead of trusting its navigation.
    d = calib.parse_codex_reasoning_picker(_fx("codex_effort.txt"))
    assert d["model"] == "gpt-5.6-sol"
    # 'Extra high' → xhigh; '(default)'/'(current)' stripped; descriptions never become efforts.
    assert d["efforts"] == ["low", "medium", "high", "xhigh", "max", "ultra"]


# LIVE shape (codex 0.156.1, 2026-09-27): both stages draw the models TITLE-CASED. Stage 1 slugs were
# already lower-cased, stage 2 was not, so every model read as "asked for gpt-6-sol but the reasoning
# screen names GPT-6-Sol" and the whole walk refused to store.
_CODEX_0156_STAGE1 = """  Select Model and Effort

  1. GPT-6-Astra (default)  Frontier intelligence for the most demanding work.
  2. GPT-6-Sol              Workhorse model for coding and everyday work.
› 3. GPT-5.6-Sol (current)  Older coding model for complex work.

  enter select · esc back
"""
_CODEX_0156_STAGE2 = """  Select Reasoning Level for GPT-6-Sol

  1. Low               Fast responses with lighter reasoning
› 2. Medium (default)  Balances speed and reasoning depth for everyday tasks
  3. High              Greater reasoning depth for complex problems
  4. Extra high        Extra high reasoning depth for complex problems

  enter default · s session · esc back
"""


def test_codex_title_cased_stages_agree_on_the_slug():
    assert calib.parse_codex_model_picker(_CODEX_0156_STAGE1) == [
        "gpt-6-astra", "gpt-6-sol", "gpt-5.6-sol"]
    d = calib.parse_codex_reasoning_picker(_CODEX_0156_STAGE2)
    assert d["model"] == "gpt-6-sol"
    assert d["efforts"] == ["low", "medium", "high", "xhigh"]


def test_grok_picker_names_are_switch_args_and_descriptions_survive():
    d = calib.parse_grok_model_picker(_fx("grok_model_picker.txt"))
    assert d["models"] == ["Composer 2.5", "Grok Build"]
    assert d["descriptions"]["Grok Build"] == "Best for advanced coding tasks"


def test_grok_effort_stage_reads_the_axis_the_first_screen_never_showed():
    """grok DOES have an effort axis — it lives on stage 2 of /model, not stage 1.

    The probe used to capture only the model completion and record ``efforts: []`` under a note
    saying grok exposed no effort vocabulary. Live 2026-09-15 proved otherwise: choosing a model
    opens Extra High / High / Medium / Low. ``[]`` is only an honest answer once the surface has
    actually been looked at.
    """
    assert calib.parse_grok_effort_picker(_fx("grok_effort_picker.txt")) == [
        "low", "medium", "high", "xhigh"]


def test_grok_effort_rows_drop_wrapped_description_lines():
    """Two of the four rows wrap their prose onto an unlabelled continuation line.

    Those rows reach the mapper looking exactly like labels, so the closed effort vocabulary is
    what keeps them out — the same guard that stopped antigravity's transcript prose becoming
    'efforts'. Four rows in, four efforts out, never six.
    """
    efforts = calib.parse_grok_effort_picker(_fx("grok_effort_picker.txt"))
    assert len(efforts) == 4
    assert "reasoning" not in efforts and "testing" not in efforts


def test_grok_active_marker_and_trailing_noun_map_like_every_other_cli():
    """grok writes ``High Effort (active)``; claude and codex write ``High (current)``.

    Both reach the SAME slug through the shared mapper. The alternative — a grok-private effort
    table — is how two CLIs end up disagreeing about what 'high' means.
    """
    from conveyor_engine.calibration.parsers import _label_to_effort
    assert _label_to_effort("High Effort (active)") == "high"
    assert _label_to_effort("Extra High Effort") == "xhigh"
    assert _label_to_effort("High (current)") == "high"          # claude's shape, unchanged
    assert _label_to_effort("Extra high") == "xhigh"             # codex's shape, unchanged
    # a description row still maps to nothing, so _known_efforts drops it
    assert _label_to_effort("Highest effort and reasoning level") not in ("high", "xhigh")


def test_opencode_dialog_parses_padded_prose_columns():
    d = calib.parse_opencode_model_dialog(_fx("opencode_model_dialog.txt"))
    assert set(d["models"]) == {"MiniMax-M3", "MiMo V2.5 Free", "Big Pickle", "Hy3 Free",
                                "North Mini Code Free", "Nemotron 3 Ultra Free",
                                "DeepSeek V4 Flash Free", "Kimi For Coding"}
    assert d["providers"]["North Mini Code Free"] == ["OpenCode Zen"]


def test_qwen_model_picker_keys_rows_by_number_because_it_is_a_window():
    # LIVE fixture: qwen renders 10 rows of 25. The parser returns {row_number: slug} — NOT a list —
    # because one screen is a WINDOW, and only the numbers can prove later that we saw the whole list.
    win = calib.parse_qwen_model_picker(_fx("qwen_model.txt"))
    assert win[1] == "MiniMax-M3" and win[10] == "deepseek-v4-pro"
    assert sorted(win) == list(range(1, 11))          # rows 1-10: a window, not a catalog
    # the slug is the TRAILING parens ('[openai] [MiniMax] MiniMax-M3 (MiniMax-M3)'); the first token
    # is '[openai]', the API KIND, which is not a model.
    assert "[openai]" not in win.values()
    scrolled = calib.parse_qwen_model_picker(_fx("qwen_model_scrolled.txt"))
    assert sorted(scrolled) == list(range(15, 25)) and scrolled[15] == "kimi-k2.5"


def test_qwen_cursor_row_is_the_witness_of_where_the_list_ends():
    # The cursor is what the probe WALKS; its wrap is the only proof of the list's end.
    assert calib.qwen_cursor_row(_fx("qwen_model.txt")) == 4
    assert calib.qwen_cursor_row(_fx("qwen_model_scrolled.txt")) == 24
    assert calib.qwen_cursor_row("no picker here") is None


def test_qwen_effort_picker_is_real_and_split_on_the_dash():
    # The goal allowed for qwen having NO effort axis; the live surface settled it — it has one.
    # Its rows separate label from description with an EM-DASH, not the 2-space gap other CLIs use.
    assert calib.parse_qwen_effort_picker(_fx("qwen_effort.txt")) == [
        "low", "medium", "high", "xhigh", "max"]


def test_antigravity_picker_reuses_agy_parser(monkeypatch):
    # the antigravity probe REUSES panes._agy_parse_picker — prove it parses the committed fixture.
    from observatory import holo_terminal
    monkeypatch.setattr(holo_terminal, "capture", lambda sid, lines=30: _fx("antigravity_model.txt"))
    rows = panes._agy_parse_picker("sid")
    assert calib.parse_antigravity_picker(rows) == [
        "Gemini 3.5 Flash (Medium)", "Gemini 3.5 Flash (High)", "Gemini 3.5 Flash (Low)",
        "Gemini 3.1 Pro (Low)", "Gemini 3.1 Pro (High)", "Claude Sonnet 4.6 (Thinking)",
        "Claude Opus 4.6 (Thinking)", "GPT-OSS 120B (Medium)"]


def test_antigravity_picker_stops_at_the_effort_slider():
    """antigravity grew a `←/→ Effort` slider between the model rows and the Keyboard hint.

    The row scan ran to "Keyboard:", so on 2026-07-28 three lines of slider chrome — the bar, its
    "low high" labels and the blurb under it — were stored in agent_config.json as selectable
    MODELS. The boundary now ends at the Effort line, and the slider is read as the effort axis
    instead (the same one-screen shape kimi has).
    """
    from observatory import holo_terminal
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(holo_terminal, "capture",
                            lambda sid, lines=30: _fx("antigravity_model_effort.txt"))
        rows = panes._agy_parse_picker("sid")
    finally:
        monkeypatch.undo()
    assert calib.parse_antigravity_picker(rows) == [
        "Gemini 3.6 Flash", "Gemini 3.5 Flash", "Gemini 3.1 Pro",
        "Claude Sonnet 4.6 (Thinking)", "Claude Opus 4.6 (Thinking)", "GPT-OSS 120B (Medium)"]
    assert calib.parse_antigravity_efforts(_fx("antigravity_model_effort.txt")) == ["low", "high"]


def test_antigravity_pre_slider_picker_still_parses():
    # the older surface (effort baked into the model NAMES, no slider) must keep working.
    assert calib.parse_antigravity_efforts(_fx("antigravity_model.txt")) == []


def test_hermes_provider_picker_captures_provider_level_evidence():
    # LIVE fixture: provider rows carry a nested endpoint paren, e.g. 'MiniMax (minimax.io) (3 models)'.
    observed = calib.parse_hermes_provider_picker(_fx("hermes_model.txt"))
    assert observed["current"] == "MiniMax-M3 on MiniMax (minimax.io)"
    names = [(p["name"], p["count"]) for p in observed["providers"]]
    assert ("MiniMax (minimax.io)", 3) in names and ("GitHub Copilot", 16) in names
    assert ("Kimi / Kimi Coding Plan", 7) in names   # a name with a slash survives


def test_hermes_model_picker_preserves_provider_and_exact_model_names():
    parsed = calib.parse_hermes_model_picker(_fx("hermes_models_minimax.txt"))
    assert parsed == {"provider": "MiniMax (minimax.io)",
                      "models": ["MiniMax-M3", "MiniMax-M2.7", "MiniMax-M2.7-highspeed"]}


def test_kimi_model_and_effort_surface():
    # Kimi Code's /model picker: a model LIST + a Thinking (effort) row, on one screen.
    r = calib.parse_kimi_model_surface(_fx("kimi_model.txt"))
    assert r["models"] == ["K2.7 Coding", "K2.7 Coding Highspeed", "K3"]
    assert r["efforts"] == ["low", "high", "max"]
    assert r["current_model"] == "K3"          # the ❯ / ← current row
    assert r["current_effort"] == "high"       # the [ bracketed ] Thinking option
    assert r["surface_seen"] is True
    # the DEGRADE branch: an unknown screen yields EMPTY lists (never a fabricated catalog)
    nothing = calib.parse_kimi_model_surface(_fx("kimi_none.txt"))
    assert nothing["models"] == [] and nothing["efforts"] == []
    assert nothing["surface_seen"] is False and "no switch surface" in nothing["note"]


# ============================================================ parse-FAILURE (the HARD RULE)
def test_parser_raises_on_wrong_screen():
    # a screen that isn't the picker must RAISE — never invent a list from junk.
    for fn in (calib.parse_claude_model_picker, calib.parse_grok_model_picker,
               calib.parse_opencode_model_dialog, calib.parse_codex_model_picker,
               calib.parse_codex_reasoning_picker, calib.parse_qwen_model_picker,
               calib.parse_qwen_effort_picker):
        with pytest.raises(ValueError):
            fn("some unrelated agent chatter\nnothing to see here")


# ============================================================ config WRITER (train_store)
@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    (tmp_path / "train").mkdir(parents=True)
    cfg = {
        "_comment": "keep me byte-for-byte",
        "agents": {
            "claude": {"setup_template": ["/model {model}", "/effort {effort}"],
                       "models": ["opus", "sonnet"], "efforts": ["low", "high"]},
            "codex": {"setup_template": ["/model {model}"], "models": ["gpt-5.5"], "efforts": ["high"]},
            "hermes": {"setup_template": [], "models": [], "efforts": []},
            # OLD catalogs, so 'keeps old' / 'replaces old' regression tests have a baseline.
            "grok": {"setup_template": ["/model {model}", "/effort {effort}"],
                     "models": ["grok-composer-2.5-fast", "grok-build"], "efforts": ["low", "high"]},
            "opencode": {"setup_template": [],
                         "models": ["old-model-a", "old-model-b"], "efforts": []},
            # qwen's OLD (pre-pane-probe) catalog: 4 models and NO effort axis. The live picker has
            # 25 rows and a real low…max effort list, so this is the baseline the pane probe must
            # REPLACE — and the one it must LEAVE ALONE when it cannot prove a complete read.
            "qwen": {"setup_template": ["/model {model}"],
                     "models": ["qwen3.7-plus", "qwen3.6-flash"], "efforts": []},
        },
        "role_defaults": {"SU": {"agent": "claude", "model": "opus", "effort": "high"},
                          "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
                          "AU": {"agent": "codex", "model": "auto", "effort": "auto"}},
    }
    (tmp_path / "train" / "agent_config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    import train_store as ts
    return ts


def _raw(store) -> dict:
    return json.loads(store._agent_config_file().read_text(encoding="utf-8"))


def test_writer_mutates_only_target_agent(store):
    before = _raw(store)
    store.write_agent_calibration("claude", models=["fable", "opus", "sonnet", "haiku"],
                                  efforts=["low", "medium", "high"])
    after = _raw(store)
    # claude updated…
    assert after["agents"]["claude"]["models"] == ["fable", "opus", "sonnet", "haiku"]
    assert after["agents"]["claude"]["efforts"] == ["low", "medium", "high"]
    assert after["agents"]["claude"]["calibrated_at"]                 # timestamp stamped
    # …setup_template preserved, and EVERY other agent + role_defaults + _comment untouched.
    assert after["agents"]["claude"]["setup_template"] == before["agents"]["claude"]["setup_template"]
    assert after["agents"]["codex"] == before["agents"]["codex"]
    assert after["agents"]["hermes"] == before["agents"]["hermes"]
    assert after["role_defaults"] == before["role_defaults"]
    assert after["_comment"] == before["_comment"]


def test_writer_scrubs_auto_sentinel(store):
    store.write_agent_calibration("claude", models=["opus", "auto", "sonnet"])
    assert _raw(store)["agents"]["claude"]["models"] == ["opus", "sonnet"]


def test_writer_none_field_leaves_old_list(store):
    # efforts=None must NOT clobber the existing efforts (the stale-list guard).
    store.write_agent_calibration("claude", models=["opus"], efforts=None)
    entry = _raw(store)["agents"]["claude"]
    assert entry["models"] == ["opus"]
    assert entry["efforts"] == ["low", "high"]          # unchanged


def test_writer_stores_observed_for_hermes(store):
    store.write_agent_calibration("hermes", models=[], observed={"kind": "provider_picker",
                                  "current": "MiniMax-M3", "providers": [{"name": "MiniMax", "count": 3}]})
    entry = _raw(store)["agents"]["hermes"]
    assert entry["models"] == [] and entry["observed"]["current"] == "MiniMax-M3"
    assert entry["calibrated_at"]


def test_writer_rejects_unknown_agent(store):
    with pytest.raises(store.InvalidField):
        store.write_agent_calibration("nope", models=["x"])


def test_describe_surfaces_calibrated_at(store):
    store.write_agent_calibration("claude", models=["opus"], calibrated_at="2026-07-10T12:00:00+03:00")
    d = store.describe_agent_config()
    assert d["agents"]["claude"]["calibrated_at"] == "2026-07-10T12:00:00+03:00"


# ============================================================ ORCHESTRATOR (fake transport)
class _FakeTransport:
    """A transport that replays fixture screens per typed command — zero real panes."""
    def __init__(self, screens):
        self.screens = screens          # {command: screen text}
        self.spawned = []
        self.closed = []
        self._cur = ""

    def spawn(self, *, role, runtime, cwd):
        self.spawned.append((runtime, cwd))
        return panes.PaneHandle(role=role, runtime=runtime, session_id=f"fake:{runtime}", cwd=cwd)

    def wait_ready(self, handle, **_k):
        return True

    def send(self, handle, text, *, kind="brief", effort=None):
        self._cur = self.screens.get(text.strip(), "")
        return {"ok": True, "sent": True}

    def send_key(self, handle, key):
        self._cur = ""                   # esc → back to a clean prompt
        return {"ok": True}

    def read_tail(self, handle, lines=40):
        return self._cur

    def close(self, handle):
        self.closed.append(handle.session_id)
        return {"ok": True}


def test_calibrate_claude_happy_path_stores(store, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = _FakeTransport({"/model": _fx("claude_model.txt"), "/effort": _fx("claude_effort.txt")})
    r = calib.calibrate("claude", transport=t)
    assert r.ok and r.stored
    assert r.models == ["sonnet", "fable", "opus", "haiku"]
    assert r.efforts == ["low", "medium", "high", "xhigh", "max"]
    assert t.closed == ["fake:claude"]                 # the scratch pane was force-closed
    assert t.spawned[0][0] == "claude"
    # and it actually persisted to the isolated config
    assert _raw(store)["agents"]["claude"]["models"] == ["sonnet", "fable", "opus", "haiku"]


def test_calibrate_parse_failure_stores_nothing(store, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"]["claude"]["models"]
    t = _FakeTransport({"/model": "junk chatter, no picker here", "/effort": ""})
    r = calib.calibrate("claude", transport=t)
    assert not r.ok and "parse failed" in r.error
    assert r.evidence                                   # raw capture carried back
    assert not r.stored
    assert _raw(store)["agents"]["claude"]["models"] == before   # OLD list survives — the HARD RULE
    assert t.closed == ["fake:claude"]                 # pane still cleaned up


def test_opencode_waits_for_the_dialog_to_settle(store, monkeypatch):
    """A capture taken mid-paint parses cleanly into GARBAGE — that is how a 97-model catalog became
    a 5-model one on 2026-07-28 (the stale-list guard only fires on a parse ERROR). The probe now
    waits for two identical frames that the parser can actually read."""
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = sims.OpencodeDialogSim(bad_frames=3)
    r = calib.calibrate("opencode", transport=t)
    assert r.ok and r.stored, r.error
    assert r.models == [m for _p, m, _pr in sims.OPENCODE_CATALOG]
    # the free rows are tagged — the ones that run without connecting a provider (ctrl+a)
    assert r.observed["free"] == ["MiMo V2.5 Free", "Big Pickle", "Hy3 Free"]


def test_opencode_never_settles_stores_nothing(store, monkeypatch):
    """A modal that keeps repainting must leave the previous catalog untouched."""
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = list(_raw(store)["agents"].get("opencode", {}).get("models") or [])
    t = sims.OpencodeDialogSim(bad_frames=999)
    r = calib.calibrate("opencode", transport=t)
    assert not r.ok and not r.stored
    assert "never stopped repainting" in (r.error or "")
    assert list(_raw(store)["agents"].get("opencode", {}).get("models") or []) == before


def test_opencode_truncated_capture_is_refused(store, monkeypatch):
    """Completeness is proved by the FRAME, not by a walk: the parser demands the header AND the
    `Connect provider ctrl+a` footer, so a capture cut off mid-list raises instead of returning a
    prefix. (A ↓ walk was tried against the real CLI and is wrong here — the modal is not a
    viewport, it renders the whole catalog, and the arrow presses closed the dialog.)"""
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = list(_raw(store)["agents"].get("opencode", {}).get("models") or [])
    full = _fx("opencode_model_dialog.txt")
    cut = full[:full.index("Connect provider")]          # the footer never arrives
    t = _FakeTransport({"/models": cut})
    r = calib.calibrate("opencode", transport=t)
    assert not r.ok and not r.stored
    # caught at the SETTLE gate, which is the earlier of the two guards: a frame the parser cannot
    # read is never "settled", so the truncated capture never reaches the store at all.
    assert "never stopped repainting" in (r.error or "") or "footer not found" in (r.error or "")
    assert list(_raw(store)["agents"].get("opencode", {}).get("models") or []) == before


def test_calibrate_grok_and_opencode_use_panes_and_replace_old_lists(store, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    grok_t = sims.GrokPickerSim(_fx("grok_model_picker.txt"), _fx("grok_effort_picker.txt"))
    grok = calib.calibrate("grok", transport=grok_t)
    assert grok.ok and grok.stored and grok.models == ["Composer 2.5", "Grok Build"]
    assert _raw(store)["agents"]["grok"]["models"] == grok.models
    assert grok_t.closed == ["sim:grok"]
    assert not grok_t.committed

    oc_t = _FakeTransport({"/models": _fx("opencode_model_dialog.txt")})
    oc = calib.calibrate("opencode", transport=oc_t)
    assert oc.ok and oc.stored and "North Mini Code Free" in oc.models
    assert _raw(store)["agents"]["opencode"]["models"] == oc.models
    assert oc_t.closed == ["fake:opencode"]


@pytest.mark.parametrize("agent,command", [("grok", "/model"), ("opencode", "/models")])
def test_grok_and_opencode_parse_failure_keep_old_catalog(store, monkeypatch, agent, command):
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = json.loads(json.dumps(_raw(store)["agents"][agent]))
    t = _FakeTransport({command: "unrelated prose, no picker structure"})
    r = calib.calibrate(agent, transport=t)
    assert not r.ok and not r.stored and not r.calibrated_at
    assert r.evidence and _raw(store)["agents"][agent] == before
    assert t.closed == [f"fake:{agent}"]


def test_scrub_is_deny_by_default_so_a_new_field_cannot_ship_unguarded():
    # The leak came back TWICE by the same route: a field nobody had thought to list. An allowlist
    # repeats that mistake by design — the next display field ships unscrubbed until someone
    # remembers it. So the EXEMPTION is the thing that must be declared, not the protection.
    r = calib.CalibrationResult(agent="opencode")
    r.models = ["sk-telecom/model-v1", "provider/token:transformer-v1"]   # exempt: identifiers…
    r.efforts = ["low", "high"]
    r.diagnostics = {"raw_headers": "api_key=sk-live-FUTURE-abcdef012345"}  # …a field added TOMORROW
    assert r.models == ["sk-telecom/model-v1", "provider/token:transformer-v1"]  # never corrupted
    assert r.efforts == ["low", "high"]
    assert "sk-live-FUTURE" not in json.dumps(r.diagnostics)              # scrubbed with no code change
    # and the plain fields survive intact — a '[redacted]' timestamp would itself be a bug.
    r.calibrated_at = "2026-07-11T07:00:00+03:00"
    assert r.calibrated_at == "2026-07-11T07:00:00+03:00"


# -------------------------------------------------- CHANGED-CATALOG regression (auditor's ask)
# Seed an OLD catalog, then calibrate against a CHANGED surface — prove it REPLACES the old list
# (for capturable CLIs) or FAILS honestly without stamping success (for unprobeable ones).
def test_changed_catalog_replaces_old_claude(store, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    assert _raw(store)["agents"]["claude"]["models"] == ["opus", "sonnet"]   # OLD
    # a CHANGED picker: a new model 'sonnet' order + 'haiku' appears, 'opus' gone from the caps.
    changed = (" Select model\n"
               "   1. Default (recommended)  Sonnet 5\n"
               "   2. Sonnet                 Sonnet 5\n"
               " ❯ 3. Haiku                  Haiku 4.5\n"
               " Enter to set as default · Esc to cancel\n")
    t = _FakeTransport({"/model": changed, "/effort": _fx("claude_effort.txt")})
    r = calib.calibrate("claude", transport=t)
    assert r.ok and r.stored
    assert _raw(store)["agents"]["claude"]["models"] == ["sonnet", "haiku"]   # REPLACED, not merged


def test_changed_catalog_replaces_old_codex(store, monkeypatch):
    """A codex that ships new models REPLACES the stored catalog — not merges into it.

    The whole point of the module: `models` is what the CLI shows TODAY, so a slug the CLI dropped
    must disappear, and the per-model effort map must be rebuilt from the same read.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    assert _raw(store)["agents"]["codex"]["models"] == ["gpt-5.5"]            # OLD
    t = sims.CodexPickerSim({"gpt-6.0": ["high", "ultra"], "gpt-6.0-mini": ["low"]})
    r = calib.calibrate("codex", transport=t)
    assert r.ok and r.stored, r.error
    assert _raw(store)["agents"]["codex"]["models"] == ["gpt-6.0", "gpt-6.0-mini"]   # REPLACED
    assert _raw(store)["agents"]["codex"]["efforts_by_model"]["gpt-6.0"] == ["high", "ultra"]
    assert "gpt-5.5" not in _raw(store)["agents"]["codex"]["models"]          # the old slug is GONE


def test_changed_catalog_replaces_old_qwen(store, monkeypatch):
    """…and the same for qwen, whose stored list (4 models, NO efforts) is doubly stale: the live
    picker has 25 rows AND a real effort axis, so both fields are replaced by what the CLI shows."""
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    assert _raw(store)["agents"]["qwen"]["efforts"] == []                     # OLD: no effort axis
    r = calib.calibrate("qwen", transport=sims.QwenPickerSim())
    assert r.ok and r.stored, r.error
    stored = _raw(store)["agents"]["qwen"]
    assert stored["models"] == r.models and len(stored["models"]) == 19       # REPLACED
    assert stored["efforts"] == ["low", "medium", "high", "xhigh", "max"]     # a REAL axis, stored
    assert "qwen3.6-flash" not in stored["models"]                            # the old slug is GONE


def _committed_cfg() -> dict:
    import json as _json
    from pathlib import Path as _Path
    return _json.loads((_Path(__file__).resolve().parent.parent / "train" / "agent_config.json")
                       .read_text(encoding="utf-8"))


def test_committed_config_opencode_has_no_unaccepted_switch_line(store):
    assert _committed_cfg()["agents"]["opencode"]["setup_template"] == []


def test_committed_config_grok_has_an_effort_axis_that_is_not_applied_yet(store):
    """grok HAS an effort axis — and the board does not apply it yet. Both halves matter.

    This test used to assert ``efforts == []`` on the belief that grok exposed no effort
    vocabulary. It exposes four; the old probe only ever read stage 1 of ``/model``, where they
    are not shown. Reading them is done (live-calibrated 2026-09-15).

    APPLYING them is not, and the second assertion guards that honestly rather than pretending.
    ``test_committed_config_qwen_applies_its_proven_effort`` sets the bar: a setup line is added
    only once the inline literal is live-proven to switch the CLI. Until grok's is, an
    ``{effort}`` step here would offer the board a level the departure silently drops — a stored
    capability that never reaches the pane, which is the same class of lie as a stale list.
    """
    grok = _committed_cfg()["agents"]["grok"]
    assert grok["efforts"] == ["low", "medium", "high", "xhigh"]
    assert grok["setup_template"] == ["/model {model}"]
    assert not any("{effort}" in step for step in grok["setup_template"])


def test_committed_config_qwen_applies_its_proven_effort(store):
    """qwen's effort is APPLIED, not merely calibrated (round 3).

    The mirror image of the grok correction above: grok's effort line was removed because grok has NO
    effort axis, and qwen's is ADDED because it demonstrably has one. Inline `/effort <level>` is
    live-proven to switch qwen three independent ways (it echoes 'Reasoning effort: <level>', the
    status bar changes, and the picker's 'No effort configured' line disappears). Without this line
    the board would have OFFERED an effort that the departure silently dropped — a stored capability
    that never reaches the pane, which is the same class of lie as a stale list.
    """
    qwen = _committed_cfg()["agents"]["qwen"]
    assert qwen["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert qwen["setup_template"] == ["/model {model}", "/effort {effort}"]
    # …and it really emits at departure (through the real resolver, not by eyeballing the JSON).
    lines = panes.resolve_setup_lines({"agent": "qwen", "model": "qwen3.7-max", "effort": "high"},
                                      _committed_cfg())
    assert lines == ["/model qwen3.7-max", "/effort high"]
    # 'auto' still omits the line entirely — the stale-list guard is untouched.
    assert panes.resolve_setup_lines({"agent": "qwen", "model": "auto", "effort": "auto"},
                                     _committed_cfg()) == []


def test_committed_templates_emit_only_accepted_switch_commands(store):
    cfg = _committed_cfg()
    # OpenCode's models are informational until separate picker navigation lands. `/models` takes
    # no argument; emitting `/models Big Pickle` burns a chat turn and does not switch.
    assert panes.resolve_setup_lines({"agent": "opencode", "model": "Big Pickle"}, cfg) == []
    assert panes.resolve_setup_lines({"agent": "grok", "model": "Grok Build", "effort": "high"},
                                     cfg) == ["/model Grok Build"]


class _NoSpawnTransport(_FakeTransport):
    def spawn(self, *, role, runtime, cwd):
        return None            # a placeholder runtime can't spawn a pane


def test_calibrate_placeholder_runtime_is_honest_nothing(store, monkeypatch):
    # A placeholder runtime (crew-runtime-not-configured) that HAS a pane probe can't spawn a pane —
    # that's an honest 'no switch surface observed', never a crash, never a fabricated list. kimi USED
    # to be that case; it is now a wired runtime (see test_calibrate_kimi_observed_or_nothing for its
    # real probe path), so we pin kimi into the placeholder set here to exercise the defensive branch
    # regardless of which runtimes ship wired.
    from observatory import config
    monkeypatch.setattr(config, "CREW_RUNTIME_PLACEHOLDERS",
                        config.CREW_RUNTIME_PLACEHOLDERS | {"kimi"})
    r = calib.calibrate("kimi", transport=_NoSpawnTransport({}))
    assert r.ok and r.models == []
    assert r.observed["kind"] == "runtime_not_configured" and r.observed["surface_seen"] is False


class _TrustThenPicker:
    """Boots into a 'trust this folder' menu; only after Enter does it show the real pickers.

    Locks the LIVE fix: a fresh scratch pane's trust prompt must be dismissed BEFORE the first
    model command, else that command is typed into the menu and eaten (the tester's claude failure)."""
    TRUST = ("Quick safety check: Is this a project you created or one you trust?\n"
             "❯ 1. Yes, I trust this folder\n  2. No, exit")

    def __init__(self, screens):
        self.screens = screens
        self._cur = self.TRUST
        self._trusted = False
        self.closed = []

    def spawn(self, *, role, runtime, cwd):
        return panes.PaneHandle(role=role, runtime=runtime, session_id=f"fake:{runtime}", cwd=cwd)

    def wait_ready(self, handle, **_k):
        return False                          # trust menu reads as non-IDLE (like the real claude pane)

    def send(self, handle, text, *, kind="brief", effort=None):
        if not self._trusted:
            return {"ok": True}               # a command typed while the menu is up is eaten (no picker)
        self._cur = self.screens.get(text.strip(), "")
        return {"ok": True, "sent": True}

    def send_key(self, handle, key):
        if key == "enter" and not self._trusted:
            self._trusted = True              # confirming the trust menu
        self._cur = "" if self._trusted else self.TRUST
        return {"ok": True}

    def read_tail(self, handle, lines=40):
        return self._cur if self._trusted or self._cur is self.TRUST else self.TRUST

    def close(self, handle):
        self.closed.append(handle.session_id)
        return {"ok": True}


def test_calibrate_dismisses_trust_prompt_before_probing(store, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = _TrustThenPicker({"/model": _fx("claude_model.txt"), "/effort": _fx("claude_effort.txt")})
    r = calib.calibrate("claude", transport=t)
    assert r.ok and r.models == ["sonnet", "fable", "opus", "haiku"]   # picker reached AFTER trust confirm
    assert t.closed == ["fake:claude"]


class _HermesPickerSim(_FakeTransport):
    providers = [("MiniMax", ["MiniMax-M3", "MiniMax-M2.7"]),
                 ("Anthropic", ["MiniMax-M3", "Claude Sonnet 4.6"])]

    def __init__(self):
        super().__init__({})
        self.stage = "prompt"
        self.cursor = 0

    def send(self, handle, text, *, kind="brief", effort=None):
        self.stage = "providers" if text.strip() == "/model" else "prompt"
        return {"ok": True, "sent": True}

    def send_key(self, handle, key):
        if key == "down" and self.stage == "providers":
            self.cursor = (self.cursor + 1) % len(self.providers)
        elif key == "enter" and self.stage == "providers":
            self.stage = "models"
        elif key == "escape":
            self.stage = "providers" if self.stage == "models" else "prompt"
        return {"ok": True}

    def read_tail(self, handle, lines=40):
        if self.stage == "providers":
            rows = "\n".join(
                f"│ {'❯' if i == self.cursor else ' '} {name} ({len(models)} models) │"
                for i, (name, models) in enumerate(self.providers))
            return "╭─ Model Picker — Select Provider ─╮\n│ Current: MiniMax-M3 on MiniMax │\n" + rows
        if self.stage == "models":
            name, models = self.providers[self.cursor]
            rows = "\n".join(f"│ {'❯' if i == 0 else ' '} {model} │" for i, model in enumerate(models))
            return (f"╭─ Model Picker — {name} ─╮\n│ Select a model ({len(models)} available) │\n"
                    + rows + "\n│ ← Back │\n│ Cancel │")
        return "prompt"


def test_calibrate_hermes_walks_every_provider_and_replaces_old(store, monkeypatch, tmp_path):
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    monkeypatch.setenv("OBSERVATORY_HERMES_CONFIG", str(tmp_path / "no-hermes-config.yaml"))
    # The settles live with the code that WAITS on them (calibration.probes) — patching the
    # facade re-export would leave the probe reading its own module global and this test would
    # silently go back to sleeping 1.5s per picker.
    monkeypatch.setattr(calib.probes, "_PICKER_SETTLE_S", 0)
    monkeypatch.setattr(calib.probes, "_CODEX_MOVE_SETTLE_S", 0)
    t = _HermesPickerSim()
    r = calib.calibrate("hermes", transport=t)
    assert r.ok and r.models == ["MiniMax-M3", "MiniMax-M2.7", "Claude Sonnet 4.6"]
    assert r.observed["models_by_provider"]["MiniMax"] == ["MiniMax-M3", "MiniMax-M2.7"]
    assert r.observed["duplicate_ids"] == ["MiniMax-M3"]
    assert "listed under more than one provider" in r.note
    entry = _raw(store)["agents"]["hermes"]
    assert entry["models"] == r.models
    assert t.closed == ["fake:hermes"]


def test_calibrate_kimi_observed_or_nothing(store, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = _FakeTransport({"/model": _fx("kimi_none.txt")})
    r = calib.calibrate("kimi", transport=t)
    assert r.ok and r.models == []
    assert r.observed["surface_seen"] is False          # honest 'nothing observed', never a fake list


def test_calibrate_antigravity_walks_every_rows_own_slider(store, monkeypatch):
    """antigravity 1.5.11: the effort slider belongs to the HIGHLIGHTED row and differs per model
    (only Gemini 4 Hydrogen has xhigh; Orchestrator and GPT-OSS have none), so the probe walks every
    row. It starts on the (current) row mid-list and the list wraps — the stored order must still be
    the picker's. A row that cannot be selected is left out, and nothing is ever committed."""
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = sims.AgyPickerSim(cursor=3)
    r = calib.calibrate("antigravity", transport=t)
    assert r.ok and r.stored, r.error
    want = [n for n in sims.AGY_ROWS if n not in sims.AGY_UNSELECTABLE]
    assert r.models == want
    assert r.efforts_by_model == {n: sims.AGY_ROWS[n] for n in want}
    assert r.efforts == ["low", "medium", "high", "xhigh"]            # the union
    assert r.observed["unselectable"] == ["Gemini 4 Carbon"]
    assert r.observed["no_effort_slider"] == ["Orchestrator (Argon)", "GPT-OSS 120B (Medium)"]
    stored = _raw(store)["agents"]["antigravity"]
    assert stored["efforts_by_model"]["Orchestrator (Argon)"] == []    # → effort clamps to auto
    assert "Search:" not in stored["models"]
    assert t.committed is None and "enter" not in t.keys              # nothing selected
    assert t.closed == ["sim:antigravity"]


@pytest.mark.parametrize("cursor", [0, 5, 7])
def test_calibrate_antigravity_scrolling_picker_reads_every_row(store, monkeypatch, cursor):
    """A short pane shows ``[1–6 of 8 items]``: one screen holds 6 of the 8 models. The walk reads
    the cursor's row after each Down, so the rows off screen are reached too, in picker order."""
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = sims.AgyPickerSim(cursor=cursor, window=6, unselectable=())
    r = calib.calibrate("antigravity", transport=t)
    assert r.ok, r.error
    assert r.models == list(sims.AGY_ROWS)
    assert r.efforts_by_model["Gemini 4 Hydrogen"] == ["low", "medium", "high", "xhigh"]


@pytest.mark.parametrize("knobs", [
    {"stale_reads": 1}, {"stale_reads": 3}, {"torn_reads": 1}, {"torn_reads": 2},
    {"window": 6, "counter_above": True}, {"window": 3, "page_jump": True},
    {"transcript": "  low   medium   high   xhigh   max"},       # an effort-like transcript row
])
def test_calibrate_antigravity_survives_a_lagging_or_odd_picker(store, monkeypatch, knobs):
    """Audit 2026-11-18: one stale frame ended the walk early and stored one model; a torn frame
    (cursor moved, slider not yet) filed Hydrogen's xhigh under Orchestrator; a page-jump scroll
    rotated the order. The walk reads until the frame holds still with the cursor on a new row,
    and takes the list's top from the picker itself."""
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = sims.AgyPickerSim(cursor=3, unselectable=(), **knobs)
    r = calib.calibrate("antigravity", transport=t)
    assert r.ok and r.stored, r.error
    assert r.models == list(sims.AGY_ROWS)
    assert r.efforts_by_model == sims.AGY_ROWS


@pytest.mark.parametrize("knobs,why", [
    ({"refuse_down_at": 5}, "refused"),
    ({"wrap": False}, "did not move"),
    ({"stale_reads": 99}, "did not move"),
    ({"rows": {"A": ["low"], "B": ["low"], "A ": ["high"], "C": []}}, "twice"),   # duplicate name
    ({"window": 3, "stale_reads": 99}, "did not move"),
])
def test_an_incomplete_antigravity_walk_stores_nothing(store, monkeypatch, knobs, why):
    """A refused Down, a list that clamps instead of wrapping, a frame that never moves, or a walk
    short of the picker's own row count stores NOTHING — the old list survives."""
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"].get("antigravity")
    t = sims.AgyPickerSim(cursor=1, unselectable=(), **knobs)
    r = calib.calibrate("antigravity", transport=t)
    assert not r.ok and not r.stored and why in r.error, r.error
    assert _raw(store)["agents"].get("antigravity") == before
    assert t.committed is None and t.closed == ["sim:antigravity"]


def test_the_last_switch_model_header_is_the_live_picker():
    stale = "Switch Model\n> Old Model\nKeyboard: ↑/↓ Navigate  enter Select  esc Go Back\n"
    live = _fx("antigravity_1.5.11_model.txt")
    rows = panes.agy_picker_rows(stale + live)
    assert "Old Model" not in [n for n, _c in rows] and len(rows) == 8


def test_antigravity_1_5_11_picker_screens_parse():
    """The live 1.5.11 screens: the Search box and its underline are not models; each screen's
    slider is the HIGHLIGHTED row's; a row whose footer lacks 'enter Select' is not selectable."""
    from conveyor_engine.calibration import probes
    s = _fx("antigravity_1.5.11_model.txt")
    rows = panes.agy_picker_rows(s)
    assert [n for n, _c in rows] == [
        "Gemini 4 Argon", "Gemini 4 Hydrogen", "Orchestrator (Argon)", "Gemini 3.8 Flash",
        "Claude Opus 5.5", "Claude Sonnet 5.5", "GPT-OSS 120B (Medium)", "Gemini 4 Carbon"]
    assert [n for n, c in rows if c] == ["Gemini 4 Hydrogen"]
    assert calib.parse_antigravity_efforts(s) == ["low", "medium", "high", "xhigh"]
    assert probes._agy_row_selectable(s)
    no_slider = _fx("antigravity_1.5.11_model_no_slider.txt")
    assert calib.parse_antigravity_efforts(no_slider) == []
    assert len(panes.agy_picker_rows(no_slider)) == 8
    unsel = _fx("antigravity_1.5.11_model_unselectable.txt")
    assert not probes._agy_row_selectable(unsel)
    assert "Unavailable · Gemini 4 Carbon" in unsel                  # the live detail line…
    assert [n for n, _c in panes.agy_picker_rows(unsel)] == [n for n, _c in rows]   # …is no row


def test_calibrate_codex_walks_every_models_reasoning_stage(store, monkeypatch):
    """Codex is a PANE probe now (no `codex debug models`) — and it must read stage 2 PER MODEL.

    The reasoning levels differ (ultra only on sol/terra), and that map is load-bearing: train_store
    validates a card's effort against it and the board narrows the selector with it. A probe that
    read the current model's levels and applied them to all six would hand gpt-5.4-mini an `ultra`
    it does not have — a fabricated capability under a success stamp.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = sims.CodexPickerSim()
    r = calib.calibrate("codex", transport=t)
    assert r.ok and r.stored, r.error
    assert r.models == list(sims.CODEX_EBM)
    assert r.efforts_by_model == sims.CODEX_EBM                 # every model's OWN levels
    assert r.efforts == ["low", "medium", "high", "xhigh", "max", "ultra"]   # the union
    assert _raw(store)["agents"]["codex"]["efforts_by_model"]["gpt-5.4-mini"] == \
        ["low", "medium", "high", "xhigh"]                      # …and NOT ultra
    assert t.committed is None                                  # Esc, never Enter: no model switched
    assert t.closed == ["sim:codex"]                            # zero pane leaks


def test_calibrate_codex_survives_an_esc_that_closes_the_whole_picker(store, monkeypatch):
    """The walk Escapes once per model. Codex's footer says 'esc to go back' (one stage) — but the
    probe must not HINGE on that reading: if Esc drops it at the prompt, it reopens `/model` and
    carries on. The reopen only ever fires from a clean prompt, never into an open picker."""
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = sims.CodexPickerSim(esc_closes_all=True)
    r = calib.calibrate("codex", transport=t)
    assert r.ok and r.stored, r.error
    assert r.efforts_by_model == sims.CODEX_EBM          # the same complete map, the hard way
    assert t.opens > 1, "the probe never had to reopen the picker — the recovery path went untested"
    assert t.committed is None                          # still nothing switched


def test_calibrate_codex_clears_the_open_needs_calibration_window(store, monkeypatch):
    """The operator calibrates codex because /train screamed "needs calibration" — a STORED result
    must put that window away, or it stays up until someone finds the ✕ (seen live 2026-10-02: the
    board kept screaming lane 3 after the calibration landed). A FAILED probe stores nothing and
    resolves nothing, so the window stays."""
    from conveyor_engine import panel_error_antigravity as panel_error
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    panel_error.record(kind="model_no_match", detail="x", runtime="codex", model="gpt-5.5", lane=3)
    panel_error.record(kind="model_no_match", detail="y", runtime="claude", model="opus", lane=2)

    bad = calib.calibrate("codex", transport=sims.CodexPickerSim(no_stage2_for=["gpt-5.4"]))
    assert not bad.stored and panel_error.read(3)                # nothing stored → still open

    ok = calib.calibrate("codex", transport=sims.CodexPickerSim({"gpt-6.0": ["high"]}))
    assert ok.ok and ok.stored, ok.error
    assert panel_error.read(3) is None                           # codex's window: put away
    assert panel_error.read(2)["detail"] == "y"                  # another runtime's: untouched


def test_calibrate_codex_incomplete_walk_stores_nothing(store, monkeypatch):
    """One model whose reasoning screen never opens ⇒ NOTHING is stored (the HARD RULE).

    A partial efforts_by_model is not a smaller truth, it is a wrong one: the missing model would
    keep whatever the OLD config said while its siblings got fresh lists.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"]["codex"]["models"]
    t = sims.CodexPickerSim(no_stage2_for=["gpt-5.4"])
    r = calib.calibrate("codex", transport=t)
    assert not r.ok and not r.stored
    assert "gpt-5.4" in r.error and "INCOMPLETE" in r.error
    assert r.models is None and r.efforts_by_model is None
    assert _raw(store)["agents"]["codex"]["models"] == before   # the old list survives
    assert t.closed == ["sim:codex"]                            # …and the pane is still cleaned up


def test_calibrate_qwen_scrolls_the_whole_window_not_just_the_first_screen(store, monkeypatch):
    """Qwen's picker is a 10-row WINDOW over 25 rows. The probe must walk it, not read screen one.

    A first-screen parse would store 10 of 25 models under a `calibrated_at` success stamp — a real
    but INCOMPLETE catalog, which is the same quiet lie as a stale one.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = sims.QwenPickerSim()                                    # 25 rows, 6 of them duplicate ids
    r = calib.calibrate("qwen", transport=t)
    assert r.ok and r.stored, r.error
    assert len(r.models) == 19                                  # 25 rows → 19 unique ids
    assert r.models[:3] == ["model-1", "model-2", "model-3"] and r.models[-1] == "model-19"
    assert r.observed["duplicate_ids"]                          # the dupes stay visible as evidence
    assert len(r.observed["rows"]) == 25                        # …and every ROW is carried
    assert r.efforts == ["low", "medium", "high", "xhigh", "max"]   # qwen HAS an effort axis
    assert t.closed == ["sim:qwen"]


def test_calibrate_qwen_refuses_a_picker_that_cannot_prove_the_lists_end(store, monkeypatch):
    """THE PARTIAL-CATALOG TRAP. A picker that renders rows but never scrolls looks complete:
    the rows collected are a contiguous 1..10, with no gaps to find. It is a PREFIX of 25.

    Completeness is therefore proved by NAVIGATION — walking the cursor until the picker itself
    wraps (or stops) — not by the rows looking tidy. Without that proof: store nothing.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"]["qwen"]["models"]
    t = sims.QwenPickerSim(scroll=False, cursor=1)              # the window never follows the cursor
    r = calib.calibrate("qwen", transport=t)
    assert not r.ok and not r.stored
    assert "did not PROVE a complete list" in r.error
    assert _raw(store)["agents"]["qwen"]["models"] == before    # the old list survives
    assert t.closed == ["sim:qwen"]


def test_calibrate_qwen_two_dropped_keypresses_cannot_stamp_a_partial_catalog(store, monkeypatch):
    """ROUND-3 REGRESSION (auditor found it; tester reproduced it live).

    The cursor starts on row 1 — an utterly ordinary state: it is simply the operator whose current
    model is FIRST in the picker — and TWO Down presses are dropped at row 10, the window edge. That
    edge is the most lag-prone press in the walk: it is the one that forces the TUI to scroll and
    repaint.

    The old walk read "the cursor is on a row I have already visited" as "the list ends here", which
    CONFLATED a stall with a wrap. All three completeness checks then passed — visited == {1..10},
    the numbers were contiguous, the ending said list-end — and 10 of 25 models were STORED with a
    calibrated_at stamp and no error. Two dropped keypresses.

    A stall is now retried, never believed. The walk must recover and store all 25 rows.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = sims.QwenPickerSim(cursor=1, drop_at=10, drop_presses=2)
    r = calib.calibrate("qwen", transport=t)
    assert r.ok and r.stored, r.error
    assert len(r.observed["rows"]) == 25, "a dropped keypress silently truncated the catalog"
    assert len(r.models) == 19
    # the rows BEYOND the stall are really there (rows 20-25 are duplicate ids, by design)
    assert r.observed["rows"]["19"] == "model-19" and "25" in r.observed["rows"]


def test_calibrate_qwen_a_cursor_that_never_moves_again_stores_nothing(store, monkeypatch):
    """…and when the stall is NOT transient, the walk gives up and stores NOTHING.

    This is the other half of the same rule: a stall is never evidence. Retried patiently, then
    refused — never read as "the list ends here", which is what would publish 10 of 25.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"]["qwen"]["models"]
    t = sims.QwenPickerSim(cursor=1, drop_at=10, drop_presses=9999)   # the picker dies at the edge
    r = calib.calibrate("qwen", transport=t)
    assert not r.ok and not r.stored
    assert "did not PROVE a complete list" in r.error and "cursor stopped moving" in r.error
    assert _raw(store)["agents"]["qwen"]["models"] == before


def test_calibrate_qwen_refuses_a_picker_that_stops_instead_of_wrapping(store, monkeypatch):
    """A picker that STOPS at the last row cannot prove where its list ends — so we refuse.

    This is deliberate, and it is the round-3 lesson taken to its conclusion: a cursor that stopped
    and a keypress that was dropped are THE SAME OBSERVATION. The probe cannot corroborate its way
    out either — the extra presses it would use to test the edge can be dropped just as easily, which
    is exactly how two dropped presses stamped a partial catalog. Qwen's picker WRAPS (live-proved),
    so the ring closes in reality; if a future qwen stops wrapping, this fails LOUDLY and a human
    re-derives the walk, instead of the probe quietly publishing a prefix of the list.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"]["qwen"]["models"]
    t = sims.QwenPickerSim(wrap=False, cursor=4)
    r = calib.calibrate("qwen", transport=t)
    assert not r.ok and not r.stored
    assert _raw(store)["agents"]["qwen"]["models"] == before


def test_calibrate_qwen_a_single_row_picker_proves_nothing_and_stores_nothing(store, monkeypatch):
    """ROUND-4 (auditor): the one-row exception is GONE, and its removal is the point.

    It read "the picker rendered exactly one row and the cursor will not move" as "the list has one
    row" — resting on the inference that a 25-row list cannot render one row in a 34-row pane. But the
    capture carries NO witness of the total or of the window SIZE, so a rendered row count cannot PROVE
    a list length: a 25-model backend behind a one-row window with a stalled cursor stored exactly one
    model under a success stamp — the same partial-catalog lie in the smallest possible hat.

    THE COST IS REAL AND IT IS ACCEPTED: an operator with a single configured model now gets an honest
    error instead of a lucky guess. That is a far smaller harm than any operator getting a silently
    truncated catalog. If qwen ever renders a total (a count, a scrollbar), that is the structural
    witness the exception needed, and it can come back — resting on the screen, not on our assumptions.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"]["qwen"]["models"]
    r = calib.calibrate("qwen", transport=sims.QwenPickerSim(["only-model"], cursor=1))
    assert not r.ok and not r.stored
    assert _raw(store)["agents"]["qwen"]["models"] == before


def test_calibrate_qwen_a_reversed_redraw_is_not_a_wrap(store, monkeypatch):
    """ROUND-4 REGRESSION (auditor, by inspection — a KEY-drop sweep could never have found it).

    Requiring the cursor to have MOVED onto a VISITED row was still too loose: it accepted movement
    onto ANY visited row. A stale or reversed redraw at the window edge reports 10 → 9 — the cursor
    "moved" onto a row it had already been on — so the walk called it a WRAP, every completeness check
    passed, and rows 1..10 of 25 were stored. The partial-catalog lie again, arriving through a FRAME
    artifact instead of a dropped key.

    A ring is closed when it returns to WHERE IT STARTED, not when it revisits an arbitrary row.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"]["qwen"]["models"]
    # the walk starts on row 1; once the cursor reaches row 11 the pane keeps painting it on row 9.
    t = sims.QwenPickerSim(cursor=1, lie_at=11, lie_shows=9, lie_frames=9999)
    r = calib.calibrate("qwen", transport=t)
    assert not r.ok and not r.stored, "a reversed redraw was accepted as a wrap"
    assert _raw(store)["agents"]["qwen"]["models"] == before   # NOT the 10-row prefix
    assert "did not PROVE a complete list" in r.error


def test_calibrate_qwen_a_dropped_press_on_the_START_row_is_not_a_wrap(store, monkeypatch):
    """The door the round-4 rule nearly left open, found while writing its own regression test.

    Once "the ring closes on `start`" is the proof, a keypress DROPPED while the cursor sits on the
    start row renders identically to the ring closing on it — the cursor is on `start` either way. So
    a wrap requires MOVEMENT onto start, not merely being on it. Otherwise a single dropped press at
    the very first step would have published the first window as the whole catalog: the round-3 lie,
    coming back through the one row the new rule still had a door into.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"]["qwen"]["models"]
    t = sims.QwenPickerSim(cursor=1, drop_at=1, drop_presses=9999)   # never leaves the start row
    r = calib.calibrate("qwen", transport=t)
    assert not r.ok and not r.stored
    assert _raw(store)["agents"]["qwen"]["models"] == before
    assert "cursor stopped moving" in r.error


@pytest.mark.parametrize("fires_at,would_have_stored", [(11, 10), (12, 11), (15, 14), (20, 19)])
def test_calibrate_qwen_a_replayed_opening_frame_cannot_forge_the_closed_ring(
        fires_at, would_have_stored, store, monkeypatch):
    """ROUND-5 REGRESSION — THE FOURTH COSTUME (auditor by inspection, tester by simulation).

    A lagging pty REPLAYS the OPENING render: the one frame in which the cursor sat, by definition, on
    the row the walk STARTED on. Served once after the cursor has moved past the first window, it hands
    the walk the exact cursor value that is its only proof of a closed ring — and it beat ALL THREE
    checks, including the ``visited == set(numbers)`` cross-check that caught the earlier costumes,
    because at the instant that frame arrives every row RENDERED has also been STOOD ON. It stamped
    10 of 25 (fired at row 11), 11 of 25 (12), 14 of 25 (15), 19 of 25 (20) — each with a
    ``calibrated_at`` and no error. Fire it at row 10 and it is correctly refused; ONE PRESS LATER the
    sets line up and the door opens. That is how narrow it was.

    IT ALSO DISPROVED THE SAFETY CLAIM THE LAST ROUND RESTED ON — "a re-read cannot manufacture the
    wrap evidence because it cannot move the cursor". It never needed to: the evidence IS an
    observation, so any frame that SHOWS the value manufactures the proof. Privileging ``start`` is
    exactly what made ``start`` worth forging.

    The fix is the asymmetry that is actually true, and it is about TIME, not keys: a STALE frame
    RESOLVES (the cursor is really on row 11, and the next read says so), while a GENUINE wrap PERSISTS
    (no key is sent, so the cursor really is on ``start`` and stays there). So the wrap is CONFIRMED
    across frames, and one frame can never establish it.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"]["qwen"]["models"]
    t = sims.QwenPickerSim(cursor=1, replay_opening_at=fires_at, replay_frames=1)
    r = calib.calibrate("qwen", transport=t)
    # The walk must NOT be fooled. It may finish HONESTLY (the confirmation re-read resolves the stale
    # frame and the walk carries on to the real wrap — which is what it now does) or REFUSE. What it
    # may never do is publish the truncated catalog the forged wrap would have handed it.
    #
    # ROWS, not model count, is the assertion that means something here: the fixture's 25 rows carry
    # only 19 UNIQUE ids, so "19 models" is ALSO the honest answer — the row count is the only figure
    # that separates a complete walk from the forgery fired at row 20.
    stored = _raw(store)["agents"]["qwen"]["models"]
    if r.ok:
        assert len(r.observed["rows"]) == 25, (
            f"a replayed opening frame forged the closed ring: stored {would_have_stored} of 25 rows")
        assert stored == r.models
    else:
        assert stored == before and not r.stored


@pytest.mark.parametrize("persists", [2, 5, 999])
def test_calibrate_qwen_a_stale_frame_cannot_outlast_the_wrap_challenge(persists, store, monkeypatch):
    """THE REGRESSION THAT KILLED PASSIVE CONFIRMATION (via gpt-5.6-sol, 2026-07-11).

    Round 5 answered the forged ring by CONFIRMING the wrap across re-reads: "a stale frame resolves, a
    genuine wrap persists". That is a TIMING assumption, not a proof — and it is beaten by simply
    OUTLASTING it. A frame replaying the opening render for longer than the re-read budget was accepted
    as a confirmed wrap and stored 10 of 25 rows. On a heavily loaded box (the condition the whole path
    exists for) a render that lags past a 1.5s budget is ordinary, not exotic.

    No amount of LOOKING can establish something a stale frame is already showing you. So the ring is
    now proved by an ACTION: on a candidate return to the starting row, the walk takes ONE more step and
    demands the cursor answer with the row it stepped to the FIRST time it left `start` (recorded live,
    never assumed). A replayed frame can SHOW the starting row for as long as it likes; it cannot make
    the cursor RESPOND to a keypress we just sent. The challenge key is never resent — it may already
    have been processed — so an unanswered challenge stores NOTHING.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"]["qwen"]["models"]
    t = sims.QwenPickerSim(cursor=1, replay_opening_at=11, replay_frames=persists)
    r = calib.calibrate("qwen", transport=t)
    assert not r.ok and not r.stored, "a stale frame outlasted the challenge and forged the ring"
    assert _raw(store)["agents"]["qwen"]["models"] == before      # never the 10-row prefix


def test_calibrate_qwen_a_genuine_wrap_answers_the_challenge(store, monkeypatch):
    """…and the challenge must not cost us the real thing: a cursor GENUINELY back on the starting row
    answers it — one more step lands on the row it first stepped to — so an honest walk still closes."""
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    r = calib.calibrate("qwen", transport=sims.QwenPickerSim(cursor=4))
    assert r.ok and r.stored, r.error
    assert len(r.observed["rows"]) == 25 and len(r.models) == 19


def test_qwen_cursor_row_reads_the_LIVE_picker_not_a_remnant_above_it():
    """ROUND-5 (auditor): the MECHANISM. A pty capture is a SCREEN, not an event — the tail of an
    earlier render can still be sitting ABOVE the live box, and both carry a header and a cursor.
    Scanning top-down answered with the OLD cursor, which is what makes the whole stale-frame class
    reachable. The cursor is now read off the LAST picker block: the one we are actually driving.
    """
    remnant = _fx("qwen_model.txt")                      # an earlier render: cursor on row 4
    live = _fx("qwen_model_scrolled.txt")                # the live box: cursor on row 24
    assert calib.qwen_cursor_row(remnant + "\n" + live) == 24
    # …and the ROWS come from the live box too, not the stale one above it.
    assert sorted(calib.parse_qwen_model_picker(remnant + "\n" + live)) == list(range(15, 25))


def test_calibrate_qwen_survives_a_remnant_render_above_the_live_picker(store, monkeypatch):
    """The same thing end to end: every capture carries the opening render above the live box."""
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    r = calib.calibrate("qwen", transport=sims.QwenPickerSim(cursor=1, remnant_above=True))
    stored = _raw(store)["agents"]["qwen"]["models"]
    assert len(stored) != 10, "the remnant's cursor was read as the live one"
    if r.ok:
        assert len(r.observed["rows"]) == 25


def test_calibrate_qwen_survives_a_loaded_box(store, monkeypatch):
    """ROUND-4 REGRESSION (tester, by loading the machine): the walk must FINISH on a busy box.

    Idle it was 10/10; with eight CPU spinners it was 0/4, dying around row 22 — one press short of
    the wrap — on 'cursor-lost'/'picker-gone'. The cause was an asymmetry: a stalled KEYPRESS was
    retried patiently, but ONE half-drawn FRAME was fatal. Both are transients of the same kind, and
    under load the render lags into exactly such frames. A busy box is the NORMAL condition for a tool
    whose whole job is to serve a machine running agent panes.

    A re-read is an OBSERVATION, not an action: it cannot move the cursor, so it cannot manufacture
    the wrap evidence — which is why this is safe where a keypress retry would not be.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = sims.QwenPickerSim(cursor=1,
                           bad_frames=2,            # two unparseable captures (mid-repaint)
                           no_cursor_frames=2,      # two painted before the cursor glyph landed
                           lie_at=11, lie_shows=9, lie_frames=2)   # two frames one redraw behind
    r = calib.calibrate("qwen", transport=t)
    assert r.ok and r.stored, r.error
    assert len(r.observed["rows"]) == 25, "a transient bad frame truncated the catalog"
    assert len(r.models) == 19


def test_calibrate_qwen_a_permanently_unreadable_pane_still_refuses(store, monkeypatch):
    """…and the re-reads are PATIENCE, not credulity: frames that never become readable end the walk
    with nothing stored. Re-reading rides out a transient; it does not invent a list."""
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"]["qwen"]["models"]
    r = calib.calibrate("qwen", transport=sims.QwenPickerSim(cursor=1, bad_frames=9999))
    assert not r.ok and not r.stored
    assert _raw(store)["agents"]["qwen"]["models"] == before


def test_calibrate_qwen_effort_failure_stores_nothing(store, monkeypatch):
    """Qwen HAS an effort axis, so failing to READ it is a failure — never an honest `efforts: []`.

    Storing [] here would not be "no effort axis observed", it would DELETE a real capability.
    """
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    before = _raw(store)["agents"]["qwen"]["models"]
    t = sims.QwenPickerSim(efforts=[])                          # /effort renders no rows
    r = calib.calibrate("qwen", transport=t)
    assert not r.ok and not r.stored
    assert _raw(store)["agents"]["qwen"]["models"] == before


def test_calibrate_unknown_agent_is_error():
    r = calib.calibrate("bogus")
    assert not r.ok and "unknown agent" in r.error


# ============================================================ API route
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    (tmp_path / "train").mkdir(parents=True)
    (tmp_path / "train" / "agent_config.json").write_text(
        json.dumps({"agents": {"claude": {"models": ["opus"], "efforts": []}}}), encoding="utf-8")
    from starlette.testclient import TestClient
    import app as appmod
    return TestClient(appmod.app)


def test_api_unknown_agent_400(client):
    r = client.post("/api/train/calibrate/bogus")
    assert r.status_code == 400
    assert not r.json()["ok"]


def test_api_calibrates_while_a_departure_is_live(client, monkeypatch):
    """A live run is no guard: calibration touches only its own scratch pane."""
    from conveyor_engine import runlock, calibration
    monkeypatch.setattr(runlock, "peek", lambda: {"pid": 1, "run_id": "live"})
    fake = calibration.CalibrationResult(agent="claude", models=["opus"], efforts=["high"],
                                         calibrated_at="2026-10-01T12:00:00+03:00", stored=True)
    monkeypatch.setattr(calibration, "calibrate", lambda agent: fake)
    r = client.post("/api/train/calibrate/claude")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_api_happy_path_returns_result(client, monkeypatch):
    from conveyor_engine import runlock, calibration
    monkeypatch.setattr(runlock, "peek", lambda: None)
    fake = calibration.CalibrationResult(agent="claude", models=["fable", "opus"], efforts=["high"],
                                         calibrated_at="2026-07-10T12:00:00+03:00", stored=True)
    monkeypatch.setattr(calibration, "calibrate", lambda agent: fake)
    r = client.post("/api/train/calibrate/claude")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] and d["models"] == ["fable", "opus"] and d["stored"] is True


def test_kimi_picker_driver_reads_and_plans(monkeypatch):
    # The DEPARTURE side (conveyor_engine.panes): the two-step /model picker driver's pure parts —
    # reading the picker, the plan, and the board-preview steps. (The live keystroke navigation is
    # proven end-to-end on a real pane; here we pin parse + plan.)
    from conveyor_engine import panes
    screen = _fx("kimi_model.txt")
    monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=45: screen)
    p = panes._kimi_read_picker("sid")
    assert p["cursor"] == "K3"                         # the ❯ / ← current row
    assert p["models"] == ["K2.7 Coding", "K2.7 Coding Highspeed", "K3"]
    assert p["eff_cur"] == "high" and p["eff_opts"] == ["low", "high", "max"]
    assert panes.kimi_picker_plan({"model": "K3", "effort": "low"}) == {"model": "K3", "effort": "low"}
    assert panes.kimi_picker_plan({"model": "auto", "effort": "auto"}) is None
    assert panes._kimi_preview_steps({"model": "K3", "effort": "low"}) == ["/model ↑↓ K3", "/model ←→ low"]


def test_calibrate_hermes_keeps_the_operators_local_router_aliases_first(store, monkeypatch, tmp_path):
    """Aliases whose provider is a loopback endpoint (the llmr router) are /model-switchable but
    not picker rows: calibration must put them first and set the /model {model} setup line."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "providers:\n"
        "  local-llm: {api: 'http://127.0.0.1:8700/v1'}\n"
        "  cloudy: {api: 'https://api.example.com/v1'}\n"
        "model_aliases:\n"
        "  local-small: {model: llamacpp-qwen35-2b, provider: local-llm}\n"
        "  local-qwen: {model: strata-qwen38, provider: local-llm}\n"
        "  local-deepseek: {model: offload-deepseek-v41, provider: local-llm}\n"
        "  remote: {model: big, provider: cloudy}\n", encoding="utf-8")
    monkeypatch.setenv("OBSERVATORY_HERMES_CONFIG", str(cfg))
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    monkeypatch.setattr(calib.probes, "_PICKER_SETTLE_S", 0)
    monkeypatch.setattr(calib.probes, "_CODEX_MOVE_SETTLE_S", 0)
    r = calib.calibrate("hermes", transport=_HermesPickerSim())
    assert r.ok
    assert r.models[:3] == ["local-small", "local-qwen", "local-deepseek"] and "remote" not in r.models
    assert r.models[3:] == ["MiniMax-M3", "MiniMax-M2.7", "Claude Sonnet 4.6"]
    assert r.observed["local_aliases"] == ["local-small", "local-qwen", "local-deepseek"]
    entry = _raw(store)["agents"]["hermes"]
    assert entry["models"] == r.models
    assert entry["setup_template"] == ["/model {model}", "/reasoning {effort}"]
    # efforts: Hermes' own levels for any model; local aliases narrowed to their engine's levels
    # (DeepSeek's offload engine 400s on `medium`); an engine with no known set keeps the flat list.
    assert entry["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert entry["efforts_by_model"] == {"local-qwen": ["low", "medium", "high"],
                                         "local-deepseek": ["low", "high", "max"]}


def test_hermes_departure_types_the_cards_effort_and_omits_auto():
    """The card's effort reaches a Hermes pane with no hand typing: `/reasoning <level>` after
    `/model`; `auto` drops the line so Hermes keeps its configured level."""
    from conveyor_engine.calibration import hermes_local
    cfg = {"agents": {"hermes": {"setup_template": list(hermes_local.SETUP_TEMPLATE)}}}
    lines = panes.resolve_setup_lines({"agent": "hermes", "model": "local-deepseek", "effort": "max"}, cfg)
    assert lines == ["/model local-deepseek", "/reasoning max"]
    assert panes.resolve_setup_lines({"agent": "hermes", "model": "local-qwen", "effort": "auto"}, cfg) \
        == ["/model local-qwen"]


def test_hermes_local_aliases_missing_or_bad_config_is_empty(tmp_path, monkeypatch):
    from conveyor_engine.calibration import hermes_local
    assert hermes_local.local_aliases(tmp_path / "missing.yaml") == []
    bad = tmp_path / "bad.yaml"
    bad.write_text(": : :\n", encoding="utf-8")
    assert hermes_local.local_aliases(bad) == []


# LIVE-CAPTURED 2026-11-11 (codex calibrate evidence): the first display name with a SPACE.
# The catalog slug is ``gpt-6.1-terra``; the old first-word rule filed it as ``gpt-6.1``.
_CODEX_TERRA_STAGE1 = """\
  Select Model and Effort
  Access legacy models by running codex -m <model_name> or in your config.toml

› 1. GPT-6.1-Sol (current)  Latest workhorse model for coding and everyday work.
  2. GPT-6-Astra            Frontier model for complex coding, research, and real-world work.
  3. GPT-6.1 Terra          GPT-6.1 Terra Codex model.
  4. GPT-6-Sol              Previous generation workhorse model.

  Press enter to select reasoning effort, or esc to dismiss.
"""
_CODEX_TERRA_STAGE2 = """\
  Select Reasoning Level for GPT-6.1 Terra

  1. Low               Fast responses with lighter reasoning
› 2. Medium (default)  Balances speed and reasoning depth for everyday tasks
  3. High              Greater reasoning depth for complex problems

  enter default · s session · esc back
"""


def test_codex_display_name_with_space_maps_to_catalog_slug():
    assert calib.parse_codex_model_picker(_CODEX_TERRA_STAGE1) == [
        "gpt-6.1-sol", "gpt-6-astra", "gpt-6.1-terra", "gpt-6-sol"]
    d = calib.parse_codex_reasoning_picker(_CODEX_TERRA_STAGE2)
    assert d["model"] == "gpt-6.1-terra"          # stage 2 must agree with stage 1, or the walk refuses
    assert d["efforts"] == ["low", "medium", "high"]


def test_antigravity_1_5_12_planner_line_is_no_model():
    """antigravity 1.5.12 (live 2026-11-19): with the cursor on Orchestrator the picker draws
    ``Planner   [Neon]    Argon`` under the list (``←/→/tab Planner`` in the hint). The old scan
    read it as a tenth model, so the walk said "walked 9 rows but the picker has 10" and the
    operator's CALIBRATE stored nothing -- Gemini 4 Neon never reached the settings page."""
    s = _fx("antigravity_1.5.12_model_planner.txt")
    rows = panes.agy_picker_rows(s)
    assert [n for n, _c in rows] == [
        "Gemini 4 Neon", "Gemini 4 Argon", "Gemini 4 Hydrogen", "Orchestrator", "Gemini 3.8 Flash",
        "Claude Opus 5.5", "Claude Sonnet 5.5", "GPT-OSS 120B (Medium)", "Gemini 4 Carbon"]
    assert [n for n, c in rows if c] == ["Orchestrator"]
    assert calib.parse_antigravity_efforts(s) == []


def test_calibrate_antigravity_1_5_12_stores_neon(store, monkeypatch):
    sims.no_settle(monkeypatch)
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", "/tmp")
    t = sims.AgyPickerSim(sims.AGY_ROWS_1_5_12, cursor=2, planners=sims.AGY_PLANNERS_1_5_12)
    r = calib.calibrate("antigravity", transport=t)
    assert r.ok and r.stored, r.error
    want = [n for n in sims.AGY_ROWS_1_5_12 if n not in sims.AGY_UNSELECTABLE]
    assert r.models == want and r.models[0] == "Gemini 4 Neon"
    assert not any("Planner" in m for m in r.models)
    assert r.efforts_by_model["Orchestrator"] == []
    assert _raw(store)["agents"]["antigravity"]["models"] == want
    assert t.committed is None and "enter" not in t.keys
