"""P3 — EngineA state machine: all-aboard, handoff, PASS->DONE, NEEDS_FIX->coder rework,
BLOCKER->blocked. Deterministic: fake drive/sensor + a scripted agent that writes REAL log
lines via the generated bin/<role> CLI (so normalize parses them for real)."""
from __future__ import annotations

import asyncio
import subprocess

import pytest

from observatory import config
from crew import manifest
from crew.engine_a import EngineA
from crew.models import CrewState, CrewMember, role_token, DONE, BLOCKED


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    # make the loops fast: tiny poll, generous aboard
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 30.0)
    return tmp_path


def _crew(tmp, order=("CO", "AU")) -> CrewState:
    members = {c: CrewMember(role=c, pane_id=f"%{i}", name="claude")
               for i, c in enumerate(order)}
    return CrewState(crew_id="2026-06-06_0001", engine="A", preset="S1",
                     goal="demo", order=list(order), members=members,
                     workspace=str(tmp / "ws"), created_at="2026-06-06T12:00:00+03:00")


class FakeSensor:
    """Always reports the pane settled to IDLE (the scripted agent acts synchronously)."""
    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")


class ScriptDrive:
    """Fake drive whose nudge/brief makes the addressed role post its scripted log line via
    the real bin/<role> CLI. `script[code]` is a list of ('verdict'|'log'|'blocker', arg)."""
    def __init__(self, state: CrewState, script: dict):
        self.state = state
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []
        self._bin = manifest.crew_dir(state.crew_id) / "bin"

    def pane_exists(self, pane_id):
        return True

    def _role_of(self, pane_id):
        for c, m in self.state.members.items():
            if m.pane_id == pane_id:
                return c
        return None

    async def _respond(self, pane_id):
        code = self._role_of(pane_id)
        if code is None:
            return
        tok = role_token(code)
        actions = self.script.get(code)
        if not actions:
            return
        kind, arg = actions.pop(0)
        cli = str(self._bin / tok)
        if kind == "verdict":
            subprocess.run([cli, "verdict", arg, "scripted"], check=True)
        elif kind == "blocker":
            subprocess.run([cli, "blocker", arg], check=True)
        elif kind == "log":
            subprocess.run([cli, "log", arg], check=True)   # progress note — advances nothing
        else:
            # THE WORKER HANDOFF: `done` emits the anchored `DONE:` line the engine gates on.
            subprocess.run([cli, "done", arg], check=True)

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


def _run(state, script, is_ai=None):
    drv = ScriptDrive(state, script)
    eng = EngineA(state, sensor=FakeSensor(), driver=drv,
                  clock=__import__("time").time, sleep=asyncio.sleep,
                  is_ai=is_ai or {c: False for c in state.order})
    return asyncio.run(eng.run()), drv


def test_happy_path_pass(crew_root):
    st = _crew(crew_root)
    manifest.init_crew(st)
    _prejoin(st)
    # CO hands off (a plain log), AU passes
    status, drv = _run(st, {"CO": [("done", "implemented")], "AU": [("verdict", "PASS")]})
    assert status == DONE


def test_rework_then_pass(crew_root):
    st = _crew(crew_root)
    manifest.init_crew(st)
    _prejoin(st)
    # AU first NEEDS_FIX -> back to CO -> CO hands off again -> AU PASS
    status, drv = _run(st, {
        "CO": [("done", "v1"), ("done", "v2 fixed")],
        "AU": [("verdict", "NEEDS_FIX"), ("verdict", "PASS")],
    })
    assert status == DONE
    # coder was prompted twice (initial + rework)
    co_pane = st.members["CO"].pane_id
    co_calls = [c for c in drv.calls if c[0] == co_pane]
    assert len(co_calls) >= 2


def test_blocker_blocks(crew_root):
    st = _crew(crew_root)
    manifest.init_crew(st)
    _prejoin(st)
    status, drv = _run(st, {"CO": [("blocker", "cannot build")], "AU": []})
    assert status == BLOCKED


