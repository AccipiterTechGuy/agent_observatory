"""EngineR — deterministic research engine tests (R1 spec §14 step 5).

Fake drive/sensor like test_crew_p5; scripted agents act on REAL files: write research.md /
synthesis.md into the REAL minted session dir and flip REAL STATUS.txt rows. Covers: happy
path, idle-net effective-DONE, ERROR row -> BLOCKED, malformed STATUS held at last-good,
abort mid-phase, turn-timeout fail, pane-gone, R2 quorum degrade + below-quorum block."""
from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from observatory import config
from crew import manifest, research_workspace as rw
from crew.engine_r import EngineR
from crew.models import CrewState, CrewMember, role_token, DONE, BLOCKED, ABORTED


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    monkeypatch.setattr(config, "RESEARCH_MAIN_DIR", tmp_path / "Research_main")
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 60.0)
    monkeypatch.setattr(config, "CREW_RENUDGE_VERDICT_TIMEOUT_S", 0.0)  # net fires next poll
    return tmp_path


def _mk(crew_root, preset="R1", order=("RS#1", "RS#2"),
        runtimes=("claude", "codex"), skip_join=()) -> CrewState:
    cid = "2026-06-10_0001"
    researchers = {c: runtimes[i] for i, c in enumerate(order)
                   if c.split("#", 1)[0] == "RS"}
    plan = rw.prepare(cid, "Compare reconnect strategies", researchers)
    members = {c: CrewMember(role=c, pane_id=f"%{i}", name=runtimes[i],
                             runtime=runtimes[i])
               for i, c in enumerate(order)}
    st = CrewState(crew_id=cid, engine="R", preset=preset, goal="Compare reconnect strategies",
                   order=list(order), members=members, workspace=plan.path,
                   created_at="2026-06-10T12:00:00+03:00")
    manifest.init_crew(st)
    binp = manifest.crew_dir(cid) / "bin"
    for c in order:
        if c not in skip_join:
            subprocess.run([str(binp / role_token(c)), "join"], check=True)
    return st


class FakeSensor:
    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")


def _flip(session, slot, word):
    sp = rw.status_path(session)
    lines = sp.read_text(encoding="utf-8").splitlines()
    for i, ln in enumerate(lines):
        if re.match(rf"^{re.escape(slot)}\s", ln):
            lines[i] = re.sub(r"\S+$", word, ln)
    sp.write_text("\n".join(lines) + "\n", encoding="utf-8")


class RDrive:
    """Each nudge triggers the addressed role's next scripted act against REAL files.
    acts: research|write_only|flip|error|synth|synth_corrupt|abort|noop"""

    def __init__(self, state, script, fail_nudges=None):
        self.state = state
        self.session = Path(state.workspace)
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []
        self.gone = set()
        # {code: n} — the first n nudges to that role come back ok:False with drive.brief's real
        # composer-occupied error. `-1` means "every nudge fails, forever". A refused nudge runs
        # NO scripted act: nothing was delivered, so the agent cannot have acted on it.
        self.fail_nudges = dict(fail_nudges or {})

    def pane_exists(self, pane_id):
        return pane_id not in self.gone

    def _role_of(self, pane_id):
        for c, m in self.state.members.items():
            if m.pane_id == pane_id:
                return c
        return None

    def _folder(self, code):
        return rw.folder_of(code, self.state.members[code].runtime)

    async def nudge(self, pane_id, text):
        self.calls.append((pane_id, text))
        code = self._role_of(pane_id)
        left = self.fail_nudges.get(code, 0)
        if left:
            if left > 0:
                self.fail_nudges[code] = left - 1
            return {"ok": False, "sent": False,
                    "error": "composer still holds an unsubmitted prompt — "
                             "not typing on top of it"}
        acts = self.script.get(code)
        if acts:
            self._do(code, acts.pop(0))
        return {"ok": True, "sent": True}

    async def brief(self, pane_id, text):
        return await self.nudge(pane_id, text)

    def _do(self, code, act):
        slot = rw.slot_of(code)
        if act == "research":
            (self.session / self._folder(code) / "research.md").write_text(
                "# findings\n- a\n", encoding="utf-8")
            _flip(self.session, slot, "DONE")
        elif act == "write_only":
            (self.session / self._folder(code) / "research.md").write_text(
                "# findings (unflipped)\n", encoding="utf-8")
        elif act == "flip":
            _flip(self.session, slot, "DONE")
        elif act == "error":
            _flip(self.session, slot, "ERROR")
        elif act == "synth":
            (self.session / "synthesis" / "synthesis.md").write_text(
                "# synthesis\n", encoding="utf-8")
            _flip(self.session, "S", "DONE")
        elif act == "synth_corrupt":
            (self.session / "synthesis" / "synthesis.md").write_text(
                "# synthesis\n", encoding="utf-8")
            sp = rw.status_path(self.session)
            sp.write_text(sp.read_text(encoding="utf-8") + "garbage not a row\n",
                          encoding="utf-8")
        elif act == "abort":
            st = manifest.read_crew_md(self.state.crew_id)
            st.status = ABORTED
            with manifest.with_lock(self.state.crew_id):
                manifest.write_crew_md(st)
        elif act == "noop":
            pass


