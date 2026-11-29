"""Manual operator resume of a stopped crew — the /crew "Resume" button + the resume_blocked
backend gate (2026-06-14). Pairs with the engine self-heal/auto-resume (test_crew_p3) and the
resume-from-current_turn behaviour (test_crew_p3::test_resume_re_enters_at_current_turn)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from observatory import config
from crew import drive, manifest, sensing, service
from crew.service import CrewRegistry, CrewRunner
from crew.models import CrewState, CrewMember, BLOCKED, RUNNING, DONE

_ROOT = Path(__file__).resolve().parent.parent
_CREW_JS = (_ROOT / "static" / "crew.js").read_text(encoding="utf-8")
_CREW_HTML = (_ROOT / "templates" / "crew.html").read_text(encoding="utf-8")


# ---- frontend: the Resume button is present, wired, and styled -------------------------------

def test_resume_button_present_and_wired():
    # the button is offered ONLY for a blocked crew (and only with live agents — see nLive guard)
    assert 'st.status === "blocked"' in _CREW_JS
    assert "btn-resume" in _CREW_JS and "window.__crewResume" in _CREW_JS
    # the click handler hits the resume endpoint then refreshes the board
    assert '"/api/crew/" + id + "/resume"' in _CREW_JS
    # and it is styled on the crew page
    assert ".btn.btn-resume" in _CREW_HTML


# ---- backend: resume_blocked gate -----------------------------------------------------------

@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    return tmp_path


def _crew_on_disk(tmp, status, current_turn="AU"):
    order = ("CO", "AU")
    members = {c: CrewMember(role=c, pane_id=f"%{i}", name="claude")
               for i, c in enumerate(order)}
    st = CrewState(crew_id="2026-06-06_0001", engine="A", preset="S1", goal="demo",
                   order=list(order), members=members, workspace=str(tmp / "ws"),
                   created_at="2026-06-06T12:00:00+03:00")
    manifest.init_crew(st)
    st.status = status
    st.current_turn = current_turn
    manifest.write_crew_md(st)
    return st


def test_resume_blocked_flips_to_running_and_redrives(crew_root, monkeypatch):
    """The happy path: a BLOCKED crew is flipped to running on disk and the engine is re-driven
    (we stub the pane/reconstruct machinery to isolate the gate + flip)."""
    st = _crew_on_disk(crew_root, BLOCKED, current_turn="AU")
    reg = CrewRegistry()
    started = {}
    monkeypatch.setattr(reg, "_reconstruct_runner", lambda cid: object())
    monkeypatch.setattr(reg, "_recover_dead_panes", lambda runner: None)   # pane-less by design
    monkeypatch.setattr(reg, "_ensure_task", lambda runner: started.setdefault("driven", True))
    res = asyncio.run(reg.resume_blocked(st.crew_id))
    assert res["ok"] and res["resumed"] and res["from"] == "AU"
    assert started.get("driven") is True                       # the engine was re-driven
    assert manifest.read_crew_md(st.crew_id).status == RUNNING  # status flipped on disk


# ---- backend: resume must re-drive the CACHED runner (the live no-op bug) --------------------
#
# THE BUG (live: train run 2026-07-13_0008, crew 2026-07-13_0002 — resumed, then 12 minutes of
# nothing). The obs that BLOCKED the crew is still running, so its runner is still cached — and
# resume_blocked flipped the status on a CrewState it had just read off DISK. _reconstruct_runner
# handed back the cached runner untouched, whose own in-memory state still said BLOCKED; the engine
# is built on THAT state and EngineA.run() returns at its first line for a blocked one. No pane, no
# prompt, no timeout — crew.md said "running" forever. It only ever "worked" after an obs restart,
# where the runner is rebuilt FROM crew.md.
#
# The test below is the unstubbed path: a real registry + a real cached runner + a real EngineA.
# Only the two surfaces that would touch a live terminal are faked — the pane driver and the pane
# sensor — and the fake driver plays the agent, filing the auditor's verdict when the prompt lands.
# So "the engine took a real turn" is proven by the crew actually finishing.

def _briefed_crew_on_disk(tmp, *, status=BLOCKED, current_turn="AU"):
    """A crew mid-pipeline: both roles spawned, briefed and aboard; the AU's turn timed out."""
    order = ("CO", "AU")
    members = {c: CrewMember(role=c, pane_id=f"pane-{c.lower()}", name="opencode",
                             runtime="opencode", joined=True, briefed=True)
               for c in order}
    st = CrewState(crew_id="2026-07-13_0002", engine="A", preset="S1", goal="demo",
                   order=list(order), members=members, workspace=str(tmp / "ws"),
                   created_at="2026-07-13T09:00:00+03:00")
    manifest.init_crew(st)
    st.status = status
    st.current_turn = current_turn
    manifest.write_crew_md(st)
    # their join lines are already in the log — they joined long before the crew blocked
    manifest.append_log(st.crew_id, "opencode", "coder", "joined, ready.")
    manifest.append_log(st.crew_id, "opencode", "auditor", "joined, ready.")
    return st


