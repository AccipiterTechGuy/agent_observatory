"""LAZY SPAWN — a role's pane opens when its turn comes, and its first turn gets ONE prompt.

Both halves of the same disease (GOAL 1 + GOAL 2 of the card):

  * Opening every pane at crew start parked N-1 agents in panes they would not use for an hour,
    and gave each of them a bootstrap AND a turn prompt for a single turn.
  * A turn that carries two prompts is a turn that can stack them in one composer box — the live
    defect on crew 2026-07-11_0002.

So the engines are driven here with a recording driver that logs every keystroke and every spawn:
the assertions are about ORDER (panes appear one at a time, in turn order) and COUNT (one turn =
one prompt).
"""
from __future__ import annotations

import asyncio
import subprocess
import time

import pytest

from observatory import config
from crew import delivery, manifest
from crew.engine_a import EngineA
from crew.engine_b import EngineB
from crew.models import CrewMember, CrewState, role_token


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    return tmp_path


def _crew(tmp, order, engine="A"):
    """A crew whose members are all PENDING — no pane has been opened yet."""
    members = {c: CrewMember(role=c, pane_id="", runtime="claude") for c in order}
    st = CrewState(crew_id="2026-07-13_0001", engine=engine, preset="S1",
                   goal="build the worm game", order=list(order), members=members,
                   workspace=str(tmp / "ws"), created_at="2026-07-13T03:00:00+03:00",
                   spawn_plan={c: {"runtime": "claude", "cwd": str(tmp / "ws")} for c in order})
    manifest.init_crew(st)
    return st


class Recorder:
    """Stands in for the pane world: records every spawn and every message typed into a pane.

    `script[code]` is the log line the role writes when it is prompted (or when its bootstrap
    lands) — the real bin/<role> CLI is used, so the engine's sensing sees a real log.
    """

    def __init__(self, state: CrewState, script: dict) -> None:
        self.state = state
        self.script = {k: list(v) for k, v in script.items()}
        self.spawn_order: list = []          # role codes, in the order their panes were opened
        self.messages: list = []             # (role, text) — every message delivered to a pane
        self._working: set = set()           # woken by a turn-carrying bootstrap, not yet acted
        self._bin = manifest.crew_dir(state.crew_id) / "bin"

    # -- the engine's door to a pane (service.ensure_role stands in for this live) --
    async def ensure(self, code: str, *, carries_turn: bool = True) -> dict:
        m = self.state.members[code]
        if m.pane_id:
            return {"ok": True, "pane_id": m.pane_id, "fresh": False}
        self.spawn_order.append(code)
        m.pane_id = f"%pane-{code}"
        m.briefed = True
        self.messages.append((code, "BOOTSTRAP"))
        # The agent's FIRST act is to join. Its work comes after — while the engine watches the
        # pane — which is what lets the engine grant the turn against the join line.
        subprocess.run([str(self._bin / role_token(code)), "join"], check=True)
        if carries_turn:
            self._working.add(code)
        return {"ok": True, "pane_id": m.pane_id, "fresh": bool(carries_turn)}

    def work_if_woken(self, pane_id):
        """A role woken by a turn-carrying bootstrap does its turn while the engine polls it."""
        code = self._role_of(pane_id)
        if code in self._working:
            self._working.discard(code)
            self._act(code)

    def _role_of(self, pane_id):
        for c, m in self.state.members.items():
            if m.pane_id == pane_id:
                return c
        return None

    def _act(self, code):
        """The agent does its turn: pops one scripted action and writes it to the crew log."""
        acts = self.script.get(code)
        if not acts:
            return
        kind, arg = acts.pop(0)
        cli = str(self._bin / role_token(code))
        if kind == "verdict":
            subprocess.run([cli, "verdict", arg, "scripted"], check=True)
        elif kind == "directive":
            subprocess.run([cli, "directive"] + list(arg), check=True)
        elif kind == "log":
            subprocess.run([cli, "log", arg], check=True)   # progress note — advances nothing
        else:
            # THE WORKER HANDOFF: `done` emits the anchored `DONE:` line the engine gates on.
            subprocess.run([cli, "done", arg], check=True)

    # -- drive surface --
    def pane_exists(self, pane_id):
        return bool(pane_id)

    async def nudge(self, pane_id, text):
        code = self._role_of(pane_id)
        self.messages.append((code, text))
        self._act(code)
        return {"ok": True, "sent": True}

    async def brief(self, pane_id, text):
        return await self.nudge(pane_id, text)

    def prompts_for(self, code) -> list:
        """Everything typed into that role's pane EXCEPT its bootstrap."""
        return [t for c, t in self.messages if c == code and t != "BOOTSTRAP"]


