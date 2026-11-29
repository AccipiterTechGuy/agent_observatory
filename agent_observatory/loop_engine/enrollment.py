"""Enrollment — the pure function that turns (live panes + settings) into the watched set.

No YAML mutation: stale ids in ``enrolled_panes`` / ``excluded_panes`` simply never match a live pane
(harmless), so a transient ptyd blip never erases an operator's choice. The *watched* set is the
UI/enrollment concept (live + enrolled); per-tick ASKING/busy filtering is the supervisor's job
(``eligible_this_tick``), kept separate so a momentarily-busy pane never loses its ✓.

OWNERSHIP (operator ruling, 2026-07-17): "only ERROR panes, never agents stopped with purpose."
A pane owned by a running crew, train, or Space Hub run belongs to THAT engine, which decides when
the next role speaks and owns its recovery. A role pane sitting idle at its composer is not stuck;
it is waiting its turn BY DESIGN. On 2026-07-17 the loop engine nudged exactly such a pane (a crew
coder that had filed its handoff and was waiting for the auditor). Owned panes are therefore excluded
from AUTO-enroll BY DEFAULT. An operator may still enrol one explicitly — that is a deliberate,
visible act, so it overrides the guard.

The guard is now a SETTING, not a law: ``auto_enroll_owned`` (Settings → Keep-alive → "Include owned
run panes") lifts it fleet-wide. What made the 2026-07-17 nudge possible was the delay/idle
trigger plus bare-token rules; both are gone (the engine is KEYWORD-ONLY on banner-structured
error/limit rules), so an owned pane can now only be touched when its screen actually shows a
provider error — which is precisely the case the owning engines do NOT recover from (they time the
turn out instead). Turning it on accepts one residual risk: both engines may type into the same pane,
and there is no cross-engine send interlock yet.
"""
from __future__ import annotations

import re
from typing import Optional, Sequence

from .models import EngineConfig, PaneSnapshot

# Working-directory markers that mean "a crew/train run owns this pane". These are the worktree roots
# the crew and conveyor engines create for their runs; a pane sitting in one is a role pane.
_OWNER_DIR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("crew", re.compile(r"(?:^|/)\.crew-worktrees(?:/|$)")),
    ("train", re.compile(r"(?:^|/)\.train-worktrees(?:/|$)")),
)


def owner_of(pane: PaneSnapshot) -> Optional[str]:
    """Which engine owns this pane's driving, or None if nothing does.

    Two independent signals, either sufficient:
      * ``pane.owned_by`` — set by the I/O shell when the pane id is a REGISTERED role pane of a live
        run (the authoritative signal, but it needs a run registry to be readable);
      * ``pane.cwd`` under a crew/train worktree root — a structural signal that needs no registry and
        keeps working when a run's bookkeeping is mid-write.
    """
    if (pane.owned_by or "").strip():
        return pane.owned_by.strip()
    cwd = pane.cwd or ""
    for owner, pat in _OWNER_DIR_PATTERNS:
        if pat.search(cwd):
            return owner
    return None


def is_owned(pane: PaneSnapshot) -> bool:
    """True if another live run owns this pane's driving and recovery."""
    return owner_of(pane) is not None


def is_keep_alive(pane_id: str, config: EngineConfig,
                  pane: Optional[PaneSnapshot] = None) -> bool:
    """Whether a (live) pane is enrolled — drives the UI ✓. Master switch off ⇒ nothing is.

    ``pane`` is optional so older call sites keep working, but pass it whenever you have it: it is
    what makes the ownership guard effective.
    """
    if not config.enabled:
        return False
    if pane_id in config.enrolled_panes:
        return True                     # EXPLICIT operator enrolment always wins, ownership or not
    if config.auto_enroll:
        if pane_id in config.excluded_panes:
            return False
        if pane is not None and is_owned(pane) and not config.auto_enroll_owned:
            return False                # another live run drives this pane — do not auto-enrol it
        return True
    return False


def watched_panes(panes: Sequence[PaneSnapshot], config: EngineConfig) -> list[PaneSnapshot]:
    """The effective watched set: enabled + live + enrolled, minus run-owned panes under
    auto-enroll. NOT filtered by busy/ASKING — that is a per-tick concern."""
    if not config.enabled:
        return []
    return [p for p in panes if (not p.dead) and is_keep_alive(p.pane_id, config, p)]


def watched_ids(panes: Sequence[PaneSnapshot], config: EngineConfig) -> list[str]:
    """The pane ids of the watched set (for the GET /api/loop_engine ``watched`` field)."""
    return [p.pane_id for p in watched_panes(panes, config)]
