"""A USED-UP QUOTA IS A WAIT, NEVER AN ENGINE ERROR (card send-gate-finish-the-train-s-own-send).

Run 2026-11-27_0004 (card ``security-log``, lane 1), 16:3x: the Codex auditor's pane showed
``⚠ Heads up, you have less than 5% of your 5h limit left …`` and then ``■ You’ve hit your usage
limit. Upgrade to Pro (…), visit … to purchase more credits or try again at 7:35 PM.``, and the
train held the run as ``ENGINE ERROR (needs a code fix)``. The owner: "it's very clear that if there
is *You've hit your usage limit* it's not an engine error".

The train had no quota state; the Crew Deck's loop engine had one. This module gives the train the
loop engine's — IMPORTED, not copied: its limit rules (``loop_engine/rules/CLI_LIMIT_PATTERNS.md``,
the operator's own edits and switches included), its matcher, which reads a soft-wrapped banner as
one line (``loop_engine.models.logical_lines``), and its reset-time reading (a local clock rolled
past midnight, a relative "resets in …", the rule's safety buffer — ``loop_engine.supervisor``). A
banner with no reset time waits the rule's back-off schedule (3 h, 6 h, 12 h), else the loop
engine's one-hour fallback.

USED UP, NOT LOW: every banner one of the loop engine's WAITING limit rules recognises is a used-up
quota (codex, Claude, OpenCode's subscription quota, Antigravity's Starter Quota, Gemini's
RESOURCE_EXHAUSTED, an HTTP 429/402 usage limit, Grok, Kimi, Hermes …) — except a STATUS of what is
LEFT (:data:`_LEFT_RE`): codex's rule also matches its status line ``⚠ weekly limit: 18% left ·
/status`` and its ``/status`` panel (``5h limit: [██░] 80% used``), and neither means the quota is
gone. A rule that STOPS for a human (``stop`` — Kimi's weekly 7-day window, a credit balance
too low — or a model change with no reset time) is a used-up quota too: a QUOTA hold that does
not go on by itself (``Quota.auto`` False) — the operator decides, never a turn timeout or an
ENGINE ERROR. A rule that only hints is none.

Pure apart from reading the rule files; no I/O on panes.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from loop_engine import matcher, patterns, scheduler, supervisor
from loop_engine.models import Rule, RuleSet, logical_lines

#: The rule actions that WAIT for a quota to come back (the loop engine's own vocabulary). A rule
#: that stops for a human (``stop``, a model change with no reset time) or only hints is not one.
_WAIT_ACTIONS = frozenset({"wait_until_reset_then_continue", "wait_relative_reset_then_continue",
                           "wait_relative_or_clock_reset_then_continue",
                           "wait_or_stop_for_manual_model_change", "delayed_limit_retry"})
#: The rule actions that STOP for a human: still a used-up quota, but no wait the train can end.
_STOP_ACTIONS = frozenset({"stop"})
#: Explicit evidence that a quota IS GONE — a row carrying it is never set aside as a status, even
#: when it also states an amount (``You've hit your usage limit (100% used) …`` — audit rework #5).
#: An upsell beside an amount (``18% left · Upgrade to Pro for more usage``) is NOT such evidence
#: (audit rework #6): only words that say the quota ran out.
_HARD_RE = re.compile(
    r"\b(?:hit|reached|exceeded|used up|run out|ran out|exhausted)\b"
    r"|\btry again (?:at|in|later)\b"
    r"|\b100(?:\.0+)?\s*%\s*used\b|\b0(?:\.0+)?\s*%\s*(?:left|remaining)\b", re.I)
#: A STATUS of what is left (or used) of a quota — never a used-up one.
_LEFT_RE = re.compile(
    r"\d+(?:\.\d+)?\s*%\s*(?:left|remaining|used)\b|\b(?:left|remaining)\s*[·|]"
    r"|\[[█▉▊▋▌▍▎▏░▒▓ ]{4,}\]", re.I)
#: Which limit, in the banner's own words, for the card (``usage limit``, ``session limit`` …).
_KIND_RE = re.compile(
    r"\b(session|usage|daily|weekly|monthly|message|5h|5-hour|opus|individual|free|go|plan)\s+"
    r"(limit|quota)\b", re.IGNORECASE)
#: The screen's last rows a banner must sit in to be CURRENT — the loop engine's own trigger window.
WINDOW_LINES = supervisor.MATCH_WINDOW_LINES
#: The loop engine's wait when a banner names no reset time and its rule has no schedule.
FALLBACK_WAIT_S = supervisor.DEFAULT_RESET_FALLBACK_S

_ruleset_cache: dict = {}


def _rules() -> RuleSet:
    """The loop engine's rule set, re-read when a rule file changed (the Settings rules editor)."""
    d = patterns.RULES_DIR
    stamp = tuple((f, _mtime(Path(d) / f)) for f in (patterns.ALWAYS_BLOCKING_FILE,
                                                     patterns.LIMIT_FILE, patterns.ERROR_FILE))
    if _ruleset_cache.get("stamp") != stamp:
        _ruleset_cache["rules"] = patterns.load_ruleset()
        _ruleset_cache["stamp"] = stamp
    return _ruleset_cache["rules"]


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


