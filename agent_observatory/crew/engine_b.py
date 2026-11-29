"""engine_b.py — the supervisor-led relay engine ("Agent Team"). No preset rides it any more:
S7 ("Supervisor Hub"), the one preset that did, is RETIRED (see presets.py's module docstring) —
its code was reclaimed for a fresh, fully linear engine (``engine_c.py``). This class is NOT
deleted: research engines R1/R2 (engine_r.py) subclass it, so it survives purely as their
substrate.

A Supervisor (SU) robot is the team LEAD. The Python layer is a relay: it nudges SU to decide,
parses SU's `DIRECTIVE: @<role> <task>` lines, carries each directive to the named teammate as
a turn-prompt, waits for that teammate's result, and carries results back to SU. SU loops until
it logs `DECISION: PASS` (done) or a `BLOCKER`. When SU issues several directives in one turn the
relay carries them CONCURRENTLY (`_relay` gathers), and the only verdict this engine reads is the
SUPERVISOR's — a worker's result comes back as an opaque string, never tallied.

That last sentence is why S8 ("Parallel Coders") and S9 ("Audit Panel (vote)") are gone too: this
engine never counted a worker's vote, and it has no branch isolation to give two coders.

Same substrate, deps, and safety as EngineA — only the turn-decider (a robot, not a fixed
order) differs.
"""
from __future__ import annotations

import asyncio
import time
from typing import Callable, Optional

from common.role_cli import role_command
from observatory import config
from . import delivery, drive as _drive
from . import manifest, roles, sensing
from .delivery import TurnDelivery
from .models import CrewState, role_token, RUNNING, BLOCKED, DONE, ABORTED


def _base(code: str) -> str:
    return code.split("#", 1)[0]


