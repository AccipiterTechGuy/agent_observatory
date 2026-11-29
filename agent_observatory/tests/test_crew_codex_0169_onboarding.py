"""Crew onboarding on codex 0.169.0, and the start flags a crew agent may carry (2026-11-18).

THE INCIDENT (crew 2026-11-18_0001, R8: claude + codex). The codex researcher never got its
brief: "the pane is showing a pop-up the suite does not recognise". There was no pop-up. The
readiness probe typed its sentinel ``zq7xk``; ~5 s after boot codex printed its weekly-limit
notice ABOVE the input box; the pop-up guard binds the machine's own draft to the box's context,
so the draft stopped being "the machine's", the probe's own C-u was refused, the sentinel stayed in
the box — and ``prepare_pane`` still said READY. Every send after that met a box holding text
nobody owned. Reproduced live on a throwaway codex pane with the real ``prepare_pane``.

Fixtures (``fixtures/popups/codex_0.169.0_*``) are REAL ptyd renders from that reproduction, paths
replaced with ``~/scratch/codex_scratch``:

* ``ready_before_notice`` / ``probe_before_notice`` / ``probe_after_notice`` — one pane, at the
  crew's own timing: idle box, the sentinel typed, the same box after the notice arrived;
* ``trust_prompt`` — codex 0.169.0's new "Folder access / Trust this folder?" menu, which the
  catalogue did not know (the old ``codex-trust-directory`` wording is gone).

Plus the operator nudge into a WORKING claude (half the message left in its box), and the
per-role model/effort a crew can now START an agent on (never a typed ``/model``, which claude
saves as the operator's global default).
"""
from __future__ import annotations

import asyncio
import pathlib
import types

import pytest

from common import popups
from crew import cli, drive, runtime_args, service
from observatory import actions, holo_terminal

_FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "popups"
_READY = (_FIX / "codex_0.169.0_ready_before_notice.txt").read_text(encoding="utf-8")
_BEFORE = (_FIX / "codex_0.169.0_probe_before_notice.txt").read_text(encoding="utf-8")
_AFTER = (_FIX / "codex_0.169.0_probe_after_notice.txt").read_text(encoding="utf-8")
_TRUST = (_FIX / "codex_0.169.0_trust_prompt.txt").read_text(encoding="utf-8")
_SENTINEL_ROW = "› zq7xk"
_PLACEHOLDER_ROW = "› Ask Codex to do anything"


# ------------------------------------------------------------------ the fixtures are what they say

def test_the_fixtures_hold_the_incident_sequence():
    assert _SENTINEL_ROW not in _READY and _PLACEHOLDER_ROW in _READY
    assert _SENTINEL_ROW in _BEFORE and "Heads up" not in _BEFORE
    assert _SENTINEL_ROW in _AFTER and "Heads up" in _AFTER and "weekly limit:" in _AFTER


# ------------------------------------------------------------------ the usage notice is not context

def test_the_usage_notice_does_not_change_the_drafts_context():
    """The exact incident: the machine's sentinel, before and after codex's notice landed."""
    assert popups.same_input_context(popups.input_context(_BEFORE), popups.input_context(_AFTER))
    v = popups.detect(_AFTER, "codex")
    assert v.state == "unknown" and v.draft == "zq7xk"     # a draft, as before
    assert popups.owns_draft(v, ["zq7xk"])                 # and still the machine's own


def test_an_idle_box_under_the_usage_notice_reads_no_popup():
    idle = _AFTER.replace(_SENTINEL_ROW, _PLACEHOLDER_ROW)
    assert popups.detect(idle, "codex").state == "none"
    assert popups.detect(_READY, "codex").state == "none"


