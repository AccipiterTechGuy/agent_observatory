"""Regression: Claude Code's session-limit PANEL — detect it, clear it, keep the promise.

Observed live on pane f8d1900c1937 (train run 2026-07-31_0006 supervisor). Claude no longer just
prints its limit banner and idles; it parks a blocking choice panel over it:

    ⎿  You've hit your session limit · resets 5:50pm (Europe/Athens)
    ▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
     What do you want to do?

     ❯ 1. Stop and wait for limit to reset
       2. Upgrade your plan

     Enter to confirm · Esc to cancel

Three failures stacked on that one screen, and the pane was still sitting there 44 minutes after its
own limit had reset, with nothing armed and nothing sent:

  1. ``❯ 1.`` is a numbered menu → holo_terminal reads the pane as ASKING → the runner's change gate
     refused to READ it and the supervisor skipped it as "asking". The reset clock was never seen.
  2. ``arms_through_prompt`` was Antigravity-only, so even a read screen armed nothing.
  3. The panel waits for a human forever, so an armed send would have deferred until it expired.

The contract these tests lock:
  * the panel is READ through the ASKING gate and its reset clock ARMED;
  * exactly ONE Enter is pressed, and only while ``❯`` sits on "Stop and wait for limit to reset";
  * the keep-going word still goes out through the armed schedule, never as part of the keypress;
  * a reset clock already in the past on a BLOCKING panel means cleared, not "same time tomorrow".
"""
from datetime import datetime, timezone

import pytest

from loop_engine import cli_quirks, matcher, patterns, runner, sender, supervisor, timeparse
from loop_engine.decisions import Verdict
from loop_engine.models import EngineConfig, PaneRecord, PaneSnapshot

_RS = patterns.load_ruleset()
RULE = "claude_code_session_limit_with_clock_reset"

# The live capture, verbatim (the ⎿ gutter carries a NBSP, exactly as pyte rendered it).
LIVE_PANEL = (
    "● Confirmed a real defect in the at HH:MM path. Let me now run the full e2e myself.\n"
    "\n"
    "  Made 1 scratchpad edit +191, read 3 files, ran 3 shell commands\n"
    "  ⎿ \xa0You've hit your session limit · resets 5:50pm (Europe/Athens)\n"
    "▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔\n"
    "   What do you want to do?\n"
    "\n"
    "   ❯ 1. Stop and wait for limit to reset\n"
    "     2. Upgrade your plan\n"
    "\n"
    "   Enter to confirm · Esc to cancel\n"
)

# The same panel after the operator arrowed down: Enter would now confirm "Upgrade your plan".
CURSOR_MOVED = LIVE_PANEL.replace("   ❯ 1. Stop and wait", "     1. Stop and wait") \
                         .replace("     2. Upgrade your plan", "   ❯ 2. Upgrade your plan")

# The banner with no panel over it — the pre-2026-07-31 shape, still handled the old way.
BANNER_ONLY = "  ⎿ \xa0You've hit your session limit · resets 5:50pm (Europe/Athens)\n❯ \n"


def _pane(vs="waiting", command="claude"):
    return PaneSnapshot(pane_id="p1", visual_state=vs, command=command)


def _cfg(word="continue", dry_run=False):
    return EngineConfig(enabled=True, auto_enroll=True, continue_word=word,
                        allowed_words=("continue",), dry_run=dry_run)


def _at(hhmm, month=7, day=31):
    """A fixed epoch, expressed as a Athens wall clock (the zone the live banner named)."""
    from zoneinfo import ZoneInfo
    hh, mm = hhmm
    return datetime(2026, month, day, hh, mm, tzinfo=ZoneInfo("Europe/Athens")).timestamp()


def _eval(pane, tail, rec=None, now=None, cfg=None):
    rec = rec or PaneRecord(pane_id=pane.pane_id)
    now = _at((16, 0)) if now is None else now          # 4pm — before the 5:50pm reset
    return supervisor.evaluate_pane(pane, tail, rec, cfg or _cfg(), _RS, now), rec


# -- the banner itself still resolves to the right rule -------------------------------------------
def test_panel_screen_still_matches_the_claude_limit_rule():
    """The panel must not shadow the banner: LIMIT precedence still picks the per-CLI clock rule."""
    hit = matcher.match_text(_RS, LIVE_PANEL)
    assert hit is not None and hit.name == RULE
    assert hit.action == "wait_until_reset_then_continue"


def test_reset_clock_is_read_out_of_the_parenthesised_zone():
    rule = _RS.by_name(RULE)
    now = datetime(2026, 7, 31, 16, 0, tzinfo=timezone.utc)
    secs = timeparse.parse_clock_reset(LIVE_PANEL, rule.reset_time_patterns, now=now)
    assert secs is not None
    # 16:00Z is 19:00 Athens, so 5:50pm Athens has passed → tomorrow, by default.
    assert secs == pytest.approx(22.83 * 3600, abs=600)


