"""Regression: Kimi's weekly (7-day) quota banner is a STOP, not a retry.

Observed 2026-09-09 on pane b0baf95132c1 (kimi K3, CO seat of train card
`history-integrity-4-publication-handshake-staged-resync-drain`, worktree 2026-09-09_0002), right
after a 21-test pytest run finished:

    Error: [provider.auth_error] 403 You've reached your weekly (7-day) usage limit. Your quota will
    reset when the current 7-day window ends. To continue now, purchase extra usage or upgrade …

NO rule in any of the three files matched it — the whole 15k scrollback came back clean. The Kimi
section covered TPD / 5h period / monthly / billing cycle / insufficient balance, and the generic
`session_limit_no_reset_time` wants `your (session|usage|daily|weekly) limit`, which the interposed
`(7-day) usage` breaks. So the card stalled and the pane just sat there.

Two things this rule must get right, both asserted below:

1. It matches on the WHICH-limit half, never on `provider.auth_error` / `403` alone — those ride on
   every real auth failure, which `auth_or_project_problem` already owns.
2. Its action is `stop`. Every other Kimi limit rule is a `delayed_limit_retry` that types the
   continue word; on a 7-day window with no reset clock printed, a 1h/6h/12h ladder would wake into
   the same 403 and leave the card "retrying" for days.
"""
from loop_engine import matcher, models, patterns, safety, supervisor

_RS = patterns.load_ruleset()
RULE = "kimi_weekly_7day_limit"

# Verbatim tail of the live pane, wrap included (the banner breaks after "will reset when the").
LIVE_SCREEN = (
    " ✨ That was a progress note, not a handoff — the run cannot advance without one.\n"
    "    is COMPLETE, finish it with `/srv/example/agent_observatory_clone/train_runs/"
    "2026-09-09_0002/bin/coder done\n"
    '    "summary"`.\n'
    "   Error: [provider.auth_error] 403 You've reached your weekly (7-day) usage limit. "
    "Your quota will reset when the\n"
    " current 7-day window ends. To continue now, purchase extra usage or upgrade your plan:\n"
    " https://www.kimi.com/membership/subscription?tab=quota\n"
    "   If this persists, run `/export-debug-zip` and share the file with us for diagnosis.\n"
)

MATCHING = [
    LIVE_SCREEN,
    # Matching is LINE-SCOPED and this banner wraps, so each half has to stand on its own: a narrower
    # pane splits one fragment and the rule still has to land on the other.
    "Error: [provider.auth_error] 403 You've reached your weekly (7-day) usage\n"
    "limit. Your quota will reset when the\n"
    "current 7-day window ends.",
    "403 You've reached your weekly (7-day) usage limit. Your quota will reset\n"
    "when the current 7-day\n"
    "window ends.",
]

NOT_MATCHING = [
    "Error: [provider.auth_error] 403 Invalid API key.",        # a real auth fault, not a quota
    "403 Forbidden",                                            # bare status code
    "The weekly report shows a 7-day window for the usage limit calculation.",   # agent prose
    "I will compute the 7-day rolling window ends timestamp in the test.",       # agent prose
    "test_kimi_weekly_7day_limit ... PASSED",                   # this repo's own test output
]


def test_live_screen_is_claimed_as_a_session_limit():
    for screen in MATCHING:
        hit = matcher.match_text(_RS, screen)
        assert hit is not None and hit.name == RULE, f"{screen[:60]!r} -> {hit and hit.name}"
        assert hit.category == "session_limit"
        assert hit.action == "stop"


def test_the_rule_never_types_the_continue_word():
    """The whole point: a dead 7-day window must not be served a retry ladder."""
    hit = matcher.match_text(_RS, LIVE_SCREEN)
    assert hit.action not in models.SENDING_ACTIONS
    assert hit.send_text is None
    assert not hit.retry_schedule


def test_it_fires_inside_the_window_the_supervisor_actually_reads():
    """Trigger matching sees only the last MATCH_WINDOW_LINES — the banner has to survive the crop."""
    window = safety.last_lines(LIVE_SCREEN, supervisor.MATCH_WINDOW_LINES)
    ev = matcher.match_text_ev(_RS, window)
    assert ev is not None and ev[0].name == RULE
    assert "weekly (7-day) usage limit" in ev[1].line


def test_auth_faults_and_prose_do_not_match():
    for screen in NOT_MATCHING:
        hit = matcher.match_text(_RS, screen)
        assert hit is None or hit.name != RULE, f"FALSE POSITIVE: {screen[:60]!r} -> {hit.name}"


def test_a_plain_auth_fault_still_belongs_to_its_own_rule():
    """The new rule must not have swallowed the generic auth-problem case."""
    hit = matcher.match_text(_RS, "Error: [provider.auth_error] 403 Invalid API key.")
    assert hit is not None and hit.name == "auth_or_project_problem"


def test_the_other_kimi_limit_banners_keep_their_own_rules():
    for screen, want in (
        ("request reached organization TPD rate limit", "kimi_tpd_rate_limit"),
        ("You've reached kimi monthly usage limit", "kimi_monthly_limit"),
        ("exceeded_current_quota_error", "kimi_quota_exceeded"),
    ):
        hit = matcher.match_text(_RS, screen)
        assert hit is not None and hit.name == want, f"{screen!r} -> {hit and hit.name}"
