"""THE PLAN GATE — EngineA does not advance past the planner without a plan (build order 6/12).

The plan-file contract's engine half (operator decision 2026-07-13, §2): the PLANNER's turn is not
complete until crew_runs/<id>/PLAN.md exists NON-EMPTY. A log entry alone is not the deliverable —
every role after the planner is briefed with the plan INSTEAD of the goal, so advancing on a missing
plan would spawn the coder with a work order that does not exist.

Deterministic, like test_crew_p3: fake drive/sensor + a scripted agent that writes REAL log lines
through the generated bin/<role> CLI (so normalize parses them for real).
"""
from __future__ import annotations

import asyncio
import subprocess
import time

import pytest

from observatory import config
from crew import manifest, presets, roles
from crew.engine_a import EngineA
from crew.models import CrewState, CrewMember, role_token, DONE, BLOCKED


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 5.0)
    # The planner gets ONE nudge and then a short grace window before the engine alerts + pauses;
    # keep it small so the "never writes a plan" test does not sit here for two minutes.
    monkeypatch.setattr(config, "CREW_RENUDGE_VERDICT_TIMEOUT_S", 0.2)
    monkeypatch.setattr(config, "CREW_OPERATOR_WAIT_TIMEOUT_S", 1.0)
    return tmp_path


def _crew(tmp, preset="S3", order=("PL", "CO", "TE")) -> CrewState:
    members = {c: CrewMember(role=c, pane_id=f"%{i}", name="opencode", runtime="opencode")
               for i, c in enumerate(order)}
    return CrewState(crew_id="2026-07-14_0001", engine="A", preset=preset,
                     goal="build a worm game", order=list(order), members=members,
                     workspace=str(tmp / "ws"), created_at="2026-07-14T12:00:00+03:00")


class FakeSensor:
    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")


class ScriptDrive:
    """Each nudge makes the addressed role perform its next scripted action:

      ('log', text)      — log a note, write nothing (a planner that "planned in its head")
      ('plan', text)     — write PLAN.md AND log the pointer, as a planner doing its job does
      ('verdict', kind)  — a gate's verdict
      ('nothing', '')    — ignore the nudge entirely
    """
    def __init__(self, state: CrewState, script: dict):
        self.state = state
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []
        self._dir = manifest.crew_dir(state.crew_id)

    def pane_exists(self, pane_id):
        return True

    def _role_of(self, pane_id):
        for c, m in self.state.members.items():
            if m.pane_id == pane_id:
                return c
        return None

    async def _respond(self, pane_id):
        code = self._role_of(pane_id)
        actions = self.script.get(code) if code else None
        if not actions:
            return
        kind, arg = actions.pop(0)
        cli = str(self._dir / "bin" / role_token(code))
        if kind == "verdict":
            subprocess.run([cli, "verdict", arg, "scripted"], check=True)
        elif kind == "plan":
            (self._dir / "PLAN.md").write_text(arg, encoding="utf-8")
            subprocess.run([cli, "log", "plan ready -> PLAN.md"], check=True)
        elif kind == "log":
            subprocess.run([cli, "log", arg], check=True)   # progress note (the PLANNER is exempt)
        elif kind == "done":
            # THE WORKER HANDOFF: `done` emits the anchored `DONE:` line the engine gates on.
            subprocess.run([cli, "done", arg], check=True)
        # 'nothing' -> the agent ignored the nudge

    async def nudge(self, pane_id, text):
        self.calls.append((pane_id, text))
        await self._respond(pane_id)
        return {"ok": True, "sent": True}

    async def brief(self, pane_id, text):
        return await self.nudge(pane_id, text)


def _prejoin(state: CrewState):
    binp = manifest.crew_dir(state.crew_id) / "bin"
    for c in state.order:
        subprocess.run([str(binp / role_token(c)), "join"], check=True)


def _run(state, script):
    drv = ScriptDrive(state, script)
    eng = EngineA(state, sensor=FakeSensor(), driver=drv, clock=time.time, sleep=asyncio.sleep,
                  is_ai={c: False for c in state.order})
    return asyncio.run(eng.run()), drv


def _log(state) -> str:
    return manifest.log_path(state.crew_id).read_text(encoding="utf-8")


def _turns(drv, state, code) -> list:
    pane = state.members[code].pane_id
    return [t for p, t in drv.calls if p == pane]


# ---- the gate holds -------------------------------------------------------------------------

