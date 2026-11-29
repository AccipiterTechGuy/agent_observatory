"""delivery.py — how a crew engine puts a turn prompt into a pane, exactly once.

Shared by engine A (linear) and engine B (supervisor hub): both had the same delivery bugs, so
both get the same cure in one place.

Three rules, each paid for by a live failure:

1. NEVER TYPE INTO A BUSY PANE. A pane that is still generating (or running its stop hook just
   past visual idle) eats typed input with zero echo. Wait for the sensor to call it settled,
   then hold a beat longer if we only just watched it stop.

2. A FRESHLY SPAWNED ROLE IS ALREADY ON ITS TURN. Under lazy spawn a role's pane opens at its
   turn and its bootstrap pointer ends "This wake IS your turn". Sending the turn prompt on top
   of that is a second prompt for one turn — the disease this card names. The engine marks the
   spawn fresh and skips the prompt; `should_renudge` below is the net that catches a bootstrap
   that never took.

3. RE-DELIVER ONCE, ONLY INTO SILENCE — AND NEVER A MESSAGE THAT CARRIED A VERDICT. If a pane
   has shown no activity at all AND filed no log entry `RENUDGE_S` after its turn opened, a prompt
   that was never sent (a fresh spawn's) is delivered once. A prompt the driver already sent and
   checked (DELIVERED, card 2026-11-28) is never sent again: a quiet agent that took its prompt is
   not a lost prompt, and a second copy is a retype. A pane whose tail is changing is alive and
   must never be typed into again.

# CREW-PAGE CODE. The SHAPE is copied from conveyor_engine/loop.py (which live-proved it across
# runs 2026-07-11_0004..0007 and 2026-07-12_0001..0002); the code is not shared — crew/ never
# imports conveyor_engine/ and vice versa (the separation contract's AST guards).
"""
from __future__ import annotations

from typing import Optional

from observatory import config

from . import sensing

#: Give up waiting for a busy pane to settle after this long and send anyway — rule 3 is the net.
NUDGE_SETTLE_MAX_S = 60.0
#: Extra quiet after a pane we WATCHED stop working, so the prompt is not typed into a render.
NUDGE_EXTRA_SETTLE_S = 2.0
#: Silent + entry-less this long after a turn opened -> the prompt never landed. Deliver once.
RENUDGE_S = 120.0
# CLI-STATUS LIVENESS (card §9): how long one "the CLI says it is working" reading keeps a turn
# alive. Windowed for the same reason the conveyor's tail/proc guards are — a poll can land between
# two repaints of a meter that IS climbing, so "changed on THIS poll" would read a working pane as
# frozen. A counter that NEVER moves never opens the window, so a dead pane is unaffected.
STATUS_LIVENESS_S = 45.0


class TurnDelivery:
    """Mixin for the crew engines. Expects `drive`, `sensor`, `clock`, `sleep`, `_log`, `_audit`
    and `_is_done` from the engine it is mixed into."""

    def _turn_already_done(self, grant: Optional[int], tok: Optional[str],
                           is_gate: Optional[bool], *, done_gated: bool = True) -> bool:
        """Did this role finish its turn while we were waiting to deliver the prompt?

        An agent can complete a turn from its standing briefing alone. Prompting it then is a
        prompt for the NEXT turn arriving during this one — so we hold the keystroke.

        FINISHED means the role's OWN completion signal, never merely "it said something": a gate
        owes a `DECISION:` verdict, a worker owes an anchored `DONE:` handoff (the WORKER HANDOFF
        GATE — see :func:`observatory.log_readers.is_done_entry`). Reading a worker's mid-work
        PROGRESS note as "done" here would swallow its turn prompt entirely: the engine would skip
        the send, then wait for a handoff the agent was never actually asked for.

        ``done_gated=False`` is the PLANNER's exemption (and any future role gated on a real
        deliverable rather than a token): its completion is its PLAN FILE, so ANY entry from it
        still means "it is answering, hold the keystroke" — the pre-gate behavior, unchanged."""
        if grant is None or tok is None or is_gate is None:
            return False
        if is_gate:
            v = sensing.newest_verdict_after(self._log(), frozenset({tok}), grant)
            return bool(v and v["role"] == tok)
        reader = sensing.newest_done_after if done_gated else sensing.newest_entry_after
        return bool(reader(self._log(), grant, roles=frozenset({tok})))

    async def _nudge_when_settled(self, pane: str, text: str, *, grant: Optional[int] = None,
                                  tok: Optional[str] = None,
                                  is_gate: Optional[bool] = None,
                                  done_gated: bool = True) -> dict:
        """Deliver a turn prompt into a SETTLED pane. {ok, skipped?} — `skipped` = the role got
        there first and needs no prompt."""
        deadline = self.clock() + NUDGE_SETTLE_MAX_S
        watched_it_stop = False
        while self.clock() < deadline:
            if self._turn_already_done(grant, tok, is_gate, done_gated=done_gated):
                return {"ok": True, "skipped": True}
            done, _state = await self._is_done(pane, self.clock())
            if done:
                break
            watched_it_stop = True          # it was still working -> we are waiting it out
            await self.sleep(config.CREW_POLL_S)
        if self._turn_already_done(grant, tok, is_gate, done_gated=done_gated):
            return {"ok": True, "skipped": True}
        if watched_it_stop:
            # A pane found already idle has held IDLE for the sensor's settle window, so it is
            # quiet by definition. One we just watched stop is still painting — give it a beat.
            await self.sleep(NUDGE_EXTRA_SETTLE_S)
            # ...and RE-CHECK after that beat. The settle sleep is exactly the window in which a
            # pane we just watched stop files its result (that is WHY it stopped), and the check
            # above is now stale. Typing the prompt anyway lands a "do your turn" / "append
            # exactly one verdict now" AFTER the role already delivered — which can induce a
            # DUPLICATE verdict (confirmed live, TTS-2 run 2026-07-17_0006 auditor). One extra
            # read closes the race; a role that has not finished is unaffected.
            if self._turn_already_done(grant, tok, is_gate, done_gated=done_gated):
                return {"ok": True, "skipped": True}
        r = await self.drive.nudge(pane, text)
        d = r.get("delivery") if isinstance(r, dict) else None
        if isinstance(d, dict) and not d.get("delivered"):
            # WAS IT DELIVERED? (card 2026-11-28, audit rework #2) A NOT DELIVERED prompt is a
            # failed prompt — never treated as sent by the engine that asked.
            self._audit(f"{d.get('line') or 'NOT DELIVERED'} — the turn prompt to pane {pane}; "
                        f"nothing is typed again")
            return {**r, "ok": False, "error": d.get("line") or "NOT DELIVERED"}
        return r

    def _renudge_due(self, *, seen_active: bool, opened_at: float, now: float) -> bool:
        """Has the turn been silent long enough to conclude the prompt never arrived?

        Caller has already established there is no new log entry from the role. `seen_active` is
        the tail-change guard: a pane that has moved at all is working, and re-typing into it
        would stack a second prompt on the one it is already answering."""
        return (not seen_active) and (now - opened_at) >= RENUDGE_S
