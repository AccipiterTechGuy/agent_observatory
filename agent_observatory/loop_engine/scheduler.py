"""RetryScheduler — pure timing decisions: is a pane's retry due, how long is the next backoff, is the
schedule exhausted, and has loop protection tripped (same rule firing too often). Operates on a
:class:`~loop_engine.models.PaneRecord` + :class:`~loop_engine.models.Rule` + ``now``.
"""
from __future__ import annotations

from typing import Optional

from .models import PaneRecord, Rule
from .timeparse import parse_duration

# Rate cap: the DUMB, defeat-proof backstop — a pane may be nudged at most LOOP_MAX_FIRES times per
# LOOP_WINDOW_S, period. The window is 1 HOUR (the 5-min original was too short: the live burn was 4
# sends spread over 16 min, so minute-gaps pruned the window and it never tripped). recent_fires is
# KEPT across recovery-resets, so this counter can't be cleared by the incident/recovery logic.
LOOP_WINDOW_S = 3600.0     # 1 hour
LOOP_MAX_FIRES = 3

# HARD lifetime ceiling per pane — a simple absolute counter NOTHING resets (not recovery, not a new
# incident). After this many total sends the engine stops touching the pane until it closes / a human
# resets. The last line of defence against any timing/reset bug.
MAX_TOTAL_SENDS_PER_PANE = 25

# A non-schedule sending action (plain ``continue``) is one-shot per piece of evidence: anti-retrigger
# stops a re-send on the same screen, so it needs no backoff list.
DEFAULT_MAX_RETRIES_NO_SCHEDULE = 1


def max_retries(rule: Rule) -> int:
    """How many sends the rule allows before it is exhausted."""
    return len(rule.retry_schedule) if rule.retry_schedule else DEFAULT_MAX_RETRIES_NO_SCHEDULE


def is_exhausted(rule: Rule, record: PaneRecord) -> bool:
    """True once the pane has used up the rule's allotted sends."""
    return record.retry_count >= max_retries(rule)


def schedule_wait_seconds(rule: Rule, retry_count: int) -> Optional[float]:
    """Seconds to wait before the (retry_count-th) send, from ``retry_schedule``. None if the rule has
    no schedule (send immediately) or the index is past the end (exhausted)."""
    sched = rule.retry_schedule
    if not sched:
        return None
    if retry_count >= len(sched):
        return None
    return parse_duration(sched[retry_count])


def is_due(record: PaneRecord, now: float) -> bool:
    """True if there is no pending wait window, or it has elapsed."""
    return record.next_retry_at is None or now >= record.next_retry_at


def prune_fires(recent_fires: tuple[float, ...], now: float,
                window: float = LOOP_WINDOW_S) -> tuple[float, ...]:
    """Drop fire timestamps older than the loop-protection window."""
    cutoff = now - window
    return tuple(t for t in recent_fires if t >= cutoff)


def loop_protection_tripped(record: PaneRecord, now: float,
                            window: float = LOOP_WINDOW_S, limit: int = LOOP_MAX_FIRES) -> bool:
    """True if the pane has fired >= ``limit`` times within ``window`` (the rate cap, default 3/hour)."""
    return len(prune_fires(record.recent_fires, now, window)) >= limit


def send_cap_reached(record: PaneRecord, cap: int = MAX_TOTAL_SENDS_PER_PANE) -> bool:
    """True once the pane has hit its absolute lifetime send ceiling (immune to any reset)."""
    return record.total_sends >= cap


def register_fire(record: PaneRecord, rule: Rule, now: float) -> None:
    """Record that a send just happened: bump counters, append the fire, advance the wait window.

    Also sets ``pace_until`` — the SCHEDULE-BEATS-FINGERPRINT floor. ``next_retry_at`` alone was not
    enough: on 2026-07-17 the nudge made the pane busy, the busy-recovery reset cleared
    ``next_retry_at`` and ``retry_count``, and the next tick read the same banner as a brand-new
    incident with a fresh 30s window — three sends in three minutes off a 30s/2m/5m schedule. The
    engine's own typed word changing the screen must never buy it another send, so this floor
    survives every reset path (like ``recent_fires``).
    """
    record.recent_fires = prune_fires(record.recent_fires, now) + (now,)
    record.retry_count += 1
    record.total_sends += 1                         # lifetime counter — never reset
    record.last_action_at = now
    record.last_action = "send_continue"
    nxt = schedule_wait_seconds(rule, record.retry_count)
    record.next_retry_at = (now + nxt) if nxt is not None else None
    if nxt is not None:
        record.pace_until = max(record.pace_until or 0.0, now + nxt)
        record.pace_rule = rule.name