def test_planner_that_logs_but_writes_no_plan_does_not_advance_the_pipeline(crew_root):
    """The whole point: PL logs "plan ready!" and writes NOTHING. The coder must never be
    prompted — the engine holds the turn, nudges for the file, alerts, and finally blocks on the
    operator-wait cap rather than running a crew with no work order."""
    st = _crew(crew_root)
    manifest.init_crew(st)
    _prejoin(st)

    status, drv = _run(st, {
        "PL": [("log", "plan ready (in my head)"), ("nothing", ""), ("nothing", "")],
        "CO": [("done", "should never run")],
        "TE": [("verdict", "PASS")],
    })

    assert status == BLOCKED
    assert not _turns(drv, st, "CO"), "the coder was prompted without a plan"
    assert not (manifest.crew_dir(st.crew_id) / "PLAN.md").exists()
    log = _log(st)
    assert "turn NOT complete, pipeline held" in log          # the alert, not a silent advance
    assert "should never run" not in log


def test_the_planner_is_nudged_for_the_file_it_forgot(crew_root):
    """It logged, so it thinks it is done. The engine tells it exactly what is missing — once."""
    st = _crew(crew_root)
    manifest.init_crew(st)
    _prejoin(st)

    _status, drv = _run(st, {
        "PL": [("log", "plan ready (in my head)"), ("nothing", "")],
        "CO": [], "TE": [],
    })

    plan = f"{manifest.crew_dir(st.crew_id)}/PLAN.md"
    nudges = [t for t in _turns(drv, st, "PL") if plan in t and "missing or empty" in t]
    assert len(nudges) == 1, f"expected exactly one plan nudge, got {_turns(drv, st, 'PL')}"


def test_an_empty_plan_file_is_not_a_plan(crew_root):
    """A touched-but-empty PLAN.md must not open the gate (§2: exist AND non-empty)."""
    st = _crew(crew_root)
    manifest.init_crew(st)
    _prejoin(st)

    status, drv = _run(st, {
        "PL": [("plan", "   \n"), ("nothing", ""), ("nothing", "")],
        "CO": [("done", "should never run")], "TE": [("verdict", "PASS")],
    })

    assert status == BLOCKED
    assert (manifest.crew_dir(st.crew_id) / "PLAN.md").exists()   # the file is there...
    assert not _turns(drv, st, "CO")                              # ...but it is not a plan


# ---- ...and opens the moment the plan exists -------------------------------------------------

def test_a_real_plan_advances_the_crew_to_done(crew_root):
    """The happy path: PL writes the plan file + logs its pointer, CO codes, TE passes."""
    st = _crew(crew_root)
    manifest.init_crew(st)
    _prejoin(st)

    status, drv = _run(st, {
        "PL": [("plan", "# PLAN\n## GOAL\nworm game\n## ACCEPTANCE\n1. it runs\n")],
        "CO": [("done", "worm.py written")],
        "TE": [("verdict", "PASS")],
    })

    assert status == DONE
    assert _turns(drv, st, "CO"), "the coder never got its turn"
    # no plan nudge was needed — the planner delivered on its first turn
    assert not [t for t in _turns(drv, st, "PL") if "missing or empty" in t]


def test_the_gate_self_heals_when_the_plan_arrives_late(crew_root):
    """The planner forgets the file, is nudged, and THEN writes it: the turn completes and the
    crew advances — an operator who hand-holds the planner never has to restart the crew."""
    st = _crew(crew_root)
    manifest.init_crew(st)
    _prejoin(st)

    status, drv = _run(st, {
        "PL": [("log", "plan ready (in my head)"),          # turn 1: no file
               ("plan", "# PLAN\n## GOAL\nworm game\n")],   # the nudge lands -> writes it
        "CO": [("done", "worm.py written")],
        "TE": [("verdict", "PASS")],
    })

    assert status == DONE
    assert (manifest.crew_dir(st.crew_id) / "PLAN.md").read_text(encoding="utf-8").strip()
    log = _log(st)
    assert "plan received at" in log and "advancing" in log


def test_the_s5_pipeline_runs_single_pass_through_the_plan_gate(crew_root):
    """S5 (build order 8/12) — the full linear pipeline, every role exactly once: the plan gate
    opens, and the POLISHER (a NON-gate role after the planner) gets its turn on the way to the two
    gates. Pins that a plan crew with more than one gate still ends on the TERMINAL one: the
    tester's PASS advances to the auditor, and it is the auditor's PASS that means DONE."""
    st = _crew(crew_root, preset="S5", order=("PL", "CO", "PO", "TE", "AU"))
    manifest.init_crew(st)
    _prejoin(st)

    status, drv = _run(st, {
        "PL": [("plan", "# PLAN\n## GOAL\nworm game\n## ACCEPTANCE\n1. it runs\n")],
        "CO": [("done", "worm.py written")],
        "PO": [("done", "renamed two locals; behavior unchanged")],
        "TE": [("verdict", "PASS")],
        "AU": [("verdict", "PASS")],
    })

    assert status == DONE
    assert roles.plan_code(st) == "PL"
    for code in ("CO", "PO", "TE", "AU"):
        assert _turns(drv, st, code), f"{role_token(code)} never got its turn"
    log = _log(st)
    assert "renamed two locals" in log                  # the polisher's single pass really ran
    assert "missing or empty" not in log                # the planner delivered on its first turn


