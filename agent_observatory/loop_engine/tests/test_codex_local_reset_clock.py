"""Regression: a zoneless codex reset clock is LOCAL time, not UTC.

Observed live on pane 8c7dc129aae7 (2026-10-03, Europe/Athens, EEST = UTC+3). At 16:24 codex said

    ■ You’ve hit your usage limit. ... or try again at 6:16 PM.

and the engine armed the keep-going for 21:19 — 18:16 *UTC* plus the 3-minute buffer — because the
tick handed the clock parser a UTC ``now`` and the parser assumes ``now``'s zone for a zoneless clock.
"""
import os
import time
from datetime import datetime

import pytest

from loop_engine import patterns, supervisor

BANNER = ("■ You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
          "https://chatgpt.com/codex/settings/usage to purchase more credits or try again at 6:16 PM.")


@pytest.fixture
def athens(monkeypatch):
    if not hasattr(time, "tzset"):   # POSIX-only: Windows cannot re-zone a running process
        pytest.skip("needs time.tzset() to pin the local zone (POSIX only)")
    monkeypatch.setenv("TZ", "Europe/Athens")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_zoneless_codex_clock_is_read_in_local_time(athens):
    rule = patterns.load_ruleset().by_name("codex_cli_session_limit_with_clock_reset")
    now = datetime(2026, 10, 3, 16, 24, 42).timestamp()          # local (EEST) wall clock
    wait, must_stop, from_reset = supervisor._initial_wait(rule, BANNER, now=now)
    assert (must_stop, from_reset) == (False, True)
    fire = datetime.fromtimestamp(now + wait)
    assert (fire.hour, fire.minute) == (18, 19)                    # 6:16 PM local + 3 min buffer
