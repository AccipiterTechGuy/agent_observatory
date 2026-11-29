"""Regression: Kimi's framed provider fault (`Error: [provider.rate_limit] 429 …`) is a transient error.

Observed 2026-07-30 on pane 267576cdfcfd (kimi K3, train worktree 2026-07-30_0004), right after a
`cargo check` tool call:

    Error: [provider.rate_limit] 429 The engine is currently overloaded, please try again later
    If this persists, run `/export-debug-zip` and share the file with us for diagnosis. …

The turn simply ended — no `Retrying after rate limit · attempt` banner, so ``kimi_native_retry_banner``
never claimed it and NO rule in any of the three files matched. The pane sat idle instead of being
nudged. The banner carries no reset clock, so it is a transient error on a short ladder, not a limit.
"""
from loop_engine import matcher, patterns

_RS = patterns.load_ruleset()
RULE = "kimi_provider_rate_limit_overloaded"

LIVE_SCREEN = (
    " ◍ Ran a command\n"
    "   $ cargo check -p example-core 2>&1 | grep -E '^error' -A10 | head -80; echo DONE\n"
    "   error[E0432]: unresolved import `tree::project_run_started`\n"
    "   ... (79 more lines, ctrl+o to expand)\n"
    "   Error: [provider.rate_limit] 429 The engine is currently overloaded, please try again later\n"
    "   If this persists, run `/export-debug-zip` and share the file with us for diagnosis.\n"
)

MATCHING = [
    LIVE_SCREEN,
    "Error: [provider.rate_limit] 429 The engine is currently overloaded, please try again later",
    "  Error: [provider.overloaded] the engine is busy",
]

NOT_MATCHING = [
    "we back off on provider.rate_limit 429 responses",          # prose about the code
    "# Error: [provider.rate_limit] handling is documented below",  # a code comment on screen
    "test_kimi_provider_rate_limit ... PASSED",                  # this repo's own test output
    "429 The engine is currently overloaded, please try again later",  # bare text, no framed label
]


def test_live_screen_is_claimed_as_a_transient_error():
    for screen in MATCHING:
        hit = matcher.match_text(_RS, screen)
        assert hit is not None and hit.name == RULE, f"{screen[:60]!r} -> {hit and hit.name}"
        assert hit.category == "transient_error"
        assert hit.action == "retry_with_backoff"
        assert hit.send_text == "continue"


def test_prose_and_test_output_do_not_match():
    for screen in NOT_MATCHING:
        hit = matcher.match_text(_RS, screen)
        assert hit is None or hit.name != RULE, f"FALSE POSITIVE: {screen[:60]!r} -> {hit.name}"


def test_native_retry_banner_still_owns_the_retrying_case():
    """When Kimi prints its own retry banner, that rule keeps the pane (do not pre-empt)."""
    hit = matcher.match_text(_RS, "Retrying after rate limit · attempt 2/5")
    assert hit is not None and hit.name == "kimi_native_retry_banner"
