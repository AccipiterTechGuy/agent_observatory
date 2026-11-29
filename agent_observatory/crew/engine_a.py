"""engine_a.py — the headless deterministic "Crew Pipeline" state machine.

Walks a fixed ordered role list. For each role: send its turn-prompt, wait for the pane to
settle to IDLE *and* for THAT ROLE'S OWN COMPLETION SIGNAL to appear in log.md. Any NEEDS_FIX/FAIL
routes back to the coder; BLOCKER stops the crew; DONE when a full pass reaches past the last role
(only possible after the terminal gate PASSes).

EVERY ROLE OWES AN EXPLICIT HANDOFF — a new log entry alone is never one:

  * GATE roles (AU/TE/SU) emit `DECISION: PASS|NEEDS_FIX|FAIL`.
  * WORKER roles (CO/PO/RS/DO/IN) emit `DONE: <summary>` — anchored at the entry start, exactly
    like the tokens above, and written by `bin/<role> done "summary"`. Anything else they log is
    a PROGRESS NOTE: it stays in the log and advances nothing. This is the WORKER HANDOFF GATE,
    added after the engine's old "any new entry from the acting role = turn done" rule let a
    coder's mid-work "…Now implementing." advance the queue and spawn the auditor against a clean
    tree (live, crew 2026-07-17_0002). Held like the plan gate below: nudge once naming the exact
    command, then alert + operator-pause under the finite backstop, auto-resuming the moment the
    handoff lands.
  * The PLANNER is the one EXEMPTION, and deliberately so — see the plan-file note below: it is
    already gated on a real DELIVERABLE, which is a stronger signal than a self-declared token.
    (EngineR's researchers are exempt for the same reason: they hand off by flipping a STATUS.txt
    row, which the engine can actually see.)

Two different things can hold the crew, and the audit log keeps them apart: a real, agent-authored
`BLOCKER:` line (scanned from ANY role's log entry — `_scan_blocker`, ANCHORED: the entry's text
must START WITH "BLOCKER:", so prose that merely mentions the word mid-line never halts the run)
is a stage's own judgment that the run is at a dead end, audited as "BLOCKER from <role>: ...". An
ENGINE-INTERNAL fault (pane gone, spawn/open/delivery failure — `_run_turn`'s own pane-open and
prompt-delivery checks) is not a judgment on the work at all; it is audited as "engine fault for
<role>: ..." and never phrased as a BLOCKER from anyone, so nothing reading the log downstream
mistakes the engine's own plumbing failing for a stage rejecting the work.

One non-gate role is still held to a deliverable: in a PLAN crew (`roles.plan_code`) the PLANNER's
turn completes only once its PLAN FILE exists non-empty — every role after it is briefed with that
plan INSTEAD of the goal, so advancing without one would hand the crew a work order that isn't
there.

Dependencies (drive / sensor / clock / sleep) are injectable so the state machine can be
driven deterministically in tests without real panes.
"""
from __future__ import annotations

import asyncio
import time
from typing import Callable, Optional

from common.role_cli import role_command
from observatory import config, holo_terminal
from . import drive as _drive
from . import delivery, manifest, roles, sensing
from .delivery import TurnDelivery
from .models import (CrewState, GATE_ROLES, role_token,
                     RUNNING, BLOCKED, DONE, ABORTED)


def _base(code: str) -> str:
    return code.split("#", 1)[0]


def _is_gate(code: str) -> bool:
    return _base(code) in GATE_ROLES


