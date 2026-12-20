"""Regression: a usage-limit banner on a TALL pane must still be seen.

Observed 2026-12-18 (train run, codex AU pane): the pane was 300 rows tall. Codex printed

    ■ You've hit your usage limit. … or try again at 10:24 PM.

on row 68 and drew its input box at the bottom of the grid; the 232 rows between were empty. The
engine read only the screen's last 200 rows (``watcher.read_screen``) and matched only the last 20
of those (``MATCH_WINDOW_LINES``) — both counted the empty rows, so the banner was never matched and
nothing was armed for the reset. A shorter pane next day showed the same banner 7 rows up and it
matched at once.

The windows now count only rows that HOLD TEXT (``safety.last_text_rows``); the empty rows are kept
where they stand but do not count.
"""
from datetime import datetime

from loop_engine import patterns, safety, supervisor, watcher
from loop_engine.decisions import Verdict
from loop_engine.models import EngineConfig, PaneRecord, PaneSnapshot

_RS = patterns.load_ruleset()
BANNER = ("■ You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
          "https://chatgpt.com/settings/usage to purchase more credits or try again at 10:24 PM.")
BOX = ("› Ask Codex to do anything", "", "", "  ← for agents · ? for shortcuts")


def _tall_screen(rows: int = 300, banner_row: int = 68) -> str:
    """A codex screen as ptyd renders it on a tall pane: output at the top, the box at the bottom."""
    top = [f"  ran check {i}" for i in range(banner_row - 1)] + [BANNER]
    blank = [""] * (rows - len(top) - len(BOX))
    return "\n".join(top + blank + list(BOX))


def _decide(evidence: str, when: datetime):
    pane = PaneSnapshot(pane_id="p1", visual_state="idle", command="codex", agent_kind="codex")
    cfg = EngineConfig(enabled=True, auto_enroll=True, dry_run=True)
    rec = PaneRecord(pane_id="p1")
    return supervisor.evaluate_pane(pane, evidence, rec, cfg, _RS, when.timestamp()), rec


# ---------------------------------------------------------------- safety.last_text_rows
def test_counts_only_rows_that_hold_text():
    text = "a\nb\n\n\nc\n\n\nd\n\n"
    assert safety.last_text_rows(text, 2) == "c\n\n\nd\n"
    assert safety.last_text_rows(text, 3) == "b\n\n\nc\n\n\nd\n"


def test_shorter_text_than_the_window_is_returned_whole():
    assert safety.last_text_rows("a\n\nb", 20) == "a\n\nb"


def test_empty_and_non_positive_windows():
    assert safety.last_text_rows("", 5) == ""
    assert safety.last_text_rows("a\nb", 0) == ""
    assert safety.last_text_rows("\n\n\n", 3) == "\n\n"


def test_a_short_screen_reads_as_before():
    """No blank rows: exactly the last N rows, as the old row-count window gave."""
    text = "\n".join(f"r{i}" for i in range(50))
    assert safety.last_text_rows(text, 20) == safety.last_lines(text, 20)


# ---------------------------------------------------------------- the 2026-12-18 screen
def test_the_tall_screen_banner_is_in_the_match_window():
    screen = _tall_screen()
    window = safety.last_text_rows(screen, supervisor.MATCH_WINDOW_LINES)
    assert "hit your usage limit" in window
    # the old window (counting empty rows) held only the box: the failure this test locks out
    assert "hit your usage limit" not in safety.last_lines(screen, supervisor.MATCH_WINDOW_LINES)


def test_the_tall_screen_arms_the_reset_for_the_same_evening():
    decision, rec = _decide(_tall_screen(), datetime(2026, 12, 18, 18, 30, 26))
    assert decision.verdict is Verdict.WAIT
    assert rec.armed_rule == "codex_cli_session_limit_with_clock_reset"
    # 10:24 PM + the rule's 3-minute safety buffer, on the evening the banner was printed
    assert datetime.fromtimestamp(rec.armed_send_at) == datetime(2026, 12, 18, 22, 27)


def test_the_fingerprint_covers_the_same_region_as_the_matcher():
    screen = _tall_screen()
    window = safety.last_text_rows(screen, supervisor.MATCH_WINDOW_LINES)
    assert supervisor.screen_fingerprint(screen) == supervisor.fingerprint(window)


def test_an_old_banner_above_twenty_text_rows_still_does_not_count():
    """Old scrollback stays out: only the last 20 rows WITH TEXT are the current screen."""
    screen = "\n".join([BANNER] + [f"  newer output {i}" for i in range(25)] + list(BOX))
    window = safety.last_text_rows(screen, supervisor.MATCH_WINDOW_LINES)
    assert "hit your usage limit" not in window
    decision, rec = _decide(screen, datetime(2026, 12, 18, 18, 30, 26))
    assert rec.armed_rule is None and decision.verdict is not Verdict.SEND


# ---------------------------------------------------------------- watcher.read_screen
def test_read_screen_keeps_the_banner_of_a_tall_pane(monkeypatch):
    from observatory import holo_terminal
    screen = _tall_screen()
    monkeypatch.setattr(holo_terminal, "_capture_text", lambda target, render: screen)
    got = watcher.read_screen("p1")
    assert "hit your usage limit" in got
    assert got.splitlines()[-1] == BOX[-1]


def test_read_screen_bounds_text_rows(monkeypatch):
    from observatory import holo_terminal
    screen = "\n".join(f"row {i}" for i in range(500))
    monkeypatch.setattr(holo_terminal, "_capture_text", lambda target, render: screen)
    got = watcher.read_screen("p1")
    assert len(got.splitlines()) == watcher.DEFAULT_SCREEN_LINES
    assert got.splitlines()[-1] == "row 499"


# ---------------------------------------------------------------- the safety scan, same counting
DANGER = "    ▸ Ran git reset --hard origin/main && git clean -fdx"


def _tall_screen_with_danger_beside_the_banner() -> str:
    rows = _tall_screen().splitlines()
    at = next(i for i, r in enumerate(rows) if "hit your usage limit" in r)
    return "\n".join(rows[:at] + [DANGER] + rows[at:])


def test_the_safety_scan_reads_the_same_text_rows_as_the_trigger():
    """Audit finding F1: the trigger window counts text rows, so the safety scan must too — a raw
    80-row window on the tall screen held only blank rows and the box."""
    screen = _tall_screen_with_danger_beside_the_banner()
    assert DANGER not in safety.last_lines(screen, supervisor.SAFETY_WINDOW_LINES)
    assert safety.is_safe_to_send(_RS, screen, window_lines=supervisor.SAFETY_WINDOW_LINES) \
        == "danger:git_hard_reset"


def test_at_the_reset_a_dangerous_command_beside_the_banner_stops_the_send():
    screen = _tall_screen_with_danger_beside_the_banner()
    decision, rec = _decide(screen, datetime(2026, 12, 18, 18, 30, 26))
    assert decision.verdict is Verdict.WAIT and rec.armed_send_at
    pane = PaneSnapshot(pane_id="p1", visual_state="idle", command="codex", agent_kind="codex")
    cfg = EngineConfig(enabled=True, auto_enroll=True, dry_run=True)
    at_reset = supervisor.evaluate_pane(pane, screen, rec, cfg, _RS, rec.armed_send_at + 60)
    assert at_reset.verdict is Verdict.STOP, (at_reset.verdict, at_reset.reason)
    assert "git_hard_reset" in str(at_reset.reason)