def test_all_aboard_timeout_blocks(crew_root, monkeypatch):
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 0.2)
    st = _crew(crew_root)
    manifest.init_crew(st)
    # only CO joins; AU never does -> all-aboard times out -> blocked
    binp = manifest.crew_dir(st.crew_id) / "bin"
    subprocess.run([str(binp / "coder"), "join"], check=True)
    status, drv = _run(st, {"CO": [], "AU": []})
    assert status == BLOCKED


# --- idle-based per-turn timeout (a long-but-working turn must NOT be killed) ----------------

class _Clock:
    """A hand-cranked clock; `sleep` is what advances it (see `_advance`)."""
    def __init__(self):
        self.t = 0.0


def _advance(clk):
    async def _sleep(s):
        clk.t += s
    return _sleep


class _PhasedSensor:
    """Pane is actively working (NOT settled-idle) until the clock reaches `active_until`,
    then it settles to IDLE. Mirrors CrewSensor.is_done_with_turn's (done, state) contract."""
    def __init__(self, clk, active_until):
        self.clk = clk
        self.active_until = active_until

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        if self.clk.t < self.active_until:
            return (False, "PROCESSING")
        return (True, "IDLE")


class _SilentDrive:
    """nudge/brief do nothing — the agent never posts a handoff/verdict, so the turn can only
    end via the timeout path (which is exactly what we want to exercise)."""
    def pane_exists(self, pane_id):
        return True

    async def nudge(self, pane_id, text):
        return {"ok": True}

    async def brief(self, pane_id, text):
        return {"ok": True}


def _turn(st, sensor, clk, is_ai=None):
    eng = EngineA(st, sensor=sensor, driver=_SilentDrive(),
                  clock=lambda: clk.t, sleep=_advance(clk),
                  is_ai=is_ai or {c: False for c in st.order})
    return asyncio.run(eng._run_turn("CO"))