@pytest.mark.parametrize("line", [
    "⚠ Heads up, you have less than 25% of your weekly limit left. Continue? (y/n)",
    "⚠ Heads up: your session will be moved. Run /status for a breakdown.",
    "⚠ weekly limit: 18% left · /status · press 1 to upgrade?",
    "Do you want to continue with less than 25% of your weekly limit left?",
    "⚠ Usage limit reached. Press enter to switch to a cheaper model",
    "› 1. Update now (runs `sh -c '…'`)",
    "Update available — install it now? [y/n]",
    "⚠ Heads up: your session will be moved.",
])
def test_a_line_that_asks_or_says_something_else_is_still_context(line):
    """Matched by words, but never a line that ASKS (a ?, y/n, a key or choice word, a numbered
    row) or one that names no usage limit and no update."""
    assert not popups.notice_line(line)
    now = _BEFORE.replace(_SENTINEL_ROW, f"{line}\n{_SENTINEL_ROW}")
    assert not popups.same_input_context(popups.input_context(_BEFORE), popups.input_context(now))


@pytest.mark.parametrize("line", [
    # the two codex 0.169.0 printed (live)
    "⚠ Heads up, you have less than 25% of your weekly limit left. Run /status for a breakdown.",
    "                                         ⚠ weekly limit: 18% left · /status",
    # the same notices REWORDED, as a later release may (operator: match by words, not sentence)
    "⚠ Heads up, you have less than 10% of your 5h limit left.",
    "⚠ You have used 90% of your 5-hour usage limit.",
    "Quota: 12% remaining this week",
    "⚠ Rate limit reached — it resets at 14:00",
    "⚠ Daily credits: 3 left",
    "✨ Update available! 0.170.0 -> 0.171.0",
    "A new version of Codex is out. Run npm i -g @openai/codex to update.",
    "See full release notes: https://github.com/openai/codex/releases/latest",
])
def test_cli_notices_are_matched_by_words(line):
    assert popups.notice_line(line)
    now = _BEFORE.replace(_SENTINEL_ROW, f"{line}\n{_SENTINEL_ROW}")
    assert popups.same_input_context(popups.input_context(_BEFORE), popups.input_context(now))


_BANNER_READY = (_FIX / "codex_0.169.0_update_banner_ready.txt").read_text(encoding="utf-8")


def _without_banner(screen: str) -> str:
    lines = screen.splitlines()
    top = next(i for i, ln in enumerate(lines) if ln.strip().startswith("╭"))
    end = next(i for i, ln in enumerate(lines) if ln.strip().startswith("╰"))
    return "\n".join(lines[:top] + lines[end + 1:])


def test_the_framed_update_banner_is_a_notice():
    """codex 0.169.0's real "✨ Update available!" box, landing above a box that holds the
    machine's typing, does not make that typing someone else's."""
    typed = _BANNER_READY.replace(_PLACEHOLDER_ROW, _SENTINEL_ROW)
    assert "Update available!" in typed and _SENTINEL_ROW in typed
    before = _without_banner(typed)
    assert popups.same_input_context(popups.input_context(before), popups.input_context(typed))
    assert popups.detect(_BANNER_READY, "codex").state == "none"


@pytest.mark.parametrize("ask", ["│ Install the update now? (y/n)                  │",
                                 "│ › 1. Update now                                │",
                                 "│ Press enter to update                          │"])
def test_a_framed_box_that_asks_is_still_context(ask):
    typed = _BANNER_READY.replace(_PLACEHOLDER_ROW, _SENTINEL_ROW)
    lines = typed.splitlines()
    end = next(i for i, ln in enumerate(lines) if ln.strip().startswith("╰"))
    asking = "\n".join(lines[:end] + [ask] + lines[end:])
    assert not popups.same_input_context(popups.input_context(_without_banner(typed)),
                                         popups.input_context(asking))


# ------------------------------------------------------------------ codex's update MENU, vaguely

