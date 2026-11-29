"""THE WORKER HANDOFF GATE — a worker advances the pipeline ONLY on an anchored `DONE:`.

The defect this pins (live, 2026-07-17, crew 2026-07-17_0002, preset S1): the engines treated ANY
new log entry from the acting worker as "turn done", so the coder's mid-work PROGRESS note
("…Now implementing.") advanced the queue and lazy-spawned the codex auditor against a clean tree.
Gate roles (`DECISION:`) and the planner (its PLAN file) already had an explicit handoff; workers
were the one class of role with neither a token nor a deliverable.

Covered here, for BOTH engines (crew EngineA/EngineC and the train's ConveyorLoop):
  * a progress note does NOT advance the turn — the next role is never spawned/prompted
  * an anchored `DONE:` DOES
  * prose merely MENTIONING "DONE:" mid-line does NOT (the anti-overreach half — the same rule
    `is_blocker_entry` learned when a mid-prose "BLOCKER:" froze a live crew)
  * the self-heal: the gate nudges exactly ONCE, then auto-resumes the instant the handoff lands
  * the PLANNER and the GATES are untouched by all of it
  * the notes-file lifecycle, and the stale re-nudge race, and the CLI-status liveness signal

Deterministic throughout: fake drive/sensor/clock, and every log line is written by the REAL
generated `bin/<role>` CLI so the engines' own parser is what is being exercised.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import subprocess
import time
from pathlib import Path

import pytest

from common.role_cli import role_command

import train_store as ts
from observatory import config, holo_terminal, log_readers
from crew import manifest, service as crew_service
from crew.engine_a import EngineA
from crew.engine_c import EngineC
from crew.models import CrewState, CrewMember, role_token, DONE, BLOCKED
from conveyor_engine import branch_janitor, loop, runs, transitions
from conveyor_engine.loop import ConveyorLoop, RunContext


# ============================================================== the anchored reader (both engines)
@pytest.mark.parametrize("text,is_done", [
    ("DONE: built the parser", True),
    ("  DONE: leading whitespace still counts", True),          # normalize strips; lstrip guard
    ("DONE:", True),                                            # degenerate but still the token
    ("Now implementing the parser.", False),                    # the live regression's own note
    ("I will post DONE: when the suite is green", False),       # MID-PROSE — must never count
    ("almost DONE: two files left", False),
    ("done: lowercase is not the reserved token", False),
    ("DECISION: PASS — a gate verdict is not a worker handoff", False),
    ("", False),
])
def test_done_is_anchored_at_the_entry_start_only(text, is_done):
    """The whole anti-overreach rule in one place: `DONE:` counts as the LEADING token or not at
    all. A worker describing its plan ("I will post DONE: when…") must not end its own turn."""
    assert log_readers.is_done_entry(text) is is_done


# ================================================================================ the crew engine
@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 5.0)
    # Keep the gate's nudge grace + operator-pause cap tiny so the "never hands off" tests block
    # in a second instead of a day.
    monkeypatch.setattr(config, "CREW_RENUDGE_VERDICT_TIMEOUT_S", 0.2)
    monkeypatch.setattr(config, "CREW_OPERATOR_WAIT_TIMEOUT_S", 1.0)
    return tmp_path


def _crew(tmp, order=("CO", "AU"), crew_id="2026-07-19_0001", engine="A", preset="S1"):
    members = {c: CrewMember(role=c, pane_id=f"%{i}", name="claude", runtime="claude")
               for i, c in enumerate(order)}
    st = CrewState(crew_id=crew_id, engine=engine, preset=preset,
                   goal="build the thing", order=list(order), members=members,
                   workspace=str(tmp / "ws"), created_at="2026-07-19T00:00:00+03:00")
    manifest.init_crew(st)
    binp = manifest.crew_dir(crew_id) / "bin"
    for c in order:
        subprocess.run([str(binp / role_token(c)), "join"], check=True)
    return st


class IdleSensor:
    """Every pane reads settled — so ONLY the log decides when a turn is over."""
    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")


class ScriptDrive:
    """Each nudge makes the addressed role perform its next scripted action, through the REAL CLI.

      ('log', text)     — a PROGRESS NOTE (advances nothing under the gate)
      ('done', text)    — THE WORKER HANDOFF (`DONE: text`)
      ('verdict', kind) — a gate verdict
      ('nothing', '')   — ignore the nudge entirely
    """
    def __init__(self, state: CrewState, script: dict) -> None:
        self.state = state
        self.script = {k: list(v) for k, v in script.items()}
        self.nudges: list = []
        self._bin = manifest.crew_dir(state.crew_id) / "bin"

    def _role_of(self, pane_id):
        for c, m in self.state.members.items():
            if m.pane_id == pane_id:
                return c
        return None

    def pane_exists(self, pane_id):
        return bool(pane_id)

    async def nudge(self, pane_id, text):
        code = self._role_of(pane_id)
        self.nudges.append((code, text))
        acts = self.script.get(code) or []
        if acts:
            kind, arg = acts.pop(0)
            cli = str(self._bin / role_token(code))
            if kind == "verdict":
                subprocess.run([cli, "verdict", arg, "scripted"], check=True)
            elif kind == "done":
                subprocess.run([cli, "done", arg], check=True)
            elif kind == "log":
                subprocess.run([cli, "log", arg], check=True)
        return {"ok": True, "sent": True}

    async def brief(self, pane_id, text):
        return await self.nudge(pane_id, text)

    def nudges_for(self, code):
        return [t for c, t in self.nudges if c == code]


def _run_crew(state, script, engine_cls=EngineA):
    drv = ScriptDrive(state, script)
    eng = engine_cls(state, sensor=IdleSensor(), driver=drv, clock=time.time,
                     sleep=asyncio.sleep, is_ai={c: True for c in state.order})
    return asyncio.run(eng.run()), drv


def test_a_worker_progress_note_does_not_advance_the_turn(crew_root):
    """THE REGRESSION. The coder posts a mid-work note and NOTHING else: the crew must NOT reach
    the auditor. Before the gate this advanced immediately and burned an auditor turn on a clean
    tree; now the coder's turn is still open and the run ends held, not passed."""
    st = _crew(crew_root)
    status, drv = _run_crew(st, {
        "CO": [("log", "Read the spec. Now implementing.")],
        "AU": [("verdict", "PASS")],
    })
    assert status == BLOCKED, f"a bare progress note advanced the pipeline: {status}"
    assert drv.nudges_for("AU") == [], (
        "the AUDITOR was prompted off a coder progress note — the live 2026-07-17 defect")