class IdleSensor:
    """Every pane reads as settled. Polling one is also when a bootstrap-woken agent does its
    turn — the engine is watching the pane, exactly as it would live."""
    def __init__(self, rec: "Recorder") -> None:
        self.rec = rec

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        self.rec.work_if_woken(pane_id)
        return (True, "IDLE")


def _run_a(state, script):
    rec = Recorder(state, script)
    eng = EngineA(state, sensor=IdleSensor(rec), driver=rec, clock=time.time,
                  sleep=asyncio.sleep, is_ai={c: True for c in state.order},
                  ensure=rec.ensure)
    return asyncio.run(eng.run()), rec


def test_panes_open_one_at_a_time_in_turn_order(crew_root):
    """The whole point: at no moment does a role that has not had a turn own a pane."""
    st = _crew(crew_root, ("PL", "CO", "AU"))
    status, rec = _run_a(st, {
        "PL": [("done", "planned it")],
        "CO": [("done", "implemented it")],
        "AU": [("verdict", "PASS")],
    })
    assert status == "done", status
    assert rec.spawn_order == ["PL", "CO", "AU"], (
        "panes did not open in turn order (a start-time burst, or the wrong role woke first)")


def test_a_fresh_pane_gets_its_bootstrap_and_no_turn_prompt(crew_root):
    """ONE turn = ONE prompt. The bootstrap says "This wake IS your turn", so a separate turn
    prompt on top of it is the second of the three prompts that stacked in one composer."""
    st = _crew(crew_root, ("CO", "AU"))
    status, rec = _run_a(st, {
        "CO": [("done", "implemented it")],
        "AU": [("verdict", "PASS")],
    })
    assert status == "done", status
    for code in ("CO", "AU"):
        assert rec.prompts_for(code) == [], (
            f"{code} was sent a turn prompt on top of the bootstrap that already carried its turn: "
            f"{rec.prompts_for(code)}")
    # each pane was written to exactly once — its bootstrap
    assert [c for c, _ in rec.messages] == ["CO", "AU"]


def test_a_returning_role_does_get_a_turn_prompt(crew_root):
    """The skip is for the FIRST turn only. A rework sends the coder back — its pane is already
    open and long past its bootstrap, so that turn must be prompted or it will never start."""
    st = _crew(crew_root, ("CO", "AU"))
    status, rec = _run_a(st, {
        "CO": [("done", "first attempt"), ("done", "fixed it")],
        "AU": [("verdict", "NEEDS_FIX"), ("verdict", "PASS")],
    })
    assert status == "done", status
    assert rec.spawn_order == ["CO", "AU"], "a rework re-spawned a pane instead of reusing it"
    co_prompts = rec.prompts_for("CO")
    assert len(co_prompts) == 1, f"the coder's rework turn got {len(co_prompts)} prompts"
    assert "Your turn" in co_prompts[0]
    au_prompts = rec.prompts_for("AU")
    assert len(au_prompts) == 1, f"the auditor's 2nd turn got {len(au_prompts)} prompts"


def _assigned_crew(tmp, order):
    """A crew of panes the OPERATOR already opened (the /crew page's Send-Pairs flow).

    Every role has a pane BEFORE the crew runs and there is no spawn_plan — nothing to lazily
    spawn. This is the other half of the world, and the half lazy spawn regressed."""
    members = {c: CrewMember(role=c, pane_id=f"%pane-{c}", runtime="claude") for c in order}
    st = CrewState(crew_id="2026-07-13_0002", engine="A", preset="S1",
                   goal="build the worm game", order=list(order), members=members,
                   workspace=str(tmp / "ws"), created_at="2026-07-13T03:00:00+03:00")
    manifest.init_crew(st)
    return st


def test_send_pair_does_not_tell_every_assigned_pane_that_its_turn_is_now(crew_root, monkeypatch):
    """Send-Pair briefs EVERY role at the same instant, so NONE of them is on its turn.

    The regression: each bootstrap carried "This wake IS your turn — begin now", which set the
    auditor working on an empty workspace at crew start, and marked it as having already been
    handed its turn — so the engine then SKIPPED the turn prompt it was really owed. Only a pane
    opened BECAUSE its turn came may carry that turn."""
    from crew import roles as _roles, service as _service

    st = _assigned_crew(crew_root, ("CO", "AU"))
    sent: list = []

    async def _brief(pane_id, text):
        sent.append((pane_id, text))
        return {"ok": True, "sent": True}

    async def _prepare(pane_id, **kw):
        return {"ok": True, "ready": True}

    monkeypatch.setattr(_service.drive, "pane_exists", lambda p: True)
    monkeypatch.setattr(_service.drive, "prepare_pane", _prepare)
    monkeypatch.setattr(_service.drive, "brief", _brief)
    monkeypatch.setattr(_service.CrewRegistry, "_ensure_task", lambda self, runner: None)

    reg = _service.CrewRegistry()
    res = asyncio.run(reg.send_pair(st.crew_id))
    assert res["ok"] and sorted(res["briefed"]) == ["AU", "CO"]

    assert len(sent) == 2, f"expected one bootstrap per assigned pane, got {len(sent)}"
    for pane_id, text in sent:
        assert _roles._TURN_CARRY not in text, (
            f"{pane_id} was told its wake IS its turn — but every role was briefed at once, so the "
            "auditor would start auditing an empty workspace")

    # ...and no role is recorded as already-woken-on-its-turn, so the engine still owes each of
    # them exactly one turn prompt when its turn actually comes.
    runner = reg._reconstruct_runner(st.crew_id)
    for code in ("CO", "AU"):
        r = asyncio.run(reg.ensure_role(runner, code))
        assert r["ok"] and r["fresh"] is False, (
            f"{code} was marked fresh — the engine will skip the turn prompt it is owed")


