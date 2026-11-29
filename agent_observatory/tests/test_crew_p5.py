"""P5 — EngineB (supervisor relay): SU issues directives via the real bin CLI, the relay
carries them to workers, results return, SU signs off -> DONE. Deterministic (fake
drive/sensor + scripted agents writing REAL log lines)."""
from __future__ import annotations

import asyncio
import subprocess

import pytest

from observatory import config
from crew import manifest, presets
from crew.engine_b import EngineB
from crew.models import CrewState, CrewMember, role_token, DONE, BLOCKED


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 30.0)
    return tmp_path


def _crew(tmp, order) -> CrewState:
    members = {c: CrewMember(role=c, pane_id=f"%{i}", name="claude")
               for i, c in enumerate(order)}
    return CrewState(crew_id="2026-06-06_0001", engine="B", preset="S7",
                     goal="demo", order=list(order), members=members,
                     workspace=str(tmp / "ws"), created_at="2026-06-06T12:00:00+03:00")


class FakeSensor:
    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")


class ScriptDrive:
    """Each nudge makes the addressed role run its next scripted bin/crew action.
    script[code] = list of tuples: ('directive', to, task) | ('verdict', kind, reason) | ('log', text)."""
    def __init__(self, state, script):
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
        acts = self.script.get(code) if code else None
        if not acts:
            return
        a = acts.pop(0)
        cli = str(self._bin / role_token(code))
        if a[0] == "directive":
            subprocess.run([cli, "directive", a[1], a[2]], check=True)
        elif a[0] == "verdict":
            subprocess.run([cli, "verdict", a[1], a[2]], check=True)
        elif a[0] == "log":
            subprocess.run([cli, "log", a[1]], check=True)   # progress note — advances nothing
        else:
            # THE WORKER HANDOFF: `done` emits the anchored `DONE:` line the engine gates on.
            subprocess.run([cli, "done", a[1]], check=True)

    async def nudge(self, pane_id, text):
        self.calls.append((pane_id, text))
        await self._respond(pane_id)
        return {"ok": True, "sent": True}

    async def brief(self, pane_id, text):
        return await self.nudge(pane_id, text)


def _prejoin(state):
    binp = manifest.crew_dir(state.crew_id) / "bin"
    for c in state.order:
        subprocess.run([str(binp / role_token(c)), "join"], check=True)


def _run(state, script):
    drv = ScriptDrive(state, script)
    eng = EngineB(state, sensor=FakeSensor(), driver=drv,
                  clock=__import__("time").time, sleep=asyncio.sleep,
                  is_ai={c: False for c in state.order})
    return asyncio.run(eng.run()), drv


def test_hub_directive_then_pass(crew_root):
    st = _crew(crew_root, ["SU", "CO", "AU"])
    manifest.init_crew(st)
    _prejoin(st)
    status, drv = _run(st, {
        "SU": [("directive", "coder", "build greet.py"), ("verdict", "PASS", "looks good")],
        "CO": [("done", "built greet.py")],
        "AU": [],
    })
    assert status == DONE
    # the coder pane was actually relayed a task
    co_pane = st.members["CO"].pane_id
    assert any(c[0] == co_pane for c in drv.calls)


def test_parallel_duplicate_coders(crew_root):
    # ENGINE mechanics, not a preset: no ENGINE-B preset repeats a role any more (S8, the one that
    # did, is retired — R1/R2 still repeat the researcher, but they run on engine R), yet engine B
    # still keys duplicates CO#1/CO#2 and relays to each pane, and a hand-built crew (or a CLI spawn
    # map) can still hand it one. Unchanged by the retirement.
    st = _crew(crew_root, ["SU", "CO#1", "CO#2", "AU"])
    manifest.init_crew(st)
    _prejoin(st)
    status, drv = _run(st, {
        "SU": [("directive", "co#1", "do file a"), ("directive", "co#2", "do file b"),
               ("verdict", "PASS", "both done")],
        "CO#1": [("done", "did file a")],
        "CO#2": [("done", "did file b")],
        "AU": [],
    })
    assert status == DONE
    # both duplicate coders were relayed to
    assert any(c[0] == st.members["CO#1"].pane_id for c in drv.calls)
    assert any(c[0] == st.members["CO#2"].pane_id for c in drv.calls)


def test_supervisor_blocker(crew_root):
    st = _crew(crew_root, ["SU", "CO", "AU"])
    manifest.init_crew(st)
    _prejoin(st)
    status, drv = _run(st, {"SU": [("directive", "coder", "x")], "CO": [("log", "BLOCKER: cannot")], "AU": []})
    assert status == BLOCKED


def test_no_preset_rides_engine_b_any_more():
    """S8/S9 are RETIRED (codes burned). S7 was retired too, then RECLAIMED on a brand new engine
    ("C", the reborn linear pipeline) — never engine "B" again. EngineB has no preset left on it;
    it survives only as the substrate research engines R1/R2 subclass (crew/engine_r.py)."""
    assert [c for c, p in presets.PRESETS.items() if p.engine == "B"] == []
    assert presets.get("S8") is None and presets.get("S9") is None
    assert presets.get("S7") is not None and presets.get("S7").engine == "C"