def test_an_anchored_done_advances_the_turn(crew_root):
    """The other half: the SAME crew, with the coder's note replaced by a real handoff, ships."""
    st = _crew(crew_root)
    status, drv = _run_crew(st, {
        "CO": [("done", "implemented and verified")],
        "AU": [("verdict", "PASS")],
    })
    assert status == DONE, status
    assert drv.nudges_for("AU"), "the auditor never got its turn after a real handoff"


def test_a_progress_note_that_mentions_done_mid_line_does_not_advance(crew_root):
    """ANTI-OVERREACH, end to end: a coder writing about the grammar it is about to use must not
    thereby end its own turn. (`is_blocker_entry` learned this when a mid-prose "BLOCKER:" froze a
    live crew — the worker token gets the same rule, proven through the real CLI + parser.)"""
    st = _crew(crew_root)
    status, drv = _run_crew(st, {
        "CO": [("log", "Suite is running; I will post DONE: once it is green.")],
        "AU": [("verdict", "PASS")],
    })
    assert status == BLOCKED, "a mid-prose DONE: mention falsely completed the worker's turn"
    assert drv.nudges_for("AU") == []


def test_the_gate_nudges_once_then_auto_resumes_when_the_handoff_lands(crew_root):
    """THE SELF-HEAL (copied from the plan gate): a worker that logs but does not hand off gets
    EXACTLY ONE reminder naming the command — and the moment the handoff appears the turn
    completes and the crew advances, with no restart and no operator."""
    st = _crew(crew_root)
    status, drv = _run_crew(st, {
        # note first; the gate's reminder is what triggers the handoff on the next action
        "CO": [("log", "still wiring it up"), ("done", "wired and verified")],
        "AU": [("verdict", "PASS")],
    })
    assert status == DONE, f"the gate did not auto-resume when the handoff landed: {status}"
    reminders = [t for t in drv.nudges_for("CO") if "done" in t and "progress note" in t]
    assert len(reminders) == 1, f"expected exactly ONE handoff reminder, got {reminders}"
    assert f'{role_command("", "coder")} done "summary"' in reminders[0], (
        f"the reminder must name the exact command: {reminders[0]}")


def test_engine_c_inherits_the_worker_gate(crew_root):
    """S7 rides EngineA's `_run_turn` unchanged (`EngineC(EngineA)`), so the gate must hold there
    too — the preset with the most worker→gate handoffs is exactly where haste costs most."""
    st = _crew(crew_root, order=("CO", "TE", "AU", "SU"), engine="C", preset="S7")
    status, drv = _run_crew(st, {
        "CO": [("log", "Now implementing.")],
        "TE": [("verdict", "PASS")], "AU": [("verdict", "PASS")], "SU": [("verdict", "PASS")],
    }, engine_cls=EngineC)
    assert status == BLOCKED, status
    assert drv.nudges_for("TE") == [], "EngineC advanced to the tester on a progress note"


def test_the_gate_roles_are_untouched_by_the_worker_gate(crew_root):
    """A GATE still completes on its `DECISION:` verdict and NOTHING else — the new worker token
    must not have become a second way to end a gate's turn. The auditor here hands off like a
    worker first: the engine must refuse it, ask for a verdict exactly as it always did, and only
    then advance on the real one."""
    st = _crew(crew_root)
    status, drv = _run_crew(st, {
        "CO": [("done", "built it")],
        "AU": [("done", "audited, looks fine"), ("verdict", "PASS")],
    })
    assert status == DONE, status
    asks = [t for t in drv.nudges_for("AU") if "Append exactly one verdict now" in t]
    assert len(asks) == 1, (
        f"the gate treated a worker-style DONE: as its verdict instead of asking: {asks}")


def test_the_planner_keeps_its_deliverable_gate_and_needs_no_done_token(crew_root):
    """THE PLANNER IS EXEMPT, deliberately: its turn is already gated on a real deliverable (the
    PLAN FILE), which is a STRONGER signal than a self-declared token. So a planner that writes
    its plan and logs a plain pointer — exactly today's behavior — still advances."""
    st = _crew(crew_root, order=("PL", "CO", "TE"), preset="S3")
    plan = manifest.crew_dir(st.crew_id) / "PLAN.md"

    class PlanDrive(ScriptDrive):
        async def nudge(self, pane_id, text):
            if self._role_of(pane_id) == "PL" and not plan.exists():
                plan.write_text("# the plan\n1. do it\n", encoding="utf-8")
            return await super().nudge(pane_id, text)

    drv = PlanDrive(st, {
        "PL": [("log", "plan ready -> PLAN.md")],          # a PLAIN log line, no DONE: token
        "CO": [("done", "implemented")],
        "TE": [("verdict", "PASS")],
    })
    eng = EngineA(st, sensor=IdleSensor(), driver=drv, clock=time.time,
                  sleep=asyncio.sleep, is_ai={c: True for c in st.order})
    assert asyncio.run(eng.run()) == DONE, "the planner's plan-file gate regressed"