def _run(state, script, sensor=None, fail_nudges=None):
    drv = RDrive(state, script, fail_nudges=fail_nudges)
    eng = EngineR(state, sensor=sensor or FakeSensor(), driver=drv,
                  clock=__import__("time").time, sleep=asyncio.sleep,
                  is_ai={c: False for c in state.order})
    return asyncio.run(eng.run()), drv


def _log_text(state):
    return manifest.log_path(state.crew_id).read_text(encoding="utf-8")


# ---- R1 ----------------------------------------------------------------------

def test_r1_happy_path(crew_root):
    st = _mk(crew_root)
    status, drv = _run(st, {"RS#1": ["research"], "RS#2": ["research", "synth"]})
    assert status == DONE
    sess = Path(st.workspace)
    assert (sess / "1_claude" / "research.md").is_file()
    assert (sess / "2_codex" / "research.md").is_file()
    assert (sess / "synthesis" / "synthesis.md").is_file()
    parsed = rw.parse_status(rw.status_path(sess).read_text(encoding="utf-8"))
    assert all(r["status"] == "DONE" for r in parsed["rows"].values())
    # phase-2 prompt went to agent ② (the LAST researcher) and listed BOTH research files
    p2 = [(p, t) for p, t in drv.calls if "Phase 2 now" in t]
    assert len(p2) == 1 and "1_claude" in p2[0][1] and "2_codex" in p2[0][1]
    assert p2[0][0] == st.members["RS#2"].pane_id


def test_r1_idle_net_effective_done(crew_root):
    st = _mk(crew_root)
    # ① writes its file but never flips: ONE nudge, then effective-DONE via the net
    status, drv = _run(st, {"RS#1": ["write_only", "noop"], "RS#2": ["research", "synth"]})
    assert status == DONE
    assert "effective-DONE via idle net" in _log_text(st)
    nudges = [t for _p, t in drv.calls if "Phase incomplete: flip" in t]
    assert len(nudges) == 1


def test_r1_error_row_blocks(crew_root):
    st = _mk(crew_root)
    status, _ = _run(st, {"RS#1": ["research"], "RS#2": ["error"]})
    assert status == BLOCKED
    assert "research slot(s) failed" in _log_text(st)


def test_r1_malformed_status_held_at_last_good(crew_root):
    st = _mk(crew_root)
    # ② synthesizes but CORRUPTS STATUS.txt instead of flipping S: the engine must hold
    # the last-good parse (audit once) and rescue slot S via the idle net.
    status, _ = _run(st, {"RS#1": ["research"],
                          "RS#2": ["research", "synth_corrupt", "noop"]})
    assert status == DONE
    log = _log_text(st)
    assert "malformed" in log and "effective-DONE" in log


def test_r1_abort_mid_phase1(crew_root):
    st = _mk(crew_root)
    status, _ = _run(st, {"RS#1": ["abort"], "RS#2": ["noop"]})
    assert status == ABORTED


def test_r1_timeout_fails_slot(crew_root, monkeypatch):
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 0.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 0.0)
    st = _mk(crew_root)
    status, _ = _run(st, {"RS#1": ["noop"], "RS#2": ["noop"]})
    assert status == BLOCKED
    assert "turn timeout" in _log_text(st)


