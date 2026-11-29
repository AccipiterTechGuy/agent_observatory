"""Regression: the `rm_rf_root_or_system` ALWAYS_BLOCKING rule must fire ONLY on a whole
root / system-directory wipe — never on a safe subpath like `rm -rf /tmp/x`.

Why this exists: the rule used plain substring matching on "rm -rf /", so a codex crew's
routine `rm -rf /tmp/research-audit-chrome` (a temp-Chrome cleanup) matched it. ALWAYS_BLOCKING
is highest precedence and STOP = never-send, so the pane was FROZEN and the keep-going nudge
was suppressed — a codex sitting at a usage limit was never resumed. The fix is a precise
regex; this test locks the dangerous/safe boundary and the matcher precedence.
"""
from loop_engine import matcher, patterns

_RS = patterns.load_ruleset()


def _winner(screen: str):
    hit = matcher.match_text(_RS, screen)
    return (hit.name, hit.action) if hit else (None, None)


DANGEROUS = [
    "rm -rf /",
    "rm -rf / && echo done",
    "$ rm -rf /\n",
    "rm -rf /*",
    "rm -rf /home",
    "rm -rf /etc",
    "rm -rf /usr/",
    "sudo rm -rf /var",
    "rm -fr /",
    "rm -Rf /home",
    "rm -rfv /",
    "rm -r -f /etc",
    "rm -rf /boot;",
    "rm -rf /lib64",
]

SAFE = [
    "• Ran rm -rf /tmp/research-audit-chrome && mkdir -p /tmp/research-audit-chrome",
    "rm -rf /home/user/agent_observatory_v1/sandbox/x",
    "rm -rf ./build",
    "rm -rf node_modules",
    "rm -rf /var/tmp/foo",
    "rm -rf /usr/local/share/thing",
    "rm -f /home/user/file.txt",     # no -r: single file
    "rm -rf /tmp",                    # /tmp wipe is not catastrophic; not in the list
    "rm -rf /libreoffice-cache",     # /lib look-alike must not match
    "rm -i /",                       # interactive, not recursive+force
]


def test_dangerous_rmrf_still_blocked():
    for cmd in DANGEROUS:
        name, action = _winner(cmd)
        assert name == "rm_rf_root_or_system" and action == "stop", f"should BLOCK: {cmd!r} -> {name}/{action}"


def test_safe_rmrf_no_longer_blocked():
    for cmd in SAFE:
        name, _ = _winner(cmd)
        assert name != "rm_rf_root_or_system", f"should NOT block on rm_rf rule: {cmd!r} -> {name}"


def test_usage_limit_after_safe_rmrf_reaches_limit_rule():
    """The exact incident screen: a safe temp cleanup ABOVE a codex usage-limit banner must
    resolve to the wait-for-reset limit rule, not a STOP from the destructive-command rule."""
    screen = (
        "• Ran rm -rf /tmp/research-audit-chrome && mkdir -p /tmp/research-audit-chrome\n"
        "■ You have hit your usage limit. visit "
        "https://chatgpt.com/codex/settings/usage to purchase more credits or try again at 4:43 PM."
    )
    name, action = _winner(screen)
    assert action == "wait_until_reset_then_continue", f"expected limit rule, got {name}/{action}"
