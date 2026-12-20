"""Antigravity's rating survey drawn IN PLACE of its input box, above its ``? for shortcuts`` hint.

Live incident (train run 2026-12-16_0001, 2026-12-16/17): the coder's
antigravity pane hit its quota and then drew::

     How's the CLI experience so far? Help us improve:
     [1] Good  [2] Fine  [3] Bad  [0] Skip

    ? for shortcuts                                        auto · Gemini 4 Neon · high

with NO input box. The catalogue's ``antigravity-cli-survey`` entry read the ``? for shortcuts``
hint as a ready composer below the survey ("transcript above a ready prompt") and did not match;
the screen read unknown, the box "not empty", and the QUOTA WAIT never answered it — the run sat
8 hours past its reset. The operator pressed ``0``: the survey went, the empty box came back, the
``0`` was not typed into it, and the train went on by itself.

The fix is one NEW catalogue entry (``antigravity-cli-survey-over-footer``) and one OPT-IN field
(``Popup.footer_below``): a composer signature below the rows is not "transcript" when no input box
is drawn below them and the full heading, choice row and footer are adjacent (ignoring blank lines). Every other entry leaves the
field empty and reads exactly as before — checked below against every committed screen fixture.
The stored fixture retains the observed survey/footer and uses synthetic preceding transcript text.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from common import popups
from test_popup_guard import env_loop  # noqa: F401 — the loop-level test's environment

_FIX = Path(__file__).resolve().parent / "fixtures"
SURVEY = (_FIX / "popups" / "antigravity_2026-12-17_survey_over_footer.txt").read_text(
    encoding="utf-8")
NEW_ID = "antigravity-cli-survey-over-footer"

#: antigravity's real ready input box (tests/fixtures/popups/antigravity_1.5.11_rework_ready.txt)
_READY_TAIL = "\n".join(
    (_FIX / "popups" / "antigravity_1.5.11_rework_ready.txt").read_text(encoding="utf-8")
    .splitlines()[-4:])


def _survey_lines() -> list:
    """The real screen up to and including the survey's bracket row."""
    lines = SURVEY.splitlines()
    at = max(i for i, ln in enumerate(lines) if "[0] Skip" in ln)
    return lines[:at + 1]


def _without_new_entry(monkeypatch):
    monkeypatch.setattr(popups, "CATALOGUE", tuple(p for p in popups.CATALOGUE if p.id != NEW_ID))


def _reading(v) -> tuple:
    return (v.state, v.id, v.rows, v.cursor, v.target, v.keys, v.draft, getattr(v, 'blocks', v.showing))


# ----------------------------------------------------------------------------- the real screen
def test_the_real_stuck_screen_reads_as_the_known_survey():
    for v in (popups.detect(SURVEY, "antigravity"), popups.gate_detect(SURVEY, "antigravity")):
        assert (v.state, v.id) == ("known", NEW_ID), (v.state, v.id, v.excerpt)
        assert getattr(v, 'blocks', v.showing) is True
        assert v.entry.kind in popups.ANSWERABLE
        assert v.rows[v.target] == "skip" or v.rows[v.target].lower() == "skip", v.rows
        assert v.keys[v.target] == "0"


def test_only_the_skip_key_is_let_through():
    v = popups.detect(SURVEY, "antigravity")
    assert popups.automated_send_refusal(v, text="0", answering=NEW_ID) == ""
    for kw in ({"text": "1"}, {"text": "3"}, {"text": "continue"}, {"keys": ("Enter",)},
               {"text": "0"}):                        # not declared as answering it: refused
        assert popups.automated_send_refusal(v, **kw).startswith("refused"), kw


def test_pane_ready_hands_the_quota_wait_a_catalogued_answerable_popup(monkeypatch):
    from observatory import actions
    monkeypatch.setattr(actions, "gate_screen", lambda _pid: (SURVEY, ""))
    ok, why, view = actions.pane_ready("pane-x", "antigravity")
    assert ok is False and why.startswith("pop-up:"), why
    assert view is not None and view.state == "known" and view.id == NEW_ID
    assert view.entry.kind in popups.ANSWERABLE