def test_idle_timer_keeps_a_working_turn_alive(crew_root, monkeypatch):
    """A turn that stays BUSY for 200s is NOT killed — the idle clock resets on every active
    poll. A fixed 30s ceiling would have guillotined it at 30s (the real bug). It only times
    out ~30s AFTER the pane finally goes quiet, well short of the 600s hard backstop."""
    monkeypatch.setattr(config, "CREW_POLL_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 600.0)
    st = _crew(crew_root)
    manifest.init_crew(st)
    _prejoin(st)
    clk = _Clock()
    outcome, _ = _turn(st, _PhasedSensor(clk, active_until=200.0), clk)
    assert outcome == "timeout"
    assert 200.0 <= clk.t < 300.0   # survived all 200s of work, then idle-fired ~30s later


def test_idle_timer_fires_on_a_silent_turn(crew_root, monkeypatch):
    """A turn that is settled-idle and makes no progress from the start times out at the idle
    window (~30s), NOT at the 600s hard backstop."""
    monkeypatch.setattr(config, "CREW_POLL_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 600.0)
    st = _crew(crew_root)
    manifest.init_crew(st)
    _prejoin(st)
    clk = _Clock()
    outcome, _ = _turn(st, _PhasedSensor(clk, active_until=0.0), clk)
    assert outcome == "timeout"
    assert clk.t < 60.0   # idle window decided it, far below the hard ceiling


# --- operator-pause must SELF-HEAL, not die (the 2026-06-14 freeze regression) ----------------

def test_operator_pause_self_heals_on_late_verdict(crew_root, monkeypatch):
    """A gate pane parked on a prompt (ASKING) past the asking-limit must NOT be killed. The
    turn timeout is SUSPENDED while it waits on the operator, and the engine RESUMES when the
    operator re-prompts it and a verdict finally lands — even long AFTER the hard ceiling.

    Pre-2026-06-14 this returned a terminal `needs_operator` at the asking-limit; the operator's
    later verdict was thrown away (it froze two real crews — a planner question and a
    token-exhausted tester the operator recovered 2h+ later)."""
    monkeypatch.setattr(config, "CREW_POLL_S", 5.0)
    monkeypatch.setattr(config, "CREW_ASKING_LIMIT_S", 10.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 60.0)   # hard cap BELOW operator return
    st = _crew(crew_root)                                       # order ("CO","AU"); AU is the gate
    manifest.init_crew(st)
    _prejoin(st)
    clk = _Clock()
    binp = manifest.crew_dir(st.crew_id) / "bin"

    class _ParkThenVerdict:
        """AU is parked on a prompt (ASKING) until the operator 'returns' at t=120s — far past
        the 60s hard cap — then a verdict lands (operator re-prompted the stalled agent)."""
        def __init__(self):
            self.posted = False

        def is_done_with_turn(self, pane_id, now, *, settle_s=None):
            if clk.t >= 120.0 and not self.posted:
                self.posted = True
                subprocess.run([str(binp / role_token("AU")), "verdict", "PASS", "late"],
                               check=True)
            return (False, "ASKING")

    eng = EngineA(st, sensor=_ParkThenVerdict(), driver=_SilentDrive(),
                  clock=lambda: clk.t, sleep=_advance(clk),
                  is_ai={c: False for c in st.order})
    outcome, kind = asyncio.run(eng._run_turn("AU"))
    assert outcome == "verdict" and kind == "PASS"   # resumed instead of dying at the asking-limit
    assert clk.t >= 120.0                             # survived WAY past the 60s hard cap (suspended)


def test_operator_pause_finite_backstop_blocks_abandoned_crew(crew_root, monkeypatch):
    """A crew paused for an operator who NEVER returns must EVENTUALLY block at the generous
    finite cap (CREW_OPERATOR_WAIT_TIMEOUT_S) — not hang forever, and not die at the normal hard
    timeout (which is suspended while paused). This is the abandoned-crew backstop."""
    monkeypatch.setattr(config, "CREW_POLL_S", 5.0)
    monkeypatch.setattr(config, "CREW_ASKING_LIMIT_S", 10.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 60.0)            # would have killed at 60s…
    monkeypatch.setattr(config, "CREW_OPERATOR_WAIT_TIMEOUT_S", 100.0)  # …but the pause cap is 100s
    st = _crew(crew_root)
    manifest.init_crew(st)
    _prejoin(st)
    clk = _Clock()

    class _ParkedForever:
        def is_done_with_turn(self, pane_id, now, *, settle_s=None):
            return (False, "ASKING")     # parked on a prompt, operator never returns

    eng = EngineA(st, sensor=_ParkedForever(), driver=_SilentDrive(),
                  clock=lambda: clk.t, sleep=_advance(clk),
                  is_ai={c: False for c in st.order})
    outcome, _ = asyncio.run(eng._run_turn("AU"))
    assert outcome == "timeout"
    assert clk.t > 60.0      # survived past the suspended normal hard timeout
    assert clk.t < 200.0     # but the finite pause cap did eventually block the abandoned crew


def test_resume_re_enters_at_current_turn(crew_root):
    """Resuming a stopped crew (current_turn set) re-drives from THAT role, not the top — so
    completed turns are not re-run. Here CO is 'already done'; only AU is scripted, and the crew
    reaches DONE without CO ever being nudged again."""
    st = _crew(crew_root)            # order ("CO","AU")
    st.current_turn = "AU"           # as if CO finished and the crew stopped on the AU gate
    manifest.init_crew(st)
    _prejoin(st)
    status, drv = _run(st, {"AU": [("verdict", "PASS")]})
    assert status == DONE
    assert not any(pid == st.members["CO"].pane_id for pid, _ in drv.calls)  # CO never re-driven