_UPDATE_MENU = (_FIX / "codex_0.169.0_update_menu.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("screen", [
    _UPDATE_MENU,
    # reworded around its "Update now" row, as a later release may
    _UPDATE_MENU.replace("Update available · 0.169.0 → 0.170.0", "A new Codex is ready (0.171.0)")
                .replace("3. Skip until next version", "3. Remind me later"),
], ids=["live-0.169.0", "reworded"])
def test_the_update_menu_is_known_by_its_update_now_row(screen):
    v = popups.detect(screen, "codex")
    assert (v.state, v.id) == ("known", "codex-update-menu")
    assert v.rows[v.target].startswith("update now")
    # a crew or role pane never touches it — only the departure pre-flight that declares it
    for keys in (("Enter",), ("Down", "Enter"), ("Escape",)):
        assert popups.automated_send_refusal(v, keys=keys)
    assert popups.automated_send_refusal(v, keys=("Enter",), answering="codex-update-menu") == ""


@pytest.mark.parametrize("line,volatile", [
    ("  tab to queue message", True),
    ("  ← for agents · ? for shortcuts                                       ⚠ 2 warnings · f2 to view",
     True),
    ("  ? for shortcuts                ⚠ 1 warning · f2 to view", True),
    ("  tab to queue message?", False),
    ("  tab to queue message · press 1 to send", False),
])
def test_codex_footer_redraws_while_a_draft_sits_in_the_box(line, volatile):
    assert popups._volatile_below(line) is volatile


# ------------------------------------------------------------------ codex 0.169.0's trust prompt

def test_the_codex_0169_trust_prompt_is_catalogued_and_answered_by_text():
    v = popups.detect(_TRUST, "codex")
    assert (v.state, v.id) == ("known", "codex-folder-access")
    assert v.entry.kind == popups.TRUST and v.entry.answer == "Trust and continue"
    assert v.cursor is not None and v.cursor == v.target       # codex puts the cursor on row 1
    assert popups.automated_send_refusal(v, keys=("Enter",)) == ""
    assert popups.automated_send_refusal(v, keys=("Down", "Enter"))   # never "Back"
    assert popups.automated_send_refusal(v, text="zq7xk")             # never typed into


# ------------------------------------------------------------------ the REAL probe over the REAL funnel

class _CodexPane:
    """codex 0.169.0 replayed from the real renders: the input box holds what was typed; the
    weekly-limit notice lands the moment the first TEXT reaches the box — between the probe's
    sentinel and its C-u, exactly as live."""

    def __init__(self):
        self.box, self.notice, self.writes = "", False, []

    @property
    def screen(self) -> str:
        base = _AFTER if self.notice else _BEFORE
        return base.replace(_SENTINEL_ROW, f"› {self.box}" if self.box else _PLACEHOLDER_ROW)

    def write(self, data: bytes) -> None:
        self.writes.append(bytes(data))
        if data == b"\x15":
            self.box = ""
        elif data == b"\r":
            self.box = ""
        elif not data.startswith(b"\x1b"):
            self.box += data.decode("utf-8")
            self.notice = True


@pytest.fixture
def codex_pane(monkeypatch):
    pane = _CodexPane()

    def cap(_sid, lines=None, scrollback=None):
        return "\n".join(pane.screen.splitlines()[-lines:]) if lines else pane.screen

    row = {"pane_id": "cx", "id": "cx", "command": "codex", "label": "codex", "alive": True,
           "pane_height": 44}
    monkeypatch.setattr(holo_terminal, "capture", cap)
    monkeypatch.setattr(holo_terminal, "capture_checked", lambda _sid, lines=None: cap(_sid, lines))
    monkeypatch.setattr(holo_terminal, "list_panes", lambda: [row])
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: [row])
    monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda _pid: 44)
    monkeypatch.setattr(actions.ptyd_client, "input",
                        lambda _sid, data, **_kw: pane.write(data) or {"ok": True})
    monkeypatch.setattr(actions, "_POPUP_RECHECK_SETTLE_S", 0.0)
    monkeypatch.setattr(drive, "_SENTINEL_GONE_S", 0.3)
    actions.forget_machine_typing()
    yield pane
    actions.forget_machine_typing()