def test_before_this_entry_the_same_screen_was_the_stall(monkeypatch):
    """The incident, reproduced: without the new entry the screen is unknown with a stale 'draft'
    and pane_ready says only 'box not empty' — nothing the wait can answer."""
    from observatory import actions
    _without_new_entry(monkeypatch)
    v = popups.detect(SURVEY, "antigravity")
    assert v.state == "unknown" and v.draft
    assert getattr(v, "blocks", v.showing) is getattr(popups, "UNKNOWN_BLOCKS", True)
    monkeypatch.setattr(actions, "gate_screen", lambda _pid: (SURVEY, ""))
    assert actions.pane_ready("pane-x", "antigravity") == (
        False, "its input box is not empty (or none is drawn)", None)


# ----------------------------------------------------------------------------- what must NOT match
def test_a_survey_left_above_a_real_input_box_is_not_answered(monkeypatch):
    """Survey text in the transcript above antigravity's live (empty) input box: no key may go
    into that box. The reading is exactly what it was before this entry existed."""
    screen = "\n".join(_survey_lines() + ["", _READY_TAIL])
    v = popups.detect(screen, "antigravity")
    assert v.id != NEW_ID
    got = _reading(v)
    _without_new_entry(monkeypatch)
    assert got == _reading(popups.detect(screen, "antigravity"))


@pytest.mark.parametrize("below", [
    "esc to cancel                                         auto · Gemini 4 Neon · high",   # busy
    "⣷  Loading...",
    "some other text",
    "? for shortcuts\nsomething after the footer",
    "? something else                                      auto · Gemini 4 Neon · high",   # not the hint
    "esc to cancel  ? for shortcuts",                      # the hint text, but not at the start
    "? for shortcuts\n? something else",                   # the hint, then another '?' line
    "? for shortcuts  [4] Later",
    "? for shortcuts  esc to cancel",
    "? for shortcuts  auto · Gemini 4 Neon · high [4] Later",
    "? for shortcuts  auto · Gemini 4 Neon · high esc to cancel",
    "? for shortcuts  auto · esc to cancel · high",
    "? for shortcuts  auto · Gemini 4 Neon esc to cancel · high",
    "? for shortcuts  auto · Gemini 4 Neon esc to interrupt · high",
    "? for shortcuts\n? for shortcuts",
    "? for shortcutsauto · Gemini 4 Neon · high",              # the hint's words run on
    "? for shortcuts  ⣷ Working",                              # a spinner in the status
    "? for shortcuts  Do you want to continue? (y/n)",         # a y/n prompt
    "? for shortcuts  Enter to confirm · Esc to cancel",       # a chooser footer
    "? for shortcuts  auto · Gemini 5 Pro · high · ESC TO INTERRUPT",
    # another menu, a cursor row, a question or a busy sign IN the status (audit 3, B1)
    "? for shortcuts                                        1. Yes  2. No",
    "? for shortcuts                                        ❯ 1. Allow",
    "? for shortcuts                                        ❯ Yes",
    "? for shortcuts                                        Enter to select · Tab to switch",
    "? for shortcuts                                        Press enter to continue",
    "? for shortcuts                                        ↑↓ navigate",
    "? for shortcuts                                        Keyboard: ↑/↓ Navigate  enter Select",
    "? for shortcuts                                        Do you want to proceed?",
    "? for shortcuts                                        Approve? 1/2/3",
    "? for shortcuts                                        ✻ Thinking… (12s)",
    "? for shortcuts                                        ◐ Working (3s)",
    "? for shortcuts                                        * Generating… (4s)",
    "? for shortcuts                                        ⬝⬝⬝■■■  esc interrupt",
    # a short line that is not the hint (audit 3, O1) and a 1-space run-on (O2)
    "agy > hello",
    "kimi >",
    "? for shortcuts are listed here",
])
def test_anything_but_the_footer_below_the_survey_is_not_this_entry(below, monkeypatch):
    screen = "\n".join(_survey_lines() + ["", below])
    v = popups.detect(screen, "antigravity")
    assert v.id != NEW_ID, (below, v.state, v.id)
    got = _reading(v)
    _without_new_entry(monkeypatch)
    assert got == _reading(popups.detect(screen, "antigravity"))