@dataclass(frozen=True)
class Quota:
    """A used-up quota on a seat's pane, and when the train goes on."""
    cli: str
    rule: str
    kind: str            # "usage limit", "session limit", … ("quota" when the banner names none)
    line: str            # the banner line (one logical line, bounded)
    wait_s: float        # from the reading until the train goes on (the rule's buffer included)
    from_reset: bool     # the reset time was READ OFF THE SCREEN
    reset_at: Optional[float] = None    # the reset itself (epoch), when read off the screen
    resume_at: float = 0.0              # when the train goes on (epoch)
    attempt: int = 0                    # 0 = the first wait on this banner; back-off steps after
    #: the train ends the wait by itself (False: the rule stops for a human — only a ruling ends it)
    auto: bool = True
    #: (``auto`` False) why it needs a human, in the rule's own words
    note: str = ""

    def resets(self) -> str:
        """``resets at 19:35`` / ``no reset time on screen — waiting 3 h (back-off)`` /
        ``no reset the train can wait for — it needs you``."""
        if not self.auto:
            return "no reset the train can wait for — it needs you"
        if self.reset_at is not None:
            return f"resets at {_clock(self.reset_at)}"
        return f"no reset time on screen — waiting {_span(self.wait_s)} (back-off)"

    def label(self, seat_token: str) -> str:
        """``codex on the AU pane, usage limit, resets at 19:35``."""
        return f"{self.cli or 'the CLI'} on the {seat_token} pane, {self.kind}, {self.resets()}"


def _clock(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).astimezone().strftime("%H:%M")


def _span(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    h, m = divmod(s // 60, 60)
    return f"{h} h" if h and not m else f"{h} h {m} min" if h else f"{max(1, m)} min"


def used_up_quota(screen: str, cli: str = "", *, now: Optional[float] = None,
                  attempt: int = 0) -> Optional[Quota]:
    """The used-up quota ``screen`` shows NOW — a banner of the loop engine's limit rules in the
    screen's last :data:`WINDOW_LINES` rows that says the quota IS gone — else ``None``.

    ``attempt``: how many times the train already waited on this banner and found it still there
    (0 the first time): a banner with no reset time waits the rule's back-off step for it (3 h,
    6 h, 12 h, then 12 h again), else :data:`FALLBACK_WAIT_S`."""
    now = time.time() if now is None else float(now)
    window = "\n".join(str(screen or "").splitlines()[-WINDOW_LINES:])
    if not window.strip():
        return None
    # a STATUS of what is left is never the evidence: those lines are set aside BEFORE matching, so
    # one drawn above the real banner (codex's ``⚠ weekly limit: 18% left · /status`` over ``You've
    # hit your usage limit … try again at 7:35 PM``) cannot hide it — and its own clock (``resets
    # 22:41``) is never read as the reset (audit rework #3)
    # FIRST each drawn row: a status row is blanked where it stands, so a full-width one is never
    # glued onto the banner under it (a narrow pane, audit rework #4); THEN the wrapped runs are
    # merged by the loop engine's own parser and a status that only reads as one once merged goes
    rows = ["" if _benign(r) else r for r in window.splitlines()]
    kept = [text for _n, text in logical_lines(rows) if not _benign(text)]
    window = "\n".join(kept)
    if not window.strip():
        return None
    rules = [r for r in _rules().limits
             if r.enabled and r.category == "session_limit"
             and (r.action in _WAIT_ACTIONS or r.action in _STOP_ACTIONS)]
    hit = matcher.first_text_match_ev(rules, window)
    if hit is None:
        return None
    rule, ev = hit
    line = " ".join(str(ev.line or "").split())
    m = _KIND_RE.search(line)
    kind = f"{m.group(1).lower()} {m.group(2).lower()}" if m else "quota"
    human = Quota(cli=str(cli or ""), rule=rule.name, kind=kind, line=line[:240], wait_s=0.0,
                  from_reset=False, resume_at=0.0, auto=False, note=str(rule.message or "")[:200])
    if rule.action in _STOP_ACTIONS:
        return human                      # used up, and only a human goes on (the rule says so)
    wait, must_stop, from_reset = supervisor._initial_wait(rule, window, now=now)
    if must_stop or wait is None:
        return human                      # a cap only a human resolves (a model change)
    reset_at = None
    if from_reset:
        reset_at = now + max(0.0, wait - rule.safety_buffer_minutes * 60)
    elif attempt:
        wait = _backoff(rule, attempt)
    return Quota(cli=str(cli or ""), rule=rule.name, kind=kind, line=line[:240],
                 wait_s=float(wait), from_reset=bool(from_reset), reset_at=reset_at,
                 resume_at=now + float(wait), attempt=attempt)


def _benign(text: str) -> bool:
    """A STATUS of what is left or used — and no explicit evidence that the quota is gone."""
    return bool(_LEFT_RE.search(text)) and not _HARD_RE.search(text)


def _backoff(rule: Rule, attempt: int) -> float:
    """The loop engine's back-off for a banner with no reset time, step ``attempt``."""
    wait = scheduler.schedule_wait_seconds(rule, attempt)
    if wait is None and rule.retry_schedule:
        wait = scheduler.schedule_wait_seconds(rule, len(rule.retry_schedule) - 1)
    return float(wait if wait is not None else FALLBACK_WAIT_S)
