"""Regression: a provider PLAN/QUOTA exhaustion seen through Hermes is a LIMIT, not a transient error.

Observed 2026-07-27 on pane cf301d5f1716 (MiniMax provider, 5h window at 0%):

    API call failed after 3 retries: HTTP 429: Token Plan usage limit reached: Upgrade your
    Token Plan or purchase Credits for more usage. (2056)

It wears the same "API call failed after N retries" jacket as the transient 529 banner, so
``hermes_api_call_failed_after_retries`` (30s/2m/5m) would have claimed it and typed `keep going`
three times into a pane whose quota window does not reopen for hours — the exact token-burn shape
of the 2026-06-29 / 2026-07-01 incidents. LIMIT precedence must put the long ladder in front.
"""
from loop_engine import matcher, patterns, supervisor

_RS = patterns.load_ruleset()
RULE = "hermes_provider_plan_quota_exhausted"

LIVE_SCREEN = (
    "─ ⚕ Hermes ────────────────────────────────────────────────────────────────────\n"
    "\n"
    "    API call failed after 3 retries: HTTP 429: Token Plan usage limit reached: Upgrade your\n"
    "    Token Plan or purchase Credits for more usage. (2056)\n"
    "\n"
    "❯ \n"
)

MATCHING = [
    LIVE_SCREEN,
    "Token Plan usage limit reached: Upgrade your Token Plan or purchase Credits for more usage.",
    "HTTP 429: Token Plan usage limit reached",
    "API call failed after 3 retries: HTTP/1.1 429: Token Plan usage limit reached: purchase Credits",
]

NOT_MATCHING = [
    "we should upgrade the token plan docs and mention credits",
    "the tool output was truncated because a usage limit reached the display cap",
    "API call failed after 3 retries: HTTP 529: The server cluster is currently under high load.",
]


def test_quota_banner_wins_as_a_limit_not_a_transient_error():
    for screen in MATCHING:
        hit = matcher.match_text(_RS, screen)
        assert hit is not None and hit.name == RULE, f"{screen[:60]!r} -> {hit and hit.name}"
        assert hit.category == "session_limit"
        assert hit.action == "delayed_limit_retry"


def test_first_wait_is_long_not_the_transient_30s():
    rule = _RS.by_name(RULE)
    wait, must_stop, from_reset = supervisor._initial_wait(rule, LIVE_SCREEN)
    assert not must_stop and not from_reset      # no reset clock is printed in this banner
    assert wait is not None and wait >= 30 * 60, f"first retry after {wait}s — too eager for a quota window"


def test_transient_hermes_banner_is_unaffected():
    """The 529 capacity blip must still be handled by the fast transient rule."""
    hit = matcher.match_text(
        _RS, "API call failed after 3 retries: HTTP 529: The server cluster is currently under high load.")
    assert hit is not None and hit.name == "hermes_api_call_failed_after_retries"


def test_other_usage_limit_phrasings_still_land_in_the_limit_bucket():
    """A provider that words it differently ("… usage limit reached for <plan>") is claimed by the
    generic ``gemini_cli_usage_limit_clock_reset`` rule, which sits earlier in the LIMIT file. Which
    rule gets the credit does not matter; what matters is that no such banner ever falls through to
    a transient 30s/2m/5m retry."""
    hit = matcher.match_text(
        _RS, "API call failed after 3 retries: HTTP/1.1 429: monthly usage limit reached for this key")
    assert hit is not None and hit.category == "session_limit", f"-> {hit and (hit.name, hit.category)}"
    wait, _, _ = supervisor._initial_wait(hit, "monthly usage limit reached for this key")
    assert wait is None or wait >= 30 * 60, f"limit banner would retry after {wait}s"


def test_prose_does_not_match():
    for screen in NOT_MATCHING:
        hit = matcher.match_text(_RS, screen)
        assert hit is None or hit.name != RULE, f"FALSE POSITIVE: {screen[:60]!r} -> {hit.name}"