def test_the_probe_clears_its_own_sentinel_across_the_usage_notice(codex_pane):
    res = asyncio.run(drive._prepare_with_consent("cx", timeout=8.0, min_boot=0.0,
                                                  skip_consent_dialogs=False, kind="codex",
                                                  rows=44))
    assert res["ready"] is True and res["reason"] == "composer_echo_confirmed", res
    assert codex_pane.notice, "the notice must have landed between the sentinel and its C-u"
    assert codex_pane.box == "", "the probe left its sentinel in the box"
    assert codex_pane.writes[-1] == b"\x15"


def test_a_probe_that_cannot_clear_its_sentinel_is_not_ready(codex_pane, monkeypatch):
    """The other half: whatever refuses the C-u, the pane is NOT called ready with the sentinel
    still in its box — the crew log gets the real reason instead of a phantom pop-up later."""
    real = popups.automated_send_refusal

    def refuse_cu(view, *, text=None, keys=(), answering=""):
        return "refused: test" if "C-u" in keys and codex_pane.box else real(
            view, text=text, keys=keys, answering=answering)

    monkeypatch.setattr(popups, "automated_send_refusal", refuse_cu)
    res = asyncio.run(drive._prepare_with_consent("cx", timeout=3.0, min_boot=0.0,
                                                  skip_consent_dialogs=False, kind="codex",
                                                  rows=44))
    assert res["ready"] is False and res["reason"] == "sentinel_not_cleared", res


# ------------------------------------------------------------------ the operator nudge, mid-turn

_CLAUDE_WORKING = "\n".join([
    "● Read(build-space-hub-package.mjs)",
    "✢ Brewing… (6m 26s · ↓ 35.0k tokens · thinking with xhigh effort)",
    "  ⎿  Tip: Use /btw to ask a quick side question without interrupting Claude's current work",
    "─" * 80, "❯ ", "─" * 80,
    "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt",
])
_CODEX_WORKING = _AFTER.replace(_SENTINEL_ROW, f"• Working (8s • esc to interrupt)\n{_PLACEHOLDER_ROW}")


@pytest.mark.parametrize("screen,busy", [
    (_CLAUDE_WORKING, True), (_CODEX_WORKING, True),
    (_CLAUDE_WORKING.replace(" · esc to interrupt", ""), False), (_READY, False), ("", False),
])
def test_mid_turn(screen, busy):
    assert drive.mid_turn(screen) is busy


def test_an_operator_nudge_to_a_working_agent_types_nothing(monkeypatch):
    state = types.SimpleNamespace(status="running", members={
        "RS#1": types.SimpleNamespace(pane_id="cl")})
    monkeypatch.setattr(service.manifest, "read_crew_md", lambda _cid: state)
    monkeypatch.setattr(service.holo_terminal, "capture", lambda *_a, **_k: _CLAUDE_WORKING)
    typed = []

    async def _nudge(pane_id, text):
        typed.append(text)
        return {"ok": True}

    monkeypatch.setattr(drive, "nudge", _nudge)
    res = asyncio.run(service.CrewRegistry().nudge("2026-11-18_0001", "rs#1", "merge both"))
    assert res["ok"] is False and res.get("busy") is True, res
    assert typed == []
    monkeypatch.setattr(service.holo_terminal, "capture",
                        lambda *_a, **_k: _CLAUDE_WORKING.replace(" · esc to interrupt", ""))
    assert asyncio.run(service.CrewRegistry().nudge("2026-11-18_0001", "RS#1", "merge"))["ok"]
    assert typed == ["merge"]


# ------------------------------------------------------------------ start flags

_REGISTRY = {"agents": {
    "claude": {"models": ["opus", "fable", "sonnet", "haiku"],
               "efforts": ["low", "medium", "high", "xhigh", "max", "ultracode"]},
    "codex": {"models": ["gpt-6.1-sol", "gpt-6-luna"], "efforts": ["low", "medium", "high", "xhigh"],
              "efforts_by_model": {"gpt-6-luna": ["low", "medium"]}},
    "opencode": {"models": ["Big Pickle"], "efforts": []},
}}


