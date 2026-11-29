"""EngineC — S7's reborn "Linear Pipeline": CODER -> TESTER -> AUDITOR -> SUPERVISOR.

The opposite topology of the retired hub: a strict ordered pipeline, gated forward, with
loop-back to the CODER on any gate failure — CODER is the sole producer, TESTER and AUDITOR only
ever pass-forward or fail-back (never ship, never end the run), and SUPERVISOR is the one
terminal PASS. All routing is engine policy read off each pane's verdict; no pane ever addresses
another (see test_all_signals_go_through_the_engine_never_pane_to_pane below, and the REAL
generated-command-surface regression test_the_generated_s7_command_surface_refuses_msg_and_directive
below it — a static source scan alone cannot see that surface).

Driven the same way test_crew_lazy_spawn.py drives EngineA: a Recorder/IdleSensor harness that
runs the REAL bin/<role> CLI so the engine's sensing sees a real log, and the assertions are
about ORDER (panes open one at a time, in turn order) and ROUTING (a fail-back always lands on
the coder; a fresh rework re-enters the pipeline from the top).
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import pytest

from observatory import config
from crew import manifest
from crew.engine_a import EngineA
from crew.engine_c import EngineC
from crew.models import CrewMember, CrewState, role_token


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    return tmp_path


def _crew(tmp, order=("CO", "TE", "AU", "SU"), crew_id="2026-07-15_0001"):
    """An S7 crew whose members are all PENDING — no pane opened yet (lazy spawn)."""
    members = {c: CrewMember(role=c, pane_id="", runtime="claude") for c in order}
    st = CrewState(crew_id=crew_id, engine="C", preset="S7",
                   goal="build the worm game", order=list(order), members=members,
                   workspace=str(tmp / "ws"), created_at="2026-07-15T03:00:00+03:00",
                   spawn_plan={c: {"runtime": "claude", "cwd": str(tmp / "ws")} for c in order})
    manifest.init_crew(st)
    return st


class Recorder:
    """Stands in for the pane world (copied shape from test_crew_lazy_spawn.py's harness): records
    every spawn and every message typed into a pane, and drives each role's scripted actions
    through the REAL bin/<role> CLI so the engine's log-based sensing is exercised for real."""

    def __init__(self, state: CrewState, script: dict) -> None:
        self.state = state
        self.script = {k: list(v) for k, v in script.items()}
        self.spawn_order: list = []
        self.messages: list = []
        self._working: set = set()
        self._bin = manifest.crew_dir(state.crew_id) / "bin"

    async def ensure(self, code: str, *, carries_turn: bool = True) -> dict:
        m = self.state.members[code]
        if m.pane_id:
            return {"ok": True, "pane_id": m.pane_id, "fresh": False}
        self.spawn_order.append(code)
        m.pane_id = f"%pane-{code}"
        m.briefed = True
        self.messages.append((code, "BOOTSTRAP"))
        subprocess.run([str(self._bin / role_token(code)), "join"], check=True)
        if carries_turn:
            self._working.add(code)
        return {"ok": True, "pane_id": m.pane_id, "fresh": bool(carries_turn)}

    def work_if_woken(self, pane_id):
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
        acts = self.script.get(code)
        if not acts:
            return
        kind, arg = acts.pop(0)
        cli = str(self._bin / role_token(code))
        if kind == "verdict":
            subprocess.run([cli, "verdict", arg, "scripted"], check=True)
        elif kind == "write":
            # The CODER's REAL deliverable: an actual file landed in the actual workspace, not
            # just a claim string — the shipping smoke below compiles it to prove the artifact
            # is real, not a self-authored "PASS".
            filename, content = arg
            (Path(self.state.workspace) / filename).write_text(content, encoding="utf-8")
            subprocess.run([cli, "done", f"wrote {filename}"], check=True)
        elif kind == "log":
            # A PROGRESS NOTE. Under the worker handoff gate this completes nothing — the role
            # is still on its turn until it runs `done` (see the gate tests below).
            subprocess.run([cli, "log", arg], check=True)
        else:
            # THE WORKER HANDOFF: `done` emits the anchored `DONE:` line the engine gates on.
            subprocess.run([cli, "done", arg], check=True)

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
        return [t for c, t in self.messages if c == code and t != "BOOTSTRAP"]


class IdleSensor:
    """Every pane reads as settled; polling one is also when a bootstrap-woken agent acts."""
    def __init__(self, rec: "Recorder") -> None:
        self.rec = rec

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        self.rec.work_if_woken(pane_id)
        return (True, "IDLE")


def _run_c(state, script):
    rec = Recorder(state, script)
    eng = EngineC(state, sensor=IdleSensor(rec), driver=rec, clock=time.time,
                  sleep=asyncio.sleep, is_ai={c: True for c in state.order},
                  ensure=rec.ensure)
    return asyncio.run(eng.run()), rec


# ------------------------------------------------------------ lazy spawn: happy path -----------
def test_lazy_spawn_opens_panes_one_at_a_time_in_pipeline_order(crew_root):
    """DoD: TE/AU/SU are absent (no pane) until the engine actually routes to them."""
    st = _crew(crew_root)
    status, rec = _run_c(st, {
        "CO": [("done", "worm game implemented")],
        "TE": [("verdict", "PASS")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS")],
    })
    assert status == "done", status
    assert rec.spawn_order == ["CO", "TE", "AU", "SU"], (
        f"panes did not open strictly in pipeline order: {rec.spawn_order}")


_WORM_PY = '''"""A tiny terminal worm/snake, written by the scripted CODER — a REAL artifact, not a claim."""
def main():
    body = [(0, 0), (0, 1), (0, 2)]
    direction = (0, 1)
    body = [(x + direction[0], y + direction[1]) for x, y in body]
    return body


if __name__ == "__main__":
    main()
'''


def test_lazy_spawn_worm_smoke_ships_a_real_compiled_artifact(crew_root):
    """The ENGINE-level half of the DoD's lazy-spawn worm smoke. Not a self-authored 'PASS' claim
    — the scripted CODER writes a REAL worm.py into the crew's REAL workspace, the crew ships (SU
    PASS) through the full lazy-spawn CO->TE->AU->SU pipeline, and this test then py_compiles the
    file that landed on disk. This drives EngineC directly (fast, deterministic); the OTHER half —
    the same smoke through the REAL service seam (CrewRegistry.create -> send_pair ->
    ensure_role/_spawn_role) — is test_a_real_service_level_lazy_spawn_crosses_crewregistry_create
    below."""
    st = _crew(crew_root)
    Path(st.workspace).mkdir(parents=True, exist_ok=True)
    status, rec = _run_c(st, {
        "CO": [("write", ("worm.py", _WORM_PY))],
        "TE": [("verdict", "PASS")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS")],
    })
    assert status == "done", status
    assert rec.spawn_order == ["CO", "TE", "AU", "SU"]

    worm = Path(st.workspace) / "worm.py"
    assert worm.is_file(), "the coder's turn ran but no worm.py landed in the workspace"
    r = subprocess.run([sys.executable, "-m", "py_compile", str(worm)],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, f"worm.py does not compile: {r.stderr}"


def test_a_real_service_level_lazy_spawn_crosses_crewregistry_create(crew_root, monkeypatch):
    """The SERVICE-level half: the DoD's lazy-spawn worm smoke proved through the REAL production
    seam — CrewRegistry.create(preset='S7', spawn=...) -> send_pair (the crew starts PENDING, no
    panes at all) -> the real CrewRunner.run()/EngineC -> service.ensure_role/_spawn_role opening
    each pane sequentially as its turn comes. Only the pane-spawn primitive (_spawn_role) and the
    pane-driving primitives (drive.brief/nudge/prepare_pane/pane_exists,
    sensing.CrewSensor.is_done_with_turn) are faked — everything else (create's validation, the
    lazy spawn_plan, the real on-disk workspace, the generated bin/<role> CLI, the real crew.md
    and log.md, EngineC's real routing) runs for real, unlike the direct-EngineC test above."""
    from crew import service as _service, sensing as _sensing

    reg = _service.CrewRegistry()
    goal = "Create worm.py: a tiny playable terminal Snake/worm game in Python."
    spawn = {c: "claude" for c in ("CO", "TE", "AU", "SU")}
    res = reg.create(preset="S7", goal=goal, spawn=spawn,
                     target_repo=str(crew_root / "not_a_repo"))
    assert res["ok"], res
    crew_id = res["crew_id"]
    assert res["spawned"] is True
    st = manifest.read_crew_md(crew_id)
    assert st.engine == "C" and st.spawn_plan, "not a real lazy-spawn plan"
    for code in st.order:
        assert st.members[code].pending, f"{code} already had a pane at create — not lazy"

    script = {
        "CO": [("write", ("worm.py", _WORM_PY))],
        "TE": [("verdict", "PASS")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS")],
    }
    spawn_order: list = []
    bin_dir = manifest.crew_dir(crew_id) / "bin"

    def _act(code):
        acts = script.get(code)
        if not acts:
            return
        kind, arg = acts.pop(0)
        cli = str(bin_dir / role_token(code))
        if kind == "verdict":
            subprocess.run([cli, "verdict", arg, "scripted"], check=True)
        elif kind == "write":
            filename, content = arg
            (Path(st.workspace) / filename).write_text(content, encoding="utf-8")
            # THE WORKER HANDOFF: a worker's turn completes only on the anchored `DONE:` line.
            subprocess.run([cli, "done", f"wrote {filename}"], check=True)
        elif kind == "log":
            subprocess.run([cli, "log", arg], check=True)     # a progress note — advances nothing
        else:
            subprocess.run([cli, "done", arg], check=True)

    def _role_of_pane(pane_id):
        cur = manifest.read_crew_md(crew_id)
        for c, m in cur.members.items():
            if m.pane_id == pane_id:
                return c
        return None

    counter = {"n": 0}
    working: set = set()   # roles whose bootstrap carried their turn — act on the NEXT poll,
                           # never inside brief() itself: the engine's turn-grant is the log's
                           # newest index right AFTER the join+bootstrap, and must be captured
                           # BEFORE the action lands or the action's own entry never counts as
                           # "new" (the same two-step shape Recorder.ensure/work_if_woken use).

    def fake_spawn_role(self, crew_id_, code, plan, *, bridges=None):
        counter["n"] += 1
        return {"ok": True, "pane_id": f"%svc-pane-{counter['n']}-{code}"}

    async def fake_prepare_pane(pane_id, *, is_ai=True, timeout=45.0):
        return {"ok": True, "ready": True}

    async def fake_brief(pane_id, text):
        code = _role_of_pane(pane_id)
        spawn_order.append(code)
        subprocess.run([str(bin_dir / role_token(code)), "join"], check=True)
        working.add(code)   # the bootstrap CARRIES the first turn (lazy spawn, GOAL 1)
        return {"ok": True, "sent": True}

    async def fake_nudge(pane_id, text):
        _act(_role_of_pane(pane_id))
        return {"ok": True, "sent": True}

    def fake_is_done_with_turn(self, pane_id, now, *, settle_s=None):
        code = _role_of_pane(pane_id)
        if code in working:
            working.discard(code)
            _act(code)
        return (True, "IDLE")

    monkeypatch.setattr(_service.CrewRegistry, "_spawn_role", fake_spawn_role)
    monkeypatch.setattr(_service.drive, "prepare_pane", fake_prepare_pane)
    monkeypatch.setattr(_service.drive, "pane_exists", lambda pid: bool(pid))
    monkeypatch.setattr(_service.drive, "brief", fake_brief)
    monkeypatch.setattr(_service.drive, "nudge", fake_nudge)
    monkeypatch.setattr(_sensing.CrewSensor, "is_done_with_turn", fake_is_done_with_turn)

    async def _drive_it():
        sp = await reg.send_pair(crew_id)
        assert sp["ok"], sp
        assert sorted(sp["pending"]) == ["auditor", "coder", "supervisor", "tester"], sp
        runner = reg.crews[crew_id]
        await asyncio.wait_for(runner.task, timeout=30)   # CrewRunner.run() returns None; the
        return runner.state.status                        # real status lives on the state

    status = asyncio.run(_drive_it())
    assert status == "done", status
    assert spawn_order == ["CO", "TE", "AU", "SU"], (
        f"panes did not open strictly in pipeline order through the REAL service seam: "
        f"{spawn_order}")

    worm = Path(st.workspace) / "worm.py"
    assert worm.is_file(), "the coder's turn ran but no worm.py landed in the REAL workspace"
    r = subprocess.run([sys.executable, "-m", "py_compile", str(worm)],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, f"worm.py does not compile: {r.stderr}"


def test_a_run_that_blockers_at_the_coder_never_spawns_the_rest(crew_root):
    """DoD: 'A run that blockers at the coder never spawns TE/AU/SU.'"""
    st = _crew(crew_root)
    status, rec = _run_c(st, {
        "CO": [("log", "BLOCKER: cannot find the target repo, true dead end")],
    })
    assert status == "blocked", status
    assert rec.spawn_order == ["CO"], f"a coder blocker still spawned: {rec.spawn_order}"
    for code in ("TE", "AU", "SU"):
        assert st.members[code].pending, f"{code} was spawned despite the coder's blocker"
    log_text = manifest.log_path(st.crew_id).read_text(encoding="utf-8")
    assert "BLOCKER from coder:" in log_text, (
        "a real agent-authored BLOCKER: line must still be audited as a coder blocker")


def test_a_mid_line_blocker_mention_from_the_coder_never_halts(crew_root):
    """DoD rule 6: 'Prose mentions of \"blocker\" mid-line never halt.' Only BLOCKER: ANCHORED at
    the START of an entry's text is a real stage judgment (_scan_blocker) — a coder merely
    describing a check that mentions the word must continue straight through to TE."""
    st = _crew(crew_root)
    status, rec = _run_c(st, {
        # The mention rides on the coder's HANDOFF line, so the run both (a) proves the mid-line
        # mention never halts and (b) still reaches TE — under the worker gate a bare progress
        # note would not have advanced the turn at all, which would prove nothing about anchoring.
        "CO": [("done", "prose says this is not a real BLOCKER: token mention")],
        "TE": [("verdict", "PASS")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS")],
    })
    assert status == "done", status
    assert rec.spawn_order == ["CO", "TE", "AU", "SU"], (
        f"a mid-line BLOCKER: mention falsely halted the run: {rec.spawn_order}")


@pytest.mark.parametrize("gate,fail_word", [("TE", "FAIL"), ("AU", "NEEDS_FIX"), ("SU", "REJECT")])
def test_a_mid_line_blocker_mention_from_a_gate_never_halts_or_reroutes(crew_root, gate, fail_word):
    """Full end-to-end proof, per gate: a GATE's own prose mentioning "BLOCKER:" mid-line (not
    anchored at the start) must neither halt the run (`_scan_blocker`) NOR be misread as a real
    BLOCKER verdict and bounced back to the coder (`normalize._verdict_kind`, which fed
    `sensing.newest_verdict_after` — the fix for rework #2's isolated `_scan_blocker`-only test
    covered the first path but not this second one, since a gate's own text IS scanned for verdict
    kind, unlike a non-gate role's). The gate logs its mid-line mention first (no verdict yet —
    the engine's own re-nudge-for-verdict net delivers the follow-up verdict), then the real PASS."""
    st = _crew(crew_root)
    script = {
        "CO": [("done", "implemented it")],
        "TE": [("verdict", "PASS")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS")],
    }
    mention = f"checked for a false BLOCKER: token mention before filing my {fail_word}"
    script[gate] = [("log", mention), ("verdict", "PASS")]
    status, rec = _run_c(st, script)
    assert status == "done", status
    assert rec.spawn_order == ["CO", "TE", "AU", "SU"], (
        f"a mid-line BLOCKER: mention from {gate} falsely halted or rerouted the run: "
        f"{rec.spawn_order}")
    assert rec.prompts_for("CO") == [], (
        f"{gate}'s mid-line BLOCKER: mention was misread as a real verdict and bounced to the "
        f"coder: {rec.prompts_for('CO')}")
    log_text = manifest.log_path(st.crew_id).read_text(encoding="utf-8")
    assert "BLOCKER from" not in log_text, log_text
    assert "DECISION: PASS" in log_text


# ------------------------------------------------------- engine-fault vs verdict split ---------
def test_a_spawn_failure_is_an_engine_fault_not_a_coder_blocker(crew_root):
    """DoD rule 6: 'An engine-internal fault (pane gone, spawn fail) holds the TRACK, it does not
    count as a coder blocker.' A failed `ensure()` must never be audited as "BLOCKER from coder"
    — that phrase is reserved for a real, agent-authored BLOCKER: line."""
    st = _crew(crew_root)

    async def _broken(code, *, carries_turn=True):
        return {"ok": False, "error": "ptyd boom", "fresh": False}

    eng = EngineC(st, sensor=IdleSensor(Recorder(st, {})), driver=Recorder(st, {}),
                  clock=time.time, sleep=asyncio.sleep,
                  is_ai={c: True for c in st.order}, ensure=_broken)
    status = asyncio.run(eng.run())
    assert status == "blocked", status
    log_text = manifest.log_path(st.crew_id).read_text(encoding="utf-8")
    assert "engine fault for coder: ptyd boom" in log_text, log_text
    assert "BLOCKER from coder" not in log_text, (
        "a spawn failure must not be audited as a coder blocker: " + log_text)


def test_a_vanished_pane_is_an_engine_fault_not_a_coder_blocker(crew_root):
    """Same split, the other trigger: a pane that existed and then disappeared."""
    st = _crew(crew_root)
    rec = Recorder(st, {})

    async def _ensure_then_vanish(code, *, carries_turn=True):
        m = st.members[code]
        m.pane_id = f"%pane-{code}"
        return {"ok": True, "pane_id": m.pane_id, "fresh": True}

    eng = EngineC(st, sensor=IdleSensor(rec), driver=rec, clock=time.time,
                  sleep=asyncio.sleep, is_ai={c: True for c in st.order},
                  ensure=_ensure_then_vanish)
    rec.pane_exists = lambda pane_id: False   # the pane is gone by the time the engine checks
    status = asyncio.run(eng.run())
    assert status == "blocked", status
    log_text = manifest.log_path(st.crew_id).read_text(encoding="utf-8")
    assert "engine fault for coder:" in log_text and "is gone" in log_text, log_text
    assert "BLOCKER from coder" not in log_text, (
        "a vanished pane must not be audited as a coder blocker: " + log_text)


def test_a_delivery_failure_on_a_joined_non_fresh_pane_is_an_engine_fault(crew_root):
    """The third trigger the first rework's split missed: `_nudge_when_settled` (typing the
    re-prompt into an ALREADY-open, already-joined pane — a real rework turn, not a fresh spawn)
    failing must also be an engine fault, never 'BLOCKER from coder'."""
    st = _crew(crew_root)

    class _FlakyRecorder(Recorder):
        async def nudge(self, pane_id, text):
            # CO's first turn rides its bootstrap (never calls nudge at all — see Recorder.ensure);
            # the ONLY nudge() call CO ever gets in this script is its rework re-prompt.
            if self._role_of(pane_id) == "CO":
                return {"ok": False, "error": "send boom"}
            return await super().nudge(pane_id, text)

    rec = _FlakyRecorder(st, {
        "CO": [("done", "first attempt")],
        "TE": [("verdict", "FAIL")],
    })
    eng = EngineC(st, sensor=IdleSensor(rec), driver=rec, clock=time.time, sleep=asyncio.sleep,
                  is_ai={c: True for c in st.order}, ensure=rec.ensure)
    status = asyncio.run(eng.run())
    assert status == "blocked", status
    log_text = manifest.log_path(st.crew_id).read_text(encoding="utf-8")
    assert "engine fault for coder: could not prompt coder: send boom" in log_text, log_text
    assert "BLOCKER from coder" not in log_text, (
        "a delivery failure must not be audited as a coder blocker: " + log_text)


# ------------------------------------------------------------ loop-back: every gate ------------
def test_tester_fail_bounces_to_the_coder_then_forward_re_run_to_ship(crew_root):
    """TESTER FAIL -> CODER; the reworked hand-off re-enters FORWARD (TE, then AU, then SU)."""
    st = _crew(crew_root)
    status, rec = _run_c(st, {
        "CO": [("done", "first attempt"), ("done", "fixed per tester")],
        "TE": [("verdict", "FAIL"), ("verdict", "PASS")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS")],
    })
    assert status == "done", status
    # panes open exactly once each — a rework REUSES the coder's pane, never respawns it
    assert rec.spawn_order == ["CO", "TE", "AU", "SU"], rec.spawn_order
    assert len(rec.prompts_for("CO")) == 1, "the coder's rework turn should get exactly one prompt"
    assert len(rec.prompts_for("TE")) == 1, "the tester's second turn should get exactly one prompt"


def test_auditor_needs_fix_bounces_to_the_coder_then_forward_re_run_to_ship(crew_root):
    """AUDITOR NEEDS_FIX -> CODER; forward re-run passes back THROUGH the tester, not around it."""
    st = _crew(crew_root)
    status, rec = _run_c(st, {
        "CO": [("done", "first attempt"), ("done", "fixed per auditor")],
        "TE": [("verdict", "PASS"), ("verdict", "PASS")],
        "AU": [("verdict", "NEEDS_FIX"), ("verdict", "PASS")],
        "SU": [("verdict", "PASS")],
    })
    assert status == "done", status
    assert rec.spawn_order == ["CO", "TE", "AU", "SU"]
    # the tester ran TWICE — a bounce from the auditor does not skip straight back to it
    assert len(rec.prompts_for("TE")) == 1, "the tester's re-run turn should get exactly one prompt"


def test_supervisor_reject_bounces_to_the_coder_then_forward_re_run_to_ship(crew_root):
    """SUPERVISOR REJECT -> CODER; the reworked pass is re-tested AND re-audited before it can ever
    reach the supervisor again — nothing ships un-checked. REJECT is its own real verdict word
    (normalize._DECISION_KINDS + the bin/<role> verdict CLI both accept it), not a NEEDS_FIX
    stand-in — the engine routes ANY non-PASS gate verdict back to the coder generically."""
    st = _crew(crew_root)
    status, rec = _run_c(st, {
        "CO": [("done", "first attempt"), ("done", "fixed per supervisor")],
        "TE": [("verdict", "PASS"), ("verdict", "PASS")],
        "AU": [("verdict", "PASS"), ("verdict", "PASS")],
        "SU": [("verdict", "REJECT"), ("verdict", "PASS")],
    })
    assert status == "done", status
    assert rec.spawn_order == ["CO", "TE", "AU", "SU"]
    log_text = manifest.log_path(st.crew_id).read_text(encoding="utf-8")
    assert "DECISION: REJECT" in log_text, log_text
    assert len(rec.prompts_for("TE")) == 1
    assert len(rec.prompts_for("AU")) == 1
    assert len(rec.prompts_for("SU")) == 1


# ------------------------------------------------------------ SU is the only terminal PASS -----
def test_tester_and_auditor_pass_never_end_the_run(crew_root):
    """A TE or AU PASS only advances the pipeline — DONE fires only after the SUPERVISOR's PASS."""
    st = _crew(crew_root)

    class _Recorder(Recorder):
        def _act(self, code):
            before = self.state.status
            super()._act(code)
            if code in ("TE", "AU"):
                assert manifest.read_crew_md(self.state.crew_id).status != "done", (
                    f"{code}'s PASS ended the crew — only the supervisor may do that "
                    f"(status was {before!r})")

    rec = _Recorder(st, {
        "CO": [("done", "implemented it")],
        "TE": [("verdict", "PASS")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS")],
    })
    eng = EngineC(st, sensor=IdleSensor(rec), driver=rec, clock=time.time, sleep=asyncio.sleep,
                  is_ai={c: True for c in st.order}, ensure=rec.ensure)
    status = asyncio.run(eng.run())
    assert status == "done", status
    assert rec.spawn_order == ["CO", "TE", "AU", "SU"]


# ------------------------------------------------------------ all signals through the engine ---
def test_all_signals_go_through_the_engine_never_pane_to_pane():
    """Static proof, not just a behavioral one: EngineC carries NO hub/relay machinery (no
    DIRECTIVE parsing, no pane-to-pane addressing) — it is a pure identity subclass of the already
    proven EngineA, so every routing decision goes through the SAME sole message bus (the engine
    reads a pane's verdict off the log and decides the next turn-prompt itself)."""
    import inspect

    from crew import engine_c as engine_c_mod

    assert EngineC.__bases__ == (EngineA,)
    # No method is overridden — S7's "own module" is a dispatch identity, not new pane-wiring.
    # Filter by CALLABILITY, not by name. The old {"__doc__", "__module__"} allow-list broke on
    # Python 3.13+ (and so on Ubuntu 26.04's default 3.14), which injects __firstlineno__ and
    # __static_attributes__ into every class __dict__ — but simply skipping every dunder would be
    # worse than the bug: a real __init__/__call__ override is exactly what this test exists to
    # catch, and a name-based skip would wave it through. Everything the compiler injects is a
    # str/int/tuple value, never callable, so this stays correct against future interpreter
    # dunders while still failing on any genuine override, dunder or not.
    overrides = {n for n, v in vars(EngineC).items()
                 if callable(v) or isinstance(v, (property, staticmethod, classmethod))}
    assert overrides == set(), f"EngineC overrides {sorted(overrides)} — no longer a pure identity subclass"
    src = inspect.getsource(engine_c_mod)
    for token in ("DIRECTIVE", "directive", ".nudge(pane", "parse_directives"):
        assert token not in src, f"engine_c.py references hub/relay machinery: {token!r}"


def test_the_generated_s7_command_surface_refuses_msg_and_directive(crew_root):
    """Not just prose: the REAL generated bin/<role> wrapper (manifest.write_crew_cli) must refuse
    both peer-addressing commands for an S7/engine-C crew — a static scan of engine_c.py's own
    source (the test above) cannot see this, because the capability lives in the SHARED dispatcher
    script every crew's wrapper execs. The dispatcher derives the engine straight off crew.md's own
    frontmatter (never a caller-supplied flag) — see
    test_a_direct_or_forged_dispatcher_invocation_still_gets_refused below for why that matters."""
    from crew import roles

    st = _crew(crew_root)
    crew_dir = manifest.crew_dir(st.crew_id)
    bin_co = crew_dir / "bin" / "coder"

    r = subprocess.run([str(bin_co), "msg", "tester", "psst"], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode != 0, r.stdout + r.stderr
    assert "not available" in (r.stdout + r.stderr)
    assert list((crew_dir / "inbox" / "tester").glob("*")) == [], \
        "msg wrote into the tester's inbox despite being refused"

    r = subprocess.run([str(bin_co), "directive", "tester", "do the thing"],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode != 0, r.stdout + r.stderr
    assert "not available" in (r.stdout + r.stderr)

    log_text = manifest.log_path(st.crew_id).read_text(encoding="utf-8")
    assert "@tester psst" not in log_text
    assert "DIRECTIVE: @tester" not in log_text

    # and the rendered briefing itself never offers either command or the "message any of them"
    # framing — it is served the pipeline-roster text instead.
    txt = roles.render_briefing("CO", st, str(crew_dir))
    assert "msg " not in txt and "directive coder" not in txt
    assert "you may message any of them" not in txt
    assert "you never contact" in txt or "never contact them" in txt

    # Contrast: the SAME shared dispatcher, for an engine-B (hub) crew, still allows it — this is
    # HUB machinery being gated by the crew's REAL engine, not deleted outright (R1/R2 need it).
    b_members = {c: CrewMember(role=c, pane_id=f"p{i}", runtime="claude")
                 for i, c in enumerate(("SU", "CO", "TE", "AU"))}
    b_state = CrewState(crew_id="2026-07-15_0002", engine="B", preset="S7", goal="x",
                        order=["SU", "CO", "TE", "AU"], members=b_members,
                        workspace=str(crew_root / "ws2"), created_at="2026-07-15T03:00:00+03:00")
    manifest.init_crew(b_state)
    b_dir = manifest.crew_dir(b_state.crew_id)
    r = subprocess.run([str(b_dir / "bin" / "supervisor"), "directive", "coder", "go"],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_direct_or_forged_dispatcher_invocation_still_gets_refused(crew_root):
    """The REGRESSION the previous rework's --engine FLAG left open: invoking the shared bin/crew
    dispatcher directly (bypassing bin/<role>), with the flag omitted OR forged to a non-C value,
    used to still execute msg/directive and write another role's inbox — the peer lock trusted a
    caller-supplied argument instead of the crew's own recorded state. The fix derives the engine
    from crew.md's frontmatter INSIDE the dispatcher, so there is no flag left to omit or forge:
    direct invocation of bin/crew for an S7/engine-C crew is refused exactly like the cooperative
    bin/<role> wrapper is, with or without any --engine-shaped argument on the command line."""
    st = _crew(crew_root)
    crew_dir = manifest.crew_dir(st.crew_id)
    dispatcher = crew_dir / "bin" / "crew"
    assert '--engine' not in dispatcher.parent.joinpath("coder").read_text(encoding="utf-8"), (
        "a forgeable --engine flag must not be baked into the wrapper at all")

    # direct invocation, no forged flag of any kind — just the raw dispatcher a caller could exec
    r = subprocess.run([str(dispatcher), "--dir", str(crew_dir), "--code", "CO", "--role", "coder",
                       "--name", "Coder", "msg", "tester", "bypass"],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode != 0, r.stdout + r.stderr
    assert list((crew_dir / "inbox" / "tester").glob("*")) == [], (
        "direct dispatcher invocation with no forged engine still wrote the tester's inbox")

    r = subprocess.run([str(dispatcher), "--dir", str(crew_dir), "--code", "CO", "--role", "coder",
                       "--name", "Coder", "directive", "tester", "bypass"],
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode != 0, r.stdout + r.stderr
    log_text = manifest.log_path(st.crew_id).read_text(encoding="utf-8")
    assert "DIRECTIVE: @tester bypass" not in log_text