class AssignedRecorder(Recorder):
    """A Recorder wired to the REAL service seam (send_pair briefs through it, and the engine's
    `fresh` comes from the real `ensure_role`).

    The one thing it adds is the agent's side of the contract: AN AGENT TOLD TO BEGIN NOW BEGINS.
    It reacts to the bootstrap TEXT, not to a flag the test hands it — so a bootstrap that wrongly
    carries the turn shows up here as the auditor working at crew start, exactly as it did live."""

    async def brief(self, pane_id, text):
        from crew import roles as _roles
        code = self._role_of(pane_id)
        self.messages.append((code, "BOOTSTRAP"))
        subprocess.run([str(self._bin / role_token(code)), "join"], check=True)
        if _roles._TURN_CARRY in text:
            self._act(code)          # "begin now" — so it does, turn or no turn
        return {"ok": True, "sent": True}


def test_an_assigned_auditor_stays_dormant_until_the_coder_hands_off(crew_root, monkeypatch):
    """The consequence, through the real service: with panes assigned up front, the auditor must be
    silent until the coder hands off, and must then get exactly ONE turn prompt.

    Under the regression its bootstrap told it to begin at crew start — so it audited an empty
    workspace — and the engine, believing it had already been handed its turn, then skipped the
    prompt it was actually owed."""
    from crew import service as _service

    st = _assigned_crew(crew_root, ("CO", "AU"))
    rec = AssignedRecorder(st, {
        "CO": [("done", "implemented it")],
        "AU": [("verdict", "PASS")],
    })

    async def _prepare(pane_id, **kw):
        return {"ok": True, "ready": True}

    monkeypatch.setattr(_service.drive, "pane_exists", lambda p: True)
    monkeypatch.setattr(_service.drive, "prepare_pane", _prepare)
    monkeypatch.setattr(_service.drive, "brief", rec.brief)
    monkeypatch.setattr(_service.CrewRegistry, "_ensure_task", lambda self, runner: None)

    reg = _service.CrewRegistry()
    asyncio.run(reg.send_pair(st.crew_id))

    # DORMANCY. A briefing is not a turn: after Send-Pair the auditor has joined and NOTHING else.
    entries = [ln for ln in manifest.log_path(st.crew_id).read_text(encoding="utf-8").splitlines()
               if "(auditor):" in ln and "joined" not in ln]
    assert entries == [], f"the auditor worked before the coder had written a line: {entries}"

    runner = reg._reconstruct_runner(st.crew_id)
    eng = EngineA(runner.state, sensor=IdleSensor(rec), driver=rec, clock=time.time,
                  sleep=asyncio.sleep, is_ai={c: True for c in st.order},
                  ensure=reg._ensurer(runner))          # the REAL fresh signal, not a stub
    status = asyncio.run(eng.run())
    assert status == "done", status
    assert rec.spawn_order == [], "an assigned crew spawned a pane — its panes already existed"

    # ORDER proves dormancy held through the run; COUNT proves one turn = one prompt.
    assert [c for c, _ in rec.messages] == ["CO", "AU", "CO", "AU"], (
        f"expected both bootstraps, then one turn prompt each in order; got {rec.messages}")
    for code in ("CO", "AU"):
        prompts = rec.prompts_for(code)
        assert len(prompts) == 1, f"{code}'s turn got {len(prompts)} prompts, expected exactly 1"
        assert "Your turn" in prompts[0]