# -- the panel recogniser --------------------------------------------------------------------------
def test_panel_recognised_only_with_the_cursor_on_the_safe_option():
    assert cli_quirks.claude_limit_panel(LIVE_PANEL)
    assert not cli_quirks.claude_limit_panel(CURSOR_MOVED)   # ❯ moved → Enter would upgrade the plan
    assert not cli_quirks.claude_limit_panel(BANNER_ONLY)    # no panel at all
    assert not cli_quirks.claude_limit_panel("")


def test_panel_needs_both_halves_never_one():
    """Neither half alone is evidence: a question with no options says nothing about what Enter does,
    and an option line alone could be any menu quoting similar words."""
    assert not cli_quirks.claude_limit_panel("   What do you want to do?\n   ❯ 1. Delete everything\n")
    assert not cli_quirks.claude_limit_panel("   ❯ 1. Stop and wait for limit to reset\n")
    assert not cli_quirks.claude_limit_panel(
        "   Which one?\n   ❯ 1. Stop and wait for limit to reset\n")


def test_agent_prose_about_the_panel_is_not_the_panel():
    assert not cli_quirks.claude_limit_panel(
        "● I'll stop and wait for limit to reset, then ask what do you want to do?\n")


def test_dismiss_key_is_claude_only_and_panel_only():
    assert cli_quirks.dismiss_key(_pane(command="claude"), LIVE_PANEL) == "enter"
    assert cli_quirks.dismiss_key(_pane(command="claude"), CURSOR_MOVED) is None
    assert cli_quirks.dismiss_key(_pane(command="claude"), BANNER_ONLY) is None
    for cmd in ("agy", "codex", "grok", "opencode", "kimi", ""):
        assert cli_quirks.dismiss_key(_pane(command=cmd), LIVE_PANEL) is None, cmd


def test_arms_through_prompt_is_screen_scoped_for_claude_but_not_for_agy():
    """agy's quirk is unconditional (its survey can sit anywhere); Claude's is panel-only."""
    assert cli_quirks.arms_through_prompt(_pane(command="agy"), "anything at all")
    assert cli_quirks.arms_through_prompt(_pane(command="claude"), LIVE_PANEL)
    assert not cli_quirks.arms_through_prompt(_pane(command="claude"), BANNER_ONLY)
    assert not cli_quirks.arms_through_prompt(_pane(command="codex"), LIVE_PANEL)


# -- the ASKING gate, where the live pane died -----------------------------------------------------
def test_panel_is_read_through_the_asking_gate_and_arms_plus_presses_enter():
    """THE regression. visual_state == waiting used to be a bare skip — nothing read, nothing armed."""
    d, rec = _eval(_pane("waiting"), LIVE_PANEL)
    assert d.verdict is Verdict.KEY
    assert d.key == "enter"
    assert d.reason == "dismiss_limit_panel:asking"
    assert d.word is None                      # a keypress types NO text
    assert rec.armed_rule == RULE              # …and the promise was made on the way out
    assert rec.armed_send_at == pytest.approx(_at((17, 53)), abs=1)   # 5:50pm + 3min buffer
    assert rec.match_fingerprint is None       # only a real SEND may advance the anti-retrigger id


def test_the_armed_event_rides_along_on_the_keypress():
    d, _ = _eval(_pane("waiting"), LIVE_PANEL)
    events = [e.get("event") for e in d.audit]
    assert "schedule_armed" in events


def test_cursor_moved_off_the_safe_option_means_hands_off_entirely():
    d, rec = _eval(_pane("waiting"), CURSOR_MOVED)
    assert d.verdict is Verdict.SKIP and d.reason == "asking"
    assert not rec.has_armed_schedule


def test_other_clis_at_this_screen_are_never_pressed():
    for cmd in ("codex", "grok", "opencode", "kimi", ""):
        d, rec = _eval(_pane("waiting", command=cmd), LIVE_PANEL)
        assert d.verdict is not Verdict.KEY, cmd
        assert d.reason == "asking", cmd


def test_a_normal_claude_question_is_still_untouchable():
    """The quirk buys nothing outside the limit panel: an ordinary approval prompt still just skips."""
    d, rec = _eval(_pane("waiting"), "Do you want to proceed?\n ❯ 1. Yes\n   2. No, tell Claude\n")
    assert d.verdict is Verdict.SKIP and d.reason == "asking"
    assert not rec.has_armed_schedule


def test_danger_on_screen_stops_instead_of_pressing():
    """A keypress is still a write into a terminal — the same safety scan guards it as a send."""
    d, rec = _eval(_pane("waiting"), LIVE_PANEL + "\n$ rm -rf ~/\n")
    assert d.verdict is Verdict.STOP
    assert d.reason.startswith("safety_scan:")