class EngineA(TurnDelivery):
    def __init__(self, state: CrewState, *, sensor=None, driver=_drive,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable = asyncio.sleep,
                 is_ai: Optional[dict] = None,
                 on_event: Optional[Callable] = None,
                 ensure: Optional[Callable] = None) -> None:
        self.state = state
        self.sensor = sensor or sensing.CrewSensor()
        self.drive = driver
        self.clock = clock
        self.sleep = sleep
        # role code -> is this pane an AI agent? (controls prose vs literal prompts)
        self.is_ai = is_ai or {c: True for c in state.order}
        self.on_event = on_event
        self._crew_dir = str(manifest.crew_dir(state.crew_id))
        # LAZY SPAWN: `ensure(code)` opens a role's pane and delivers its bootstrap the first time
        # the role's turn comes round, and reports {ok, pane_id, fresh}. Wired by the runner; None
        # in tests and for engines whose panes are all open and briefed up front.
        self._ensure = ensure
        self._fresh_spawn = set()   # roles whose bootstrap CARRIED this turn — no second prompt

    # ---- helpers ------------------------------------------------------------
    def _log(self):
        return manifest.log_path(self.state.crew_id)

    def _persist(self):
        with manifest.with_lock(self.state.crew_id):
            manifest.write_crew_md(self.state)

    def _audit(self, text: str):
        manifest.append_log(self.state.crew_id, "crew-engine", "system", text)
        if self.on_event:
            self.on_event(text)

    def _verdict_roles(self) -> frozenset:
        return self.state.verdict_roles()

    async def _is_done(self, pane_id: str, now: float):
        return await asyncio.to_thread(self.sensor.is_done_with_turn, pane_id, now)

    async def _status_busy(self, pane_id: str) -> Optional[str]:
        """The pane's CLI-STATUS busy token via the sensor's optional ``status_busy`` seam.

        The THIRD liveness signal (card §9): the CLI's own "I am working" status line, which is
        the only thing that sees pure API-side THINKING (zero local CPU, frozen screen) and work
        in DETACHED children. A sensor WITHOUT ``status_busy`` (scripted test sensors) yields
        ``None`` ⇒ no signal ⇒ today's behavior. Only a positive reading ever extends a turn."""
        reader = getattr(self.sensor, "status_busy", None)
        if reader is None:
            return None
        try:
            return await asyncio.to_thread(reader, pane_id)
        except Exception:  # noqa: BLE001 — a capture hiccup degrades to screen-only, never fatal
            return None

    # ---- main loop ----------------------------------------------------------
    async def run(self) -> str:
        if self.state.status in (BLOCKED, DONE, ABORTED):
            return self.state.status
        self.state.status = RUNNING
        self._persist()
        if not await self._wait_aboard():
            return self.state.status

        order = self.state.order
        n = len(order)
        # Resume support: re-enter at the role that was active when the crew last stopped
        # (operator resume of a blocked/capped crew) instead of re-running completed turns.
        # A fresh crew has current_turn unset/order[0], so this is 0 -> normal start.
        i = self._resume_index()
        while self.state.status == RUNNING:
            # re-read status under lock so an abort takes effect promptly
            cur = manifest.read_crew_md(self.state.crew_id)
            if cur and cur.status in (ABORTED, BLOCKED, DONE):
                self.state.status = cur.status
                break
            if i >= n:
                self.state.status = DONE
                self._audit("all roles passed — crew DONE")
                self._persist()
                break

            role = order[i]
            outcome, payload = await self._run_turn(role)
            if outcome == "engine_fault":
                # An ENGINE-INTERNAL fault (pane gone, spawn/open failure) is not a stage's
                # judgment on the work — it must never read as "BLOCKER from <role>", which is
                # reserved for a real agent-authored `BLOCKER:` line (see _scan_blocker below).
                # The crew still cannot proceed, so it holds the same way, but the log text keeps
                # the two causes distinguishable for anything reading it downstream.
                self.state.status = BLOCKED
                self._audit(f"engine fault for {role_token(role)}: {payload} — "
                           f"crew held (not a coder blocker)")
                self._persist()
                break
            if outcome == "blocked":
                self.state.status = BLOCKED
                self._audit(f"BLOCKER from {role_token(role)}: {payload}")
                self._persist()
                break
            if outcome == "timeout":
                self.state.status = BLOCKED
                self._audit(f"turn timeout for {role_token(role)} — crew blocked")
                self._persist()
                break
            if outcome == "needs_operator":
                self.state.status = BLOCKED
                self._audit(f"{role_token(role)} paused on a prompt — operator needed")
                self._persist()
                break
            if outcome == "verdict":
                if payload == "PASS":
                    i += 1
                else:  # NEEDS_FIX / FAIL -> back to the coder
                    co_i = self._coder_index()
                    self._audit(f"{payload} from {role_token(role)} — routing back to coder")
                    i = co_i if co_i is not None else i + 1
            else:  # handoff (non-gate role finished)
                i += 1
            self.state.current_turn = order[i] if i < n else None
            self._persist()
        return self.state.status

    def _resume_index(self) -> int:
        """Index in `order` to (re)start the loop at. current_turn is the role active when the
        crew last stopped — resuming there avoids re-running completed turns. Falls back to 0
        for a fresh crew (current_turn unset or not in order)."""
        ct = self.state.current_turn
        if ct and ct in self.state.order:
            return self.state.order.index(ct)
        return 0

    def _coder_index(self) -> Optional[int]:
        for idx, code in enumerate(self.state.order):
            if _base(code) == "CO":
                return idx
        return None

    async def _wait_aboard(self) -> bool:
        """Wait until the roles that must be aboard have posted their join line.

        Under LAZY SPAWN nobody is aboard yet — and nobody CAN be: a role joins from the pane its
        turn opens, so waiting for a join here would deadlock the crew before it started. Each role
        is waited for individually, right after its pane is opened (`_run_turn`). A crew whose panes
        were all opened and briefed up front keeps the original all-hands gate."""
        if self._ensure is not None:
            self.state.status = RUNNING
            self._persist()
            return True

        tokens = [role_token(c) for c in self.state.order]
        deadline = self.clock() + config.CREW_ALL_ABOARD_S
        while self.clock() < deadline:
            js = sensing.join_status(self._log(), tokens)
            # reflect join state into members
            for code in self.state.order:
                tok = role_token(code)
                if js.get(tok) and not self.state.members[code].joined:
                    self.state.members[code].joined = True
            if all(js.get(t) for t in tokens):
                self.state.status = RUNNING
                self._audit("all aboard — every role joined")
                self._persist()
                return True
            await self.sleep(config.CREW_POLL_S)
        missing = [t for t in tokens if not sensing.join_status(self._log(), tokens).get(t)]
        self.state.status = BLOCKED
        self._audit(f"all-aboard timeout — missing: {', '.join(missing)}")
        self._persist()
        return False

    async def _open_pane(self, role: str) -> dict:
        """The role's pane, spawned + briefed if this is its first turn. {ok, pane_id, fresh}."""
        m = self.state.members[role]
        if self._ensure is None:
            ok = bool(m.pane_id)
            return {"ok": ok, "pane_id": m.pane_id, "fresh": False,
                    "error": "" if ok else f"no pane assigned to {role_token(role)}"}
        res = await self._ensure(role)
        if res.get("fresh"):
            # Its bootstrap ended "This wake IS your turn" — the turn prompt would be a SECOND
            # prompt for one turn. Consumed on entry to the turn below.
            self._fresh_spawn.add(role)
        return res

    async def _wait_role_aboard(self, role: str) -> bool:
        """Wait for ONE role's join line before its turn runs."""
        tok = role_token(role)
        deadline = self.clock() + config.CREW_ALL_ABOARD_S
        while self.clock() < deadline:
            if self._aborted():
                return False
            if sensing.join_status(self._log(), [tok]).get(tok):
                if not self.state.members[role].joined:
                    self.state.members[role].joined = True
                    self._audit(f"{tok} is aboard")
                    self._persist()
                return True
            await self.sleep(config.CREW_POLL_S)
        self.state.status = BLOCKED
        self._audit(f"all-aboard timeout — {tok} never joined")
        self._persist()
        return False

    async def _run_turn(self, role: str):
        """Send the turn prompt, then wait for idle + a new entry/verdict from this role."""
        member = self.state.members[role]
        tok = role_token(role)
        opened = await self._open_pane(role)
        if not opened.get("ok"):
            return ("engine_fault", opened.get("error") or f"could not open a pane for {tok}")
        pane = opened.get("pane_id") or member.pane_id
        if not self.drive.pane_exists(pane):
            return ("engine_fault", f"pane {pane} for {tok} is gone")
        if not await self._wait_role_aboard(role):
            return ("timeout", f"{tok} never joined")

        # AFTER the join line: the grant is what the turn is measured against, and a join is not
        # a turn. Granting before it would let the role's own join count as its result.
        grant = sensing.newest_entry_index(self._log())
        self.state.current_turn = role
        self._persist()
        is_gate = _is_gate(role)
        # THE PLAN GATE (plan-file contract §2). In a plan crew the PLANNER's turn is not complete
        # until it has written a non-empty PLAN.md — the pipeline must not advance without one,
        # because every role after it is briefed with the plan INSTEAD of the goal: advancing on a
        # missing plan would hand the coder a work order that does not exist.
        is_planner = roles.plan_code(self.state) == role
        plan_file = roles.plan_path(self._crew_dir)
        prompt = roles.turn_prompt(role, self.state, self._crew_dir,
                                   is_ai=self.is_ai.get(role, True))
        fresh = role in self._fresh_spawn
        self._fresh_spawn.discard(role)
        opened_at = self.clock()
        checked = False           # the prompt was sent AND carried a delivery verdict
        if fresh:
            # The bootstrap carried this turn. The re-nudge net below still watches it.
            self._audit(f"{tok}: bootstrap carried its first turn — no separate turn prompt")
        else:
            r = await self._nudge_when_settled(pane, prompt, grant=grant, tok=tok, is_gate=is_gate,
                                              done_gated=not is_planner)
            if not r.get("ok"):
                return ("engine_fault", f"could not prompt {tok}: {r.get('error')}")
            checked = bool(r.get("delivery"))

        # The delivery net stays armed either way: a bootstrap that never took and a turn prompt
        # a busy pane swallowed both look the same from here — silent pane, no log entry — and
        # both are cured by delivering the prompt ONCE, into a pane proven to be doing nothing.
        seen_active = False       # tail has moved at all -> the pane is alive, never re-type
        # a prompt sent and verified DELIVERED is never sent again (card 2026-11-28): the net only
        # ever delivers a prompt that was not sent, or whose transport could not say
        redelivered = checked
        nudged = False
        ask_quiet_since = None    # gate logged, no verdict, no liveness — since when
        asking_since = None
        # Operator-pause latches. When set, the turn is waiting on a human (a real
        # question, or a token-limit/login screen) — we SUSPEND the turn timeout and
        # keep polling, so when the operator re-prompts the agent (possibly hours
        # later) and it posts a verdict/entry, the detection below resumes routing.
        # (Before 2026-06-14 this returned a terminal `needs_operator` that killed the
        # crew permanently — it threw away a tester verdict the operator recovered 2h
        # later. Now the engine self-heals on progress.)
        verdict_alerted = False   # gate posted chatter but no verdict (sticky for the turn)
        asking_alerted = False    # pane parked on a prompt (cleared when it resumes)
        paused_since = None       # when the operator-pause began -> generous finite backstop
        plan_nudged = False       # planner logged but wrote no plan -> asked once for the file
        plan_nudge_ts = 0.0
        plan_alerted = False      # planner still has no plan file (sticky for the turn)
        done_nudged = False       # worker logged but filed no `DONE:` -> asked once for it
        done_nudge_ts = 0.0
        done_alerted = False      # worker still has not handed off (sticky for the turn)
        # CLI-STATUS LIVENESS state (card §9). For a MOVEMENT CLI the FIRST sighting only
        # BASELINES the counter — a counter has not moved until we have two readings, so a pane
        # frozen mid-render can never claim liveness from one look at its stale meter.
        status_tok: Optional[str] = None
        status_live_t: Optional[float] = None
        timer = sensing.IdleTimer(self.clock(), idle_s=config.CREW_TURN_IDLE_TIMEOUT_S,
                                  hard_s=config.CREW_TURN_TIMEOUT_S)
        while True:
            if self._aborted():
                return ("timeout", "aborted")
            now = self.clock()
            done, pstate = await self._is_done(pane, now)
            if not done:
                seen_active = True   # the tail moved: it is working, never type into it again
            # CLI-STATUS LIVENESS: the CLI's own "I am working" line. PRESENCE-class CLIs
            # (opencode/antigravity) carry no counter, so the line being on screen IS the signal;
            # MOVEMENT-class CLIs (claude/codex/grok) count only when their counter actually
            # CHANGED, so a frozen meter never holds a turn open.
            tok_now = await self._status_busy(pane)
            if tok_now is not None:
                if holo_terminal.status_busy_is_presence(tok_now):
                    status_live_t = now
                elif status_tok is not None and tok_now != status_tok:
                    status_live_t = now
                status_tok = tok_now
            status_alive = (status_live_t is not None
                            and (now - status_live_t) < delivery.STATUS_LIVENESS_S)
            if status_alive:
                # The CLI says it is mid-turn ⇒ the prompt provably landed and the pane is not
                # stalled: latch it exactly like a moving tail, so the delivery net can never
                # re-type into a pane that is merely thinking server-side.
                seen_active = True
            # IDLE-based timer: an actively-working pane keeps its turn alive (reset the clock);
            # only a settled-idle pane making no progress counts down toward the timeout. A pane
            # whose CLI reports work is progressing even when PaneState reads IDLE.
            timer.mark(now, active=(not done) or status_alive)
            # a BLOCKER from anyone after the grant stops the crew
            bl = self._scan_blocker(grant)
            if bl:
                return ("blocked", bl)
            # PRIMARY: log-entry detection. A NEW log entry with `index > grant` from THIS role
            # is the definitive "turn done" signal — independent of the pane's visual state.
            # opencode's animated status line + codex's reasoning animation keep the tail
            # hash moving forever, so PaneState's hash-based IDLE never fires for them.
            # The log entry is what the agent is actually communicating — trust it.
            v = sensing.newest_verdict_after(self._log(), self._verdict_roles(), grant)
            if is_gate and v and v["role"] == tok:
                member.last_turn_ts = v["ts"]
                return ("verdict", v["kind"])
            ne = sensing.newest_entry_after(self._log(), grant, roles=frozenset({tok}))
            if ne:
                # This role has SPOKEN since the grant. Whether that COMPLETES its turn depends
                # on the role's class — a new entry alone never does any more:
                #   gate   -> owes a `DECISION:` verdict          (below)
                #   planner-> owes its PLAN FILE                  (below)
                #   worker -> owes an anchored `DONE:` handoff    (the WORKER HANDOFF GATE below)
                # A bare progress note is a PROGRESS NOTE: it stays in the log and completes
                # nothing (live regression, crew 2026-07-17_0002 — see log_readers.is_done_entry).
                if is_gate:
                    if v and v["role"] == tok:
                        return ("verdict", v["kind"])
                    # LIVENESS FIRST — the train's twin of this branch carries the full note
                    # (`conveyor_engine/loop.py`, the gate's verdict ask). Short form: the ask
                    # used to fire the instant a gate logged anything short of a verdict, so an
                    # auditor that logs findings as it goes was told to file "now" mid-review
                    # and hurried out a thinner verdict. Hold it while the pane is
                    # mid-generation (`not done`) or its CLI says the turn is in flight
                    # (`status_alive`), then for a further CREW_VERDICT_ASK_QUIET_S of unbroken
                    # quiet; a gate that STOPS without a verdict is still asked once.
                    if (not done) or status_alive:
                        ask_quiet_since = None
                        await self.sleep(config.CREW_POLL_S)
                        continue
                    if not nudged:
                        if ask_quiet_since is None:
                            ask_quiet_since = now
                        if (now - ask_quiet_since) < config.CREW_VERDICT_ASK_QUIET_S:
                            await self.sleep(config.CREW_POLL_S)
                            continue
                        nudged = True
                        nudge_ts = self.clock()
                        await self.drive.nudge(
                            pane,
                            f"Append exactly one verdict now: `{role_command(self._crew_dir, tok)} "
                            f"verdict PASS|NEEDS_FIX|FAIL \"reason\"`.")
                        await self.sleep(config.CREW_POLL_S)
                        continue
                    # Nudged already. BUGFIX: the agent may have filed the verdict in the SAME
                    # poll-iteration that produced a non-verdict entry (e.g. codex writes a long
                    # "Auditor validation complete..." description FIRST, then the verdict a
                    # second later). Don't give up on the very first post-nudge non-verdict
                    # entry — give the agent a full CREW_TURN_IDLE_TIMEOUT_S window to file
                    # the verdict. If the verdict still hasn't appeared, THEN it really needs
                    # an operator.
                    if (self.clock() - nudge_ts) < config.CREW_RENUDGE_VERDICT_TIMEOUT_S:
                        await self.sleep(config.CREW_POLL_S)
                        continue
                    # CLI-STATUS GUARD: if the gate's own CLI still reports work in flight, it is
                    # actively reasoning toward its verdict (the codex >25min API-side thinking
                    # pause) — never raise a premature "no verdict yet" operator-pause at it.
                    if status_alive:
                        await self.sleep(config.CREW_POLL_S)
                        continue
                    # No verdict after the nudge window. DON'T die — the gate may be
                    # token-stalled or waiting on the operator. Alert once, suspend the
                    # timeout (verdict_alerted), and keep polling; the verdict-detection
                    # at the top resumes routing the moment the operator gets it filed.
                    if not verdict_alerted:
                        verdict_alerted = True
                        if paused_since is None:
                            paused_since = self.clock()
                        self._audit(f"{tok}: no verdict yet — needs operator "
                                    f"(paused, will auto-resume when a verdict is filed)")
                    await self.sleep(config.CREW_POLL_S)
                    continue
                # The PLANNER logged — but its deliverable is the PLAN FILE, not the log line. No
                # plan (missing/empty) = the turn is NOT complete: hold the pipeline exactly as a
                # gate with no verdict is held. Ask once, then alert and keep polling — the moment
                # the plan appears the turn completes and the crew advances (self-healing, so an
                # operator who hand-holds the planner does not have to restart the crew).
                if is_planner and not roles.plan_ready(self._crew_dir):
                    if not plan_nudged:
                        plan_nudged = True
                        plan_nudge_ts = self.clock()
                        await self.drive.nudge(
                            pane,
                            f"Your plan file {plan_file} is missing or empty — write your FULL plan "
                            f"there now (the crew cannot advance past your turn without it), then "
                            f"log a one-line pointer to it.")
                        await self.sleep(config.CREW_POLL_S)
                        continue
                    if (self.clock() - plan_nudge_ts) < config.CREW_RENUDGE_VERDICT_TIMEOUT_S:
                        await self.sleep(config.CREW_POLL_S)
                        continue
                    if not plan_alerted:
                        plan_alerted = True
                        if paused_since is None:
                            paused_since = self.clock()
                        self._audit(f"{tok}: no plan at {plan_file} — turn NOT complete, pipeline "
                                    f"held (needs operator; auto-resumes when the plan is written)")
                    # Held for the operator, so the idle/hard timers are suspended — but the same
                    # generous finite backstop the other pauses use still blocks a planner that is
                    # never coming back (this branch `continue`s, so it must check the cap itself).
                    if (self.clock() - (paused_since or self.clock())
                            >= config.CREW_OPERATOR_WAIT_TIMEOUT_S):
                        self._audit(f"{tok}: still no plan after the "
                                    f"{config.CREW_OPERATOR_WAIT_TIMEOUT_S:.0f}s pause cap — blocking")
                        return ("timeout", None)
                    await self.sleep(config.CREW_POLL_S)
                    continue
                # THE WORKER HANDOFF GATE (contract §1). A worker's deliverable is its WORK, which
                # the engine cannot see — so its turn completes on an explicit STATUS CHANGE: a
                # log entry ANCHORED at `DONE:` (what `bin/<tok> done "summary"` emits), the worker
                # mirror of a gate's `DECISION:`. Everything else it logs is a PROGRESS NOTE and
                # advances nothing. Held EXACTLY like the plan gate above — nudge once, then alert
                # + operator-pause under the same finite backstop, auto-resuming the instant the
                # handoff lands — because the failure mode is identical: the role is mid-work and
                # the pipeline must not run ahead of it (crew 2026-07-17_0002: a coder's "…Now
                # implementing." spawned the auditor against a clean tree).
                #
                # THE PLANNER IS EXEMPT, and only the planner: its turn is ALREADY gated on an
                # explicit status change — the PLAN FILE checked just above, a deliverable the
                # engine can actually see. That is a STRONGER gate than a self-declared token, so
                # layering `DONE:` on top would add ceremony, not safety, and would change a path
                # this contract requires to stay exactly as it was. (Same reasoning retires item 6
                # for engine R: its researchers hand off by flipping their STATUS.txt row, another
                # real deliverable — see engine_r._wait_rows.) The gate targets precisely the role
                # class the live regression exposed: workers with NEITHER a token nor a deliverable.
                dn = (True if is_planner
                      else sensing.newest_done_after(self._log(), grant, roles=frozenset({tok})))
                if not dn:
                    # LIVENESS FIRST — the train's twin of this branch carries the full note
                    # (`conveyor_engine/loop.py`, the worker handoff gate). Short form: the
                    # reminder used to fire the instant a progress note landed, interrupting a
                    # coder that was still working, and it is the one nudge that bypasses
                    # `delivery`'s never-type-into-a-busy-pane rule. Hold it while the CLI says
                    # the turn is in flight (`status_alive`) or the pane is mid-generation
                    # (`not done`); the gate itself is untouched, so a note still advances
                    # nothing, and both signals decay so a coder that STOPS is still reminded.
                    if (not done) or status_alive:
                        await self.sleep(config.CREW_POLL_S)
                        continue
                    if not done_nudged:
                        done_nudged = True
                        done_nudge_ts = self.clock()
                        await self.drive.nudge(
                            pane,
                            f"That was a progress note, not a handoff — the crew cannot advance "
                            f"without one. When (and only when) your turn's work is COMPLETE, "
                            f"finish it with `{role_command(self._crew_dir, tok)} done \"summary\"`.")
                        await self.sleep(config.CREW_POLL_S)
                        continue
                    if (self.clock() - done_nudge_ts) < config.CREW_RENUDGE_VERDICT_TIMEOUT_S:
                        await self.sleep(config.CREW_POLL_S)
                        continue
                    # Same CLI-STATUS guard: a worker whose CLI reports work in flight is still
                    # producing the very thing the handoff will describe.
                    if status_alive:
                        await self.sleep(config.CREW_POLL_S)
                        continue
                    if not done_alerted:
                        done_alerted = True
                        if paused_since is None:
                            paused_since = self.clock()
                        self._audit(f"{tok}: logged but filed no `DONE:` handoff — turn NOT "
                                    f"complete, pipeline held (needs operator; auto-resumes when "
                                    f"the handoff is filed)")
                    # Same finite backstop the plan gate uses — this branch `continue`s, so it
                    # must check the operator-wait cap itself.
                    if (self.clock() - (paused_since or self.clock())
                            >= config.CREW_OPERATOR_WAIT_TIMEOUT_S):
                        self._audit(f"{tok}: still no `DONE:` handoff after the "
                                    f"{config.CREW_OPERATOR_WAIT_TIMEOUT_S:.0f}s pause cap — blocking")
                        return ("timeout", None)
                    await self.sleep(config.CREW_POLL_S)
                    continue
                if is_planner and (plan_nudged or plan_alerted):
                    self._audit(f"{tok}: plan received at {plan_file} — advancing")
                if done_nudged or done_alerted:
                    self._audit(f"{tok}: handoff received — advancing")
                member.last_turn_ts = ne["ts"] if dn is True else dn["ts"]
                return ("handoff", None)
            # An agent parked on a permission/approval prompt (a real question OR a
            # token-limit/login screen) makes no progress. DON'T kill it — alert once,
            # suspend the timeout while parked, and resume automatically when it continues.
            if pstate == "ASKING":
                if asking_since is None:
                    asking_since = self.clock()
                elif (self.clock() - asking_since) >= config.CREW_ASKING_LIMIT_S:
                    if not asking_alerted:
                        asking_alerted = True
                        if paused_since is None:
                            paused_since = self.clock()
                        self._audit(f"{tok} paused — needs operator: answer its question OR "
                                    f"(if token/usage-limited) re-prompt it to continue. "
                                    f"Auto-resumes on progress; blocks only after the pause cap.")
            else:
                asking_since = None
                asking_alerted = False   # pane resumed work -> clear the parked latch
                if not verdict_alerted and not plan_alerted and not done_alerted:
                    paused_since = None   # no longer paused -> reset the operator-wait clock
            # DELIVERY NET. No entry from this role, nothing on its screen has moved, and its turn
            # opened RENUDGE_S ago: whatever we sent never arrived (a bootstrap that did not take,
            # or a prompt a settling pane swallowed). Deliver it ONCE. A pane that has shown any
            # activity is answering already, and typing into it is how prompts stack.
            if not redelivered and self._renudge_due(seen_active=seen_active,
                                                     opened_at=opened_at, now=now):
                redelivered = True
                self._audit(f"{tok}: silent {delivery.RENUDGE_S:.0f}s into its turn — "
                            f"delivering the turn prompt once")
                await self._nudge_when_settled(pane, prompt, grant=grant, tok=tok, is_gate=is_gate,
                                              done_gated=not is_planner)
            # While PAUSED for the operator the normal idle/hard timeouts are suspended (a human
            # may take hours), but a GENEROUS finite backstop still blocks a truly abandoned crew.
            if verdict_alerted or asking_alerted or plan_alerted or done_alerted:
                if (paused_since is not None
                        and (now - paused_since) >= config.CREW_OPERATOR_WAIT_TIMEOUT_S):
                    self._audit(f"{tok}: operator did not return within the "
                                f"{config.CREW_OPERATOR_WAIT_TIMEOUT_S:.0f}s pause cap — blocking")
                    return ("timeout", None)
            elif timer.expired(now):
                return ("timeout", None)
            await self.sleep(config.CREW_POLL_S)

    def _scan_blocker(self, grant: int) -> Optional[str]:
        # The first real `BLOCKER:` line (any role) after `grant`, ANCHORED at the START of the
        # entry's text: prose that merely MENTIONS "BLOCKER:" mid-line (an operator quoting the
        # grammar, a coder describing a check) is not a stage's own judgment and must never halt
        # the run. This method was the ORIGINAL home of that anchored rule; it now delegates to
        # the ONE shared reader (observatory.log_readers, via the crew.sensing facade) so crew and
        # train can never drift on the token match again — same anchored result, one copy.
        return sensing.scan_blocker(self._log(), grant)

    def _aborted(self) -> bool:
        cur = manifest.read_crew_md(self.state.crew_id)
        return bool(cur and cur.status == ABORTED)
