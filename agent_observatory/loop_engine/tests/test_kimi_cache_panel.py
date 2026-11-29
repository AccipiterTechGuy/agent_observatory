"""Regression: Kimi's cache-expired PANEL — answer it with "Compact and continue", then nudge.

Observed live on pane 8e5884960547 (kimi K3, ~/agent_observatory_v1/sandbox) on 2026-08-10. After a
long idle Kimi refuses to send anything until the operator picks how to pay for the re-sent history::

    This session has been idle for 3h and is ~320k tokens.
    ↑↓ navigate · Enter select · Esc cancel

    Cache expired — the next message re-sends the entire history at full price.
      › Compact and continue   one-time compact cost · cheapest way to keep this topic
        Start a new session     zero context cost · best for a new task
        Continue as-is          full history kept · highest cost per turn
        Don't ask me again

Claude's limit panel (test_claude_limit_panel.py) taught the engine to answer a blocking panel. This
screen is worse in two ways:

  1. NO NUMBERS ANYWHERE. Worded options under a bare `›`, footed by "Enter select · Esc cancel" —
     neither holo_terminal's ASKING heuristic (`❯ 1.` lists) nor safety.looks_interactive (bracket
     menus / y-N) saw a prompt, so the pane read as plain IDLE. Not a stall like Claude's: the engine
     would have typed its continue WORD into an arrow-key menu.
  2. NO CLOCK. It is a cost decision, not a limit, so there is no reset time to arm a promise off —
     the old prompt gate required one before it would press anything.

The contract these tests lock:
  * the panel screen is treated as a PROMPT (never typed into), cursor wherever it sits;
  * exactly ONE Enter is pressed, and only while `›` is on "Compact and continue" — never on
    "Continue as-is" (full price every turn) or "Don't ask me again" (a durable setting change);
  * the keep-going word follows on the ordinary ERROR ladder once the panel is gone, keyword-driven;
  * no other CLI is ever pressed at this screen.
"""
import pytest

from loop_engine import cli_quirks, matcher, patterns, safety, supervisor
from loop_engine.decisions import Verdict
from loop_engine.models import EngineConfig, PaneRecord, PaneSnapshot

_RS = patterns.load_ruleset()
RULE = "kimi_cache_expired_panel"

# The live capture (the quota error Kimi had just printed is kept: the panel sat on top of it).
LIVE_PANEL = (
    "Error: [provider.auth_error] 403 You've reached your usage limit for this billing cycle.\n"
    "If this persists, run `/export-debug-zip` and share the file with us for diagnosis.\n"
    "\n"
    " This session has been idle for 3h and is ~320k tokens.\n"
    " ↑↓ navigate · Enter select · Esc cancel\n"
    "\n"
    " Cache expired — the next message re-sends the entire history at full price.\n"
    "   › Compact and continue   one-time compact cost · cheapest way to keep this topic\n"
    "     Start a new session     zero context cost · best for a new task\n"
    "     Continue as-is          full history kept · highest cost per turn\n"
    "     Don't ask me again\n"
)

# The same panel after the cursor was arrowed down — Enter would now buy full price every turn.
CURSOR_MOVED = (LIVE_PANEL.replace("   › Compact and continue", "     Compact and continue")
                          .replace("     Continue as-is", "   › Continue as-is"))

# The panel with its footer gone (a repaint mid-scroll): still a menu, still not typeable.
NO_FOOTER = LIVE_PANEL.replace(" ↑↓ navigate · Enter select · Esc cancel\n", "")

# Kimi working normally — the compaction has happened and the panel is gone.
AFTER_COMPACTION = (
    "  ◍ Compacted the conversation · 320k → 41k tokens\n"
    "  ── input ──────────────────────────────────────────\n"
)


def _pane(vs="idle", command="kimi"):
    return PaneSnapshot(pane_id="p1", visual_state=vs, command=command)


def _cfg():
    return EngineConfig(enabled=True, auto_enroll=True, continue_word="continue",
                        allowed_words=("continue",), dry_run=False)


def _eval(pane, tail, rec=None, now=1000.0):
    rec = rec or PaneRecord(pane_id=pane.pane_id)
    return supervisor.evaluate_pane(pane, tail, rec, _cfg(), _RS, now), rec


