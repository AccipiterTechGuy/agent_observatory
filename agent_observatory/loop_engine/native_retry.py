"""Native-retry detection — many CLIs retry a transient failure ON THEIR OWN ("retrying in 5s ·
attempt 2/5"). While that is happening the engine must NOT send: it would inject ``continue`` into a
client that is already recovering. So when a native-retry banner is seen the engine WATCHes for an
observation window and only acts if the CLI is still stuck when the window closes.
"""
from __future__ import annotations

import re

# Wording shared across CLIs (claude/codex/opencode/kimi/…). Kept broad but anchored to retry vocab so
# ordinary prose ("I'll retry the approach") doesn't trip it — we require a retry verb + a count or a
# delay, the way a real native-retry banner reads.
_NATIVE_RETRY_RE = re.compile(
    r"\bretry(?:ing)?\b[^\n]*\b(?:in\s+\d+\s*(?:ms|s|m|sec|seconds?|min)|attempt\s*#?\s*\d+|\d+\s*/\s*\d+)"
    r"|\battempt\s*#?\s*\d+\s*/\s*\d+"
    r"|\bretrying\s+after\b[^\n]*\battempt\b"          # kimi "Retrying after … · attempt N"
    r"|\bre-?trying\b[^\n]*\bin\s+\d+",
    re.IGNORECASE,
)

# Default observation window: how long to keep WATCHing a self-retrying CLI before deciding it is
# genuinely stuck (CLI_GUARD_MAIN.md native-retry section).
DEFAULT_OBSERVATION_MINUTES = 15.0


def detect(text: str) -> bool:
    """True if the tail shows the CLI is retrying on its own."""
    return _NATIVE_RETRY_RE.search(text or "") is not None


def within_observation_window(first_seen_at: float, now: float,
                              minutes: float = DEFAULT_OBSERVATION_MINUTES) -> bool:
    """True while still inside the native-retry observation window started at ``first_seen_at``."""
    if first_seen_at is None:
        return False
    return (now - first_seen_at) < (minutes * 60.0)
