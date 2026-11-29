"""Regression: a soft-wrapped limit banner is ONE sentence (2026-10-22, pane 69729282091e).

Codex's "You've hit your usage limit. … or try again at 10:44 AM." wrapped on a narrow pane. Matching
is line-scoped, so line 1 (limit, no "try again at") hit `session_limit_no_reset_time` first and armed
a blind 3h backoff; the pane sat past its 10:44 reset. A wrapped sentence must read as one line.
"""
import time
from datetime import datetime

import pytest

from loop_engine import matcher, patterns, supervisor
from loop_engine.models import logical_lines

ONE_LINE = ("■ You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
            "https://chatgpt.com/settings/usage to purchase more credits or try again at 10:44 AM.")
WRAPPED = ("■ You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit\n"
           "https://chatgpt.com/settings/usage to purchase more credits or try again at 10:44 AM.\n")
# wrap lands BETWEEN "try again at" and the clock
SPLIT_AT_CLOCK = ("■ You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage to purchase more credits or try again at\n"
                  "10:44 AM.\n")
CODEX = "codex_cli_session_limit_with_clock_reset"


@pytest.fixture
def athens(monkeypatch):
    if not hasattr(time, "tzset"):   # POSIX-only: Windows cannot re-zone a running process
        pytest.skip("needs time.tzset() to pin the local zone (POSIX only)")
    monkeypatch.setenv("TZ", "Europe/Athens")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("screen", [ONE_LINE, WRAPPED, "  prompt >\n" + WRAPPED + "\n  footer"])
def test_wrapped_banner_picks_the_clock_rule_not_the_blind_backoff(screen):
    hit = matcher.match_text_ev(patterns.load_ruleset(), screen)
    assert hit is not None and hit[0].name == CODEX


@pytest.mark.parametrize("screen", [WRAPPED, SPLIT_AT_CLOCK])
def test_wrapped_banner_waits_for_the_printed_clock(athens, screen):
    rule = patterns.load_ruleset().by_name(CODEX)
    now = datetime(2026, 10, 22, 10, 0, 37).timestamp()
    wait, must_stop, from_reset = supervisor._initial_wait(rule, screen, now=now)
    assert (must_stop, from_reset) == (False, True)
    fire = datetime.fromtimestamp(now + wait)
    assert (fire.hour, fire.minute) == (10, 47)                    # 10:44 + 3 min buffer


def test_banner_with_no_reset_clock_still_gets_the_blind_backoff():
    banner = ("■ You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit\n"
              "https://chatgpt.com/settings/usage to purchase more credits.\n")
    hit = matcher.match_text_ev(patterns.load_ruleset(), banner)
    assert hit is not None and hit[0].name == "session_limit_no_reset_time"


def test_unrelated_lines_are_never_joined():
    long_line = "x" * 100
    lines = [long_line, "", "short", long_line, "next"]
    assert [n for n, _ in logical_lines(lines)] == [1, 2, 3, 4]    # blank line / short line break runs
    assert logical_lines(["a" * 30, "b" * 30]) == [(1, "a" * 30), (2, "b" * 30)]   # too narrow to trust
