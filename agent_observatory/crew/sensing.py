"""sensing.py — read-only turn/verdict/join detection over ptyd + the crew log.

Idle detection uses observatory.holo_terminal.PaneState (the PROCESSING/ASKING/IDLE/WAITING
heuristic), but a crew owns its OWN PaneState instance (NOT the board singleton) to avoid
racing the unlocked board dict. Verdict reading tails the crew log.md via the existing
normalize parser; the engine ANDs idle-settle with a NEW log entry so a frozen screen never
advances a turn.
"""
from __future__ import annotations

from typing import Optional

from observatory import config, holo_terminal

# Log.md readers live in the ONE neutral home beside the parser they use
# (observatory.log_readers); re-exported here so `crew.sensing.<reader>` call
# sites (the engines, delivery, tests) keep working unchanged. This is the
# facade half of B1 — the reader BODIES no longer live here, so the conveyor
# COPY of them can be deleted and the two engines can never drift again.
from observatory.log_readers import (  # noqa: F401 (re-export facade)
    newest_entry_index,
    newest_verdict_after,
    newest_entry_after,
    newest_done_after,
    is_done_entry,
    parse_directives,
    join_status,
    log_tail,
    scan_blocker,
)


class IdleTimer:
    """An IDLE-based turn timer, shared by every engine turn loop.

    The whole point: a turn must not be killed while the agent is still *working*. So the
    deadline RESETS on every poll where the pane is active (`mark(now, active=True)`); the turn
    only expires after `idle_s` of continuous *inactivity* (pane settled to IDLE, no progress),
    or after a generous `hard_s` wall-clock backstop against a genuine runaway. Callers pass
    `active=not done`, where `done` is `CrewSensor.is_done_with_turn`'s settled-idle flag — so a
    PROCESSING/ASKING/WAITING pane keeps its turn alive, and only a quiet one counts down.
    """

    def __init__(self, now: float, *, idle_s: float, hard_s: float) -> None:
        self.start = now
        self.last_active = now
        self.idle_s = idle_s
        self.hard_s = hard_s

    def mark(self, now: float, *, active: bool) -> None:
        if active:
            self.last_active = now

    def expired(self, now: float) -> Optional[str]:
        """None while alive; 'hard' if the backstop tripped; 'idle' on inactivity timeout."""
        if now - self.start >= self.hard_s:
            return "hard"
        if now - self.last_active >= self.idle_s:
            return "idle"
        return None


class CrewSensor:
    """Per-crew idle sensor. Wraps an isolated PaneState (no shared mutation)."""

    def __init__(self) -> None:
        self._panes = holo_terminal.PaneState()

    def pane_state(self, pane_id: str, now: float) -> str:
        """'PROCESSING' | 'ASKING' | 'IDLE' | 'WAITING' for a pane (blocking capture —
        call via asyncio.to_thread)."""
        return self._panes.update(pane_id, now)

    def status_busy(self, pane_id: str) -> Optional[str]:
        """This pane's CLI-STATUS busy token, or None — the third liveness signal.

        Thin pass-through to :func:`holo_terminal.status_busy_token`; see its docstring for the
        MOVEMENT vs PRESENCE contract. Lives on the sensor so the engines reach it through the
        same injectable seam they already fake in tests (a test sensor that omits this method
        yields no signal at all, i.e. today's behavior)."""
        return holo_terminal.status_busy_token(pane_id)

    def is_done_with_turn(self, pane_id: str, now: float, *,
                          settle_s: Optional[float] = None) -> tuple:
        """(done, state). Done iff IDLE has been held continuously >= settle_s.
        PROCESSING/ASKING => not done (ASKING also means the operator must answer)."""
        settle = config.CREW_TURN_SETTLE_S if settle_s is None else settle_s
        state = self._panes.update(pane_id, now)
        if state in ("PROCESSING", "ASKING"):
            return (False, state)
        if state == "IDLE":
            since = self._panes.state_since(pane_id)
            if since is not None and (now - since) >= settle:
                return (True, state)
        return (False, state)


# --- log.md reads (no PaneState needed) --------------------------------------
# The reader bodies moved to observatory.log_readers (the ONE shared home) and
# are re-exported at the top of this module: newest_entry_index,
# newest_verdict_after, newest_entry_after, parse_directives, join_status,
# log_tail, scan_blocker. `crew.sensing.<reader>` still resolves for every
# existing call site (the engines' _scan_blocker now delegates to scan_blocker).