def test_the_s6_pipeline_runs_PAST_the_auditors_pass_to_the_integrator_documenter_and_supervisor(crew_root):
    """S6 — the one preset with deliverable-owing roles BEHIND a gate, and a TERMINAL gate behind
    THEM.

    EngineA is DONE when a pass runs off the END of the order, not when a gate PASSes: here the
    AUDITOR's PASS is a HANDOFF, and the crew is not finished until the integrator has wired and
    merged, the documenter has documented the assembled product, and the SUPERVISOR — the terminal
    gate — has validated it. This is the engine behaviour S6's gate briefings must be told the truth
    about (`roles.post_gate_roles`), pinned here against the engine itself: a future change that made
    the auditor's PASS terminal would fail loudly instead of silently dropping the last three roles
    of the longest preset.

    The ORDER comes from the preset, not a literal — the point of the test is S6's real shape."""
    order = tuple(presets.PRESETS["S6"].order)
    assert order == ("PL", "CO", "PO", "TE", "AU", "IN", "DO", "SU")
    st = _crew(crew_root, preset="S6", order=order)
    manifest.init_crew(st)
    _prejoin(st)

    status, drv = _run(st, {
        "PL": [("plan", "# PLAN\n## GOAL\nworm game\n## ACCEPTANCE\n1. it runs\n2. README\n")],
        "CO": [("done", "worm.py written")],
        "PO": [("done", "renamed two locals; behavior unchanged")],
        "TE": [("verdict", "PASS")],
        "AU": [("verdict", "PASS")],
        "IN": [("done", "seams proven; merged to master")],
        "DO": [("done", "README.md written")],
        "SU": [("verdict", "PASS")],
    })

    assert status == DONE
    # The AUDITOR hands off to IN and DO; the SUPERVISOR has nothing owing behind it.
    assert roles.post_gate_roles(st, "AU") == ("IN", "DO")
    assert roles.post_gate_roles(st, "SU") == ()
    # The auditor PASSed — and the crew kept going, exactly as its briefing promises.
    for code in ("IN", "DO", "SU"):
        assert _turns(drv, st, code), f"{role_token(code)} never got its turn after the AU PASS"
    log = _log(st)
    # INTEGRATE, then DOCUMENT: the documenter's turn happens AFTER the integrator's merge, so it
    # documents a product that exists. Then the terminal gate validates the assembled whole.
    assert log.index("merged to master") < log.index("README.md written")
    assert log.index("README.md written") < log.rindex("PASS")


def test_an_s6_gate_needs_fix_still_routes_back_to_the_coder(crew_root):
    """The carve-out did not soften the gate: a real defect still returns NEEDS_FIX, the engine
    routes to the CODER, and the documenter/integrator do not run until a PASS finally comes."""
    st = _crew(crew_root, preset="S6", order=("PL", "CO", "PO", "TE", "AU", "DO", "IN"))
    manifest.init_crew(st)
    _prejoin(st)

    status, drv = _run(st, {
        "PL": [("plan", "# PLAN\n## GOAL\nworm game\n## ACCEPTANCE\n1. it runs\n")],
        "CO": [("done", "worm.py written"), ("done", "fixed the crash")],
        "PO": [("done", "tidied"), ("done", "tidied again")],
        "TE": [("verdict", "NEEDS_FIX"), ("verdict", "PASS")],
        "AU": [("verdict", "PASS")],
        "DO": [("done", "README.md written")],
        "IN": [("done", "merged to master")],
    })

    assert status == DONE
    assert len(_turns(drv, st, "CO")) >= 2, "NEEDS_FIX did not route back to the coder"
    log = _log(st)
    assert "NEEDS_FIX from tester — routing back to coder" in log
    assert log.index("fixed the crash") < log.index("README.md written")


# ---- a crew with no planner is untouched ------------------------------------------------------

def test_a_preset_without_a_planner_never_gates_on_a_plan(crew_root):
    """S1 (CO -> AU): no PL, so no plan file is ever expected. Today's behaviour, byte for byte."""
    st = _crew(crew_root, preset="S1", order=("CO", "AU"))
    manifest.init_crew(st)
    _prejoin(st)

    status, drv = _run(st, {"CO": [("done", "implemented")], "AU": [("verdict", "PASS")]})

    assert status == DONE
    assert roles.plan_code(st) == ""
    assert not (manifest.crew_dir(st.crew_id) / "PLAN.md").exists()
    assert "missing or empty" not in _log(st)