# ================================================================== the train (conveyor) engine
@pytest.fixture
def env(tmp_path, monkeypatch):
    """Throwaway train store + run-dir root + fast cadence (the canonical conveyor fixture)."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    importlib.reload(ts)
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 8.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 20.0)
    # Keep the gate's grace + operator-pause cap tiny so a "never hands off" run blocks in a
    # second rather than a day.
    monkeypatch.setattr(config, "CREW_RENUDGE_VERDICT_TIMEOUT_S", 0.2)
    monkeypatch.setattr(config, "CREW_OPERATOR_WAIT_TIMEOUT_S", 1.0)
    monkeypatch.setattr(loop, "_NUDGE_EXTRA_SETTLE_S", 0.0)
    return tmp_path


def _write_card(slug):
    ts._cards_dir().mkdir(parents=True, exist_ok=True)
    ts._card_file(slug).write_text(json.dumps({
        "slug": slug, "title": slug, "status": "on_rails", "sealed": True, "track": None,
        "repo_path": "~/x", "order": 0.0, "spec": "do the thing",
        "loadout": {"SU": {"agent": "claude", "model": "opus", "effort": "high"},
                    "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
                    "AU": {"agent": "codex", "model": "auto", "effort": "auto"}},
        "created_at": "2026-07-05T00:00:00+03:00",
    }), encoding="utf-8")


def _prep(env, slug, run_id):
    """Card on the rails -> departed -> run dir + bin scripts -> all three roles joined."""
    _write_card(slug)
    transitions.depart(slug, run_id)
    runs.prepare_run(run_id, card_slug=slug, workspace=str(env / "wt"), status="departing")
    binp = runs.run_dir(run_id) / "bin"
    for role in ("CO", "AU", "SU"):
        subprocess.run([str(binp / runs.ROLE_TOKEN[role]), "join"], check=True)
    return RunContext(run_id=run_id, run_dir=str(runs.run_dir(run_id)),
                      workspace=str(env / "wt"), branch=f"train/{run_id}", base="master")


class TrainSensor:
    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")


class TrainDriver:
    def __init__(self, run_id, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []
        self._bin = runs.run_dir(run_id) / "bin"

    def pane_id(self, role):
        return f"pane:{role}"

    def pane_exists(self, role):
        return True

    def nudge(self, role, text):
        self.calls.append((role, text))
        acts = self.script.get(role) or []
        if acts:
            kind, arg, *extra = acts.pop(0)
            cli = str(self._bin / runs.ROLE_TOKEN[role])
            if kind == "verdict":
                subprocess.run([cli, "verdict", arg, extra[0] if extra else "scripted"],
                               check=True)
            elif kind == "done":
                subprocess.run([cli, "done", arg], check=True)
            elif kind == "log":
                subprocess.run([cli, "log", arg], check=True)
        return {"ok": True, "sent": True}

    def calls_for(self, role):
        return [t for r, t in self.calls if r == role]


def _train(env, slug, run_id, script):
    ctx = _prep(env, slug, run_id)
    drv = TrainDriver(run_id, script)
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=ctx, driver=drv, sensor=TrainSensor(),
                       clock=time.time, sleep=lambda *_: None)
    return eng.run(), drv


def test_train_coder_progress_note_does_not_advance_the_run(env):
    """The train's CO has the crew coder's identical haste — same gate, same proof."""
    status, drv = _train(env, "noteonly", "2026-07-19_9001", {
        "CO": [("log", "Read the card. Now implementing.")],
        "AU": [("verdict", "PASS")], "SU": [("verdict", "PASS")],
    })
    assert status == loop.BLOCKED, f"a coder progress note advanced the train: {status}"
    assert drv.calls_for("AU") == [], "the AUDITOR was prompted off a coder progress note"


def test_train_anchored_done_advances_and_ships(env):
    status, drv = _train(env, "handoff", "2026-07-19_9002", {
        "CO": [("done", "implemented and verified")],
        "AU": [("verdict", "PASS")], "SU": [("verdict", "PASS", "branch-ready")],
    })
    assert status == loop.SHIPPED, status
    assert drv.calls_for("AU"), "the auditor never got its turn after a real handoff"


def test_train_mid_prose_done_mention_does_not_advance(env):
    status, drv = _train(env, "prose", "2026-07-19_9003", {
        "CO": [("log", "Suite running; I will post DONE: once green.")],
        "AU": [("verdict", "PASS")], "SU": [("verdict", "PASS")],
    })
    assert status == loop.BLOCKED
    assert drv.calls_for("AU") == []


def test_train_gate_nudges_once_then_auto_resumes(env):
    status, drv = _train(env, "resume", "2026-07-19_9004", {
        "CO": [("log", "still wiring"), ("done", "wired and verified")],
        "AU": [("verdict", "PASS")], "SU": [("verdict", "PASS", "branch-ready")],
    })
    assert status == loop.SHIPPED, f"the train gate did not auto-resume: {status}"
    reminders = [t for t in drv.calls_for("CO") if "progress note" in t]
    assert len(reminders) == 1, f"expected exactly ONE handoff reminder, got {reminders}"
    assert f'{role_command("", "coder")} done "summary"' in reminders[0]


# =============================================================== the coder notes-file lifecycle
def test_crew_coder_notes_exists_empty_at_run_start_and_is_cleared_at_close(crew_root):
    """Per-run SCRATCH MEMORY: provisioned EMPTY by the engine, gone when the run closes. It is
    never a deliverable, so it must not survive its run and become the next reader's 'memory'."""
    st = _crew(crew_root)
    notes = manifest.crew_dir(st.crew_id) / "coder_notes.md"
    assert notes.is_file() and notes.read_text(encoding="utf-8") == "", "no EMPTY coder_notes.md at run start"

    notes.write_text("scratch from the run\n", encoding="utf-8")
    removed = manifest.clear_coder_notes(st)
    assert removed == ["coder_notes.md"], removed
    assert not notes.exists(), "coder scratch memory outlived its run"


def test_crew_multi_coder_preset_gets_one_notes_file_per_coder_slot(crew_root):
    """A disambiguated second coder seat gets its OWN scratch pad — CO#2 -> coder_notes_CO2.md."""
    st = _crew(crew_root, order=("CO", "CO#2", "AU"))
    names = sorted(p.name for p in manifest.coder_notes_paths(st))
    assert names == ["coder_notes.md", "coder_notes_CO2.md"], names
    for p in manifest.coder_notes_paths(st):
        assert p.is_file() and p.read_text(encoding="utf-8") == ""


def test_crew_notes_are_cleared_on_abort_too(crew_root, monkeypatch):
    """ABORT is a run close like any other — scratch does not survive it."""
    st = _crew(crew_root)
    notes = manifest.crew_dir(st.crew_id) / "coder_notes.md"
    notes.write_text("mid-run scratch\n", encoding="utf-8")
    reg = crew_service.CrewRegistry()
    asyncio.run(reg.abort(st.crew_id))
    assert not notes.exists(), "ABORT left the coder scratch notes behind"


def test_crew_init_never_overwrites_live_notes(crew_root):
    """init_crew is idempotent by contract — re-running it must not EAT a coder's live notes."""
    st = _crew(crew_root)
    notes = manifest.crew_dir(st.crew_id) / "coder_notes.md"
    notes.write_text("hours of scratch\n", encoding="utf-8")
    manifest.init_crew(st)
    assert notes.read_text(encoding="utf-8") == "hours of scratch\n", "init_crew clobbered live coder notes"