# -- the recogniser ---------------------------------------------------------------------------------
def test_panel_recognised_only_with_the_cursor_on_compact_and_continue():
    assert cli_quirks.kimi_cache_panel(LIVE_PANEL)
    assert not cli_quirks.kimi_cache_panel(CURSOR_MOVED)
    assert not cli_quirks.kimi_cache_panel(AFTER_COMPACTION)
    assert not cli_quirks.kimi_cache_panel("")


def test_panel_needs_both_halves_never_one():
    assert not cli_quirks.kimi_cache_panel(" Cache expired — the next message re-sends…\n")
    assert not cli_quirks.kimi_cache_panel("   › Compact and continue\n")


def test_a_boxed_or_bulleted_repaint_of_the_same_panel_still_matches():
    """The anchor tolerates a box gutter and a leading icon — kimi repaints its panels several ways."""
    boxed = ("│ ⚠ Cache expired — the next message re-sends the entire history at full price.\n"
             "│   › Compact and continue   one-time compact cost\n")
    assert cli_quirks.kimi_cache_panel(boxed)
    assert matcher.first_text_match(_RS.errors, boxed).name == RULE


def test_agent_prose_about_the_panel_is_not_the_panel():
    assert not cli_quirks.kimi_cache_panel(
        "● The cache expired, so I'll compact and continue — let me pick that option.\n")


def test_dismiss_key_is_kimi_only_and_panel_only():
    assert cli_quirks.dismiss_key(_pane(command="kimi"), LIVE_PANEL) == "enter"
    assert cli_quirks.dismiss_key(_pane(command="kimi-cli"), LIVE_PANEL) == "enter"
    assert cli_quirks.dismiss_key(_pane(command="kimi"), CURSOR_MOVED) is None
    assert cli_quirks.dismiss_key(_pane(command="kimi"), AFTER_COMPACTION) is None
    for cmd in ("claude", "agy", "codex", "grok", "opencode", ""):
        assert cli_quirks.dismiss_key(_pane(command=cmd), LIVE_PANEL) is None, cmd


def test_the_menu_is_a_prompt_whatever_the_cursor_is_on():
    """panel_on_screen is the no-type gate; dismiss_key is the may-press gate. Not the same question."""
    assert cli_quirks.panel_on_screen(_pane(), LIVE_PANEL)
    assert cli_quirks.panel_on_screen(_pane(), CURSOR_MOVED)
    assert cli_quirks.panel_on_screen(_pane(), NO_FOOTER)
    assert not cli_quirks.panel_on_screen(_pane(), AFTER_COMPACTION)
    assert not cli_quirks.panel_on_screen(_pane(command="codex"), LIVE_PANEL)


def test_the_menu_footer_alone_already_reads_as_interactive():
    """Belt: even with no CLI attribution, "Enter select · Esc cancel" is a menu — never type there."""
    assert safety.looks_interactive(" ↑↓ navigate · Enter select · Esc cancel")
    assert not safety.looks_interactive(AFTER_COMPACTION)


# -- the rule ---------------------------------------------------------------------------------------
def test_the_panel_matches_its_own_error_rule():
    """The follow-up word comes from the ERROR ladder — the quota banner behind the panel keeps
    LIMIT precedence on the screen as a whole, which is why the panel branch looks at errors."""
    hit = matcher.first_text_match(_RS.errors, LIVE_PANEL)
    assert hit is not None and hit.name == RULE, f"-> {hit and hit.name}"
    assert hit.action == "retry_with_backoff"
    assert hit.send_text == "continue"


def test_prose_and_this_repos_own_output_do_not_match_the_rule():
    for text in ("we handle the cache expired panel by compacting",
                 "# Cache expired — the next message re-sends the entire history (documented below)",
                 "test_kimi_cache_panel ... PASSED"):
        hit = matcher.match_text(_RS, text)
        assert hit is None or hit.name != RULE, f"FALSE POSITIVE: {text[:50]!r}"