def test_r1_pane_gone_blocks(crew_root):
    st = _mk(crew_root)
    drv = RDrive(st, {"RS#1": ["research"], "RS#2": []})
    drv.gone.add(st.members["RS#2"].pane_id)
    eng = EngineR(st, sensor=FakeSensor(), driver=drv,
                  clock=__import__("time").time, sleep=asyncio.sleep,
                  is_ai={c: False for c in st.order})
    assert asyncio.run(eng.run()) == BLOCKED


# ---- R2 ----------------------------------------------------------------------

def test_r2_quorum_degrade_skips_failed_slot(crew_root):
    st = _mk(crew_root, preset="R2", order=("RS#1", "RS#2", "RS#3", "SY"),
             runtimes=("claude", "codex", "opencode", "claude"))
    status, drv = _run(st, {
        "RS#1": ["research"], "RS#2": ["research"], "RS#3": ["error"],
        "SY": ["synth"],
    })
    assert status == DONE
    log = _log_text(st)
    assert "quorum proceed" in log and "skipping slot(s) 3" in log
    p2 = [t for _p, t in drv.calls if "Phase 2 now" in t]
    assert len(p2) == 1
    assert "1_claude" in p2[0] and "2_codex" in p2[0] and "3_opencode" not in p2[0]
    # the dedicated SY pane got the synthesis prompt (not researcher ①)
    assert p2[0] != "" and drv.calls and \
        [p for p, t in drv.calls if "Phase 2 now" in t] == [st.members["SY"].pane_id]


def test_r2_below_quorum_blocks(crew_root):
    st = _mk(crew_root, preset="R2", order=("RS#1", "RS#2", "SY"),
             runtimes=("claude", "codex", "claude"))
    status, _ = _run(st, {"RS#1": ["error"], "RS#2": ["error"], "SY": []})
    assert status == BLOCKED
    assert "research slot(s) failed" in _log_text(st)


# ---- all-aboard quorum (live finding: a wedged pane must not stall an R2 crew) -

def test_r2_aboard_quorum_drops_never_joined(crew_root, monkeypatch):
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 0.0)   # immediate timeout
    st = _mk(crew_root, preset="R2", order=("RS#1", "RS#2", "RS#3", "SY"),
             runtimes=("claude", "codex", "opencode", "claude"),
             skip_join=("RS#3",))                            # RS#3 never joins (wedged pane)
    status, drv = _run(st, {
        "RS#1": ["research"], "RS#2": ["research"], "SY": ["synth"], "RS#3": []})
    assert status == DONE
    log = _log_text(st)
    assert "all-aboard quorum" in log and "rs#3" in log
    p2 = [t for _p, t in drv.calls if "Phase 2 now" in t]
    assert len(p2) == 1 and "3_opencode" not in p2[0]        # dropped slot never listed


def test_r1_aboard_stays_strict(crew_root, monkeypatch):
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 0.0)
    st = _mk(crew_root, skip_join=("RS#2",))
    status, _ = _run(st, {"RS#1": [], "RS#2": []})
    assert status == BLOCKED
    assert "all-aboard timeout" in _log_text(st)


# ---- delivery is not completion (crew 2026-08-14_0001) ----------------------
# THE LIVE FAILURE: run 2026-08-14_0001 went BLOCKED seven seconds in because RS#2's turn-prompt
# came back ok:False (drive.brief refusing to type over a composer that still held an unsubmitted
# prompt) and `run()` failed the WHOLE crew on the spot — before `_wait_rows` had begun watching
# STATUS.txt. Both researchers then completed the work anyway; the engine never looked again.

def test_a_refused_prompt_is_retried_not_fatal(crew_root):
    """The exact live shape: RS#2's first nudge is refused. The crew must still finish."""
    st = _mk(crew_root)
    status, drv = _run(st, {"RS#1": ["research"], "RS#2": ["research", "synth"]},
                       fail_nudges={"RS#2": 1})
    assert status == DONE, "one occupied composer must not block the crew"
    assert "not delivered" in _log_text(st) and "delivered on retry" in _log_text(st)
    assert (Path(st.workspace) / "2_codex" / "research.md").is_file()


