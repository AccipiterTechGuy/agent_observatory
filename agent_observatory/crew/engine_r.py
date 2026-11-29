"""engine_r.py — the deterministic research engine (R1 pair / R2 swarm).

EngineB's substrate with the Python loop as the hub: EngineB hard-requires an SU robot to
decide turns; a research crew has none — the schedule is FIXED (parallel research, then one
fan-in synthesis turn), so the engine itself is the coordinator. Subclassing inherits the
all-aboard gate, idle sensing (CrewSensor/IdleTimer), persist/audit and abort plumbing
unchanged; only run() differs. Specs: harness_research/research_engines/R{1,2}_*.md.

WORKER HANDOFF GATE — WHY ENGINE R NEEDS NO `DONE:` TOKEN (card §6, mapped 2026-07-19). The gate
added to engines A/C and the conveyor exists for workers with NEITHER a token NOR a deliverable:
their turn ended on ANY new log entry, so a progress note advanced the pipeline. That is not this
engine's contract. EngineR overrides `run()` entirely and never calls `EngineB._wait_worker`: a
researcher's turn ends when it FLIPS ITS OWN STATUS.txt ROW to DONE/ERROR (`_wait_rows` below),
with its output file's existence as the secondary check. That is a real DELIVERABLE gate — the
engine reads a file the agent had to actually produce — which is STRICTLY STRONGER than a
self-declared token, so researchers may log all the progress notes they like and nothing advances.
Layering `DONE:` on top would add ceremony, not safety. (The PLANNER is exempt from the token for
exactly the same reason: its PLAN FILE is its deliverable.)

Completion signal = STATUS.txt in the session dir (state.workspace), single-writer-per-row:
the scaffold wrote it once, each agent flips ONLY its own row, this engine only READS it.
A malformed file never advances a phase (last-good parse + the idle net carry the crew).

Done-detection ladder per slot (spec §6):
  row DONE/ERROR  ->  terminal (primary)
  pane idle + output file non-empty + row unflipped  ->  ONE nudge, then effective-DONE
      after CREW_RENUDGE_VERDICT_TIMEOUT_S (the engine still never edits the file)
  pane idle + no output file  ->  ONE nudge, then the IdleTimer (idle/hard) fails the slot
R8 blocks if any researcher fails; R9 (dynamic_roles) proceeds with >= RESEARCH_MIN_DONE_R2
    (the CONSTANT keeps its old name on purpose — it is a config key operators may have set)
completed researchers and names the skipped slots in the synthesis prompt.

DELIVERY IS NOT COMPLETION (crew 2026-08-14_0001, the fix below). The first version of `run()`
prompted every researcher in a loop and `_fail`ed the WHOLE crew on the first nudge that came back
`ok: False` — before `_wait_rows` had begun watching STATUS.txt at all. Live: RS#1 was prompted,
RS#2's nudge hit `drive.brief`'s refusal to type over a composer that still held an unsubmitted
prompt (`crew/drive.py:358-362`), and the crew went BLOCKED 7 seconds into a run that both
researchers then completed anyway — the engine simply never looked again. Two rules follow, and
both are load-bearing:

  * A DELIVERY FAILURE IS TRANSIENT UNTIL PROVEN OTHERWISE. That refusal is self-healing: the
    pending text is remembered (`drive._remember`) and the NEXT brief flushes it. So an undelivered
    prompt is retried on the poll cadence for CREW_DELIVERY_RETRY_S, and one stuck pane never
    delays a healthy one (everyone is prompted once first; only the failures are retried).
  * THE ROW IS THE ONLY COMPLETION SIGNAL, so a slot that goes terminal WITHOUT our prompt needs
    no prompt. An agent nudged by its operator, or one that read its briefing unprompted, ends the
    retry immediately. This is also what makes the engine RESTART-SAFE: `_rows()` is read BEFORE
    each phase prompts, an already-terminal row is never re-prompted, and a crew resumed after
    every row is flipped walks straight through both phases to DONE without typing at anyone.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from observatory import config
from . import presets, research_workspace as rws, roles, sensing
from .engine_b import EngineB
from .models import RUNNING, BLOCKED, DONE, ABORTED, role_token

_TERMINAL_OK = ("DONE", "EFFECTIVE")

#: Row words that mean the AGENT has finished with a slot, one way or the other. Distinct from
#: `_TERMINAL_OK` (which is the engine's verdict vocabulary and carries the idle net's EFFECTIVE):
#: this one answers only "does this slot still need a prompt?", for which ERROR counts as much as
#: DONE — `_wait_rows` adjudicates what the word MEANS a moment later, exactly as it always has.
_TERMINAL_ROW = ("DONE", "ERROR")



def _typed(r) -> bool:
    """The prompt's bytes WERE typed (a NOT DELIVERED, card 2026-11-28): a retry would be a
    retype. Only a send that typed nothing (an occupied composer, a busy pane) is retried."""
    return bool(isinstance(r, dict) and r.get("sent") and isinstance(r.get("delivery"), dict))

class EngineR(EngineB):
    def __init__(self, state, **kw) -> None:
        super().__init__(state, **kw)
        self._session = Path(state.workspace)
        self._researchers = []          # [(code, slot, folder)] in order — RS roles only
        for c in state.order:
            if c.split("#", 1)[0] == "RS":
                rt = (getattr(state.members.get(c), "runtime", "") or "agent")
                self._researchers.append((c, rws.slot_of(c), rws.folder_of(c, rt)))
        # the synthesis performer: the dedicated SY (R2/R9), else the LAST researcher doubling —
        # agent ② of the R8 pair (same rule as roles._research_synth_code)
        self._synth_code = next(
            (c for c in state.order if c.split("#", 1)[0] == "SY"),
            self._researchers[-1][0] if self._researchers else "")
        slots_map = {slot: folder for _c, slot, folder in self._researchers}
        slots_map["S"] = "synthesis"
        self._expected = rws.expected_rows(slots_map)       # restart-safe (re-derived)
        self._slot_code = {slot: code for code, slot, _f in self._researchers}
        self._slot_code["S"] = self._synth_code
        self._file_of = {slot: self._session / folder / "research.md"
                         for _c, slot, folder in self._researchers}
        self._file_of["S"] = self._session / "synthesis" / "synthesis.md"
        pr = presets.get(state.preset)
        self._dynamic = bool(pr and getattr(pr, "dynamic_roles", False))

    # ---- main loop -----------------------------------------------------------
    async def run(self) -> str:
        if self.state.status in (BLOCKED, DONE, ABORTED):
            return self.state.status
        if not self._researchers:
            self.state.status = BLOCKED
            self._audit("Engine R requires at least one RS role")
            self._persist()
            return self.state.status
        self.state.status = RUNNING
        self._persist()
        if not await self._wait_aboard():
            return self.state.status

        # ---- phase 1: parallel research (prompt all, then ONE shared row-wait) ----
        self._audit(f"research phase 1: {len(self._researchers)} researcher(s), "
                    f"session {self._session}")
        self.state.current_turn = None      # parallel — no single turn-holder
        self._persist()
        sp = rws.status_path(self._session)
        rows = self._rows()          # restart-safe: an already-terminal row is never re-prompted
        pending = []                 # [(code, slot, pane_id, text)] — delivery failed, retry later
        for code, slot, folder in self._researchers:
            m = self.state.members[code]
            # ROW FIRST, PANE SECOND — the order `_wait_rows` already uses (a DONE row is read
            # before `pane_exists` there too). Inverted, a resumed crew whose researcher finished
            # and whose pane was then AUTOCLOSED fails on a pane we have no further use for.
            if rows.get(slot) in _TERMINAL_ROW:
                self._audit(f"slot {slot} already {rows[slot]} — not re-prompting {code}")
                continue
            if not self.drive.pane_exists(m.pane_id):
                self._fail(f"researcher pane gone before phase 1 ({code})")
                return self.state.status
            note = (f"Phase 1: research the topic per your briefing -> write "
                    f"{self._session}/{folder}/research.md -> then flip STATUS.txt "
                    f"({sp}) row {slot} to DONE. Do NOT read the other researchers' folders.")
            text = roles.turn_prompt(
                code, self.state, self._crew_dir, is_ai=self.is_ai.get(code, True), note=note)
            r = await self.drive.nudge(m.pane_id, text)
            if not r.get("ok"):
                if _typed(r):
                    # Typed, NOT DELIVERED (card 2026-11-28): visible, and never typed again —
                    # the row-wait's nudge / idle-net / timeout ladder owns what happens next.
                    self._audit(f"prompt to researcher {code} {r.get('error') or 'NOT DELIVERED'} "
                                f"— not typed again")
                    continue
                # NOT a crew failure — see the module docstring. Everyone else is prompted first,
                # so one occupied composer never delays a healthy researcher.
                self._audit(f"prompt to researcher {code} not delivered "
                            f"({r.get('error')}) — will retry")
                pending.append((code, slot, m.pane_id, text))
        if pending and not await self._deliver(pending):
            return self.state.status
        results = await self._wait_rows({slot for _c, slot, _f in self._researchers})
        if results is None:
            self.state.status = ABORTED
            self._persist()
            return self.state.status
        done_slots = sorted(s for s, st in results.items() if st in _TERMINAL_OK)
        failed = {s: st for s, st in results.items() if st not in _TERMINAL_OK}
        if failed:
            if not self._dynamic or len(done_slots) < config.RESEARCH_MIN_DONE_R2:
                self._fail(f"research slot(s) failed: "
                           f"{', '.join(f'{s}={v}' for s, v in sorted(failed.items()))} "
                           f"({len(done_slots)} done)")
                return self.state.status
            self._audit(f"quorum proceed: {len(done_slots)} researcher(s) done, "
                        f"skipping slot(s) {', '.join(sorted(failed))}")

        # ---- phase 2: one fan-in synthesis turn ----
        sy = self._synth_code
        m = self.state.members[sy]
        self.state.current_turn = sy
        self._persist()
        rows = self._rows()
        if rows.get("S") in _TERMINAL_ROW:
            # Restart-safe: the synthesis turn is already over. Do not type at anyone; let
            # `_wait_rows` read the row and adjudicate DONE vs failure exactly as it always does.
            # Checked BEFORE `pane_exists` on purpose — a crew that FINISHED and was then
            # autoclosed must reach DONE on resume, not block on a pane nobody needs.
            self._audit(f"slot S already {rows['S']} — not prompting {sy}")
        elif not self.drive.pane_exists(m.pane_id):
            self._fail(f"synthesis pane gone ({sy})")
            return self.state.status
        else:
            files = " and ".join(str(self._file_of[s]) for s in done_slots)
            note = (f"Phase 2 now: read {files}, write the merged synthesis to "
                    f"{self._session}/synthesis/synthesis.md, then flip STATUS.txt row S to "
                    f"DONE. Re-read the Phase 2 section of your briefing.")
            text = roles.turn_prompt(
                sy, self.state, self._crew_dir, is_ai=self.is_ai.get(sy, True), note=note)
            r = await self.drive.nudge(m.pane_id, text)
            if not r.get("ok") and _typed(r):
                self._audit(f"prompt to synthesizer {sy} {r.get('error') or 'NOT DELIVERED'} — "
                            f"not typed again")
            elif not r.get("ok"):
                self._audit(f"prompt to synthesizer {sy} not delivered "
                            f"({r.get('error')}) — will retry")
                if not await self._deliver([(sy, "S", m.pane_id, text)]):
                    return self.state.status
        res2 = await self._wait_rows({"S"})
        if res2 is None:
            self.state.status = ABORTED
            self._persist()
            return self.state.status
        if res2.get("S") in _TERMINAL_OK:
            self.state.status = DONE
            self.state.current_turn = None
            self._audit(f"synthesis complete — research session {self._session} DONE")
            self._persist()
        else:
            self._fail(f"synthesis failed (slot S = {res2.get('S')})")
        return self.state.status

    # ---- STATUS.txt reads + prompt delivery ----------------------------------
    def _rows(self) -> dict:
        """``{slot: status word}`` from STATUS.txt right now, or ``{}`` when it is
        missing/malformed.

        READ-ONLY, like every other STATUS.txt access in this engine — the file is
        single-writer-per-row and the engine owns no row. Same parse+validate pair `_wait_rows`
        uses, so a malformed file degrades the SAME way in both places: to "I know nothing", which
        for this caller means "prompt as usual" — the safe direction, since a redundant prompt
        costs a duplicate turn while a skipped one strands the phase.
        """
        try:
            text = rws.status_path(self._session).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return {}
        parsed = rws.parse_status(text)
        if parsed is None or not rws.validate_status(parsed, self._expected):
            return {}
        return {s: r.get("status") for s, r in parsed["rows"].items()}

    async def _deliver(self, pending: list) -> bool:
        """Retry prompts that did not land. True to carry on, False only if the crew was ABORTED.

        `pending` is ``[(code, slot, pane_id, text)]``. An item leaves the queue when its prompt is
        delivered, when its slot goes terminal on its own (an agent already working needs no prompt
        — re-typing at one is how a composer ends up holding two), or when its pane disappears
        (`_wait_rows` owns what a gone pane MEANS, per-slot, so R9 can still make quorum — deciding
        it twice, in two places, is how the two verdicts drift apart).

        NEVER TYPES INTO A WORKING PANE. A retry fires only on a pane the sensor reads as
        done-with-turn; otherwise the agent is mid-something and a late prompt would land on top of
        it. But `done` is a TAIL-HASH verdict, and `engine_b.py:209-213` records that codex's and
        opencode's animated status lines keep that hash moving forever — such a pane NEVER reads
        idle. So busy is a reason to SKIP THIS ROUND, never a reason to wait indefinitely: after
        CREW_DELIVERY_RETRY_S this hands off to `_wait_rows`, which already owns the whole
        nudge / idle-net / effective-DONE / timeout ladder for a researcher that has not delivered.
        Failing the crew HERE would duplicate that ladder — and getting it wrong here is precisely
        what blocked crew 2026-08-14_0001.
        """
        deadline = self.clock() + config.CREW_DELIVERY_RETRY_S
        while pending:
            if self._aborted():
                self.state.status = ABORTED
                self._persist()
                return False
            await self.sleep(config.CREW_POLL_S)
            now = self.clock()
            rows = self._rows()
            still = []
            for code, slot, pane_id, text in pending:
                if rows.get(slot) in _TERMINAL_ROW:
                    self._audit(f"slot {slot} went {rows[slot]} before its prompt landed — "
                                f"{code} needs none")
                    continue
                if not self.drive.pane_exists(pane_id):
                    self._audit(f"pane gone while waiting to prompt {code} — "
                                f"slot {slot} left to the row-wait")
                    continue
                done, _state = await self._is_done(pane_id, now)
                if not done:
                    still.append((code, slot, pane_id, text))
                    continue          # working — never type on top of a live turn
                r = await self.drive.nudge(pane_id, text)
                if r.get("ok"):
                    self._audit(f"prompt to {code} delivered on retry")
                    continue
                if _typed(r):                 # typed, NOT DELIVERED: never typed a third time
                    self._audit(f"prompt to {code} {r.get('error') or 'NOT DELIVERED'} — not "
                                f"typed again")
                    continue
                still.append((code, slot, pane_id, text))
            pending = still
            if pending and self.clock() >= deadline:
                self._audit("still undelivered after "
                            f"{config.CREW_DELIVERY_RETRY_S:.0f}s: " + ", ".join(
                                f"{c} (slot {s})" for c, s, _p, _t in pending)
                            + " — handing off to the row-wait")
                return True
        return True

    # ---- research-aware all-aboard -------------------------------------------
    async def _wait_aboard(self) -> bool:
        """EngineB's gate, with a quorum DEGRADE on timeout for dynamic (R2) crews.

        Live finding (crew 2026-06-10_0014): an N-way simultaneous spawn can wedge one
        pane's TUI before it ever joins — the inherited all-or-block gate then stalls the
        WHOLE crew for CREW_ALL_ABOARD_S and fails it, even though R2's philosophy is
        quorum-degrade. So: on timeout, an R2 crew proceeds when the synthesis performer
        and >= RESEARCH_MIN_DONE_R2 researchers joined — the never-joined researchers are
        DROPPED from phase 1 (audited; their panes are left for the operator). R1 (static
        pair) keeps the strict gate: both perspectives are the point.

        A bootstrap PROVEN undelivered reaches the same decision without the wait: that role can
        never join, so a dynamic crew degrades as soon as every role that CAN join has, and a
        static one stops immediately instead of sitting out the window. Both roads go through
        :meth:`_quorum_degrade`.
        """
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
            # A role whose BOOTSTRAP was never delivered cannot join — EVER. Research crews are
            # never lazy, so every member is handed an already-open pane and onboarded up front
            # (service.send_pair -> _onboard_and_deliver); `briefed` False on a member that HAS a
            # pane therefore means onboarding PROVED the bootstrap never left the composer and
            # said so in this log. Polling its join line for the rest of CREW_ALL_ABOARD_S adds
            # no information and hides the answer behind a 24h timeout — precisely the
            # 2026-08-15 R8 shape.
            #
            # But "it can never join" is NOT the same as "the crew is over", and conflating them
            # broke R9. An undelivered researcher is exactly the never-joins case the DYNAMIC
            # quorum rule exists for; it simply became knowable now instead of 24h from now. So
            # ask the two questions the quorum rule already asks, in order:
            #   1. is the gate still REACHABLE without them — a synthesizer we can still hear
            #      from, and enough surviving researchers to make quorum?
            #   2. if so, has every role that CAN still join already joined? A briefed-but-slow
            #      researcher may yet arrive, and dropping it early would throw away a
            #      perspective the crew was promised.
            # Only when the answer to (1) is no do we stop; when (2) turns true we degrade
            # immediately rather than sitting out the window. A STATIC crew (R8) has no quorum to
            # degrade to — both perspectives are the point — so for it an undelivered role is
            # terminal, as before.
            undelivered = [c for c in self.state.order
                           if not js.get(role_token(c))
                           and self.state.members[c].pane_id
                           and not self.state.members[c].briefed]
            if undelivered:
                surviving = [c for c, _s, _f in self._researchers if c not in undelivered]
                reachable_gate = (self._dynamic
                                  and self._synth_code not in undelivered
                                  and len(surviving) >= config.RESEARCH_MIN_DONE_R2)
                if reachable_gate:
                    if all(js.get(role_token(c)) for c in self.state.order
                           if c not in undelivered):
                        if self._quorum_degrade(js, why="undelivered bootstrap"):
                            return True
                    await self.sleep(config.CREW_POLL_S)
                    continue
                self._fail("bootstrap never reached "
                           + ", ".join(role_token(c) for c in undelivered)
                           + " — its pane renders but took no message, so it can never join "
                             "(see the onboarding lines above). Not waiting out all-aboard.")
                self._persist()
                return False
            await self.sleep(config.CREW_POLL_S)
        js = sensing.join_status(self._log(), tokens)
        if self._quorum_degrade(js, why="timeout"):
            return True
        missing = [role_token(c) for c in self.state.order
                   if not js.get(role_token(c))]
        self._fail(f"all-aboard timeout — missing: {', '.join(missing)}")
        return False

    def _quorum_degrade(self, js: dict, *, why: str) -> bool:
        """DYNAMIC (R9) only: proceed with the researchers that joined, dropping the rest.

        ONE implementation for both callers — the all-aboard timeout, and the earlier moment a
        bootstrap is proven undelivered. They are the same decision reached by two roads, and
        two copies of it is how the earlier road came to ignore the rule entirely.

        Returns True when the crew may proceed (and has been mutated to drop the never-joined
        researchers); False when quorum is not met, or the crew is static, or the synthesis
        performer itself is missing — without a synthesizer there is no R9 to degrade to.
        """
        if not self._dynamic:
            return False
        if not js.get(role_token(self._synth_code)):
            return False
        joined_rs = [c for c, _s, _f in self._researchers if js.get(role_token(c))]
        if len(joined_rs) < config.RESEARCH_MIN_DONE_R2:
            return False
        dropped = [c for c, _s, _f in self._researchers if c not in joined_rs]
        self._researchers = [r for r in self._researchers if r[0] in joined_rs]
        self._audit(f"all-aboard quorum ({why}): proceeding with "
                    f"{len(joined_rs)} researcher(s), dropping "
                    f"{', '.join(role_token(c) for c in dropped)} (never joined)")
        self._persist()
        return True

    # ---- the STATUS.txt row-wait (shared by both phases) ---------------------
    async def _wait_rows(self, slots: set) -> Optional[dict]:
        """Poll STATUS.txt + the idle net until every slot in `slots` is terminal.
        Returns {slot: DONE|EFFECTIVE|ERROR|FAILED}; None if the crew was aborted."""
        sp = rws.status_path(self._session)
        timers = {s: sensing.IdleTimer(self.clock(),
                                       idle_s=config.CREW_TURN_IDLE_TIMEOUT_S,
                                       hard_s=config.CREW_TURN_TIMEOUT_S)
                  for s in slots}
        nudged: dict = {}     # slot -> ts of its ONE flip-your-row nudge
        out: dict = {}
        last_good: dict = {}  # slot -> status word from the last VALID parse
        bad_sig = None
        while set(out) != set(slots):
            if self._aborted():
                return None
            now = self.clock()
            try:
                text = sp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            parsed = rws.parse_status(text)
            if parsed is not None and rws.validate_status(parsed, self._expected):
                last_good = {s: parsed["rows"][s]["status"]
                             for s in slots if s in parsed["rows"]}
                bad_sig = None
            else:
                sig = hash(text)
                if sig != bad_sig:      # audit once per content change, not per poll
                    bad_sig = sig
                    self._audit("STATUS.txt malformed/missing — holding last-good parse "
                                "(idle net active)")
            for s in sorted(slots):
                if s in out:
                    continue
                row = last_good.get(s, "PENDING")
                if row == "DONE":
                    out[s] = "DONE"
                    self._audit(f"slot {s} DONE (row flip)")
                    continue
                if row == "ERROR":
                    out[s] = "ERROR"
                    self._audit(f"slot {s} ERROR (agent-set)")
                    continue
                pane = self.state.members[self._slot_code[s]].pane_id
                if not self.drive.pane_exists(pane):
                    out[s] = "FAILED"
                    self._audit(f"slot {s} pane gone — failed")
                    continue
                done, _state = await self._is_done(pane, now)
                timers[s].mark(now, active=not done)
                if done:
                    fp = self._file_of[s]
                    has_file = fp.is_file() and fp.stat().st_size > 0
                    if has_file:
                        if s not in nudged:
                            nudged[s] = now
                            await self.drive.nudge(
                                pane, f"Phase incomplete: flip your STATUS.txt row "
                                      f"(slot {s}) to DONE now — edit {sp} — or set it "
                                      f"to ERROR and log why.")
                        elif now - nudged[s] >= config.CREW_RENUDGE_VERDICT_TIMEOUT_S:
                            # the work exists; only the flip is missing. The engine still
                            # never edits the file (single-writer rule) — audit + proceed.
                            out[s] = "EFFECTIVE"
                            self._audit(f"slot {s} effective-DONE via idle net "
                                        f"(row not flipped)")
                            continue
                    elif s not in nudged:
                        nudged[s] = now
                        await self.drive.nudge(
                            pane, f"Phase incomplete: write {fp} then flip your "
                                  f"STATUS.txt row (slot {s}) to DONE — or set it to "
                                  f"ERROR and log why.")
                exp = timers[s].expired(now)
                if exp and s not in out:
                    out[s] = "FAILED"
                    self._audit(f"slot {s} turn timeout ({exp}) — failed")
            if set(out) != set(slots):
                await self.sleep(config.CREW_POLL_S)
        return out