@pytest.fixture
def fast_engine(monkeypatch):
    """Engine timings small enough to run a turn inside a test, without changing its shape."""
    monkeypatch.setattr(config, "CREW_POLL_S", 0.01)
    monkeypatch.setattr(config, "CREW_TURN_SETTLE_S", 0.01)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 3.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 10.0)


@pytest.fixture
def fake_panes(monkeypatch):
    """The pane surfaces, faked: every pane exists and is settled-idle, and a prompt delivered to
    a pane is ANSWERED — the driver plays the agent and files the auditor's verdict. Returns the
    list of prompts actually delivered: [(pane_id, text)]."""
    delivered: list = []

    monkeypatch.setattr(drive, "pane_exists", lambda pane_id: True)
    monkeypatch.setattr(sensing.CrewSensor, "is_done_with_turn",
                        lambda self, pane_id, now, **kw: (True, "IDLE"))

    async def _nudge(pane_id, text):
        delivered.append((pane_id, text))
        if pane_id == "pane-au":   # the auditor answers its turn prompt with a verdict
            manifest.append_log("2026-07-13_0002", "opencode", "auditor",
                                "DECISION: PASS — the resumed turn actually ran")
        return {"ok": True}

    monkeypatch.setattr(drive, "nudge", _nudge)
    return delivered


def test_resume_of_a_cached_runner_re_drives_the_engine(crew_root, fast_engine, fake_panes):
    """REGRESSION (the live no-op). The app that blocked the crew is still up, so the runner is
    cached and its in-memory state still says BLOCKED. Resume must make THAT runner see running:
    the resumed role gets its turn prompt and the crew moves — not just a repainted crew.md."""
    st = _briefed_crew_on_disk(crew_root, status=BLOCKED, current_turn="AU")
    reg = CrewRegistry()

    # exactly the runner the app kept when the crew blocked
    cached = CrewRunner(st, is_ai={"CO": True, "AU": True})
    cached.ensure = reg._ensurer(cached)
    reg.crews[st.crew_id] = cached
    assert cached.state.status == BLOCKED

    async def go():
        res = await reg.resume_blocked(st.crew_id)
        assert res["ok"] and res["resumed"] and res["from"] == "AU"
        assert cached.task is not None, "resume did not re-drive the runner"
        await asyncio.wait_for(cached.task, timeout=15)

    asyncio.run(go())

    # 1. the engine RAN: it delivered the resumed role's turn prompt into its pane...
    panes_prompted = [p for p, _ in fake_panes]
    assert panes_prompted == ["pane-au"], (
        f"expected exactly one turn prompt, to the resumed role's pane; got {fake_panes!r}")
    # ...re-entering at current_turn (the coder's completed turn is NOT re-run)
    assert "pane-co" not in panes_prompted

    # 2. the state the ENGINE ran on is the CACHED runner's own state object — and it moved
    assert cached.engine is not None and cached.engine.state is cached.state
    assert cached.state.status == DONE, "the cached runner's in-memory state never advanced"

    # 3. ...and that is what reached the board
    assert manifest.read_crew_md(st.crew_id).status == DONE

    # 4. one runner per crew — resume re-drove the cached one, it did not build a second
    assert reg.crews[st.crew_id] is cached


def test_reconstruct_runner_adopts_the_persisted_status(crew_root):
    """The seam itself: a cached runner comes back from _reconstruct_runner holding crew.md's
    status (an operator flip writes the disk view), and it is the SAME runner — never a second."""
    st = _briefed_crew_on_disk(crew_root, status=BLOCKED, current_turn="AU")
    reg = CrewRegistry()
    cached = CrewRunner(st, is_ai={"CO": True, "AU": True})
    reg.crews[st.crew_id] = cached

    disk = manifest.read_crew_md(st.crew_id)   # a SEPARATE CrewState object, as resume_blocked has
    disk.status = RUNNING
    manifest.write_crew_md(disk)
    assert cached.state.status == BLOCKED      # the cached runner has not noticed

    got = reg._reconstruct_runner(st.crew_id)
    assert got is cached                       # single runner per crew
    assert got.state.status == RUNNING         # ...now holding what the operator wrote
    assert got.state.current_turn == "AU"