@pytest.mark.parametrize("leading, choice_row", [
    ("Choose an action", "[1] Yes  [2] No  [0] Skip"),
    ("[1] Good  [2] Fine  [3] Bad  [0] Skip\nChoose an action",
     "[1] Yes  [2] No  [0] Skip"),
    ("Choose an action", "[1] Good  [2] Fine  [3] Bad  [0] Skip"),
    ("", "[1] Good  [2] Fine  [0] Skip"),
    ("", "[0] Good  [2] Fine  [3] Bad  [1] Skip"),
    ("", "[1] Good  [2] Fine  [3] Bad  [0] Skip  [4] Later"),
    ("", "extra [1] Good  [2] Fine  [3] Bad  [0] Skip"),
])
def test_stale_heading_or_wrong_choices_never_answered(leading, choice_row, monkeypatch):
    from conveyor_engine import loop, panes
    from observatory import actions, holo_terminal

    heading = "How's the CLI experience so far? Help us improve:"
    screen = "\n".join([heading, leading, choice_row, "", "? for shortcuts"])
    sent = []
    sid = "fake-agy-survey"
    monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda *_a: 40)
    monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_kw: screen)
    monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_kw: screen)
    monkeypatch.setattr(holo_terminal, "list_panes",
                        lambda: [{"pane_id": sid, "command": "antigravity", "alive": True}])
    monkeypatch.setattr(actions.ptyd_client, "input",
                        lambda _sid, data, **_kw: sent.append(bytes(data)) or {"ok": True})
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    handle = panes.PaneHandle(role="CO", runtime="antigravity", session_id=sid, cwd="/w")
    driver = loop.LiveDriver(panes.LiveTransport(), {"CO": handle})
    driver.answer_popup("CO", popups.detect(SURVEY, "antigravity"))
    assert sent == []
    assert popups.detect(screen, "antigravity").id != NEW_ID
    assert popups.gate_detect(screen, "antigravity").id != NEW_ID


@pytest.mark.parametrize("earlier", ["", "1. Continue\n2. Skip\n", "Skip\n"])
def test_live_answer_path_sends_one_zero_for_the_complete_survey(earlier, monkeypatch):
    from conveyor_engine import loop, panes
    from observatory import actions, holo_terminal

    screen = [earlier + SURVEY]
    sent = []
    sid = "fake-agy-survey"
    monkeypatch.setattr(holo_terminal, "_state_capture_lines", lambda *_a: 40)
    monkeypatch.setattr(holo_terminal, "capture", lambda *_a, **_kw: screen[0])
    monkeypatch.setattr(holo_terminal, "capture_checked", lambda *_a, **_kw: screen[0])
    monkeypatch.setattr(holo_terminal, "list_panes",
                        lambda: [{"pane_id": sid, "command": "antigravity", "alive": True}])

    def write(_sid, data, **_kw):
        sent.append(bytes(data))
        screen[0] = _READY_TAIL
        return {"ok": True}

    monkeypatch.setattr(actions.ptyd_client, "input", write)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    handle = panes.PaneHandle(role="CO", runtime="antigravity", session_id=sid, cwd="/w")
    driver = loop.LiveDriver(panes.LiveTransport(), {"CO": handle})
    result = driver.answer_popup("CO", popups.detect(SURVEY, "antigravity"))
    assert result["ok"] and result["answered"] == [NEW_ID], result
    assert sent == [b"0"]


@pytest.mark.parametrize("status", [
    "",                                                        # the bare hint
    "auto · Gemini 4 Neon · high",                             # the incident's footer
    "auto · Gemini 4 Carbon · high",                           # seen live
    "auto · Gemini 4 Neon · high · 1 task(s) · /tasks",        # seen live: extra fields
    "auto · Claude Opus 5.5 · low",
    "auto · Orchestrator",                                     # a model without an effort
    "auto · GPT-OSS 120B (Medium)",
    "auto · Gemini 5 Pro · high",                              # a model that does not exist yet
    "auto · Gemini 4 Neon · max",                              # an effort that does not exist yet
    "plan · Some Future Model 9 · ultra · 3 task(s)",          # a new mode, model, effort, field
])
def test_any_model_effort_or_status_after_the_hint_is_recognised(status):
    """The footer is never matched by model or effort NAME (owner, 2026-12-18: "models change,
    footer will change later"): whatever the status says, the survey reads and Skip is 0."""
    foot = "? for shortcuts" + (" " * 40 + status if status else "")
    screen = "\n".join(_survey_lines() + ["", foot])
    for view in (popups.detect(screen, "antigravity"), popups.gate_detect(screen, "antigravity")):
        assert view.id == NEW_ID and getattr(view, "blocks", view.showing), (status, view.state, view.id)
        assert view.keys[view.target] == "0"