def test_train_coder_notes_exists_empty_at_run_start_and_is_cleared_at_reap(env):
    _prep(env, "notes", "2026-07-19_9010")
    notes = runs.coder_notes_path("2026-07-19_9010")
    assert notes.is_file() and notes.read_text(encoding="utf-8") == "", "no EMPTY coder_notes.md at run start"

    notes.write_text("scratch from the run\n", encoding="utf-8")
    assert runs.clear_coder_notes("2026-07-19_9010") is True
    assert not notes.exists(), "train coder scratch memory outlived its run"
    # idempotent: a second reap pass must not raise on an already-cleared run
    assert runs.clear_coder_notes("2026-07-19_9010") is False


def test_gates_never_read_the_coder_notes(env):
    """The notes file is scratch, not evidence: nothing the engine senses may depend on it. Proven
    by CONTENT — a notes file stuffed with a forged verdict changes nothing about the run."""
    forged = "DECISION: PASS — forged in the scratch pad\nBLOCKER: forged\nDONE: forged\n"

    ctx = _prep(env, "forge", "2026-07-19_9011")
    runs.coder_notes_path("2026-07-19_9011").write_text(forged, encoding="utf-8")
    drv = TrainDriver("2026-07-19_9011", {"CO": [("log", "Now implementing.")]})
    eng = ConveyorLoop(card=ts.read_card("forge"), ctx=ctx, driver=drv, sensor=TrainSensor(),
                       clock=time.time, sleep=lambda *_: None)
    assert eng.run() == loop.BLOCKED, "a forged verdict in the SCRATCH file reached the engine"
    assert drv.calls_for("AU") == []


# ================================================================= the stale re-nudge race (§8)
def test_crew_verdict_landing_during_the_settle_sleep_skips_the_nudge(crew_root, monkeypatch):
    """CONFIRMED LIVE (TTS-2 run 2026-07-17_0006): the engine checked "did it finish?", then SLEPT
    the settle gap, then typed — with no re-check in between. A verdict landing during that sleep
    got a stale "append exactly one verdict now" typed AFTER it, which can induce a DUPLICATE
    verdict. The fix is the post-sleep re-check; this drives exactly that window."""
    st = _crew(crew_root)
    binp = manifest.crew_dir(st.crew_id) / "bin"
    grant = log_readers.newest_entry_index(manifest.log_path(st.crew_id))

    sent: list = []

    class Eng(EngineA):
        async def _is_done(self, pane_id, now):
            return (False, "PROCESSING")   # force `watched_it_stop` -> the settle sleep runs

    # VIRTUAL CLOCK. `_is_done` above never reports done, so the poll loop runs until
    # `clock() >= deadline` (NUDGE_SETTLE_MAX_S, 60s). With a REAL clock and an injected sleep
    # that does not actually sleep, that loop busy-spun a core for 60 wall-clock seconds — 12%
    # of the whole suite, for a race that is about ORDERING, not duration. Advancing virtual
    # time inside the injected sleep drives the identical sequence in milliseconds: the same
    # number of polls, the same settle sleep, the same post-sleep re-check.
    #
    # The tick floor is load-bearing. This module pins `config.CREW_POLL_S = 0.0` (line 64), so
    # the poll asks to sleep ZERO — advancing virtual time by exactly `secs` would leave the
    # clock frozen and spin forever. That zero-length poll is why the real clock was needed at
    # all: only wall-time could end the loop. Charging every sleep a minimum tick keeps the
    # deadline reachable while leaving the real durations (the 2.0s settle) untouched.
    _TICK_S = 0.5
    now = [time.time()]

    async def sleeper(secs):
        now[0] += max(secs, _TICK_S)
        # THE RACE: the auditor files its verdict DURING the settle sleep, after the pre-sleep
        # check has already passed.
        if secs == 2.0 and not sent:
            sent.append(True)
            subprocess.run([str(binp / "auditor"), "verdict", "PASS", "landed mid-sleep"],
                           check=True)

    drv = ScriptDrive(st, {})
    eng = Eng(st, sensor=IdleSensor(), driver=drv, clock=lambda: now[0], sleep=sleeper,
              is_ai={c: True for c in st.order})
    r = asyncio.run(eng._nudge_when_settled(st.members["AU"].pane_id, "append a verdict",
                                            grant=grant, tok="auditor", is_gate=True))
    assert sent, "the scenario never fired the verdict during the settle sleep"
    assert r.get("skipped") is True, "a stale nudge was typed after the verdict already landed"
    assert drv.nudges == [], f"the engine typed into the pane anyway: {drv.nudges}"


def test_train_verdict_landing_during_the_settle_sleep_skips_the_nudge(env, monkeypatch):
    """The same race, the same fix, in the train's own `_nudge_when_settled` (10s settle gap)."""
    monkeypatch.setattr(loop, "_NUDGE_EXTRA_SETTLE_S", 10.0)
    ctx = _prep(env, "race", "2026-07-19_9020")
    binp = runs.run_dir("2026-07-19_9020") / "bin"
    grant = log_readers.newest_entry_index(runs.log_path("2026-07-19_9020"))

    sent: list = []

    def sleeper(secs):
        if secs == 10.0 and not sent:
            sent.append(True)
            subprocess.run([str(binp / "auditor"), "verdict", "PASS", "landed mid-sleep"],
                           check=True)

    class NeverSettles:
        def is_done_with_turn(self, pane_id, now, *, settle_s=None):
            return (True, "IDLE")

    drv = TrainDriver("2026-07-19_9020", {})
    eng = ConveyorLoop(card=ts.read_card("race"), ctx=ctx, driver=drv, sensor=NeverSettles(),
                       clock=time.time, sleep=sleeper)
    r = eng._nudge_when_settled("AU", "pane:AU", "append a verdict",
                                grant=grant, tok="auditor", is_gate=True)
    assert sent, "the scenario never fired the verdict during the settle sleep"
    assert r.get("skipped") is True, "a stale nudge was typed after the verdict already landed"
    assert drv.calls == [], f"the engine typed into the pane anyway: {drv.calls}"