class EngineB(TurnDelivery):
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
        self.is_ai = is_ai or {c: True for c in state.order}
        self.on_event = on_event
        self._crew_dir = str(manifest.crew_dir(state.crew_id))
        self._by_token = {role_token(c): c for c in state.order}   # @directive resolution
        self._su = next((c for c in state.order if _base(c) == "SU"), None)
        # LAZY SPAWN: the supervisor's pane opens when the hub loop starts; a teammate's opens the
        # first time SU directs work to it. `ensure(code)` -> {ok, pane_id, fresh}; None in tests
        # and for crews whose panes are all open and briefed up front.
        self._ensure = ensure
        self._fresh_spawn = set()

    # ---- helpers (mirror EngineA) ------------------------------------------
    def _log(self):
        return manifest.log_path(self.state.crew_id)

    def _persist(self):
        with manifest.with_lock(self.state.crew_id):
            manifest.write_crew_md(self.state)

    def _audit(self, text: str):
        manifest.append_log(self.state.crew_id, "crew-engine", "system", text)
        if self.on_event:
            self.on_event(text)

    async def _is_done(self, pane_id: str, now: float):
        return await asyncio.to_thread(self.sensor.is_done_with_turn, pane_id, now)

    def _aborted(self) -> bool:
        cur = manifest.read_crew_md(self.state.crew_id)
        return bool(cur and cur.status == ABORTED)

    def _scan_blocker(self, grant: int) -> Optional[str]:
        # THE FIX (B5): this was the last surviving substring copy — `"BLOCKER:" in e["text"]` —
        # of the bug that froze a live crew on 2026-07-05 (a mid-prose mention of the token halted
        # the run) and, via EngineR(EngineB), was inherited by every research crew. It now
        # delegates to the ONE shared, ANCHORED reader (observatory.log_readers, via the
        # crew.sensing facade): only a LEADING `BLOCKER:` token halts, matching EngineA and the
        # conveyor engine exactly.
        return sensing.scan_blocker(self._log(), grant)

    # ---- main loop ----------------------------------------------------------
    async def run(self) -> str:
        if self.state.status in (BLOCKED, DONE, ABORTED):
            return self.state.status
        if not self._su:
            self.state.status = BLOCKED
            self._audit("Engine B requires a supervisor (SU) role")
            self._persist()
            return self.state.status
        self.state.status = RUNNING
        self._persist()
        if not await self._wait_aboard():
            return self.state.status

        su = self._su
        su_tok = role_token(su)
        pointer = sensing.newest_entry_index(self._log())
        first = True

        while self.state.status == RUNNING:
            cur = manifest.read_crew_md(self.state.crew_id)
            if cur and cur.status in (ABORTED, BLOCKED, DONE):
                self.state.status = cur.status
                break
            opened = await self._open_pane(su)
            if not opened.get("ok"):
                self._fail(opened.get("error") or "could not open the supervisor pane")
                break
            su_pane = opened.get("pane_id") or self.state.members[su].pane_id
            if not self.drive.pane_exists(su_pane):
                self._fail("supervisor pane is gone")
                break
            if first and not await self._wait_role_aboard(su):
                break

            self.state.current_turn = su
            self._persist()
            # The pointer is what SU's turn is measured against. Re-read it here so a lazily
            # spawned supervisor's own join line cannot be mistaken for its first directive.
            if first:
                pointer = sensing.newest_entry_index(self._log())
            note = ("you are the LEAD: decide the first step and issue a directive — "
                    f'`{role_command(self._crew_dir, su_tok)} directive <role> "task"`.'
                    if first else
                    "read the new results in the log, then issue the next directive(s) "
                    f'or finish with `{role_command(self._crew_dir, su_tok)} verdict PASS "reason"`.')
            prompt = roles.turn_prompt(su, self.state, self._crew_dir,
                                       is_ai=self.is_ai.get(su, True), note=note)
            fresh = su in self._fresh_spawn
            self._fresh_spawn.discard(su)
            first = False
            checked = False
            if fresh:
                # Its bootstrap ended "This wake IS your turn" — a turn prompt on top of that is
                # the second of the three prompts that stacked in one composer box.
                self._audit(f"{su_tok}: bootstrap carried its first turn — no separate turn prompt")
            else:
                r = await self._nudge_when_settled(su_pane, prompt)
                if not r.get("ok"):
                    self._fail(f"could not prompt supervisor: {r.get('error')}")
                    break
                checked = bool(r.get("delivery"))

            kind, payload, new_ptr = await self._wait_su(su_pane, su_tok, pointer, prompt=prompt,
                                                         checked=checked)
            if kind == "blocked":
                self._fail(f"BLOCKER: {payload}")
                break
            if kind == "done":
                self.state.status = DONE
                self._audit("supervisor signed off — crew DONE")
                self._persist()
                break
            if kind == "stall":
                self._fail("supervisor stalled — no directive or decision")
                break
            # kind == "directives"
            pointer = new_ptr
            results = await self._relay(payload)
            summary = "; ".join(f"@{d['to']} -> {res}" for d, res in zip(payload, results))
            self._audit(f"relayed {len(payload)} directive(s); results: {summary[:280]}")
            if any(str(res).startswith("BLOCKER") for res in results):
                self._fail("a teammate reported a BLOCKER")
                break
            # advance past the relayed results; the next SU turn prompts SU to read them
            pointer = sensing.newest_entry_index(self._log())
        return self.state.status

    def _fail(self, reason: str):
        self.state.status = BLOCKED
        self._audit(reason)
        self._persist()

    # ---- supervisor turn ----------------------------------------------------
    async def _wait_su(self, pane: str, tok: str, pointer: int, *, prompt: str = "",
                       checked: bool = False):
        """Wait for SU to act. Returns (kind, payload, new_pointer):
        ('done',None,_) | ('blocked',reason,_) | ('stall',None,_) | ('directives',[...],idx)."""
        timer = sensing.IdleTimer(self.clock(), idle_s=config.CREW_TURN_IDLE_TIMEOUT_S,
                                  hard_s=config.CREW_TURN_TIMEOUT_S)
        nudged = False
        seen_active = False
        redelivered = checked     # a prompt verified DELIVERED is never sent again (2026-11-28)
        opened_at = self.clock()
        # The directive batch we are watching settle. See the dispatch below: on opencode/codex the
        # pane NEVER reads idle, so `done` cannot be the only door out of this loop.
        top_seen: Optional[int] = None
        settling_since = 0.0
        while True:
            if self._aborted():
                return ("blocked", "aborted", pointer)
            now = self.clock()
            done, _state = await self._is_done(pane, now)
            if not done:
                seen_active = True   # the supervisor is thinking — never type into it
            timer.mark(now, active=not done)   # working SU keeps its turn alive (idle-reset)
            bl = self._scan_blocker(pointer)
            if bl:
                return ("blocked", bl, pointer)
            v = sensing.newest_verdict_after(self._log(), frozenset({tok}), pointer)
            if v and v["kind"] == "PASS":
                return ("done", None, pointer)
            directives = sensing.parse_directives(self._log(), pointer, by_role=tok)
            if directives:
                # DISPATCH ON THE LOG, NOT ONLY ON IDLE. `done` comes from the pane's tail hash,
                # and opencode's animated status line (like codex's reasoning animation) keeps that
                # hash moving forever — the pane NEVER reads idle, so `done and directives` never
                # fired and the supervisor's directive was parsed and then sat there. The crew hung
                # with SU holding the turn until the hard timeout: live, on V4 (S7 + opencode), the
                # coder's pane never opened at all. Engine A already learned this and trusts the log
                # ("the log entry is what the agent is actually communicating"); the hub must too.
                #
                # A directive IS the supervisor communicating its decision. Take the batch once it
                # has STOPPED GROWING for a settle window, so an SU issuing two directives in a row
                # still relays both together. A pane that does read idle (claude/Ink) dispatches at
                # once, exactly as before.
                top = max(d["index"] for d in directives)
                if top != top_seen:
                    top_seen, settling_since = top, now
                if done or (now - settling_since) >= config.CREW_TURN_SETTLE_S:
                    return ("directives", directives, top)
            else:
                top_seen, settling_since = None, 0.0
            if done and not directives and not v:
                if not nudged:
                    nudged = True
                    await self._nudge_when_settled(
                        pane, f'Issue a directive now: `{role_command(self._crew_dir, tok)} directive '
                        f'<role> "task"`, or finish with `verdict PASS "reason"`.')
                    await self.sleep(config.CREW_POLL_S)
                    continue
                return ("stall", None, pointer)
            # DELIVERY NET: the supervisor has done nothing and shown nothing for RENUDGE_S — its
            # prompt (or its bootstrap) never landed. Deliver it once, and only into a pane that
            # has not moved since its turn opened.
            if (prompt and not redelivered and not nudged
                    and self._renudge_due(seen_active=seen_active, opened_at=opened_at, now=now)):
                redelivered = True
                self._audit(f"{tok}: silent {delivery.RENUDGE_S:.0f}s into its turn — "
                            f"delivering the turn prompt once")
                await self._nudge_when_settled(pane, prompt)
            if timer.expired(now):
                return ("blocked", "supervisor turn timeout", pointer)
            await self.sleep(config.CREW_POLL_S)

    # ---- relay directives to workers (concurrently, when SU issues several) --
    async def _relay(self, directives: list) -> list:
        async def _one(d):
            code = self._by_token.get(d["to"])
            if not code:
                self._audit(f"directive to unknown role @{d['to']} — skipped")
                return "unknown-role"
            tok = role_token(code)
            # LAZY SPAWN: a teammate's pane opens the first time the supervisor directs work to
            # it. A role SU never uses never costs a pane. Its bootstrap does NOT carry the turn —
            # only the directive below knows what the work is.
            was_pending = self.state.members[code].pending
            opened = await self._open_pane(code, carries_turn=False)
            if not opened.get("ok"):
                self._audit(f"could not open a pane for @{tok}: {opened.get('error')}")
                return "pane-gone"
            pane = opened.get("pane_id") or self.state.members[code].pane_id
            if not self.drive.pane_exists(pane):
                return "pane-gone"
            if was_pending and not await self._wait_role_aboard(code):
                return "timeout"
            self._fresh_spawn.discard(code)
            # AFTER the join: a freshly spawned teammate's join line is not its answer. Granting
            # before it would end the turn the instant it started.
            grant = sensing.newest_entry_index(self._log())
            manifest.put_inbox(self.state.crew_id, tok, role_token(self._su), d["task"])
            # Unlike a first turn in engine A, the bootstrap CANNOT carry this one: it does not
            # know the task. The prompt carries it — so it is always sent, but only into a pane
            # that has settled after its bootstrap (a fresh agent is busy joining and reading).
            prompt = roles.turn_prompt(
                code, self.state, self._crew_dir, is_ai=self.is_ai.get(code, True),
                note=f"Task from supervisor: {d['task']}")
            r = await self._nudge_when_settled(pane, prompt, grant=grant, tok=tok, is_gate=False)
            if not r.get("ok"):
                self._audit(f"could not deliver the directive to @{tok}: {r.get('error')}")
                return "pane-gone"
            return await self._wait_worker(pane, tok, grant, prompt=prompt,
                                           checked=bool(r.get("delivery")))
        return list(await asyncio.gather(*[_one(d) for d in directives]))

    async def _wait_worker(self, pane: str, tok: str, grant: int, *, prompt: str = "",
                           checked: bool = False) -> str:
        timer = sensing.IdleTimer(self.clock(), idle_s=config.CREW_TURN_IDLE_TIMEOUT_S,
                                  hard_s=config.CREW_TURN_TIMEOUT_S)
        seen_active = False
        redelivered = checked     # a directive verified DELIVERED is never sent again
        opened_at = self.clock()
        while True:
            if self._aborted():
                return "aborted"
            now = self.clock()
            done, _state = await self._is_done(pane, now)
            if not done:
                seen_active = True
            timer.mark(now, active=not done)   # working worker keeps its turn alive (idle-reset)
            bl = self._scan_blocker(grant)
            if bl:
                return f"BLOCKER:{bl[:60]}"
            v = sensing.newest_verdict_after(self._log(), frozenset({tok}), grant)
            dn = sensing.newest_done_after(self._log(), grant, roles=frozenset({tok}))
            if v or dn:
                # TRUST THE LOG, not the tail hash. Same cure as the supervisor's dispatch above:
                # opencode/codex animate their status line forever, so `done` never arrives and a
                # worker that had FINISHED — and said so in the log — was held on its turn until
                # the hard timeout. The grant is taken after the join line (above), so a freshly
                # spawned teammate's "joined" cannot be read as its answer.
                #
                # WORKER HANDOFF GATE (contract §1, applied here for a uniform contract): "said so
                # in the log" now means the role's OWN completion signal — a verdict, or an
                # anchored `DONE:` handoff — never a bare progress note, which advances nothing.
                return v["kind"] if v else "done"
            # Re-delivery is gated on TOTAL SILENCE, not on the handoff: a worker that has posted
            # ANY entry (a progress note included) provably received the directive and is working
            # on it — re-typing would stack a second prompt on the one it is already answering.
            ne = sensing.newest_entry_after(self._log(), grant, roles=frozenset({tok}))
            if (prompt and not redelivered and not ne
                    and self._renudge_due(seen_active=seen_active, opened_at=opened_at, now=now)):
                redelivered = True
                self._audit(f"{tok}: silent {delivery.RENUDGE_S:.0f}s into its turn — "
                            f"delivering the directive once")
                await self._nudge_when_settled(pane, prompt, grant=grant, tok=tok, is_gate=False)
            if timer.expired(now):
                return "timeout"
            await self.sleep(config.CREW_POLL_S)

    # ---- lazy panes ---------------------------------------------------------
    async def _open_pane(self, role: str, *, carries_turn: bool = True) -> dict:
        """The role's pane, spawned + briefed if this is the first time it is needed.

        `carries_turn=False` for a teammate: its bootstrap must NOT tell it to begin now, because
        the work only exists in the supervisor's directive, which lands a moment later."""
        m = self.state.members[role]
        if self._ensure is None:
            ok = bool(m.pane_id)
            return {"ok": ok, "pane_id": m.pane_id, "fresh": False,
                    "error": "" if ok else f"no pane assigned to {role_token(role)}"}
        res = await self._ensure(role, carries_turn=carries_turn)
        if res.get("fresh"):
            self._fresh_spawn.add(role)
        return res

    async def _wait_role_aboard(self, role: str) -> bool:
        """Wait for ONE role's join line."""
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
        self._fail(f"all-aboard timeout — {tok} never joined")
        return False

    # ---- all-aboard (same as EngineA) ---------------------------------------
    async def _wait_aboard(self) -> bool:
        # Under LAZY SPAWN only the supervisor exists at the start — the teammates have no pane to
        # join from until SU directs work to them, so waiting for them here would deadlock the
        # crew before it began. SU is waited for by the hub loop; each teammate by `_relay`.
        if self._ensure is not None:
            return True
        tokens = [role_token(c) for c in self.state.order]
        deadline = self.clock() + config.CREW_ALL_ABOARD_S
        while self.clock() < deadline:
            js = sensing.join_status(self._log(), tokens)
            for code in self.state.order:
                t = role_token(code)
                if js.get(t) and not self.state.members[code].joined:
                    self.state.members[code].joined = True
            if all(js.get(t) for t in tokens):
                self._audit("all aboard — every role joined")
                self._persist()
                return True
            await self.sleep(config.CREW_POLL_S)
        missing = [t for t in tokens if not sensing.join_status(self._log(), tokens).get(t)]
        self._fail(f"all-aboard timeout — missing: {', '.join(missing)}")
        return False