def test_only_on_antigravity():
    for rt in ("claude", "codex", "opencode", "hermes", "grok", "kimi", "qwen"):
        assert popups.detect(SURVEY, rt).id != NEW_ID, rt


# ----------------------------------------------------------------------------- no other change
def test_no_other_entry_uses_the_new_field_and_over_composer_runtimes_are_unchanged():
    assert [p.id for p in popups.CATALOGUE if p.footer_below] == [NEW_ID]
    assert popups.entry(NEW_ID).over_composer is False
    assert "antigravity" not in popups.OVER_COMPOSER_RUNTIMES
    old = popups.entry("antigravity-cli-survey")
    assert old.footer_below == () and old.over_composer is False


_ALL_SCREENS = sorted(p for p in _FIX.rglob("*.txt")
                      if p.name != "antigravity_2026-12-17_survey_over_footer.txt")
#: The new entry is skipped for every other runtime (``Popup.runtimes``), so only these two readings
#: can change at all; :func:`test_only_on_antigravity` covers the rest.
_RUNTIMES = ("antigravity", "")


def test_every_committed_screen_fixture_reads_exactly_as_before(monkeypatch):
    """Every .txt fixture in tests/fixtures, read as antigravity and as an unnamed runtime, whole
    and in the send gate's window: the reading with the new entry equals the reading without it."""
    assert len(_ALL_SCREENS) > 100
    before = {}
    _without_new_entry(monkeypatch)
    for path in _ALL_SCREENS:
        screen = path.read_text(encoding="utf-8", errors="replace")
        for rt in _RUNTIMES:
            before[(path.name, rt)] = (_reading(popups.detect(screen, rt)),
                                       _reading(popups.gate_detect(screen, rt)))
    monkeypatch.undo()
    changed = []
    for path in _ALL_SCREENS:
        screen = path.read_text(encoding="utf-8", errors="replace")
        for rt in _RUNTIMES:
            now = (_reading(popups.detect(screen, rt)), _reading(popups.gate_detect(screen, rt)))
            if now != before[(path.name, rt)]:
                changed.append((str(path.relative_to(_FIX)), rt))
    assert changed == []


# ----------------------------------------------------------------------------- the quota wait
def test_at_the_reset_the_quota_wait_answers_the_survey_with_its_catalogue_entry(env_loop,
                                                                               monkeypatch):
    """The live path: the QUOTA WAIT reads the pane with the REAL pane_ready and answers the
    survey through the catalogue (answer_popup with the new id), never a recovery Enter."""
    from datetime import datetime

    import train_store as ts
    from conveyor_engine import loop, quota
    from observatory import actions
    from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card

    monkeypatch.setattr(actions, "gate_screen", lambda _pid: (SURVEY, ""))
    calls: list = []

    class _D(ScriptDriver):
        def finish_send(self, pane_id, **kw):
            calls.append(("finish", kw.get("text")))
            return {"pressed": False, "state": "popup", "why": "pop-up"}

        def pane_ready(self, pane_id, runtime=""):
            return actions.pane_ready(pane_id, runtime or "antigravity")

        def answer_popup(self, role, v):
            calls.append(("answer", role, v.id))
            return {"ok": True}

    now = datetime(2026, 12, 16, 20, 26).timestamp()
    slug, rid = "agysurvey", "2026-12-16_2601"
    _write_card(ts, slug)
    _depart(env_loop, slug, rid)
    eng = loop.ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env_loop, rid), driver=_D(rid, {}),
                            sensor=FakeSensor(), clock=lambda: now, sleep=lambda *_a: None)
    eng.card["loadout"]["CO"]["agent"] = "antigravity"
    q = quota.used_up_quota(SURVEY, "antigravity", now=now)
    assert q is not None
    hold = eng._quota_hold(q, step="CO")
    assert eng._end_hold_by_itself(hold, loop.QUOTA_WAIT_LABEL) is None
    assert ("answer", "CO", NEW_ID) in calls, calls
    assert not [c for c in calls if c[0] == "finish" and c[1]]