def test_codex_crew_panes_start_with_the_update_check_off():
    assert runtime_args.spawn_args("codex", {}) == ["-c", "check_for_update_on_startup=false"]
    assert runtime_args.spawn_args("claude", {}) == []          # unchanged spawn for claude
    assert runtime_args.spawn_args("opencode", {}) == []


def test_model_and_effort_are_start_flags():
    assert runtime_args.spawn_args("claude", {"model": "opus", "effort": "xhigh"}) == [
        "--model", "opus", "--settings", '{"effortLevel": "xhigh"}']
    assert runtime_args.spawn_args("codex", {"model": "gpt-6.1-sol", "effort": "xhigh"}) == [
        "-c", "check_for_update_on_startup=false",
        "-m", "gpt-6.1-sol", "-c", "model_reasoning_effort=xhigh"]
    assert runtime_args.spawn_args("claude", {"model": None, "effort": "low"}) == [
        "--settings", '{"effortLevel": "low"}']


@pytest.mark.parametrize("spec,want", [
    ("opus:xhigh", ("opus", "xhigh")), ("opus", ("opus", None)), (":high", (None, "high")),
    ("auto:auto", (None, None)), ({"model": "opus", "effort": "MAX"}, ("opus", "max")),
])
def test_parse_spec(spec, want):
    assert runtime_args.parse_spec(spec) == want


@pytest.mark.parametrize("spec", ["a:b:c", 7, ["opus"], {"model": 3}])
def test_parse_spec_refuses_junk(spec):
    with pytest.raises(ValueError):
        runtime_args.parse_spec(spec)


def test_validate_against_the_calibrated_registry():
    spawn = {"RS#1": "claude", "RS#2": "codex"}
    ok, err = runtime_args.validate({"RS#1": "opus:xhigh", "RS#2": "gpt-6.1-sol:xhigh"}, spawn,
                                    _REGISTRY)
    assert err == "" and ok == {"RS#1": {"model": "opus", "effort": "xhigh"},
                                "RS#2": {"model": "gpt-6.1-sol", "effort": "xhigh"}}
    ok, err = runtime_args.validate({"RS": ":high"}, spawn, _REGISTRY)        # base code covers both
    assert err == "" and set(ok) == {"RS#1", "RS#2"}


@pytest.mark.parametrize("models,spawn,needle", [
    ({"RS#1": "opus-9"}, {"RS#1": "claude"}, "no model 'opus-9'"),
    ({"RS#1": "opus:ultracode"}, {"RS#1": "claude"}, "no effort 'ultracode'"),
    ({"RS#1": "gpt-6-luna:xhigh"}, {"RS#1": "codex"}, "no effort 'xhigh'"),
    ({"RS#1": "Big Pickle"}, {"RS#1": "opencode"}, "cannot start on a chosen model"),
    ({"AU": "opus"}, {"RS#1": "claude"}, "does not have: AU"),
    ({"RS#1": "opus"}, {"RS#1": "claude", "RS#2": "codex"}, ""),
])
def test_validate_refuses_what_the_cli_does_not_offer(models, spawn, needle):
    ok, err = runtime_args.validate(models, spawn, _REGISTRY)
    if needle:
        assert needle in err and ok == {}
    else:
        assert err == ""


def test_validate_refuses_without_a_registry():
    ok, err = runtime_args.validate({"RS#1": "opus"}, {"RS#1": "claude"}, {"agents": {}})
    assert ok == {} and "CALIBRATE" in err