# ---- resume must also re-OPEN a role whose pane died ----------------------------------------
#
# The other half of the live no-op, found by run 0011's auditor. A crew usually blocks BECAUSE its
# agent's pane died (the turn then times out) — and the member still points at that dead session.
# Re-driving the engine therefore walked straight into ensure_role's live-pane branch, which
# reports "pane for X is gone" and blocks the crew again one second later. resume said ok; nothing
# came back. The crew carries a spawn_plan that can open the pane; resume now hands the role to it.

def _lazy_crew_with_dead_pane(tmp):
    """A lazily-spawned crew blocked on a coder whose pane was killed. AU never spawned."""
    order = ("CO", "AU")
    members = {"CO": CrewMember(role="CO", pane_id="pane-co-dead", name="opencode",
                                runtime="opencode", joined=True, briefed=True),
               "AU": CrewMember(role="AU", pane_id="", name="opencode", runtime="opencode")}
    st = CrewState(crew_id="2026-07-13_0002", engine="A", preset="S1", goal="demo",
                   order=list(order), members=members, workspace=str(tmp / "ws"),
                   created_at="2026-07-13T09:00:00+03:00",
                   spawn_plan={c: {"runtime": "opencode", "sandbox": False,
                                   "cwd": str(tmp / "ws")} for c in order})
    manifest.init_crew(st)
    st.status = BLOCKED           # its pane died -> the turn timed out -> the engine blocked it
    st.current_turn = "CO"
    manifest.write_crew_md(st)
    manifest.append_log(st.crew_id, "opencode", "coder", "joined, ready.")   # from before it died
    return st


def test_resume_reopens_a_dead_pane_and_the_role_takes_its_turn(crew_root, fast_engine, monkeypatch):
    """REGRESSION (kill-the-pane resume). The resumed role's pane is DEAD. Resume must open a
    replacement from the crew's own spawn plan and let the role take its turn — through to DONE,
    in the running app, with no restart. Unstubbed: real registry, real cached runner, real
    EngineA; only the pane surfaces are faked, and a fresh pane's agent answers its bootstrap."""
    st = _lazy_crew_with_dead_pane(crew_root)
    reg = CrewRegistry()
    cached = CrewRunner(st, is_ai={"CO": True, "AU": True})     # the app that blocked it kept this
    cached.ensure = reg._ensurer(cached)
    reg.crews[st.crew_id] = cached
    reg.claimed_panes.add("pane-co-dead")

    live: set = set()          # "pane-co-dead" is NOT in here — that is the whole point
    spawned: list = []
    prompts: list = []         # turn prompts (nudges) — a fresh pane's bootstrap carries its turn

    def _spawn_role(crew_id, code, plan, *, bridges=None):
        spawned.append(code)
        pid = f"pane-{code.lower()}-new"
        live.add(pid)
        return {"ok": True, "pane_id": pid}

    async def _brief(pane_id, text):
        # the agent wakes, joins, and (a beat later, as a real one does) files its turn's entry
        code = "CO" if "-co-" in pane_id else "AU"
        tok = "coder" if code == "CO" else "auditor"
        manifest.append_log(st.crew_id, "opencode", tok, "joined, ready.")

        async def _work():
            await asyncio.sleep(0.3)      # lands AFTER the engine takes its grant
            # Each role files its OWN completion signal: a gate's `DECISION:` verdict, a worker's
            # anchored `DONE:` handoff (the worker handoff gate — a bare note advances nothing).
            manifest.append_log(st.crew_id, "opencode", tok,
                                "DECISION: PASS — the reopened pane took its turn"
                                if code == "AU" else "DONE: wrote hello.py")
        asyncio.get_running_loop().create_task(_work())
        return {"ok": True}

    async def _prepare_pane(pane_id, is_ai=True):
        return {"ready": True}

    async def _nudge(pane_id, text):
        prompts.append(pane_id)
        return {"ok": True}

    monkeypatch.setattr(reg, "_spawn_role", _spawn_role)
    monkeypatch.setattr(drive, "pane_exists", lambda pane_id: pane_id in live)
    monkeypatch.setattr(drive, "prepare_pane", _prepare_pane)
    monkeypatch.setattr(drive, "brief", _brief)
    monkeypatch.setattr(drive, "nudge", _nudge)
    monkeypatch.setattr(sensing.CrewSensor, "is_done_with_turn",
                        lambda self, pane_id, now, **kw: (True, "IDLE"))

    async def go():
        res = await reg.resume_blocked(st.crew_id)
        assert res["ok"] and res["resumed"] and res["from"] == "CO"
        await asyncio.wait_for(cached.task, timeout=20)

    asyncio.run(go())

    # 1. the dead pane was replaced from the crew's spawn plan — the resumed role FIRST
    assert spawned == ["CO", "AU"], f"expected CO respawned then AU spawned at its turn; got {spawned}"
    assert cached.state.members["CO"].pane_id == "pane-co-new"
    assert cached.state.members["CO"].briefed is True
    assert "pane-co-dead" not in reg.claimed_panes          # the dead pane is released

    # 2. ...and the crew actually ran to the end on it
    assert cached.state.status == DONE
    assert manifest.read_crew_md(st.crew_id).status == DONE

    # 3. lazy-spawn DELIVERY semantics are untouched: each fresh pane's bootstrap carried its turn,
    #    so no role was also sent a turn prompt (that double-prompt is what 910d569 cured).
    assert prompts == [], f"a freshly spawned role must not also get a turn prompt; got {prompts}"