# ----------------------------------------------------------------------------- the whole turn
class _Stop(Exception):
    pass


def _run_turn_on_the_survey(env_loop, slug, rid):
    """The incident's real order: the CO's antigravity pane shows the survey (its quota banner
    above it) mid-turn. Fake clock: 1 s a poll. Returns (what the run did, keys answered, log)."""
    from datetime import datetime

    import train_store as ts
    from conveyor_engine import loop, runs
    from test_conveyor_loop import FakeSensor, ScriptDriver, _ctx, _depart, _write_card

    lines = SURVEY.splitlines()
    banner_end = max(i for i, ln in enumerate(lines) if "Error ID" in ln)
    after = "\n".join(lines[:banner_end + 1] + ["", _READY_TAIL])     # survey gone, empty box back
    state = {"co": SURVEY, "answers": []}

    class _D(ScriptDriver):
        def screen(self, role):
            return state["co"] if role == "CO" else ""

        def tail(self, role):
            return self.screen(role)

        def answer_popup(self, role, v):
            state["answers"].append((role, v.id))
            state["co"] = after
            return {"ok": True, "answered": [v.id], "screen": after, "pre_screen": SURVEY}

    _write_card(ts, slug)
    _depart(env_loop, slug, rid)
    drv = _D(rid, {"CO": [], "AU": [("verdict", "PASS")], "SU": [("verdict", "PASS", "ok")]})
    t = {"now": datetime(2026, 12, 16, 20, 22).timestamp(), "n": 0}
    seen: list = []

    def _sleep(*_a):
        t["now"] += 1.0
        t["n"] += 1
        if runs.is_held(rid):
            seen.append(("held", runs.get_hold(rid).get("source")))
            raise _Stop()
        if t["n"] > 20000:
            seen.append(("still in the turn", t["n"]))
            raise _Stop()

    eng = loop.ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env_loop, rid), driver=drv,
                            sensor=FakeSensor(), clock=lambda: t["now"], sleep=_sleep)
    eng.card["loadout"]["CO"]["agent"] = "antigravity"
    try:
        seen.append(("returned", eng.run()))
    except _Stop:
        pass
    return seen, state["answers"], runs.log_path(rid).read_text(encoding="utf-8")


def test_mid_turn_the_train_skips_the_survey_then_just_waits(env_loop):
    """The incident end to end under the no-hold rule: the train answers the survey Skip itself
    (the operator's manual ``0``), then holds NOTHING for the quota banner above it. A usage limit
    mid-turn is not the train's business (the loop engine sends the keep-going word at the reset):
    the turn just keeps waiting for the role, and this scripted coder never hands off, so the run
    ends only by the turn's ordinary timeout."""
    from conveyor_engine import loop
    assert NEW_ID in loop._MIDTURN_ANSWER_IDS
    seen, answers, log = _run_turn_on_the_survey(env_loop, "agyturn", "2026-12-16_2611")
    assert answers == [("CO", NEW_ID)], answers
    assert ("held", "quota") not in seen, seen
    assert seen == [("returned", "blocked")], seen
    assert f"answered the known pop-up '{NEW_ID}' mid-turn with 'Skip'" in log
    assert "WAITING FOR QUOTA" not in log
    assert "turn timeout for coder" in log


def test_without_the_mid_turn_answer_the_known_survey_would_block_the_run(env_loop, monkeypatch):
    """Why the survey's id is in ``_MIDTURN_ANSWER_IDS``: a known blocking pop-up the train does not
    answer stops the run ("a pop-up first") instead of letting the turn wait."""
    from conveyor_engine import loop
    monkeypatch.setattr(loop, "_MIDTURN_ANSWER_IDS", loop._MIDTURN_ANSWER_IDS - {NEW_ID})
    seen, answers, _log = _run_turn_on_the_survey(env_loop, "agyturn2", "2026-12-16_2612")
    assert answers == []
    assert seen and seen[0][0] == "returned" and seen[0][1] == "blocked", seen