def test_a_refused_prompt_never_delays_a_HEALTHY_researcher(crew_root):
    """RS#1 is prompted BEFORE RS#2's failure is retried — everyone gets one attempt first."""
    st = _mk(crew_root)
    _, drv = _run(st, {"RS#1": ["research"], "RS#2": ["research", "synth"]},
                  fail_nudges={"RS#2": 3})
    panes = [p for p, _t in drv.calls]
    assert panes[0] == st.members["RS#1"].pane_id
    assert panes[1] == st.members["RS#2"].pane_id, "the first pass prompts every researcher once"


def test_a_slot_going_terminal_alone_ends_its_retry(crew_root):
    """An agent that got going without our prompt (operator nudge, self-read briefing) needs none:
    the retry stops on the ROW, which is this engine's only completion signal."""
    st = _mk(crew_root)
    sess = Path(st.workspace)

    class SelfStarting(RDrive):
        async def nudge(self, pane_id, text):
            # RS#1 never accepts a prompt, but does the work on its own after the first refusal.
            if self._role_of(pane_id) == "RS#1":
                self.calls.append((pane_id, text))
                (sess / "1_claude" / "research.md").write_text("# self-started\n", encoding="utf-8")
                _flip(sess, "1", "DONE")
                return {"ok": False, "sent": False, "error": "composer still holds an "
                        "unsubmitted prompt — not typing on top of it"}
            return await super().nudge(pane_id, text)

    drv = SelfStarting(st, {"RS#2": ["research", "synth"]})
    eng = EngineR(st, sensor=FakeSensor(), driver=drv, clock=__import__("time").time,
                  sleep=asyncio.sleep, is_ai={c: False for c in st.order})
    assert asyncio.run(eng.run()) == DONE
    assert "needs none" in _log_text(st)
    rs1 = [p for p, _t in drv.calls if p == st.members["RS#1"].pane_id]
    assert len(rs1) == 1, "the row ended the retry — we never typed at it twice"


def test_an_undeliverable_prompt_hands_off_to_the_row_wait(crew_root, monkeypatch):
    """`_deliver` must not grow a SECOND verdict ladder. When the retry window closes it hands the
    slot to `_wait_rows`, which already owns nudge / idle-net / effective-DONE / timeout — and the
    crew still ends up BLOCKED, through the one path that decides what an undelivered turn means."""
    monkeypatch.setattr(config, "CREW_DELIVERY_RETRY_S", 0.0)   # first pass is already past it
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 0.0)
    st = _mk(crew_root)
    status, drv = _run(st, {"RS#1": ["research", "synth"], "RS#2": ["research"]},
                       fail_nudges={"RS#2": -1})
    assert status == BLOCKED
    log = _log_text(st)
    assert "handing off to the row-wait" in log
    assert "could not prompt" not in log, "_deliver must not render its own verdict"
    assert "slot 2 turn timeout" in log, "the row-wait is what finally failed the slot"
    assert len([p for p, _t in drv.calls if p == st.members["RS#2"].pane_id]) >= 2, \
        "at least one RETRY happened before the hand-off"


def test_the_retry_never_types_into_a_WORKING_pane(crew_root, monkeypatch):
    """A retry may only ever land on an IDLE pane. Typing at a working researcher is how a late
    duplicate prompt stacks on top of a turn already in flight."""
    monkeypatch.setattr(config, "CREW_DELIVERY_RETRY_S", 0.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 0.0)
    st = _mk(crew_root)
    busy = st.members["RS#2"].pane_id

    class BusyRS2:
        def is_done_with_turn(self, pane_id, now, *, settle_s=None):
            return (False, "PROCESSING") if pane_id == busy else (True, "IDLE")

    status, drv = _run(st, {"RS#1": ["research", "synth"], "RS#2": ["research"]},
                       sensor=BusyRS2(), fail_nudges={"RS#2": -1})
    assert status == BLOCKED
    # exactly ONE call to the busy pane: the first-pass attempt. Every retry was skipped, and
    # `_wait_rows` never nudges a pane that is not done either.
    assert len([p for p, _t in drv.calls if p == busy]) == 1
    assert "handing off to the row-wait" in _log_text(st)