# ============================================================ CLI-status liveness signal (§9)
_BUSY_SCREENS = {
    "claude":      ("✻ Reticulating… (2m 14s · ↓ 8.1k tokens · esc to interrupt)",
                    "✻ Reticulating… (2m 17s · ↓ 8.4k tokens · esc to interrupt)"),
    "codex":       ("• Working (23s • esc to interrupt)", "• Working (26s • esc to interrupt)"),
    "grok":        ("Thinking… 12.4s", "Thinking… 15.1s"),
    "opencode":    ("⠋ Thinking", "⠙ Thinking"),
    "antigravity": ("⠹ Generating", "⠸ Working"),
}
#: Real reply PROSE using the very same words — the anti-overreach fixtures the repo rule demands.
_PROSE_SCREENS = {
    "claude":      "I spent 2m 14s thinking about the tokens in that file, then moved on.",
    "codex":       "Working on the parser now; I ran it for 23s and it passed.",
    "grok":        "Thinking about it, 12.4s of runtime is too slow for this path.",
    "opencode":    "Thinking out loud: the Thinking status line is what we parse here.",
    "antigravity": "Generating the report took a while, and Working on it now is my plan.",
}


@pytest.mark.parametrize("kind", sorted(_BUSY_SCREENS))
def test_each_cli_busy_status_line_is_detected(kind, monkeypatch):
    monkeypatch.setattr(holo_terminal, "_status_busy_for",
                        lambda t: holo_terminal._STATUS_BUSY_PATTERNS[kind])
    a, b = _BUSY_SCREENS[kind]
    ta = holo_terminal.status_busy_token("%p", text=a)
    tb = holo_terminal.status_busy_token("%p", text=b)
    assert ta is not None and tb is not None, f"{kind}: busy status line not detected"
    if holo_terminal.status_busy_is_presence(ta):
        assert ta == tb, f"{kind}: a PRESENCE CLI must yield a stable token"
    else:
        assert ta != tb, f"{kind}: a MOVEMENT CLI's token must change as its counter climbs"


@pytest.mark.parametrize("kind", sorted(_PROSE_SCREENS))
def test_ordinary_reply_prose_is_never_read_as_a_busy_status_line(kind, monkeypatch):
    """ANTI-OVERREACH (the repo's standing rule: structure, not token text). A reply that merely
    USES the words must not read as "this pane is working" — that would keep a finished turn
    alive forever."""
    monkeypatch.setattr(holo_terminal, "_status_busy_for",
                        lambda t: holo_terminal._STATUS_BUSY_PATTERNS[kind])
    assert holo_terminal.status_busy_token("%p", text=_PROSE_SCREENS[kind]) is None


def test_an_unknown_cli_has_no_status_signal_and_keeps_todays_behavior(monkeypatch):
    monkeypatch.setattr(holo_terminal, "_status_busy_for", lambda t: None)
    assert holo_terminal.status_busy_token("%p", text="• Working (23s)") is None


# ── claude: the ELAPSED TIMER is the counter, and the verb is matched by shape ────────────────────
@pytest.fixture()
def _claude_status(monkeypatch):
    monkeypatch.setattr(holo_terminal, "_status_busy_for",
                        lambda t: holo_terminal._STATUS_BUSY_PATTERNS["claude"])


#: Status lines claude really paints. The "↓ N tokens" segment is ABSENT early in a turn and its
#: arrow glyph varies — keying on it is what made a working pane report nothing (see below).
_CLAUDE_BUSY_LINES = (
    "✻ Catapulting… (19s · ↓ 1.1k tokens)",
    "Mulling… (4s · ↓ 25 tokens · thought for 2s)",
    "Mulling… (4s · thought for 2s)",             # no token counter at all
    "Pondering… (12s)",                            # bare elapsed meter
    "Noodling… (8s · ↑ 120 tokens)",               # upload arrow
    "✽ Simmering… (1h 2m 5s · ↓ 44.0k tokens)",   # hours
    "  ✻ Frolicking... (7s)",                      # ASCII ellipsis, indented
    "✻ Reticulating… (2m 14s · ↓ 8.1k tokens · esc to interrupt)",
)


@pytest.mark.parametrize("line", _CLAUDE_BUSY_LINES)
def test_claude_working_line_is_detected_with_or_without_a_token_counter(line, _claude_status):
    """A claude pane mid-turn must ALWAYS self-report, from the first second of the meter.

    The live gap: the pattern required "↓ N tokens", which claude has not yet drawn during the
    opening seconds of a turn (and renders with a different arrow when uploading). So a pane
    showing "Mulling… (4s · thought for 2s)" produced NO token, nothing latched status liveness,
    and the conveyor engine read a working pane as settled-idle and typed over it.
    """
    assert holo_terminal.status_busy_token("%p", text=line) is not None, line


def test_claude_elapsed_timer_alone_counts_as_movement(_claude_status):
    """MOVEMENT class: the growing seconds ARE the liveness. The user-visible contract is exactly
    "while the seconds show and climb the pane is working; when the meter is gone the turn is done"."""
    a = holo_terminal.status_busy_token("%p", text="✻ Catapulting… (19s)")
    b = holo_terminal.status_busy_token("%p", text="✻ Catapulting… (21s)")
    assert a is not None and b is not None and a != b
    assert not holo_terminal.status_busy_is_presence(a)   # never presence — a frozen meter is dead


def test_claude_status_line_survives_a_verb_we_have_never_seen(_claude_status):
    """STRUCTURE, NOT VERB. claude's spinner pool rotates and grows; an enumerated verb list would
    silently stop protecting turns the day it adds one."""
    for verb in ("Zorbling", "Perambulating", "Wombling", "Bamboozling"):
        assert holo_terminal.status_busy_token("%p", text=f"✻ {verb}… (6s)") is not None, verb


@pytest.mark.parametrize("prose", [
    "I spent 2m 14s thinking about the tokens in that file, then moved on.",
    "the retry took (4s) to run and then it passed",
    "the elapsed… (see docs) column is the one to read",
    "  ⎿ Tip: Hit shift+tab to cycle between manual mode, auto-accept edit mode, and plan mode",
    "> ",
])
def test_claude_prose_quoting_a_duration_is_never_a_busy_status_line(prose, _claude_status):
    """ANTI-OVERREACH for the widened pattern: the verb+ellipsis+parenthesised-meter SHAPE at line
    start is required, so a reply that merely mentions a duration keeps a finished turn finished."""
    assert holo_terminal.status_busy_token("%p", text=prose) is None