def test_resume_does_not_respawn_a_pane_the_operator_supplied(crew_root, fast_engine, monkeypatch):
    """The guard on the above: a UI crew's panes were opened by the operator and the crew has NO
    spawn plan for them — there is nothing to re-open one from, so a dead pane still refuses
    (unchanged behaviour) rather than the registry inventing an agent."""
    st = _lazy_crew_with_dead_pane(crew_root)
    st.spawn_plan = None                     # a crew handed already-open panes (the /crew page)
    manifest.write_crew_md(st)
    reg = CrewRegistry()
    cached = CrewRunner(st, is_ai={"CO": True, "AU": True})
    cached.ensure = reg._ensurer(cached)
    reg.crews[st.crew_id] = cached

    spawned: list = []
    monkeypatch.setattr(reg, "_spawn_role",
                        lambda *a, **kw: spawned.append(a) or {"ok": True, "pane_id": "x"})
    monkeypatch.setattr(drive, "pane_exists", lambda pane_id: False)   # the pane is gone
    monkeypatch.setattr(sensing.CrewSensor, "is_done_with_turn",
                        lambda self, pane_id, now, **kw: (True, "IDLE"))

    async def go():
        await reg.resume_blocked(st.crew_id)
        await asyncio.wait_for(cached.task, timeout=20)

    asyncio.run(go())

    assert spawned == []                                   # no agent was conjured
    assert cached.state.members["CO"].pane_id == "pane-co-dead"   # its pane is left recorded
    assert cached.state.status == BLOCKED                   # and it blocks, as it always has


def test_runner_crash_persists_blocked_to_disk(crew_root, monkeypatch):
    """Sibling of the same split, other direction: a crashing runner blocked itself only in
    MEMORY, so crew.md kept saying 'running' — the board showed a dead crew as alive, and
    resume_blocked (which gates on the disk status) refused it as 'not blocked'."""
    st = _briefed_crew_on_disk(crew_root, status=RUNNING, current_turn="AU")

    class _Boom:
        def __init__(self, state, **kw):
            self.state = state

        async def run(self):
            raise RuntimeError("engine exploded")

    monkeypatch.setattr(service, "EngineA", _Boom)
    runner = CrewRunner(st, is_ai={"CO": True, "AU": True})
    asyncio.run(runner.run())

    assert runner.state.status == BLOCKED
    assert manifest.read_crew_md(st.crew_id).status == BLOCKED   # ...and the board agrees

    # and so the operator can now resume it (before the fix: "crew is 'running', not blocked")
    reg = CrewRegistry()
    reg.crews[st.crew_id] = runner
    monkeypatch.setattr(reg, "_ensure_task", lambda r: None)   # gate only — no engine here
    res = asyncio.run(reg.resume_blocked(st.crew_id))
    assert res["ok"] and res["resumed"]


def test_resume_blocked_rejects_non_blocked(crew_root):
    """Only a BLOCKED crew can be resumed — a done/running crew is refused cleanly."""
    st = _crew_on_disk(crew_root, DONE)
    res = asyncio.run(CrewRegistry().resume_blocked(st.crew_id))
    assert res["ok"] is False and "not blocked" in res["error"]


def test_resume_blocked_unknown_crew(crew_root):
    res = asyncio.run(CrewRegistry().resume_blocked("2099-01-01_0001"))
    assert res["ok"] is False and "no such crew" in res["error"]