def test_a_busy_runtime_is_retried_only_after_it_becomes_idle(crew_root):
    """A refused prompt is not retyped while the pane is busy, then lands once it reads idle."""
    st = _mk(crew_root)
    busy = st.members["RS#2"].pane_id

    class BusyThenIdle:
        def __init__(self):
            self.busy_seen = False

        def is_done_with_turn(self, pane_id, now, *, settle_s=None):
            if pane_id == busy and not self.busy_seen:
                self.busy_seen = True
                return (False, "PROCESSING")
            return (True, "IDLE")

    status, drv = _run(
        st, {"RS#1": ["research"], "RS#2": ["research", "synth"]},
        sensor=BusyThenIdle(), fail_nudges={"RS#2": 1})
    assert status == DONE
    assert len([p for p, _t in drv.calls if p == busy and "Phase 1:" in _t]) == 2, \
        "one refused delivery plus one retry after the pane became idle"
    assert "delivered on retry" in _log_text(st)


# ---- a finished slot outlives its pane (autoclose) --------------------------

def test_a_finished_researcher_with_a_CLOSED_pane_still_completes(crew_root):
    """Resume after autoclose: slot 1 is DONE and its pane is gone. The row is checked FIRST, so
    the crew reaches synthesis (agent ②) instead of blocking on a pane nobody needs."""
    st = _mk(crew_root)
    sess = Path(st.workspace)
    (sess / "1_claude" / "research.md").write_text("# done earlier\n", encoding="utf-8")
    _flip(sess, "1", "DONE")
    drv = RDrive(st, {"RS#2": ["research", "synth"]})
    drv.gone.add(st.members["RS#1"].pane_id)          # autoclosed after it finished
    eng = EngineR(st, sensor=FakeSensor(), driver=drv, clock=__import__("time").time,
                  sleep=asyncio.sleep, is_ai={c: False for c in st.order})
    assert asyncio.run(eng.run()) == DONE
    assert not [p for p, _t in drv.calls if p == st.members["RS#1"].pane_id]


def test_a_fully_finished_crew_with_EVERY_pane_closed_reaches_done(crew_root):
    """The end state of any autoclosed research crew: every row flipped, every pane gone. Resume
    must reach DONE — this is the case that blocked when `pane_exists` was checked first."""
    st = _mk(crew_root)
    sess = Path(st.workspace)
    for slot, folder in (("1", "1_claude"), ("2", "2_codex")):
        (sess / folder / "research.md").write_text("# done earlier\n", encoding="utf-8")
        _flip(sess, slot, "DONE")
    (sess / "synthesis" / "synthesis.md").write_text("# merged earlier\n", encoding="utf-8")
    _flip(sess, "S", "DONE")
    drv = RDrive(st, {})
    drv.gone.update(m.pane_id for m in st.members.values())
    eng = EngineR(st, sensor=FakeSensor(), driver=drv, clock=__import__("time").time,
                  sleep=asyncio.sleep, is_ai={c: False for c in st.order})
    assert asyncio.run(eng.run()) == DONE
    assert drv.calls == []


# ---- restart-safety: an already-terminal row is never re-prompted ------------

def test_a_restart_does_not_re_prompt_finished_researchers(crew_root):
    """Both research rows already DONE (a crew resumed after the engine died): phase 1 types at
    nobody and the run goes straight to synthesis."""
    st = _mk(crew_root)
    sess = Path(st.workspace)
    for slot, folder in (("1", "1_claude"), ("2", "2_codex")):
        (sess / folder / "research.md").write_text("# done earlier\n", encoding="utf-8")
        _flip(sess, slot, "DONE")
    status, drv = _run(st, {"RS#1": ["research"], "RS#2": ["synth"]})
    assert status == DONE
    assert "already DONE — not re-prompting" in _log_text(st)
    assert not [t for _p, t in drv.calls if "Phase 1:" in t], "no phase-1 prompt was sent"
    assert len([t for _p, t in drv.calls if "Phase 2 now" in t]) == 1