class _SilentWorkerStatusSensor:
    """An always-IDLE pane that works SILENTLY for `after_polls` polls and only then hands off.

    `moving=True` gives it a CLIMBING CLI status counter (the frozen-screen-but-working case);
    `moving=False` gives it NO status line at all (a CLI without one — today's blind engine),
    which is the control. Nothing else about the two runs differs, so any difference in outcome
    is attributable to the status signal alone."""

    def __init__(self, bin_dir, *, moving: bool, after_polls: int) -> None:
        self._bin = bin_dir
        self.moving = moving
        self.after_polls = after_polls
        self.polls = 0
        self.worked_for = 0.0
        self._fired = False
        self._t0 = None

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        if self._t0 is None:
            self._t0 = now
        self.polls += 1
        if self.polls >= self.after_polls and not self._fired:
            self._fired = True
            self.worked_for = now - self._t0
            subprocess.run([str(self._bin / "coder"), "done", "finished after long silent work"],
                           check=True)
        return (True, "IDLE")          # byte-frozen screen the whole time

    def status_busy(self, pane_id):
        if not self.moving:
            return None                # this CLI has no status line ⇒ no signal ⇒ today
        return f"moving:{self.polls}"  # a counter that climbs on every poll


def test_a_moving_status_counter_keeps_a_frozen_pane_alive(env, monkeypatch):
    """THE PAYOFF. A pane that is settled-IDLE with a byte-frozen screen — but whose CLI status
    counter is CLIMBING — must NOT count down the idle timer and must NOT get the delivery
    re-nudge. This is the API-side-thinking / detached-children case that the tail-change and
    process-tree guards are both structurally blind to.

    The turn is made to span BOTH thresholds (re-nudge and idle timeout) before the coder finally
    hands off, so the assertions are about the guard and not about a turn that ended early. Its
    mutation CONTROL is the next test."""
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 5.0)   # trips if status is ignored
    monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 3.0)          # fires if the pane reads dead
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)  # not the thing under test
    ctx = _prep(env, "alive", "2026-07-19_9030")
    drv = TrainDriver("2026-07-19_9030", {
        "CO": [],                                # the nudge files NOTHING — it works silently
        "AU": [("verdict", "PASS", "ok")], "SU": [("verdict", "PASS", "branch-ready")],
    })
    sensor = _SilentWorkerStatusSensor(runs.run_dir("2026-07-19_9030") / "bin", moving=True,
                                       after_polls=25)
    eng = ConveyorLoop(card=ts.read_card("alive"), ctx=ctx, driver=drv, sensor=sensor,
                       clock=_StepClock(step=1.0), sleep=lambda *_: None)
    status = eng.run()

    assert sensor.worked_for > loop._DELIVERY_RENUDGE_S, (
        f"CO worked only {sensor.worked_for}s — never crossed the re-nudge threshold, so this "
        f"test would prove nothing")
    assert sensor.worked_for > config.CREW_TURN_IDLE_TIMEOUT_S, (
        f"CO worked only {sensor.worked_for}s — never crossed the idle timeout")
    logtext = runs.log_path("2026-07-19_9030").read_text(encoding="utf-8")
    assert "re-delivering it once" not in logtext, (
        "the delivery re-nudge fired at a pane whose CLI was reporting work")
    assert status == loop.SHIPPED, f"a working pane was killed by the idle timeout: {status}"
    co_turns = [t for t in drv.calls_for("CO") if "Your turn" in t]
    assert len(co_turns) == 1, f"the turn prompt was re-delivered into a working pane: {co_turns}"


def test_a_static_pane_with_no_status_signal_still_times_out_exactly_as_today(env, monkeypatch):
    """THE CONTROL (mutation). The IDENTICAL scenario with the status signal ABSENT — a CLI with
    no such line, i.e. exactly today's blind engine — must still re-nudge and still time out.
    Without this, the test above would pass even if the guard did nothing, because a turn that
    never crossed a threshold asserts nothing (the audit lesson behind the tail-guard control)."""
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 5.0)
    monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 3.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    ctx = _prep(env, "dead", "2026-07-19_9031")
    drv = TrainDriver("2026-07-19_9031", {"CO": [], "AU": [], "SU": []})
    sensor = _SilentWorkerStatusSensor(runs.run_dir("2026-07-19_9031") / "bin", moving=False,
                                       after_polls=25)
    eng = ConveyorLoop(card=ts.read_card("dead"), ctx=ctx, driver=drv, sensor=sensor,
                       clock=_StepClock(step=1.0), sleep=lambda *_: None)
    status = eng.run()
    assert status == loop.BLOCKED, "a genuinely dead pane no longer times out"
    logtext = runs.log_path("2026-07-19_9031").read_text(encoding="utf-8")
    assert "re-delivering it once" in logtext, (
        "the delivery net was weakened — a truly silent pane must still be re-delivered once")


class _StepClock:
    """Monotonic fake clock: every read advances by `step` seconds, so a poll loop crosses real
    thresholds without any sleeping."""
    def __init__(self, step=1.0, start=1_000_000.0):
        self.t = start
        self.step = step

    def __call__(self):
        self.t += self.step
        return self.t


