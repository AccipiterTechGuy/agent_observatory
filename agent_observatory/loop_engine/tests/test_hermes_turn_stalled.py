"""Regression: a Hermes turn that ended with NO usable reply must be nudged, not left to rot.

Hermes' ``run_agent.AIAgent._format_turn_completion_explanation`` maps an abnormal
``turn_exit_reason`` to a "⚠️ No reply: …" sentence and returns it as the turn's *final_response* —
so it renders as ordinary assistant text inside the ``╭─ ⚕ Hermes ─╮`` box and the pane then sits
idle forever. Most of those sentences literally end with "Send `continue`", which is exactly what
this engine types.

The one branch that a nudge CANNOT fix (ollama context window too small) must win first — it needs
an operator, so it is a separate blocking rule placed ABOVE the generic one in the rule file.

Strings verified against hermes-agent 0.16.0 (run_agent.py `_format_turn_completion_explanation`,
agent/chat_completion_helpers.py `handle_max_iterations`).
"""
from loop_engine import matcher, patterns

_RS = patterns.load_ruleset()
RULE = "hermes_turn_stalled_no_reply"
BLOCKING_RULE = "hermes_no_reply_context_too_small"

PREFIX = "⚠️ No reply: "

# one entry per abnormal turn_exit_reason Hermes can render
NUDGEABLE = [
    PREFIX + "the per-turn iteration/cost budget was exhausted before a final answer. Send `continue` to keep going.",
    PREFIX + "the maximum tool-iteration limit was reached before a final answer. Send `continue` to keep going, or raise `max_iterations`.",
    PREFIX + "an error occurred near the iteration limit before a final answer. Check the tool output above, then send `continue`.",
    PREFIX + "the model returned empty content after retries and any fallback providers. Try `continue`, switch model/provider, or inspect the tool output above.",
    PREFIX + "streaming stopped early and only a partial response was recovered. Send `continue` to resume from where it stopped.",
    PREFIX + "no new content was produced this turn; showing recovered prior context. Send `continue` to retry.",
    PREFIX + "the request was interrupted mid-call before a reply was received. Send `continue` to retry.",
    PREFIX + "the turn stopped while a tool result was still pending and the model produced no follow-up text. Send `continue` to let it summarize.",
    # the max-iteration summary path prints its own banner / fallback sentences
    "⚠️  Reached maximum iterations (90). Requesting summary...",
    "I reached the iteration limit and couldn't generate a summary.",
    "I reached the maximum iterations (90) but couldn't summarize. Error: boom",
]

# as it actually renders on the pane: indented inside the Hermes box
BOXED = (
    "╭─ ⚕ Hermes ──────────────────────────────────────────────────────────────╮\n"
    "    " + PREFIX + "the per-turn iteration/cost budget was exhausted before a final answer. Send\n"
    "    `continue` to keep going.\n"
    "╰─────────────────────────────────────────────────────────────────────────╯\n"
)

NOT_MATCHING = [
    "the candidate budget is exhausted after 10,000 tries — see occurrence/schedule.rs",
    "test result: ok. 139 passed; skip_next_on_once_consumes_pending_when_exhausted ... ok",
    "I reached the end of the file and stopped there",
    "no reply from the reviewer yet, I'll keep working",
]


def test_every_no_reply_reason_is_nudged():
    for screen in NUDGEABLE:
        hit = matcher.match_text(_RS, screen)
        assert hit is not None and hit.name == RULE, f"{screen[:70]!r} -> {hit and hit.name}"
        assert hit.action == "retry_with_backoff"


def test_all_retries_exhausted_is_nudged_by_the_generic_rule():
    """The ``all_retries_exhausted_no_response`` sentence names "rate limits" behind a ⚠ glyph, so
    the generic ``rate_limit_or_quota_pressure`` banner rule claims it first (it sits earlier in the
    file). That is the intended "generic catches the common case" design and the remedy is identical
    — retry_with_backoff — so what this locks is the ACTION, not which rule gets the credit."""
    screen = PREFIX + ("all API retries were exhausted before a response was produced "
                       "(provider errors / rate limits). Try `continue` or switch provider.")
    hit = matcher.match_text(_RS, screen)
    assert hit is not None, "no rule matched — the pane would sit idle forever"
    assert hit.action == "retry_with_backoff", f"{hit.name} -> {hit.action}"
    assert hit.name in (RULE, "rate_limit_or_quota_pressure")


def test_boxed_render_still_matches():
    hit = matcher.match_text(_RS, BOXED)
    assert hit is not None and hit.name == RULE, f"boxed -> {hit and hit.name}"


def test_context_too_small_stops_instead_of_nudging():
    screen = PREFIX + ("the local model's context window was too small to finish. "
                       "Increase the context size or use a larger model.")
    hit = matcher.match_text(_RS, screen)
    assert hit is not None and hit.name == BLOCKING_RULE, f"-> {hit and hit.name}"
    assert hit.action == "stop", "a nudge cannot fix a too-small context window"


def test_prose_about_budgets_and_iterations_does_not_match():
    for screen in NOT_MATCHING:
        hit = matcher.match_text(_RS, screen)
        assert hit is None or hit.name != RULE, f"FALSE POSITIVE: {screen[:60]!r} -> {hit.name}"