def test_a_restart_with_everything_done_prompts_nobody(crew_root):
    """Every row flipped, both artifacts present — the engine closes the crew silently."""
    st = _mk(crew_root)
    sess = Path(st.workspace)
    for slot, folder in (("1", "1_claude"), ("2", "2_codex")):
        (sess / folder / "research.md").write_text("# done earlier\n", encoding="utf-8")
        _flip(sess, slot, "DONE")
    (sess / "synthesis" / "synthesis.md").write_text("# merged earlier\n", encoding="utf-8")
    _flip(sess, "S", "DONE")
    status, drv = _run(st, {"RS#1": [], "RS#2": []})
    assert status == DONE
    assert drv.calls == [], "a finished crew must not type at any pane on resume"
    assert "slot S already DONE — not prompting" in _log_text(st)


def test_a_malformed_status_still_prompts(crew_root):
    """`_rows()` degrades to 'I know nothing', and the safe direction is to prompt: a redundant
    prompt costs one turn, a skipped one strands the phase."""
    st = _mk(crew_root)
    sp = rw.status_path(Path(st.workspace))
    sp.write_text(sp.read_text(encoding="utf-8") + "garbage not a row\n", encoding="utf-8")
    status, drv = _run(st, {"RS#1": ["research", "synth"], "RS#2": ["research"]})
    assert status == DONE
    assert len([t for _p, t in drv.calls if "Phase 1:" in t]) == 2


# ---- runtime allow-list guards (hermes join: 2026-06-14) --------------------
# R-presets need cross-family diversity, so adding a new autonomous runtime
# requires BOTH presence in RESEARCH_RUNTIMES (so the validator accepts it)
# AND a working CREW_RUNTIMES argv (so spawn_crew_agent can actually exec it).
# Catches accidental removal AND a broken launcher path in one shot.

def test_hermes_is_a_first_class_research_runtime(cli_installed):
    assert "hermes" in config.RESEARCH_RUNTIMES
    # policy + crew argv must agree with the allow-list (single source of truth)
    assert config.CREW_RUNTIME_POLICY["hermes"]["sandbox"] is False
    assert config.CREW_RUNTIME_POLICY["hermes"]["cwd"] == "worktree"
    # The launcher must RESOLVE (it is now declared by command, not by a ~/.local/bin path — the
    # resolver finds it on any OS and still hands the spawn an absolute path).
    argv = config.crew_runtime_argv("hermes")
    # and the --yolo / --accept-hooks flags must stay in argv — these are what
    # make a crew hermes autonomous (the interactive AGENT_ARGV['hermes'] intentionally omits them)
    assert "--yolo" in argv and "--accept-hooks" in argv
    if not cli_installed("hermes"):
        pytest.skip("hermes is not installed on this machine — the resolution half needs it")
    assert argv and Path(argv[0]).exists(), f"hermes launcher missing: {argv}"


def test_qwen_is_a_first_class_research_runtime(cli_installed):
    assert "qwen" in config.RESEARCH_RUNTIMES
    assert config.CREW_RUNTIME_POLICY["qwen"] == {
        "sandbox": False, "cwd": "worktree", "briefing": "standard",
    }
    argv = config.CREW_RUNTIMES["qwen"]
    assert argv == ["qwen", "--yolo"]
    if not cli_installed(argv[0]):
        pytest.skip("qwen is not installed on this machine — the resolution half needs it")
    assert shutil.which(config.crew_runtime_argv("qwen")[0]), "qwen is installed but unresolved"


def test_antigravity_is_a_first_class_research_runtime(cli_installed):
    assert "antigravity" in config.RESEARCH_RUNTIMES
    assert config.CREW_RUNTIME_POLICY["antigravity"] == {
        "sandbox": False, "cwd": "worktree", "briefing": "standard",
    }
    argv = config.CREW_RUNTIMES["antigravity"]
    assert argv == ["agy", "--dangerously-skip-permissions"]
    if not cli_installed(argv[0]):
        pytest.skip("Antigravity (agy) is not installed on this machine — the resolution half "
                    "needs it")
    assert shutil.which(config.crew_runtime_argv("antigravity")[0]), \
        "agy is installed but unresolved"