# ============================== the reminder must never interrupt a coder that is still working
# Live 2026-09-22 (train run 2026-09-22_0004): the CO logged a real mid-work progress note —
# "dry-run inserted=917503, backfill of both keys is running" — and the engine typed "That was a
# progress note, not a handoff" straight into the pane while it worked. The gate was right to
# hold the run; the REMINDER was wrong, because the engine could see the CO was alive. The
# briefing offers `bin/coder log` as a first-class mid-work move, so using it must not be
# punished. These two runs are IDENTICAL except for the CLI-status signal, so any difference is
# attributable to the guard alone.
class _NoteThenKeepWorkingSensor:
    """A coder that files a PROGRESS NOTE, keeps working for `work_polls`, and only then hands off.

    `moving=True` -> a CLIMBING CLI status counter (a CO that is visibly working).
    `moving=False` -> NO status line at all (a CLI without one: the blind control)."""

    def __init__(self, bin_dir, *, moving: bool, note_at: int = 2, work_polls: int = 30) -> None:
        self._bin = bin_dir
        self.moving = moving
        self.note_at = note_at
        self.work_polls = work_polls
        self.polls = 0
        self.noted = False
        self.handed_off = False

    def _co(self, *args):
        subprocess.run([str(self._bin / "coder"), *args], check=True)

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")            # settled-idle the whole time: only the signal differs

    def status_busy(self, pane_id):
        """Both the signal AND the script clock.

        Counting polls here rather than in `is_done_with_turn` is deliberate: the sensor's
        idle seam is also read from the pre-turn settle path, so scripting off it can land the
        note BEFORE the poll loop has taken its first status reading — and a MOVEMENT-class
        token needs two readings to count, so the guard would be blind through no fault of its
        own. This seam is read once per poll of the loop under test, and `note_at >= 2`
        guarantees a baseline reading precedes the note."""
        if pane_id != "pane:CO":
            return None
        self.polls += 1
        if self.polls == self.note_at and not self.noted:
            self.noted = True
            self._co("log", "Dry-run set/1d: inserted=917503. Backfill of both keys running.")
        elif self.polls >= self.note_at + self.work_polls and not self.handed_off:
            self.handed_off = True
            self._co("done", "backfill landed and verified")
        if not self.moving:
            return None                  # a CLI with no status line: the blind control
        return f"moving:{self.polls}"    # MOVEMENT-class token: counts only because it CHANGES


def _note_run(env, slug, run_id, *, moving, monkeypatch):
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 100_000.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    monkeypatch.setattr(config, "CREW_OPERATOR_WAIT_TIMEOUT_S", 100_000.0)
    monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 100_000.0)
    ctx = _prep(env, slug, run_id)
    drv = TrainDriver(run_id, {
        "CO": [],                        # the nudge files NOTHING — the sensor drives the CO
        "AU": [("verdict", "PASS", "ok")], "SU": [("verdict", "PASS", "branch-ready")],
    })
    sensor = _NoteThenKeepWorkingSensor(runs.run_dir(run_id) / "bin", moving=moving)
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=ctx, driver=drv, sensor=sensor,
                       clock=_StepClock(step=1.0), sleep=lambda *_: None)
    return eng.run(), drv, sensor


def test_a_working_coder_is_never_nudged_for_its_progress_note(env, monkeypatch):
    """THE FIX. The CO logs a note and keeps working with a climbing status counter — it must get
    NO handoff reminder for the whole time it works, and the run must still ship on the real
    `DONE:`. The gate is untouched: the AUDITOR is prompted only after the handoff, never off
    the note."""
    status, drv, sensor = _note_run(env, "working", "2026-09-22_9040",
                                    moving=True, monkeypatch=monkeypatch)
    assert sensor.noted and sensor.handed_off, "the scenario never ran its own script"
    reminders = [t for t in drv.calls_for("CO") if "progress note" in t]
    assert reminders == [], (
        f"a CO whose CLI was reporting work got interrupted over its progress note: {reminders}")
    assert status == loop.SHIPPED, f"the run did not ship on the real handoff: {status}"
    au_turns = drv.calls_for("AU")
    assert au_turns, "the auditor never got its turn after the handoff"


def test_a_silent_coder_still_gets_exactly_one_handoff_reminder(env, monkeypatch):
    """THE CONTROL (mutation). The SAME run with the status signal ABSENT — a pane that is
    settled-idle and provably quiet after its note is a coder that has STOPPED without handing
    off, and it must still get its single reminder. Without this, the test above would pass even
    if the guard simply deleted the nudge."""
    status, drv, sensor = _note_run(env, "silent", "2026-09-22_9041",
                                    moving=False, monkeypatch=monkeypatch)
    assert sensor.noted and sensor.handed_off
    reminders = [t for t in drv.calls_for("CO") if "progress note" in t]
    assert len(reminders) == 1, f"expected exactly ONE handoff reminder, got {reminders}"
    assert f'{role_command("", "coder")} done "summary"' in reminders[0]
    assert status == loop.SHIPPED, f"the self-heal no longer resumes on the handoff: {status}"


# ------------------------------------------------------------------ the crew engine's same pair
class _CrewNoteThenKeepWorkingSensor:
    """EngineA's twin of the sensor above (its seams are sync, driven off `pane_id`)."""

    def __init__(self, bin_dir, co_pane, *, moving: bool, note_at: int = 2,
                 work_polls: int = 30) -> None:
        self._bin = bin_dir
        self.co_pane = co_pane
        self.moving = moving
        self.note_at = note_at
        self.work_polls = work_polls
        self.polls = 0
        self.noted = False
        self.handed_off = False

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")

    def status_busy(self, pane_id):
        """Signal AND script clock — see the train sensor above for why it lives here."""
        if pane_id != self.co_pane:
            return None
        self.polls += 1
        if self.polls == self.note_at and not self.noted:
            self.noted = True
            subprocess.run([str(self._bin / "coder"), "log", "still wiring it up"], check=True)
        elif self.polls >= self.note_at + self.work_polls and not self.handed_off:
            self.handed_off = True
            subprocess.run([str(self._bin / "coder"), "done", "wired and verified"], check=True)
        if not self.moving:
            return None
        return f"moving:{self.polls}"


@pytest.mark.parametrize("moving,expected", [(True, 0), (False, 1)])
def test_crew_worker_gate_holds_its_reminder_while_the_coder_works(crew_root, monkeypatch,
                                                                   moving, expected):
    """The crew engine carries the identical guard — a coder whose CLI reports work in flight is
    producing the very thing the handoff will describe. Parametrized fix + mutation control."""
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 100_000.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    monkeypatch.setattr(config, "CREW_OPERATOR_WAIT_TIMEOUT_S", 100_000.0)
    st = _crew(crew_root, crew_id=f"2026-09-22_904{2 if moving else 3}")
    drv = ScriptDrive(st, {"CO": [], "AU": [("verdict", "PASS")]})
    sensor = _CrewNoteThenKeepWorkingSensor(manifest.crew_dir(st.crew_id) / "bin",
                                            st.members["CO"].pane_id, moving=moving)
    eng = EngineA(st, sensor=sensor, driver=drv, clock=_StepClock(step=1.0),
                  sleep=asyncio.sleep, is_ai={c: True for c in st.order})
    status = asyncio.run(eng.run())
    assert sensor.noted and sensor.handed_off, "the scenario never ran its own script"
    reminders = [t for t in drv.nudges_for("CO") if "progress note" in t]
    assert len(reminders) == expected, (
        f"moving={moving}: expected {expected} handoff reminder(s), got {reminders}")
    assert status == DONE, status