def test_spawn_role_passes_the_start_flags(monkeypatch):
    calls = []
    monkeypatch.setattr(service.actions, "spawn_crew_agent",
                        lambda rt, cwd, **kw: calls.append((rt, cwd, kw)) or {"ok": True})
    reg = service.CrewRegistry()
    reg._spawn_role("c", "RS#2", {"runtime": "codex", "cwd": "/w", "model": "gpt-6.1-sol",
                                  "effort": "high"})
    reg._spawn_role("c", "RS#1", {"runtime": "claude", "cwd": "/w"})
    assert calls[0][2]["extra_args"] == ["-c", "check_for_update_on_startup=false",
                                         "-m", "gpt-6.1-sol", "-c", "model_reasoning_effort=high"]
    assert "extra_args" not in calls[1][2]          # claude with no choice: spawn unchanged
    assert calls[1][2].get("extra_env") == {"CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION": "false"}


def test_create_refuses_a_bad_model_before_anything_spawns(monkeypatch):
    spawned = []
    monkeypatch.setattr(service.actions, "spawn_crew_agent",
                        lambda *a, **k: spawned.append(a) or {"ok": True})
    import train_store
    monkeypatch.setattr(train_store, "read_agent_config", lambda: _REGISTRY)
    res = service.CrewRegistry().create(preset="R8", goal="t\n", spawn={"RS#1": "claude",
                                                                         "RS#2": "codex"},
                                        models={"RS#1": "opus:ultracode"})
    assert res["ok"] is False and "ultracode" in res["error"] and spawned == []
    res = service.CrewRegistry().create(preset="S1", goal="t", assignments={"CO": "%1", "AU": "%2"},
                                        models={"CO": "opus"})
    assert res["ok"] is False and "SPAWNED" in res["error"]


def test_a_valid_model_on_a_SPAWNED_crew_is_not_refused_as_unassigned(monkeypatch):
    """Regression (2026-11-24): the hand-assigned crews' "unassigned roles" check sat inside the
    model block, so EVERY spawned crew started with a valid --role-model was refused — a spawned
    crew has no assignments yet. It must get past the model check to the next step."""
    import train_store
    monkeypatch.setattr(train_store, "read_agent_config", lambda: _REGISTRY)
    monkeypatch.setattr(service, "_validate_research_kinds", lambda *a, **k: "STOP-HERE")
    res = service.CrewRegistry().create(preset="R8", goal="t\n", spawn={"RS#1": "claude",
                                                                         "RS#2": "codex"},
                                        models={"RS#1": "opus:xhigh"})
    assert res["ok"] is False and res["error"] == "STOP-HERE", res
    # the hand-assigned path still refuses a crew with a role nobody holds
    res = service.CrewRegistry().create(preset="S1", goal="t", assignments={"CO": "%1"})
    assert res["ok"] is False and "unassigned roles: AU" in res["error"]


# ------------------------------------------------------------------ crewctl --role-model

def _ns(**kw):
    base = {"preset": "R8", "goal": "g", "goal_file": None, "runtime": "claude",
            "role_runtime": "RS#1=claude,RS#2=codex", "role_model": None, "repo": None,
            "box": None, "engine": None, "briefing": []}
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_crewctl_role_model_goes_into_the_payload():
    p = cli._build_create_payload(_ns(role_model="RS#1=opus:xhigh, rs#2=gpt-6.1-sol:xhigh"), "g")
    assert p["models"] == {"RS#1": "opus:xhigh", "RS#2": "gpt-6.1-sol:xhigh"}
    assert "models" not in cli._build_create_payload(_ns(), "g")


@pytest.mark.parametrize("bad", ["RS#1", "RS#1=", "=opus"])
def test_crewctl_role_model_refuses_a_bad_token(bad):
    with pytest.raises(SystemExit):
        cli._build_create_payload(_ns(role_model=bad), "g")


def test_crewctl_parser_knows_role_model():
    args = cli.build_parser().parse_args(
        ["start", "--preset", "R8", "--goal", "g", "--role-model", "RS#1=opus:xhigh"])
    assert args.role_model == "RS#1=opus:xhigh"
