"""Regression: a Hermes pane that has EXHAUSTED its own retries must be nudged with backoff.

Observed 2026-07-27 — a `╭─ Hermes ─╮` box printed

    API call failed after 3 retries: HTTP 529: The server cluster is currently under high load.
    Please retry after a short wait and thank you for your patience. (2064) (529)

and the pane then sat idle forever: no rule matched it (the generic 5xx rule wants a
``HTTP/1.1 529`` / ``API Error: 529`` / ``"status": 529`` shape, and the bare-token forms were
deliberately removed in the 2026-07-17 audit). The same banner also appears with a client-side
cause ("API call failed after 3 retries: list index out of range", pane_logs/hermes 2026-07-26).

This test locks: (1) the banner matches, wrapped or not, on either of its two halves; (2) it wins
as a transient_error/retry_with_backoff rule (no ALWAYS_BLOCKING/LIMIT rule pre-empts it); and
(3) prose about 529s / high load / retries does NOT match it — the failure mode that caused the
2026-07-17 false-positive nudge.
"""
from loop_engine import matcher, patterns

_RS = patterns.load_ruleset()
RULE = "hermes_api_call_failed_after_retries"

# the pane's screen, wrapped exactly where the terminal wrapped it
WRAPPED_SCREEN = (
    "─ ⚡ Hermes ──────────────────────────────────────────────────────────────\n"
    "──────────────────────────────\n"
    "\n"
    "    API call failed after 3 retries: HTTP 529: The server cluster is currently under high load."
    " Please retry after a shor\n"
    "t wait and thank you for your patience. (2064) (529)\n"
)

MATCHING = [
    WRAPPED_SCREEN,
    "API call failed after 3 retries: HTTP 529: The server cluster is currently under high load."
    " Please retry after a short wait and thank you for your patience. (2064) (529)",
    "API call failed after 3 retries: list index out of range",   # same banner, client-side cause
    "API call failed after 1 retry: HTTP 529",
    # only the provider sentence left on screen (the banner line scrolled off)
    "The server cluster is currently under high load. Please retry after a short wait.",
]

NOT_MATCHING = [
    "I will retry the API call if it fails; we handle HTTP 529 responses with backoff.",
    "the server was under high load yesterday, so I added a retry",
    "docs: describe what happens when an API call fails after retries",
    "test_hermes_exhausted_retries PASSED",
]


def test_hermes_exhausted_retry_banner_is_matched():
    for screen in MATCHING:
        hit = matcher.match_text(_RS, screen)
        assert hit is not None and hit.name == RULE, f"{screen[:60]!r} -> {hit and hit.name}"
        assert hit.action == "retry_with_backoff"
        assert hit.category == "transient_error"


def test_prose_about_529s_does_not_match():
    for screen in NOT_MATCHING:
        hit = matcher.match_text(_RS, screen)
        assert hit is None or hit.name != RULE, f"FALSE POSITIVE: {screen[:60]!r} -> {hit.name}"


def test_rule_has_a_real_backoff_ladder():
    rule = _RS.by_name(RULE)
    assert rule is not None and rule.enabled
    assert len(rule.retry_schedule) >= 3, "retry_with_backoff needs a ladder to pace the nudges"