# ================================ the verdict ask must never interrupt a gate that is still working
# Live 2026-10-02 (train run 2026-10-02_0002): the codex auditor logged its findings mid-review
# and the engine typed "Append exactly one verdict now" into the pane the same poll — every round,
# ~30s before the verdict the auditor then hurried out, the last with its own full-suite check
# still at 46%. The gate's twin of the coder pair above: a logged note still completes nothing,
# but a gate the engine can SEE working is not asked. Identical runs except for the CLI-status
# signal, so any difference is attributable to the guard alone.
class _GateNoteThenKeepReviewingSensor:
    """A gate that logs a FINDINGS NOTE, keeps reviewing for `work_polls`, then files its verdict.

    Serves both engines (their sensor seams are the same sync pair). `moving` as above: a climbing
    CLI status counter vs. no status line at all (the blind control)."""

    def __init__(self, cli, pane, *, moving: bool, note_at: int = 2, work_polls: int = 30) -> None:
        self._cli = str(cli)
        self.pane = pane
        self.moving = moving
        self.note_at = note_at
        self.work_polls = work_polls
        self.polls = 0
        self.noted = False
        self.ruled = False

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")

    def status_busy(self, pane_id):
        """Signal AND script clock — see `_NoteThenKeepWorkingSensor` for why it lives here."""
        if pane_id != self.pane:
            return None
        self.polls += 1
        if self.polls == self.note_at and not self.noted:
            self.noted = True
            subprocess.run([self._cli, "log", "P1 repro: lane lock leaves the card movable."],
                           check=True)
        elif self.polls >= self.note_at + self.work_polls and not self.ruled:
            self.ruled = True
            subprocess.run([self._cli, "verdict", "PASS", "all repros and the full suite pass"],
                           check=True)
        if not self.moving:
            return None
        return f"moving:{self.polls}"


#: (moving, CREW_VERDICT_ASK_QUIET_S, expected asks) — the liveness fix, its mutation control
#: (a silent gate past the quiet window IS asked), and the quiet window itself (a silent gate
#: still INSIDE it is not: the briefing already demands a verdict, the ask is only a backstop).
_VERDICT_ASK_CASES = [(True, 0.0, 0), (False, 0.0, 1), (False, 100_000.0, 0)]


@pytest.mark.parametrize("moving,quiet_s,expected", _VERDICT_ASK_CASES)
def test_train_gate_holds_its_verdict_ask_while_the_auditor_reviews(env, monkeypatch,
                                                                    moving, quiet_s, expected):
    """THE FIX + its mutation control + the quiet window. An auditor whose CLI reports work in
    flight gets NO verdict ask for the whole time it reviews; the same auditor gone quiet after
    its note gets exactly ONE, but only once it has been quiet for CREW_VERDICT_ASK_QUIET_S.
    Every way the run advances only on the real verdict."""
    monkeypatch.setattr(config, "CREW_VERDICT_ASK_QUIET_S", quiet_s)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 100_000.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    monkeypatch.setattr(config, "CREW_OPERATOR_WAIT_TIMEOUT_S", 100_000.0)
    monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 100_000.0)
    slug = f"gate-{int(moving)}-{int(quiet_s)}"
    run_id = f"2026-10-02_905{_VERDICT_ASK_CASES.index((moving, quiet_s, expected))}"
    ctx = _prep(env, slug, run_id)
    drv = TrainDriver(run_id, {
        "CO": [("done", "implemented and verified")],
        "AU": [],                        # the nudge files NOTHING — the sensor drives the AU
        "SU": [("verdict", "PASS", "branch-ready")],
    })
    sensor = _GateNoteThenKeepReviewingSensor(runs.run_dir(run_id) / "bin" / "auditor", "pane:AU",
                                              moving=moving)
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=ctx, driver=drv,
                       sensor=sensor, clock=_StepClock(step=1.0), sleep=lambda *_: None)
    status = eng.run()
    assert sensor.noted and sensor.ruled, "the scenario never ran its own script"
    asks = [t for t in drv.calls_for("AU") if "Append exactly one verdict now" in t]
    assert len(asks) == expected, (
        f"moving={moving} quiet_s={quiet_s}: expected {expected} verdict ask(s), got {asks}")
    assert status == loop.SHIPPED, f"the run did not ship on the real verdict: {status}"


@pytest.mark.parametrize("moving,quiet_s,expected", _VERDICT_ASK_CASES)
def test_crew_gate_holds_its_verdict_ask_while_the_auditor_reviews(crew_root, monkeypatch,
                                                                   moving, quiet_s, expected):
    """The crew engine carries the identical guard and the identical quiet window."""
    monkeypatch.setattr(config, "CREW_VERDICT_ASK_QUIET_S", quiet_s)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 100_000.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    monkeypatch.setattr(config, "CREW_OPERATOR_WAIT_TIMEOUT_S", 100_000.0)
    st = _crew(crew_root,
               crew_id=f"2026-10-02_906{_VERDICT_ASK_CASES.index((moving, quiet_s, expected))}")
    drv = ScriptDrive(st, {"CO": [("done", "built it")], "AU": []})
    sensor = _GateNoteThenKeepReviewingSensor(manifest.crew_dir(st.crew_id) / "bin" / "auditor",
                                              st.members["AU"].pane_id, moving=moving)
    eng = EngineA(st, sensor=sensor, driver=drv, clock=_StepClock(step=1.0),
                  sleep=asyncio.sleep, is_ai={c: True for c in st.order})
    status = asyncio.run(eng.run())
    assert sensor.noted and sensor.ruled, "the scenario never ran its own script"
    asks = [t for t in drv.nudges_for("AU") if "Append exactly one verdict now" in t]
    assert len(asks) == expected, (
        f"moving={moving} quiet_s={quiet_s}: expected {expected} verdict ask(s), got {asks}")
    assert status == DONE, status