def test_engine_b_opens_the_supervisor_first_and_a_teammate_only_when_directed(crew_root):
    """Engine B is where the defect was seen. The supervisor's pane opens for the hub loop; a
    teammate's opens only when SU directs work to it — and a role SU never uses costs no pane."""
    st = _crew(crew_root, ("SU", "CO", "TE", "AU"), engine="B")
    rec = Recorder(st, {
        # the supervisor addresses a teammate by its log token, as its briefing instructs
        "SU": [("directive", ["coder", "write the worm game"]), ("verdict", "PASS")],
        "CO": [("done", "worm game written")],
    })
    eng = EngineB(st, sensor=IdleSensor(rec), driver=rec, clock=time.time, sleep=asyncio.sleep,
                  is_ai={c: True for c in st.order}, ensure=rec.ensure)
    status = asyncio.run(eng.run())
    assert status == "done", status
    assert rec.spawn_order == ["SU", "CO"], (
        f"expected only the supervisor and the role it directed to have panes, got {rec.spawn_order}")
    assert st.members["TE"].pending and st.members["AU"].pending

    # THE INVARIANT, on the very pane where the defect was seen: ONE message per SU turn.
    # SU took two turns (issue the directive; then sign off), so its pane must have received
    # exactly two messages — the bootstrap that carried turn 1, and the prompt for turn 2.
    # The reported defect was THREE prompts for one turn, all in one composer box.
    su_messages = [t for c, t in rec.messages if c == "SU"]
    assert len(su_messages) == 2, f"2 supervisor turns took {len(su_messages)} messages"
    assert su_messages[0] == "BOOTSTRAP"        # turn 1 rode in on the bootstrap
    assert "Your turn" in su_messages[1]        # turn 2 was prompted, exactly once

    # The teammate's directive cannot ride its bootstrap (the bootstrap does not know the task),
    # so the pane gets its bootstrap and then ONE directive — never the task twice.
    co_prompts = rec.prompts_for("CO")
    assert len(co_prompts) == 1, f"the coder got {len(co_prompts)} directive prompts"
    assert "write the worm game" in co_prompts[0]


class NeverIdleSensor:
    """An opencode (or codex) pane: its animated status line keeps the tail hash moving, so the
    pane NEVER reads idle — `is_done_with_turn` is False forever, even long after the agent has
    finished and said so in the log. Engine A already knows this ("the log entry is what the agent
    is actually communicating"); engine B did not."""
    def __init__(self, rec: "Recorder") -> None:
        self.rec = rec

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        self.rec.work_if_woken(pane_id)
        return (False, "PROCESSING")


def test_engine_b_finishes_on_a_pane_that_never_reads_idle(crew_root, monkeypatch):
    """LIVE FAILURE (V4, S7 + opencode): the supervisor joined, issued its directive — and the
    crew hung. Every exit from the hub's wait was gated on the pane reading IDLE, which an
    opencode pane never does, so the directive was parsed and then just sat there: the coder's
    pane never opened, and SU held the turn until the hard timeout.

    The engine must act on what the agent SAYS (the log), not on whether its status line has
    stopped animating."""
    monkeypatch.setattr(config, "CREW_TURN_SETTLE_S", 0.0)
    monkeypatch.setattr(delivery, "NUDGE_SETTLE_MAX_S", 0.0)
    # Bound the turn timers: with the bug the engine does not fail, it WAITS — so without these
    # this test would hang for the full hard timeout instead of failing. Small values make the
    # regression show up as a fast, loud "blocked".
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 3.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 3.0)

    st = _crew(crew_root, ("SU", "CO", "TE", "AU"), engine="B")
    rec = Recorder(st, {
        "SU": [("directive", ["coder", "write the worm game"]), ("verdict", "PASS")],
        "CO": [("done", "worm game written")],
    })
    eng = EngineB(st, sensor=NeverIdleSensor(rec), driver=rec, clock=time.time,
                  sleep=asyncio.sleep, is_ai={c: True for c in st.order}, ensure=rec.ensure)
    status = asyncio.run(eng.run())
    assert status == "done", (
        f"engine B hung on a never-idle pane (status={status}) — the supervisor's directive was "
        f"never dispatched")
    assert rec.spawn_order == ["SU", "CO"], (
        f"the directed teammate's pane never opened: {rec.spawn_order}")
    # and the invariant still holds on the pane where the defect was seen
    su_messages = [t for c, t in rec.messages if c == "SU"]
    assert len(su_messages) == 2, f"2 supervisor turns took {len(su_messages)} messages"


def test_a_spawn_that_fails_blocks_the_crew_instead_of_running_headless(crew_root):
    """If the pane cannot be opened when the turn comes, the crew must stop and say so."""
    st = _crew(crew_root, ("CO", "AU"))
    rec = Recorder(st, {})

    async def _broken(code):
        return {"ok": False, "error": "ptyd boom", "fresh": False}

    eng = EngineA(st, sensor=IdleSensor(rec), driver=rec, clock=time.time, sleep=asyncio.sleep,
                  is_ai={c: True for c in st.order}, ensure=_broken)
    status = asyncio.run(eng.run())
    assert status == "blocked"
    assert rec.messages == [], "typed into a pane that was never opened"
    assert "ptyd boom" in manifest.log_path(st.crew_id).read_text(encoding="utf-8")