# -- one press per screen --------------------------------------------------------------------------
def test_enter_is_pressed_once_per_screen_not_every_tick():
    d1, rec = _eval(_pane("waiting"), LIVE_PANEL)
    assert d1.verdict is Verdict.KEY
    rec.dismissed_fingerprint = supervisor.fingerprint(
        supervisor.safety.last_lines(LIVE_PANEL, supervisor.MATCH_WINDOW_LINES))
    d2, _ = _eval(_pane("waiting"), LIVE_PANEL, rec=rec, now=_at((16, 1)))
    assert d2.verdict is Verdict.SKIP, "the engine must not hold Enter down on a stuck panel"
    assert rec.armed_send_at == pytest.approx(_at((17, 53)), abs=1)   # promise untouched


def test_a_repainted_panel_re_enables_the_press():
    """If the panel is genuinely redrawn (new screen), one more press is allowed."""
    d1, rec = _eval(_pane("waiting"), LIVE_PANEL)
    assert d1.verdict is Verdict.KEY
    rec.dismissed_fingerprint = supervisor.fingerprint(
        supervisor.safety.last_lines(LIVE_PANEL, supervisor.MATCH_WINDOW_LINES))
    repainted = LIVE_PANEL.replace("read 3 files", "read 4 files")
    d2, _ = _eval(_pane("waiting"), repainted, rec=rec, now=_at((16, 1)))
    assert d2.verdict is Verdict.KEY


# -- and then the keep-going actually lands ---------------------------------------------------------
def test_keep_going_fires_after_the_panel_clears_at_the_reset_time():
    """End to end: panel → Enter → panel gone → the armed word lands at reset + buffer."""
    d1, rec = _eval(_pane("waiting"), LIVE_PANEL)
    assert d1.verdict is Verdict.KEY
    # Enter cleared the panel; the pane is idle again with the banner still in scrollback.
    d2, _ = _eval(_pane("idle"), BANNER_ONLY, rec=rec, now=_at((16, 5)))
    assert d2.verdict is Verdict.WAIT and d2.reason == "armed_schedule"
    # …and at 5:53pm the word goes out, exactly once.
    d3, _ = _eval(_pane("idle"), BANNER_ONLY, rec=rec, now=_at((17, 54)))
    assert d3.verdict is Verdict.SEND and d3.word == "continue"
    assert d3.reason == "armed_schedule"


def test_a_reset_clock_already_past_means_cleared_not_tomorrow():
    """The panel is BLOCKING, so it is on screen right now — "resets 5:50pm" read at 6:34pm means the
    window is over. Rolling it a full day is what stranded the live pane for 23 hours."""
    d, rec = _eval(_pane("waiting"), LIVE_PANEL, now=_at((18, 34)))
    assert d.verdict is Verdict.KEY
    assert rec.armed_send_at == pytest.approx(_at((18, 34)) + 3 * 60, abs=1)   # just the buffer


def test_the_banner_alone_still_rolls_to_tomorrow():
    """No panel = no proof the banner is current, so the old (correct) rolling behaviour stands."""
    rec = PaneRecord(pane_id="p1")
    d = supervisor.evaluate_pane(_pane("idle"), BANNER_ONLY, rec, _cfg(), _RS, _at((18, 34)))
    assert d.verdict is Verdict.WAIT
    assert rec.armed_send_at == pytest.approx(_at((17, 53), month=8, day=1), abs=1)


# -- timeparse: the roll_past switch ---------------------------------------------------------------
def test_roll_past_false_returns_zero_for_a_clock_that_has_passed():
    now = datetime(2026, 7, 31, 18, 34, tzinfo=timezone.utc)
    pats = ("resets {time} ({timezone})",)
    text = "resets 5:50pm (UTC)"
    assert timeparse.parse_clock_reset(text, pats, now=now, roll_past=False) == 0.0
    assert timeparse.parse_clock_reset(text, pats, now=now) == pytest.approx(23.27 * 3600, abs=600)


def test_roll_past_false_leaves_a_future_clock_alone():
    now = datetime(2026, 7, 31, 16, 0, tzinfo=timezone.utc)
    pats = ("resets {time} ({timezone})",)
    got = timeparse.parse_clock_reset("resets 5:50pm (UTC)", pats, now=now, roll_past=False)
    assert got == pytest.approx(110 * 60, abs=1)


# -- the gated key write ----------------------------------------------------------------------------
def test_sender_key_allowlist_is_one_entry_wide():
    assert sender.ENGINE_KEYS == ("enter",)
    for bad in ("escape", "ctrl-c", "down", "y", ""):
        res = sender.press_key("p1", bad)
        assert res == {"ok": False, "sent": False, "reason": "key_not_allowlisted"}, bad