# -- the tick -------------------------------------------------------------------------------------
def test_idle_pane_at_the_panel_presses_enter_and_arms_the_follow_up_word():
    """THE regression. The pane reads as IDLE, so nothing stopped the word being typed into a menu."""
    d, rec = _eval(_pane("idle"), LIVE_PANEL)
    assert d.verdict is Verdict.KEY
    assert d.key == "enter"
    assert d.word is None                       # a keypress types NO text
    assert rec.armed_rule == RULE
    assert rec.armed_send_at == pytest.approx(1000.0 + 60.0, abs=1)   # first rung: 1m
    assert rec.match_fingerprint is None        # only a real SEND advances the anti-retrigger id


def test_the_armed_event_rides_along_on_the_keypress():
    d, _ = _eval(_pane("idle"), LIVE_PANEL)
    assert "schedule_armed" in [e.get("event") for e in d.audit]


def test_the_word_follows_once_the_panel_is_gone():
    """Enter, then continue + Enter — the word goes out through the armed schedule, not the keypress."""
    _, rec = _eval(_pane("idle"), LIVE_PANEL)
    d2, _ = _eval(_pane("idle"), AFTER_COMPACTION, rec=rec, now=1000.0 + 61.0)
    assert d2.verdict is Verdict.SEND
    assert d2.word == "continue"
    assert d2.rule == RULE


def test_the_word_waits_while_kimi_is_still_compacting():
    _, rec = _eval(_pane("idle"), LIVE_PANEL)
    d2, _ = _eval(_pane("working"), AFTER_COMPACTION, rec=rec, now=1000.0 + 61.0)
    assert d2.verdict is Verdict.WAIT           # busy → deferred, promise kept
    assert rec.has_armed_schedule


def test_cursor_moved_off_compact_means_hands_off_entirely():
    """Never confirm "Continue as-is" (full price every turn) or "Don't ask me again"."""
    d, rec = _eval(_pane("idle"), CURSOR_MOVED)
    assert d.verdict is Verdict.SKIP
    assert not rec.has_armed_schedule


def test_a_menu_with_no_footer_is_still_never_typed_into():
    d, rec = _eval(_pane("idle"), CURSOR_MOVED.replace(" ↑↓ navigate · Enter select · Esc cancel\n", ""))
    assert d.verdict is Verdict.SKIP
    assert not rec.has_armed_schedule


def test_enter_is_pressed_once_per_screen_not_every_tick():
    d1, rec = _eval(_pane("idle"), LIVE_PANEL)
    assert d1.verdict is Verdict.KEY
    rec.dismissed_fingerprint = supervisor.screen_fingerprint(LIVE_PANEL)
    fire_at = rec.armed_send_at
    d2, _ = _eval(_pane("idle"), LIVE_PANEL, rec=rec, now=1001.0)
    assert d2.verdict is not Verdict.KEY, "the engine must not hold Enter down on a stuck panel"
    assert rec.armed_send_at == fire_at, "and it must not re-arm a fresh window every tick"


def test_other_clis_at_this_screen_are_never_pressed():
    for cmd in ("claude", "codex", "grok", "opencode", "agy", ""):
        d, _ = _eval(_pane("idle", command=cmd), LIVE_PANEL)
        assert d.verdict is not Verdict.KEY, cmd
        assert d.verdict is not Verdict.SEND, cmd


def test_a_waiting_kimi_pane_reaches_the_same_answer_through_the_asking_gate():
    """If a future kimi build DOES flip the pane to waiting, the panel is still answered."""
    d, rec = _eval(_pane("waiting"), LIVE_PANEL)
    assert d.verdict is Verdict.KEY and d.key == "enter"
    assert rec.armed_rule == RULE


def test_an_ordinary_kimi_question_is_still_untouchable():
    d, rec = _eval(_pane("waiting"), "Allow this command? (y/n)\n")
    assert d.verdict is Verdict.SKIP
    assert not rec.has_armed_schedule


def test_danger_on_screen_stops_instead_of_pressing():
    d, _ = _eval(_pane("idle"), LIVE_PANEL + "\n$ rm -rf ~/\n")
    assert d.verdict is Verdict.STOP
    assert d.reason.startswith("safety_scan:")