def test_sender_key_respects_dry_run():
    res = sender.press_key("p1", "enter", dry_run=True)
    assert res["ok"] and not res["sent"] and res["reason"] == "dry_run"


# -- the runner wiring -------------------------------------------------------------------------------
def _run_tick(monkeypatch, tmp_path, *, tail, visual_state="waiting", dry_run=False,
              records=None, ram=None, stat=None):
    monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path))
    panes = [PaneSnapshot("p1", visual_state=visual_state, command="claude")]
    keys, sends, reads = [], [], []

    def read_tail(sid):
        reads.append(sid)
        return tail

    deps = runner.Deps(
        gather_panes=lambda: panes,
        read_tail=read_tail,
        stat=lambda sid: (stat or {"size": len(tail), "mtime": 1.0}),
        load_config=lambda: _cfg(dry_run=dry_run),
        send=lambda sid, word, allowed, dr: (sends.append((sid, word)) or {"ok": True, "sent": True}),
        press_key=lambda sid, key, dr: (keys.append((sid, key, dr)) or {"ok": True, "sent": not dr}),
        is_prompt=lambda t: "What do you want to do?" in t,
        now=lambda: _at((16, 0)),
    )
    out = runner.run_tick(deps, _RS, records if records is not None else {},
                          ram if ram is not None else {})
    return out, keys, sends, reads


def test_runner_presses_the_key_and_never_types_a_word(monkeypatch, tmp_path):
    records = {}
    out, keys, sends, _ = _run_tick(monkeypatch, tmp_path, tail=LIVE_PANEL, records=records)
    assert out[0].verdict is Verdict.KEY
    assert keys == [("p1", "enter", False)]
    assert sends == []                                  # the keep-going word is NOT part of this
    assert records["p1"].dismissed_fingerprint is not None
    assert records["p1"].total_sends == 0                # a keypress spends no send budget
    assert records["p1"].retry_count == 0                # …and no rung of the retry ladder


def test_runner_dry_run_never_presses(monkeypatch, tmp_path):
    _, keys, _, _ = _run_tick(monkeypatch, tmp_path, tail=LIVE_PANEL, dry_run=True)
    assert keys == [("p1", "enter", True)]               # the dry_run flag reaches the gated write
    assert sender.press_key("p1", "enter", dry_run=True)["sent"] is False


def test_runner_logs_the_keypress_as_an_incident(monkeypatch, tmp_path):
    import json

    from loop_engine import incidents
    _run_tick(monkeypatch, tmp_path, tail=LIVE_PANEL)
    rows = [json.loads(x) for x in incidents.incidents_path().read_text(encoding="utf-8").splitlines()]
    key_rows = [r for r in rows if r.get("verdict") == "key"]
    assert len(key_rows) == 1
    assert key_rows[0]["key"] == "enter"
    assert key_rows[0]["rule"] == RULE
    assert key_rows[0]["key_result"]["ok"] is True
    assert any(r.get("event") == "schedule_armed" for r in rows)


def test_runner_reads_an_asking_claude_pane_at_all(monkeypatch, tmp_path):
    """The change gate used to refuse outright: `pane.needs_human -> return False`, no read, no fix."""
    _, _, _, reads = _run_tick(monkeypatch, tmp_path, tail=LIVE_PANEL)
    assert reads == ["p1"]


def test_an_asking_claude_pane_is_not_re_read_every_tick(monkeypatch, tmp_path):
    """Letting ASKING claude panes through must not turn into a per-tick capture on every prompt: an
    ordinary question (nothing armed, nothing to press) is read once and then left alone."""
    question = "Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
    records, ram = {}, {}
    _, _, _, reads = _run_tick(monkeypatch, tmp_path, tail=question, records=records, ram=ram)
    assert reads == ["p1"]                       # first sight → read
    _, _, _, reads2 = _run_tick(monkeypatch, tmp_path, tail=question, records=records, ram=ram)
    assert reads2 == []                          # unchanged size/mtime/state → no re-read


def test_runner_still_ignores_an_asking_pane_of_any_other_cli(monkeypatch, tmp_path):
    monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path))
    reads = []
    deps = runner.Deps(
        gather_panes=lambda: [PaneSnapshot("p1", visual_state="waiting", command="codex")],
        read_tail=lambda sid: reads.append(sid) or LIVE_PANEL,
        stat=lambda sid: {"size": 10, "mtime": 1.0},
        load_config=lambda: _cfg(),
        send=lambda *a: {"ok": False},
        press_key=lambda *a: {"ok": False},
        now=lambda: _at((16, 0)),
    )
    runner.run_tick(deps, _RS, {}, {})
    assert reads == []
