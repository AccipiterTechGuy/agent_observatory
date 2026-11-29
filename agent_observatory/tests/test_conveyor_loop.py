"""conveyor_engine T2c — the LOOP + briefings + the ``python -m conveyor_engine`` CLI.

Everything here is DETERMINISTIC and OFFLINE — no real panes, no ptyd, no LLMs. The loop is
driven by engine_a's proven injectable pattern: a ``FakeSensor`` (always settled-idle), a
``ScriptDriver`` whose ``nudge`` makes the addressed role post its scripted line via the REAL
generated ``bin/<role>`` CLI (so ``normalize`` parses the log for real), and a tmp store +
tmp run dir. The card walks through the real ``transitions`` over a throwaway
``OBSERVATORY_TRAIN_DIR`` store.
"""
from __future__ import annotations

import contextlib
import importlib
import json
import os
import subprocess
import sys
import time

import psutil
import pytest

from common.role_cli import TEXT_FILE_FLAG, role_command

import train_store as ts
from observatory import config
from conveyor_engine import briefings, loop, panes, runs, sensing, transitions
from conveyor_engine.loop import ConveyorLoop, RunContext, extract_merge_hash


#: Text longer than this goes to a role command through ``--text-file`` (well under cmd.exe's
#: 8,191-character line, with room for the launcher's own python + script + flag words).
_LONG_TEXT = 2000


# ------------------------------------------------------------------------- fixtures
@pytest.fixture
def env(tmp_path, monkeypatch):
    """Throwaway train store + tmp run-dir root + fast loop cadence (no wall-time waits)."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    importlib.reload(ts)                       # re-read env (harmless; mirrors the picker suite)
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 120.0)
    return tmp_path


def _write_card(store, slug, *, status="on_rails", track=None, sealed=True,
                repo_path="~/x", order=0.0, title=None, spec="do the thing"):
    store._cards_dir().mkdir(parents=True, exist_ok=True)
    card = {
        "slug": slug, "title": title or slug, "status": status, "sealed": sealed,
        "track": track, "repo_path": repo_path, "order": order, "spec": spec,
        "loadout": {
            "SU": {"agent": "claude", "model": "opus", "effort": "high"},
            "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
            "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
        },
        "created_at": "2026-07-05T00:00:00+03:00",
    }
    store._card_file(slug).write_text(json.dumps(card), encoding="utf-8")
    return store.read_card(slug)


class FakeSensor:
    """Always reports the pane settled to IDLE (the scripted agent acts synchronously)."""
    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")


class ScriptDriver:
    """Fake driver whose nudge makes the addressed role post its scripted log line via the real
    ``bin/<role>`` CLI. ``script[role]`` is a list of ``(kind, arg)`` or ``(kind, decision, reason)``
    where kind ∈ {verdict, log, blocker, adjudicate} (adjudicate: ``("adjudicate", "REAL"|
    "OVERRULED", text)`` → the supervisor-only ``blocker-real``/``blocker-overruled`` CLI)."""
    _n = 0                                   # --text-file files written so far

    def __init__(self, run_id, script):
        self.run_id = run_id
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []
        self._bin = runs.run_dir(run_id) / "bin"

    def pane_id(self, role):
        return f"pane:{role}"

    def pane_exists(self, role):
        return True

    def nudge(self, role, text):
        self.calls.append((role, text))
        self._respond(role)
        return {"ok": True, "sent": True}

    def _text(self, text):
        """The argv words for one text argument. Long text goes through ``--text-file``, as the
        briefing tells a real agent to: on Windows the role command is a ``.cmd`` launcher and
        cmd.exe cuts a command line at 8,191 characters (the file form runs on every OS)."""
        if len(text) <= _LONG_TEXT:
            return [text]
        self._n += 1
        path = self._bin.parent / f"scripted_text_{self._n}.txt"
        path.write_bytes(text.encode("utf-8"))
        return [TEXT_FILE_FLAG, str(path)]

    def _respond(self, role):
        actions = self.script.get(role)
        if not actions:
            return
        step = actions.pop(0)
        tok = runs.ROLE_TOKEN[role]
        cli = str(self._bin / tok)
        kind = step[0]
        if kind == "verdict":
            decision = step[1]
            reason = step[2] if len(step) > 2 else "scripted"
            subprocess.run([cli, "verdict", decision, *self._text(reason)], check=True)
        elif kind == "blocker":
            subprocess.run([cli, "blocker", *self._text(step[1])], check=True)
        elif kind == "adjudicate":
            sub = "blocker-real" if step[1] == "REAL" else "blocker-overruled"
            subprocess.run([cli, sub, *self._text(step[2])], check=True)
        elif kind == "done":
            # THE WORKER HANDOFF. A non-gate role ends its turn with `done`, which emits an
            # anchored `DONE:` line — the only thing that advances the pipeline past it. `log`
            # below still exists and is still exercised, but it is now a PROGRESS NOTE that
            # completes nothing (see test_worker_progress_note_does_not_advance_the_turn).
            subprocess.run([cli, "done", *self._text(step[1])], check=True)
        else:
            subprocess.run([cli, "log", *self._text(step[1])], check=True)


class FakeClock:
    """A monotonic clock that advances ``step`` per call — for the timeout test."""
    def __init__(self, step=1.0):
        self.t = 0.0
        self.step = step

    def __call__(self):
        self.t += self.step
        return self.t


def _depart(env, slug, run_id):
    """Depart the card (🚉→🚂) + build its run dir + bin scripts, then prejoin all three roles."""
    transitions.depart(slug, run_id)
    runs.prepare_run(run_id, card_slug=slug, workspace=str(env / "wt"), status="departing")
    binp = runs.run_dir(run_id) / "bin"
    for role in ("CO", "AU", "SU"):
        subprocess.run([str(binp / runs.ROLE_TOKEN[role]), "join"], check=True)


def _ctx(env, run_id):
    return RunContext(run_id=run_id, run_dir=str(runs.run_dir(run_id)),
                      workspace=str(env / "wt"), branch=f"train/{run_id}", base="master")


def _run(env, slug, run_id, script, *, merge_enabled=False, clock=None):
    drv = ScriptDriver(run_id, script)
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv,
                       sensor=FakeSensor(), clock=clock or __import__("time").time,
                       sleep=lambda *_: None, merge_enabled=merge_enabled)
    return eng.run(), drv


# ==================================================================== happy path
def test_happy_path_co_au_pass_su_pass_ships_branch_ready(env):
    _write_card(ts, "go")
    _depart(env, "go", "2026-07-05_0001")
    status, drv = _run(env, "go", "2026-07-05_0001", {
        "CO": [("done", "implemented")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS", "branch-ready; go/no-go: green")],
    })
    assert status == loop.SHIPPED
    card = ts.read_card("go")
    assert card["status"] == "shipped"
    assert card["merge_hash"] == ""                    # toggle absent ⇒ OFF ⇒ branch-ready
    # the pipeline visited CO, then AU, then SU exactly once each
    assert [r for r, _ in drv.calls] == ["CO", "AU", "SU"]


# =============================================== AU NEEDS_FIX → ⛔ → rework → auto-return → ship
def test_au_needs_fix_blocks_then_rework_pass_auto_returns_and_ships(env):
    _write_card(ts, "fixme")
    _depart(env, "fixme", "2026-07-05_0002")

    seen = []
    drv = ScriptDriver("2026-07-05_0002", {
        "CO": [("done", "v1"), ("done", "v2 fixed the test")],
        "AU": [("verdict", "NEEDS_FIX", "missing --selftest exit code"), ("verdict", "PASS")],
        "SU": [("verdict", "PASS", "branch-ready")],
    })

    # Snapshot the card status right when the AU NEEDS_FIX mirrors (via the engine audit hook).
    def on_event(text):
        seen.append((text, ts.read_card("fixme")["status"]))

    eng = ConveyorLoop(card=ts.read_card("fixme"), ctx=_ctx(env, "2026-07-05_0002"), driver=drv,
                       sensor=FakeSensor(), clock=__import__("time").time,
                       sleep=lambda *_: None, on_event=on_event)
    status = eng.run()
    assert status == loop.SHIPPED
    card = ts.read_card("fixme")
    assert card["status"] == "shipped"
    # The card NEVER goes ⛔ for an auditor NEEDS_FIX: a gate sending work back to CO is the
    # pipeline working, not a halt. ⛔ is reserved for a TERMINAL block (SU adjudication / engine
    # fault) — mirroring it here made ordinary rework look on the board like a dead run.
    assert all(st != "blocked" for _t, st in seen)
    # the coder was re-prompted after the NEEDS_FIX (initial + rework)
    assert [r for r, _ in drv.calls].count("CO") == 2
    # routing: CO, AU(NEEDS_FIX), CO(rework), AU(PASS), SU(PASS)
    assert [r for r, _ in drv.calls] == ["CO", "AU", "CO", "AU", "SU"]


def test_reworking_card_carries_the_needs_fix_verdict_text(env):
    """The auditor's verdict text reaches the card WITHOUT the card leaving 🚂 in_progress.

    The board must still show WHY the coder was sent back — dropping the ⛔ mirror must not cost
    the operator the reason. Status stays in_progress the whole time; only the text lands."""
    _write_card(ts, "carry")
    _depart(env, "carry", "2026-07-05_0003")
    seen_verdicts = []
    statuses = []

    def on_event(text):
        c = ts.read_card("carry")
        statuses.append(c["status"])
        if c.get("verdict"):
            seen_verdicts.append(c["verdict"])   # every verdict the card carried, in order

    drv = ScriptDriver("2026-07-05_0003", {
        "CO": [("done", "v1"), ("done", "v2")],
        "AU": [("verdict", "NEEDS_FIX", "snake grows past the wall"), ("verdict", "PASS")],
        "SU": [("verdict", "PASS", "ok")],
    })
    ConveyorLoop(card=ts.read_card("carry"), ctx=_ctx(env, "2026-07-05_0003"), driver=drv,
                 sensor=FakeSensor(), clock=__import__("time").time, sleep=lambda *_: None,
                 on_event=on_event).run()
    # the auditor's reason reached the board mid-run ...
    assert any("snake grows past the wall" in v for v in seen_verdicts)
    # ... and the card never went ⛔ to deliver it
    assert "blocked" not in statuses


# ==================================================== SU NEEDS_FIX routes to CO (never AU)
def test_su_needs_fix_routes_to_coder_not_auditor(env):
    _write_card(ts, "suroute")
    _depart(env, "suroute", "2026-07-05_0004")
    status, drv = _run(env, "suroute", "2026-07-05_0004", {
        "CO": [("done", "c1"), ("done", "c2")],
        "AU": [("verdict", "PASS"), ("verdict", "PASS")],
        "SU": [("verdict", "NEEDS_FIX", "deploy probe returned 500"), ("verdict", "PASS")],
    })
    assert status == loop.SHIPPED
    # after SU NEEDS_FIX the NEXT turn is the CODER, then the auditor re-audits, then SU passes
    assert [r for r, _ in drv.calls] == ["CO", "AU", "SU", "CO", "AU", "SU"]


# ============================== BLOCKER → SU adjudication (T4a) → REAL keeps terminal ⛔
def test_blocker_adjudicated_real_ends_run_card_stays_blocked(env):
    """A real blocker: the SU's one adjudication turn rules REAL → terminal ⛔ (old behavior),
    with SU's why appended to the card verdict. The adjudication nudge carried the blocker
    text + exactly the two ruling commands."""
    _write_card(ts, "stuck")
    _depart(env, "stuck", "2026-07-05_0005")
    status, drv = _run(env, "stuck", "2026-07-05_0005", {
        "CO": [("blocker", "cannot install the toolchain (needs sudo)")],
        "AU": [],
        "SU": [("adjudicate", "REAL", "truly needs root — outside the card's spec")],
    })
    assert status == loop.BLOCKED
    card = ts.read_card("stuck")
    assert card["status"] == "blocked"                 # STAYS ⛔ (terminal)
    assert "BLOCKER:" in card["verdict"]
    assert "ADJUDICATION: REAL" in card["verdict"]     # SU's why lands on the card
    # routing: CO raised it, SU adjudicated, nobody else was prompted
    assert [r for r, _ in drv.calls] == ["CO", "SU"]
    su_prompt = drv.calls[1][1]
    assert "cannot install the toolchain" in su_prompt
    assert "blocker-real" in su_prompt and "blocker-overruled" in su_prompt


# ==================== BLOCKER → SU adjudication (T4a) → OVERRULED resumes from the coder
def test_blocker_overruled_resumes_from_coder_with_ruling_and_ships(env):
    """The overrule lever: a false blocker gets OVERRULED by the SU's one adjudication turn —
    the card auto-returns (⛔→🚂), the CO resume prompt carries the ruling VERBATIM, and the
    pipeline continues to SHIPPED. Card mirror sequence: ⛔ while adjudicating → 🚂 after the
    overrule → ✅ terminal."""
    _write_card(ts, "saved")
    _depart(env, "saved", "2026-07-05_0020")
    run_id = "2026-07-05_0020"
    ruling = "spec is authoritative: stdlib-only single file, no pyproject.toml"
    statuses = []

    def on_event(text):
        statuses.append((text, ts.read_card("saved")["status"]))

    drv = ScriptDriver(run_id, {
        "CO": [("blocker", "spec conflict: downstream packaging allegedly wants pyproject.toml"),
               ("done", "resumed per the SU ruling — kept stdlib-only single file")],
        "AU": [("verdict", "PASS")],
        "SU": [("adjudicate", "OVERRULED", ruling),
               ("verdict", "PASS", "branch-ready")],
    })
    eng = ConveyorLoop(card=ts.read_card("saved"), ctx=_ctx(env, run_id), driver=drv,
                       sensor=FakeSensor(), clock=__import__("time").time,
                       sleep=lambda *_: None, on_event=on_event)
    status = eng.run()
    assert status == loop.SHIPPED
    assert ts.read_card("saved")["status"] == "shipped"
    # routing: CO(blocker) → SU(adjudication) → CO(resume) → AU(PASS) → SU(PASS)
    assert [r for r, _ in drv.calls] == ["CO", "SU", "CO", "AU", "SU"]
    # the CO resume prompt carries the SU's ruling entry VERBATIM
    co_prompts = [t for r, t in drv.calls if r == "CO"]
    assert f"ADJUDICATION: OVERRULED — {ruling}" in co_prompts[1]
    # card mirror sequence: ⛔ while adjudicating, then 🚂 after the overrule, ✅ at the end
    adjudicating = next(i for i, (t, _st) in enumerate(statuses)
                        if "SU adjudication turn" in t)
    assert statuses[adjudicating][1] == "blocked"
    overruled = next(i for i, (t, _st) in enumerate(statuses) if "overruled" in t)
    assert overruled > adjudicating and statuses[overruled][1] == "in_progress"


def test_second_blocker_after_overrule_is_terminal_with_no_second_adjudication(env):
    """Anti ping-pong: ANY blocker (any role) after an overrule goes terminal immediately —
    the SU is never prompted for a second adjudication."""
    _write_card(ts, "pingpong")
    _depart(env, "pingpong", "2026-07-05_0021")
    status, drv = _run(env, "pingpong", "2026-07-05_0021", {
        "CO": [("blocker", "first blocker — frivolous"), ("done", "resumed per ruling")],
        "AU": [("blocker", "second blocker — after the overrule")],
        "SU": [("adjudicate", "OVERRULED", "the spec answers this; continue")],
    })
    assert status == loop.BLOCKED
    card = ts.read_card("pingpong")
    assert card["status"] == "blocked"                 # STAYS ⛔ (terminal)
    assert "no second adjudication" in card["verdict"]
    # SU was prompted exactly once (the first adjudication) — never for the second blocker
    assert [r for r, _ in drv.calls] == ["CO", "SU", "CO", "AU"]


def test_su_timeout_during_adjudication_is_failsafe_terminal(env, monkeypatch):
    """The lever can only SAVE runs, never hang them: an SU that never rules times out and
    the run ends terminally blocked (exactly the pre-T4a behavior)."""
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 3.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100.0)
    _write_card(ts, "mute")
    _depart(env, "mute", "2026-07-05_0022")
    status, drv = _run(env, "mute", "2026-07-05_0022", {
        "CO": [("blocker", "cannot proceed")],
        "AU": [], "SU": [],                            # the SU never rules
    }, clock=FakeClock(step=1.0))
    assert status == loop.BLOCKED
    card = ts.read_card("mute")
    assert card["status"] == "blocked"
    assert "adjudication timeout" in card["verdict"].lower()


# ============== reserved ADJUDICATION token: leading-token only, supervisor-only (like BLOCKER)
@pytest.mark.parametrize("text, kind", [
    ("ADJUDICATION: REAL — needs sudo, outside the spec", "REAL"),
    ("ADJUDICATION: OVERRULED — the spec answers it", "OVERRULED"),
    ("  ADJUDICATION: OVERRULED — leading whitespace still counts", "OVERRULED"),
    ("the SU may write ADJUDICATION: REAL in prose later", None),    # MENTION mid-sentence
    ("ADJUDICATION: MAYBE — not a ruling kind", None),
    ("ADJUDICATIONS: REAL — wrong token", None),
    ("", None),
])
def test_parse_adjudication_leading_token_only(text, kind):
    assert sensing.parse_adjudication(text) == kind


def test_scan_adjudication_is_supervisor_only_and_ignores_prose(env):
    """A shaped adjudication line from the CODER never parses (the lever is the SU's alone);
    a supervisor PROSE mention never parses; the real supervisor ruling does."""
    rid = "2026-07-05_0023"
    runs.prepare_run(rid, card_slug="x", workspace=str(env / "wt"))
    binp = runs.run_dir(rid) / "bin"
    subprocess.run([str(binp / "coder"), "log",
                    "ADJUDICATION: OVERRULED — a coder cannot rule"], check=True)
    subprocess.run([str(binp / "supervisor"), "log",
                    "weighing an ADJUDICATION: REAL ruling next turn"], check=True)
    assert sensing.scan_adjudication(runs.log_path(rid), -1) is None
    subprocess.run([str(binp / "supervisor"), "blocker-overruled",
                    "spec is authoritative"], check=True)
    hit = sensing.scan_adjudication(runs.log_path(rid), -1)
    assert hit is not None and hit["kind"] == "OVERRULED"
    assert hit["text"].startswith("ADJUDICATION: OVERRULED — spec is authoritative")


def test_adjudication_bin_subcommands_are_supervisor_only(env):
    """``blocker-real`` / ``blocker-overruled`` refuse every role but the supervisor, and the
    supervisor's emissions carry the exact leading-token shapes the engine parses."""
    rid = "2026-07-05_0024"
    runs.prepare_run(rid, card_slug="x", workspace=str(env / "wt"))
    binp = runs.run_dir(rid) / "bin"
    for tok in ("coder", "auditor"):
        for sub in ("blocker-real", "blocker-overruled"):
            r = subprocess.run([str(binp / tok), sub, "nope"], capture_output=True, text=True, encoding="utf-8")
            assert r.returncode == 2, f"{tok} {sub} must be refused"
            assert "supervisor-only" in r.stderr
    subprocess.run([str(binp / "supervisor"), "blocker-real", "needs sudo"], check=True)
    log_text = runs.log_path(rid).read_text(encoding="utf-8")
    assert "(supervisor): ADJUDICATION: REAL — needs sudo" in log_text


# =============================== reserved BLOCKER token: leading-token only, never a prose mention
@pytest.mark.parametrize("text, is_blocker", [
    ("BLOCKER: cannot install the toolchain", True),      # the real thing (bin/<role> blocker emits this)
    ("  BLOCKER: leading whitespace still counts", True),  # normalize strips, but be robust
    ("refactored to avoid the reserved BLOCKER: keyword", False),   # MENTION mid-sentence
    ("note: a BLOCKER: in prose must not halt", False),    # mention after another word
    ("all clear, no blockers here", False),
    ("", False),
])
def test_is_blocker_entry_leading_token_only(text, is_blocker):
    assert sensing.is_blocker_entry(text) is is_blocker


def test_scan_blocker_ignores_prose_mention_catches_real_one(env):
    """A log entry MENTIONING the reserved token mid-sentence is NOT a blocker; one STARTING
    with it is. (Regression: engine_a's substring scan froze a live crew on a prose mention.)"""
    rid = "2026-07-05_0013"
    runs.prepare_run(rid, card_slug="x", workspace=str(env / "wt"))
    binp = runs.run_dir(rid) / "bin"
    # a prose mention of the token — must NOT register as a blocker
    subprocess.run([str(binp / "coder"), "log",
                    "I avoided writing BLOCKER: literally in the code"], check=True)
    assert sensing.scan_blocker(runs.log_path(rid), -1) is None
    # a real blocker (leading token) — must register
    subprocess.run([str(binp / "coder"), "blocker", "cannot proceed without sudo"], check=True)
    hit = sensing.scan_blocker(runs.log_path(rid), -1)
    assert hit is not None and hit.startswith("BLOCKER:")


def test_loop_does_not_halt_on_prose_blocker_mention(env):
    """End-to-end: a coder turn whose log MENTIONS the reserved token mid-sentence hands off
    normally (no false ⛔); the run proceeds to SHIPPED."""
    _write_card(ts, "prose")
    _depart(env, "prose", "2026-07-05_0014")
    status, drv = _run(env, "prose", "2026-07-05_0014", {
        "CO": [("done", "refactored to avoid the reserved BLOCKER: keyword in prose")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS")],
    })
    assert status == loop.SHIPPED                          # a prose mention never halts
    assert ts.read_card("prose")["status"] == "shipped"


# =================================================================== turn timeout → ⛔
def test_turn_timeout_blocks(env, monkeypatch):
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 3.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100.0)
    _write_card(ts, "silent")
    _depart(env, "silent", "2026-07-05_0006")
    # CO never posts anything → the idle timer counts down (FakeClock advances the wall) → ⛔.
    status, drv = _run(env, "silent", "2026-07-05_0006",
                       {"CO": [], "AU": [], "SU": []}, clock=FakeClock(step=1.0))
    assert status == loop.BLOCKED
    card = ts.read_card("silent")
    assert card["status"] == "blocked"
    assert "timeout" in card["verdict"].lower()


# =============================================== operator-pause self-heal on a late verdict
def test_operator_pause_self_heals_on_late_verdict(env, monkeypatch):
    """The auditor posts CHATTER (no verdict), the re-nudge window elapses → the loop PAUSES
    (suspends the turn timeout) and keeps polling. A verdict then arrives AFTER the hard turn
    timeout would have fired — the loop must self-heal (route on the recovered verdict), not
    block. This is the self-heal that recovered real crews; the goal says keep it intact."""
    monkeypatch.setattr(config, "CREW_RENUDGE_VERDICT_TIMEOUT_S", 0.0)   # straight to the pause arm
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 0.5)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 1.0)              # WOULD trip if not suspended
    monkeypatch.setattr(config, "CREW_OPERATOR_WAIT_TIMEOUT_S", 3600.0)
    _write_card(ts, "late")
    _depart(env, "late", "2026-07-05_0007")
    run_id = "2026-07-05_0007"
    binp = runs.run_dir(run_id) / "bin"

    class ChatterThenSilentDriver(ScriptDriver):
        """CO hands off; the AU's ONLY output on a nudge is non-verdict chatter — the real
        verdict is delivered LATER by the sensor (below), while the loop is paused."""
        def __init__(self):
            super().__init__(run_id, {"CO": [("done", "done")], "SU": [("verdict", "PASS")]})

        def nudge(self, role, text):
            self.calls.append((role, text))
            if role == "AU":
                subprocess.run([str(binp / "auditor"), "log", "auditing…"], check=True)
            else:
                self._respond(role)
            return {"ok": True, "sent": True}

    class LateVerdictSensor:
        """Settled-IDLE always; files the AU verdict once the clock passes ``after_t`` — i.e.
        WELL past CREW_TURN_TIMEOUT_S, proving the timeout was suspended during the pause."""
        def __init__(self, after_t):
            self.after_t = after_t
            self.fired = False

        def is_done_with_turn(self, pane_id, now, *, settle_s=None):
            if not self.fired and now >= self.after_t:
                subprocess.run([str(binp / "auditor"), "verdict", "PASS", "recovered late"],
                               check=True)
                self.fired = True
            return (True, "IDLE")

    events = []
    eng = ConveyorLoop(card=ts.read_card("late"), ctx=_ctx(env, run_id),
                       driver=ChatterThenSilentDriver(), sensor=LateVerdictSensor(after_t=2.0),
                       clock=FakeClock(step=0.1), sleep=lambda *_: None,
                       on_event=events.append)
    status = eng.run()
    assert status == loop.SHIPPED                      # recovered — never blocked on the stall
    assert ts.read_card("late")["status"] == "shipped"
    # the pause was actually entered (timeout suspended), not a lucky fast verdict
    assert any("no verdict yet — needs operator" in e for e in events)


# =================================================== merge toggle ON records SU's pushed hash
def test_merge_toggle_on_records_supervisor_hash(env):
    _write_card(ts, "merged")
    _depart(env, "merged", "2026-07-05_0008")
    status, drv = _run(env, "merged", "2026-07-05_0008", {
        "CO": [("done", "impl")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS", "verified + merged and pushed a1b2c3d4e5 to master")],
    }, merge_enabled=True)
    assert status == loop.SHIPPED
    card = ts.read_card("merged")
    assert card["status"] == "shipped"
    assert card["merge_hash"] == "a1b2c3d4e5"          # the engine RECORDED SU's reported push


@pytest.mark.parametrize("text, expected", [
    ("merge: pushed a1b2c3d4 to master", "a1b2c3d4"),
    ("verified + merged and pushed deadbeef123 ", "deadbeef123"),
    ("merged 0badc0ffee", "0badc0ffee"),
    ("branch-ready; go/no-go summary: green", ""),     # OFF-style verdict → no hash
    ("", ""),
])
def test_extract_merge_hash(text, expected):
    assert extract_merge_hash(text) == expected


# ============================================================ all-aboard timeout → ⛔
def test_all_aboard_timeout_blocks(env, monkeypatch):
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 0.2)
    _write_card(ts, "noshow")
    transitions.depart("noshow", "2026-07-05_0009")
    runs.prepare_run("2026-07-05_0009", card_slug="noshow", workspace=str(env / "wt"))
    # nobody joins → coder all-aboard fails
    status, _ = _run(env, "noshow", "2026-07-05_0009", {"CO": [], "AU": [], "SU": []},
                     clock=FakeClock(step=0.1))
    assert status == loop.BLOCKED
    card = ts.read_card("noshow")
    assert card["status"] == "blocked"
    assert "all-aboard" in card["verdict"]


# ================================================================= SU briefing snapshot
def test_su_briefing_is_verbatim_template_with_contract_and_gates(env):
    card = _write_card(ts, "brief", spec="Build snake.py with --selftest")
    ctx = _ctx(env, "2026-07-05_0010")
    md = briefings.render_su_briefing(card, ctx, merge_enabled=False)
    # the completeness contract (verbatim from the template §5.1) is present
    assert "Emit DECISION: PASS only when the ENTIRE goal" in md
    assert "Scoped/partial PASS is NOT" in md          # (verbatim; the template wraps "allowed.")
    # the machine-checkable gate list G1–G9 is present
    for g in ("G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8", "G9"):
        assert g in md
    # run-context placeholders are filled (not left as <base>/<run_dir>)
    assert "<base>" not in md and "<run_dir>" not in md
    assert ctx.run_dir in md and "master" in md
    # the resolved toggle state banner reads OFF for this run
    assert "merge toggle = OFF" in md


def test_su_briefing_toggle_on_banner(env):
    card = _write_card(ts, "briefon")
    md = briefings.render_su_briefing(card, _ctx(env, "2026-07-05_0011"), merge_enabled=True)
    assert "merge toggle = ON" in md


def test_co_and_au_briefings_carry_role_job_where(env):
    card = _write_card(ts, "cobrief", spec="Implement the widget")
    ctx = _ctx(env, "2026-07-05_0012")
    co = briefings.render_co_briefing(card, ctx)
    au = briefings.render_au_briefing(card, ctx)
    assert "CODER" in co and "Implement the widget" in co and ctx.workspace in co
    assert f"{role_command(ctx.run_dir, 'coder')}" in co
    assert "AUDITOR" in au and "Implement the widget" in au
    assert "PASS|NEEDS_FIX|FAIL" in au                  # the gate verdict command
    assert "advances to the SUPERVISOR" in au           # AU PASS is NOT terminal (routes to SU)


def test_su_briefing_carries_blocker_adjudication_section(env):
    """The rendered SU briefing lands the template's §Blocker adjudication verbatim (with
    <run_dir> filled), and the CO briefing carries its one adjudication line."""
    card = _write_card(ts, "adjbrief")
    ctx = _ctx(env, "2026-07-05_0025")
    md = briefings.render_su_briefing(card, ctx, merge_enabled=False)
    assert "## Blocker adjudication" in md
    assert f"{role_command(ctx.run_dir, 'supervisor')} blocker-real" in md
    assert f"{role_command(ctx.run_dir, 'supervisor')} blocker-overruled" in md
    assert "MAX ONE overrule per run" in md
    assert "OVERRULE it and state the ruling" in md      # the bar for REAL vs OVERRULE
    co = briefings.render_co_briefing(card, ctx)
    assert "ADJUDICATED by the supervisor" in co
    assert "ruling you must follow" in co


def test_adjudication_prompt_is_single_line_with_both_commands(env):
    ctx = _ctx(env, "2026-07-05_0026")
    p = briefings.adjudication_prompt(ctx, "BLOCKER: cannot install\nthe toolchain")
    assert "\n" not in p                                 # panes swallow multi-line input
    assert "cannot install the toolchain" in p           # blocker text carried (flattened)
    assert f"{role_command(ctx.run_dir, 'supervisor')} blocker-real" in p
    assert f"{role_command(ctx.run_dir, 'supervisor')} blocker-overruled" in p


# ================================================= python -m conveyor_engine --once (DRY RUN)
def _copy_real_agent_config(store):
    """Copy the REAL ``train/agent_config.json`` into the tmp store so a card's sealed loadout
    survives normalization (its models/efforts lists gate the model clamp) and the setup lines
    resolve exactly like the board preview."""
    import pathlib
    real = pathlib.Path(store.__file__).parent / "train" / "agent_config.json"
    store._train_dir().mkdir(parents=True, exist_ok=True)
    (store._train_dir() / "agent_config.json").write_text(real.read_text(encoding="utf-8"),
                                                          encoding="utf-8")


def test_dry_run_cli_picks_and_loud_skips_without_touching_store(env, tmp_path, monkeypatch, capsys):
    from conveyor_engine import __main__ as cli

    ready = tmp_path / "ready_repo"
    ready.mkdir()
    _copy_real_agent_config(ts)
    # loud-skip card at the TOP of the queue (dead repo) + a ready card behind it.
    _write_card(ts, "deadcard", order=0.0, repo_path=str(tmp_path / "does_not_exist"),
                title="Dead repo card")
    _write_card(ts, "readycard", order=1.0, repo_path=str(ready), title="Ready card",
                spec="ship it")
    before = {s: ts.read_card(s)["status"] for s in ("deadcard", "readycard")}

    rc = cli.main(["--once", "--train-dir", str(ts._train_dir())])
    out = capsys.readouterr().out

    assert rc == 0
    assert "DRY RUN" in out
    # the loud skip is reported with its reason
    assert "deadcard" in out and "not a directory" in out
    # the ready card is picked and its plan is shown
    assert "PICKED: readycard" in out
    assert "git init IN PLACE" in out                  # ready_repo is a plain (non-git) folder
    assert "SU · claude → /model opus → /effort high → brief" in out
    assert "you are the SUPERVISOR" in out             # a briefing head
    assert "BLOCKER ADJUDICATION" in out               # T4a: the adjudication step is named
    # NOTHING was written: both cards keep their status, and no run dir was created
    after = {s: ts.read_card(s)["status"] for s in ("deadcard", "readycard")}
    assert after == before == {"deadcard": "on_rails", "readycard": "on_rails"}
    assert not (env / "train_runs").exists() or list((env / "train_runs").iterdir()) == []


def test_dry_run_cli_empty_board_is_clean(env, capsys):
    from conveyor_engine import __main__ as cli
    rc = cli.main(["--once", "--train-dir", str(ts._train_dir())])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Nothing to depart" in out


# ------------------------------------------------- T4a.1 — turn-prompt delivery hardening

class BusyThenIdleSensor:
    """PROCESSING until the fake clock passes ``busy_until``, then settled IDLE — models a
    coder pane still generating / running its stop hook when the engine wants to prompt it."""
    def __init__(self, busy_until):
        self.busy_until = busy_until

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        if now < self.busy_until:
            return (False, "PROCESSING")
        return (True, "IDLE")


def test_nudge_waits_for_busy_pane(env):
    """T4a.1: the turn prompt is typed only AFTER the pane settles — never mid-generation
    (the live run 2026-07-06_0001 lesson: a busy pane eats input with zero echo)."""
    slug, run_id = "busywait", "2026-07-06_9001"
    _write_card(ts, slug)
    _depart(env, slug, run_id)
    clock = FakeClock(step=1.0)
    drv = ScriptDriver(run_id, {
        "CO": [("done", "done part")],
        "AU": [("verdict", "PASS", "ok")],
        "SU": [("verdict", "PASS", "ship it")],
    })
    times = []
    orig_nudge = drv.nudge
    def timed_nudge(role, text):
        times.append((role, clock.t))
        return orig_nudge(role, text)
    drv.nudge = timed_nudge
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv,
                       sensor=BusyThenIdleSensor(busy_until=20.0), clock=clock,
                       sleep=lambda *_: None)
    assert eng.run() == "shipped"
    assert times, "no nudges recorded"
    co_role, co_t = times[0]
    assert co_role == "CO"
    assert co_t >= 20.0, f"CO was prompted at t={co_t} while the pane was still busy"


class DropFirstCONudgeDriver(ScriptDriver):
    """Simulates the eaten prompt: the FIRST CO turn nudge reports ok but nothing lands."""
    def __init__(self, run_id, script):
        super().__init__(run_id, script)
        self._dropped = False

    def nudge(self, role, text):
        if role == "CO" and not self._dropped and "Your turn" in text:
            self._dropped = True
            self.calls.append((role, text))
            return {"ok": True, "sent": True}       # lies: the pane never saw it
        return super().nudge(role, text)


def test_delivery_renudge_once(env, monkeypatch):
    """T4a.1: an eaten prompt (pane never active, no entry) is re-delivered EXACTLY once,
    with the SAME prompt text, and the run then completes normally."""
    monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 10_000.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    slug, run_id = "renudge", "2026-07-06_9002"
    _write_card(ts, slug)
    _depart(env, slug, run_id)
    drv = DropFirstCONudgeDriver(run_id, {
        "CO": [("done", "work done after re-delivery")],
        "AU": [("verdict", "PASS", "ok")],
        "SU": [("verdict", "PASS", "ship")],
    })
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv,
                       sensor=FakeSensor(), clock=FakeClock(step=1.0),
                       sleep=lambda *_: None)
    assert eng.run() == "shipped"
    co_turns = [c for c in drv.calls if c[0] == "CO" and "Your turn" in c[1]]
    assert len(co_turns) == 2, f"expected eaten send + ONE re-delivery, got {len(co_turns)}"
    assert co_turns[0][1] == co_turns[1][1]          # the SAME prompt was re-sent
    logtext = (runs.run_dir(run_id) / "log.md").read_text(encoding="utf-8")
    assert "re-delivering it once" in logtext


# ------------------------------------------------- T4a.2 — eager-ruling adjudication race

class EagerRulingDriver(ScriptDriver):
    """Models the LIVE race (run 2026-07-06_0002): the SU's ruling lands BETWEEN the blocker
    entry and the engine's adjudication prompt. CO's 'blocker' step files the blocker AND the
    SU ruling back-to-back; the SU ignores the (late) adjudication prompt entirely."""
    def nudge(self, role, text):
        self.calls.append((role, text))
        if role == "SU" and "ADJUDICATE" in text:
            return {"ok": True, "sent": True}        # already ruled — the prompt goes unanswered
        if role == "CO" and self.script.get("CO") and self.script["CO"][0][0] == "blocker":
            step = self.script["CO"].pop(0)
            subprocess.run([str(self._bin / runs.ROLE_TOKEN["CO"]), "blocker", step[1]],
                           check=True)
            subprocess.run([str(self._bin / runs.ROLE_TOKEN["SU"]), "blocker-overruled",
                            "eager ruling — the sealed spec answers it; resume per card"],
                           check=True)
            return {"ok": True, "sent": True}
        self._respond(role)
        return {"ok": True, "sent": True}


def test_eager_su_ruling_before_prompt_is_seen(env):
    """T4a.2: a ruling filed BEFORE the engine's adjudication prompt is accepted immediately
    (the grant opens at the BLOCKER entry) — no waiting for a duplicate ruling."""
    slug, run_id = "eagerrule", "2026-07-06_9003"
    _write_card(ts, slug)
    _depart(env, slug, run_id)
    drv = EagerRulingDriver(run_id, {
        "CO": [("blocker", "drill — invented, not a real defect"),
               ("done", "resumed after the eager ruling, work done")],
        "AU": [("verdict", "PASS", "ok")],
        "SU": [("verdict", "PASS", "ship")],
    })
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv,
                       sensor=FakeSensor(), clock=FakeClock(step=1.0),
                       sleep=lambda *_: None)
    assert eng.run() == "shipped"
    logtext = (runs.run_dir(run_id) / "log.md").read_text(encoding="utf-8")
    assert logtext.count("(supervisor): ADJUDICATION: OVERRULED") == 1   # ONE ruling entry ever
    assert "resuming from the coder" in logtext              # the eager ruling was consumed
    co_prompts = [t for r, t in drv.calls if r == "CO"]
    assert any("eager ruling" in t for t in co_prompts)      # resume prompt carried it verbatim


# --------------------------------------------- T4a.4 — eager FINAL verdict fast path

class EagerVerdictDriver(ScriptDriver):
    """Models the hello-run race: AU's turn files AU PASS AND an eager, premature SU PASS
    back-to-back — the SU 'judged' before its gate even opened. The SU's own turn must get
    a stale-verdict NOTE in its prompt and answer with a FRESH verdict, fast."""
    def nudge(self, role, text):
        self.calls.append((role, text))
        if role == "AU" and self.script.get("AU") and self.script["AU"][0][0] == "verdict":
            step = self.script["AU"].pop(0)
            subprocess.run([str(self._bin / runs.ROLE_TOKEN["AU"]), "verdict", step[1],
                            step[2]], check=True)
            subprocess.run([str(self._bin / runs.ROLE_TOKEN["SU"]), "verdict", "PASS",
                            "eager premature pass"], check=True)
            return {"ok": True, "sent": True}
        self._respond(role)
        return {"ok": True, "sent": True}


def test_eager_final_verdict_gets_fresh_ask_fast(env):
    """T4a.4: a gate verdict that PREDATES its trigger cannot count — but the gate is told
    so IN ITS PROMPT (no silent 120s wait), and the eager verdict never masks AU's own."""
    slug, run_id = "eagerpass", "2026-07-06_9004"
    _write_card(ts, slug)
    _depart(env, slug, run_id)
    drv = EagerVerdictDriver(run_id, {
        "CO": [("done", "work done")],
        "AU": [("verdict", "PASS", "ok")],
        "SU": [("verdict", "PASS", "fresh re-affirm after the note")],
    })
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv,
                       sensor=FakeSensor(), clock=FakeClock(step=1.0),
                       sleep=lambda *_: None)
    assert eng.run() == "shipped"
    su_prompts = [t for r, t in drv.calls if r == "SU"]
    assert any("PREDATES" in t for t in su_prompts), "stale-verdict note missing from SU prompt"
    logtext = (runs.run_dir(run_id) / "log.md").read_text(encoding="utf-8")
    assert "re-delivering it once" not in logtext          # fast path — no 120s net needed


# ================================= T4b — pane AUTO-CLOSE on shipped runs (DELAYED)
# The close is no longer done BY the loop: the loop ends at ship (it cannot wait out the
# delay) and closing right then would race the SU's own merge+push. The loop now only STAMPS
# ``shipped_at``; ``panes.sweep_shipped_panes`` — run every tick by the obs-side autofeed —
# does the closing once ``crew_train.autoclose_delay_minutes`` has passed. These tests drive
# the WHOLE chain: real loop → ship → stamp → sweep → close.
class RecordingTransport:
    """Fake transport for autoclose: records every ``close`` call; can fail specific roles."""
    def __init__(self, *, fail_roles=frozenset()):
        self.closed = []
        self.closed_ids = []
        self.fail_roles = fail_roles

    def close(self, handle):
        if handle.role in self.fail_roles:
            return {"ok": False, "error": "boom"}
        self.closed.append(handle.role)
        self.closed_ids.append(handle.session_id)
        return {"ok": True, "closed": True}


class SelectiveSensor:
    """Always settled-idle, except pane ids named in ``busy_ids`` (still PROCESSING)."""
    def __init__(self, busy_ids=frozenset()):
        self.busy_ids = busy_ids

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        if pane_id in self.busy_ids:
            return (False, "PROCESSING")
        return (True, "IDLE")


def _pane_handles(run_id):
    return {r: panes.PaneHandle(role=r, runtime="claude", session_id=f"sid-{r}-{run_id}",
                                cwd="/wt")
            for r in ("SU", "CO", "AU")}


def _ship_it(env, slug, run_id, *, transport, handles, sensor=None, record_panes=True,
             driver=None):
    """Drive a real card to ✅ SHIPPED with panes wired. Returns the loop's terminal status."""
    _write_card(ts, slug)
    _depart(env, slug, run_id)
    if record_panes:
        runs.set_panes(run_id, {r: h.session_id for r, h in handles.items()})
    drv = driver or ScriptDriver(run_id, {
        "CO": [("done", "implemented")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS", "branch-ready")],
    })
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv,
                       sensor=sensor or SelectiveSensor(), sleep=lambda *_: None,
                       transport=transport, pane_handles=handles)
    # SCAFFOLDING, not subject: these three handles exist so the AUTOCLOSE path has panes to close
    # at ship — they are not freshly-bootstrapped departure panes. Drop the freshness the
    # constructor seeds from the handle map, because this harness's roles only act when nudged and
    # a fresh role is deliberately never nudged (the real departure seeds CO only; see the
    # DEPARTURE-spawned first turn tests). Pane closing is untouched by any of this.
    eng._fresh_spawn.clear()
    return eng.run()


def _sweep(transport, sensor, *, minutes_after_ship=None, now=None):
    """Run the obs-side sweep as if ``minutes_after_ship`` had passed since the ship."""
    when = now if now is not None else time.time() + (minutes_after_ship or 0) * 60.0
    return panes.sweep_shipped_panes(transport, sensor, now=when)


def test_ship_stamps_shipped_at_and_closes_nothing_yet(env, monkeypatch):
    """THE RACE FIX: with autoclose ON, shipping must NOT close a pane — the SU may still be
    mid ``git merge``/``git push``. It stamps the clock; the delayed sweep closes later."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "15")
    slug, run_id = "autoclose-delayed", "2026-07-06_9100"
    handles, transport = _pane_handles(run_id), RecordingTransport()
    assert _ship_it(env, slug, run_id, transport=transport, handles=handles) == loop.SHIPPED
    assert transport.closed == []                             # NOT closed at ship — the whole point
    assert runs.get_shipped_at(run_id)                        # ISO stamp recorded on run.json
    assert runs.parse_iso(runs.get_shipped_at(run_id)) is not None
    logtext = (runs.run_dir(run_id) / "log.md").read_text(encoding="utf-8")
    assert "autoclose ON" in logtext and "15 min" in logtext  # the operator is told when

    assert _sweep(transport, SelectiveSensor(), minutes_after_ship=14) == {}
    assert transport.closed == []                             # still inside the grace window


def test_autoclose_on_shipped_closes_all_three_after_the_delay(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "15")
    slug, run_id = "autoclose-on", "2026-07-06_9101"
    handles, transport = _pane_handles(run_id), RecordingTransport()
    assert _ship_it(env, slug, run_id, transport=transport, handles=handles) == loop.SHIPPED

    swept = _sweep(transport, SelectiveSensor(), minutes_after_ship=16)
    assert swept == {run_id: ["SU", "CO", "AU"]}
    assert sorted(transport.closed) == ["AU", "CO", "SU"]     # exactly 3 close calls
    # ...and a second tick never re-closes an already-closed pane.
    assert _sweep(transport, SelectiveSensor(), minutes_after_ship=20) == {}
    assert sorted(transport.closed) == ["AU", "CO", "SU"]


def test_autoclose_off_by_default_makes_zero_close_calls(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "0")   # explicit default OFF
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    slug, run_id = "autoclose-off", "2026-07-06_9102"
    handles, transport = _pane_handles(run_id), RecordingTransport()
    assert _ship_it(env, slug, run_id, transport=transport, handles=handles) == loop.SHIPPED
    assert _sweep(transport, SelectiveSensor(), minutes_after_ship=999) == {}
    assert transport.closed == []                             # toggle OFF ⇒ never a close call


def test_autoclose_never_fires_on_a_blocked_run_even_when_on(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    slug, run_id = "autoclose-blocked", "2026-07-06_9103"
    handles, transport = _pane_handles(run_id), RecordingTransport()
    drv = ScriptDriver(run_id, {
        "CO": [("blocker", "cannot install the toolchain (needs sudo)")],
        "AU": [],
        "SU": [("adjudicate", "REAL", "truly needs root — outside the card's spec")],
    })
    assert _ship_it(env, slug, run_id, transport=transport, handles=handles,
                    driver=drv) == loop.BLOCKED
    assert runs.get_shipped_at(run_id) == ""                  # never stamped ⇒ never sweepable
    assert _sweep(transport, SelectiveSensor(), minutes_after_ship=999) == {}
    assert transport.closed == []                             # never on a non-shipped path


def test_autoclose_only_ever_touches_panes_recorded_in_run_json(env, monkeypatch):
    """OWNERSHIP: the sweep closes the ids ``run.json`` recorded — and nothing else. A pane the
    run never recorded (a hand-opened pane, another run's pane) is not ours to close."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    slug, run_id = "autoclose-ownership", "2026-07-06_9104"
    handles, transport = _pane_handles(run_id), RecordingTransport()
    assert _ship_it(env, slug, run_id, transport=transport, handles=handles,
                    record_panes=False) == loop.SHIPPED
    runs.set_panes(run_id, {"SU": handles["SU"].session_id, "AU": handles["AU"].session_id})

    assert _sweep(transport, SelectiveSensor(), minutes_after_ship=1) == {run_id: ["SU", "AU"]}
    assert sorted(transport.closed) == ["AU", "SU"]           # CO never recorded ⇒ never closed
    assert handles["CO"].session_id not in transport.closed_ids
    assert sorted(transport.closed_ids) == sorted(
        [handles["SU"].session_id, handles["AU"].session_id])


def test_autoclose_busy_pane_is_retried_on_the_next_tick_not_skipped_forever(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    slug, run_id = "autoclose-busy", "2026-07-06_9105"
    handles, transport = _pane_handles(run_id), RecordingTransport()
    assert _ship_it(env, slug, run_id, transport=transport, handles=handles) == loop.SHIPPED

    au_sid = handles["AU"].session_id
    assert _sweep(transport, SelectiveSensor(busy_ids={au_sid}),
                  minutes_after_ship=1) == {run_id: ["SU", "CO"]}
    assert sorted(transport.closed) == ["CO", "SU"]           # AU held back — busy
    logtext = (runs.run_dir(run_id) / "log.md").read_text(encoding="utf-8")
    assert "autoclose skip auditor" in logtext and "pane busy" in logtext

    # next tick, AU has settled: it is RETRIED and closed; the other two are not re-closed.
    assert _sweep(transport, SelectiveSensor(), minutes_after_ship=2) == {run_id: ["AU"]}
    assert sorted(transport.closed) == ["AU", "CO", "SU"]


def test_autoclose_old_run_json_without_pane_ids_never_crashes_or_closes(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    slug, run_id = "autoclose-no-ids", "2026-07-06_9106"
    handles, transport = _pane_handles(run_id), RecordingTransport()
    assert _ship_it(env, slug, run_id, transport=transport, handles=handles,
                    record_panes=False) == loop.SHIPPED       # NOTE: never written to run.json
    assert _sweep(transport, SelectiveSensor(), minutes_after_ship=999) == {}   # no crash
    assert transport.closed == []                             # no ownership record ⇒ no closes


# ------------------------------------------- lazy-spawn first turn (bootstrap carries it)

# ------------------------------------------- TAIL-CHANGE ACTIVITY GUARD (opencode busy-blind)

class AlwaysIdleSensor:
    """Always settled-IDLE — models opencode, whose busy render ('thinking' footer) NEVER trips
    PaneState PROCESSING. Without the tail-change guard this sensor makes a working pane read as
    dead (idle timeout counts down; the delivery re-nudge false-fires)."""
    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")


class ChangingTailDriver(ScriptDriver):
    """A ScriptDriver that ALSO exposes a ``tail`` read seam (like ``LiveDriver.tail``). Each
    ``tail(role)`` call returns a fresh, ever-changing snippet — the CLI-agnostic 'pane is alive'
    signal — until the scripted role has been nudged ``settle_after`` times, after which the tail
    freezes and the role's scripted log line is filed by the normal ``nudge`` path.

    ``settle_after`` defaults high so the tail keeps changing for the whole turn (test a); set it
    to 0 and never advance the script to model a FROZEN tail (that path stays on ScriptDriver)."""
    def __init__(self, run_id, script):
        super().__init__(run_id, script)
        self._ticks = {}

    def tail(self, role):
        self._ticks[role] = self._ticks.get(role, 0) + 1
        # a genuinely changing render: the tick count churns the last line every poll
        return f"opencode\n· thinking ({self._ticks[role]})\n> working line {self._ticks[role]}"


class SilentWorkerSensor(AlwaysIdleSensor):
    """Always settled-IDLE **and** the loop's per-poll hook: once the target pane has been polled
    ``after_polls`` times, it files that role's line through the real ``bin/<role>`` CLI.

    Why the SENSOR and not the driver's ``nudge``: ``is_done_with_turn`` runs on EVERY poll whether
    or not the tail guard is on, so the work's completion is guard-INDEPENDENT. ``ScriptDriver.nudge``
    files its line SYNCHRONOUSLY, which let the first poll end the turn before any threshold could
    be crossed — the guard was then never exercised and the test passed even with it disabled
    (audit finding, run 2026-07-12_0003). Here the pane instead models a genuinely SILENT worker
    (busy render never trips PROCESSING) that finishes only LONG after the re-nudge and idle
    thresholds: WITH the guard the turn survives to see the entry; WITHOUT it the loop re-nudges
    into the busy pane and idle-times-out first.

    Counting POLLS (not an absolute clock reading) keeps the trigger deterministic no matter how
    far the shared ``FakeClock`` already advanced during earlier turns — the other half of the same
    audit finding."""
    def __init__(self, binp, role, argv, *, after_polls):
        self.pane = f"pane:{role}"
        self.argv = [str(binp / runs.ROLE_TOKEN[role])] + list(argv)
        self.after_polls = after_polls
        self.polls = 0
        self.first_poll_at = None
        self.fired_at = None

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        if pane_id == self.pane:
            self.polls += 1
            if self.first_poll_at is None:
                self.first_poll_at = now
            if self.fired_at is None and self.polls >= self.after_polls:
                subprocess.run(self.argv, check=True)
                self.fired_at = now
        return (True, "IDLE")

    @property
    def worked_for(self) -> float:
        """Clock-seconds the pane spent visibly working before it filed — the span the turn had to
        survive. Asserting on this is what proves a test actually CROSSED the thresholds."""
        if self.fired_at is None or self.first_poll_at is None:
            return 0.0
        return self.fired_at - self.first_poll_at


def _silent_worker_scenario(env, monkeypatch, slug, run_id):
    """The live defect, reproduced: an always-IDLE pane (opencode) whose tail KEEPS CHANGING while
    it works silently for ~25 polls — far past BOTH the 120s-analogue delivery re-nudge and the
    turn idle timeout. The CO script is EMPTY so its nudge files nothing; the sensor finishes the
    turn later. Shared by the guard test and its mutation CONTROL so both drive identical input."""
    monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 3.0)          # fires fast if the pane reads dead
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 5.0)   # trips if the tail is ignored
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    _write_card(ts, slug)
    _depart(env, slug, run_id)
    drv = ChangingTailDriver(run_id, {
        "CO": [],                                        # nudge files NOTHING — the pane works silently
        "AU": [("verdict", "PASS", "ok")],
        "SU": [("verdict", "PASS", "ship it")],
    })
    sensor = SilentWorkerSensor(runs.run_dir(run_id) / "bin", "CO",
                                ["done", "implemented after long silent work"], after_polls=25)
    events = []
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv, sensor=sensor,
                       clock=FakeClock(step=1.0), sleep=lambda *_: None, on_event=events.append)
    return eng, drv, sensor, events


def test_changing_tail_never_renudges_and_never_idle_times_out(env, monkeypatch):
    """(a) always-IDLE sensor (opencode-style) + a CHANGING tail, with the pane working SILENTLY
    far past both thresholds: the tail-change guard keeps the turn alive — NO delivery re-nudge,
    NO idle timeout — and the run completes. Its mutation CONTROL below proves this FAILS when the
    guard is removed (i.e. the test really does exercise it)."""
    eng, drv, sensor, _ = _silent_worker_scenario(env, monkeypatch, "changingtail", "2026-07-11_9201")
    assert eng.run() == loop.SHIPPED

    # The turn must actually have SPANNED both thresholds — otherwise it proves nothing about the
    # guard (the exact hole the audit found: a synchronous nudge ended the turn on poll 1).
    assert sensor.fired_at is not None, "the silent worker never finished — scenario is broken"
    assert sensor.worked_for > loop._DELIVERY_RENUDGE_S, (
        f"CO worked only {sensor.worked_for}s — never crossed the "
        f"{loop._DELIVERY_RENUDGE_S}s re-nudge threshold")
    assert sensor.worked_for > config.CREW_TURN_IDLE_TIMEOUT_S, (
        f"CO worked only {sensor.worked_for}s — never crossed the "
        f"{config.CREW_TURN_IDLE_TIMEOUT_S}s idle timeout")

    logtext = (runs.run_dir("2026-07-11_9201") / "log.md").read_text(encoding="utf-8")
    assert "re-delivering it once" not in logtext             # the guard suppressed the re-nudge
    assert "timeout" not in logtext.lower()                   # never idle-timed-out mid-work
    co_turns = [c for c in drv.calls if c[0] == "CO" and "Your turn" in c[1]]
    assert len(co_turns) == 1, f"the turn prompt was re-delivered into a working pane: {co_turns}"


def test_guard_disabled_reproduces_the_renudge_and_idle_timeout_defect(env, monkeypatch):
    """(a-CONTROL, mutation) — the SAME silent-worker input with the guard DISABLED (``_tail_fp``
    → None, exactly what a driver with no tail seam yields) must REPRODUCE the reported live
    defect: the re-nudge fires the turn prompt into the busy pane and the turn idle-times-out.

    This is the test that PINS test (a) to the guard. Both tail tests previously passed with the
    guard disabled — they never crossed a threshold, so they asserted nothing (audit finding, run
    2026-07-12_0003). If the guard ever regresses to PaneState-only, (a) goes red and this control
    stays green, which localises the regression instead of hiding it."""
    monkeypatch.setattr(ConveyorLoop, "_tail_fp", lambda self, role: None)   # blind the loop
    eng, drv, sensor, _ = _silent_worker_scenario(env, monkeypatch, "guardoff", "2026-07-11_9204")
    assert eng.run() == loop.BLOCKED, "a blind loop should have idle-timed-out on the working pane"
    logtext = (runs.run_dir("2026-07-11_9204") / "log.md").read_text(encoding="utf-8")
    assert "re-delivering it once" in logtext                 # the false re-nudge — the live defect
    co_turns = [c for c in drv.calls if c[0] == "CO" and "Your turn" in c[1]]
    assert len(co_turns) == 2, "blind loop must have re-delivered the prompt into the busy pane"


def test_frozen_tail_still_renudges_once(env, monkeypatch):
    """(b) always-IDLE sensor + a FROZEN tail (driver has a tail seam, but it never changes):
    genuinely eaten prompt → the delivery re-nudge STILL fires exactly once (net not weakened).
    The existing ``test_delivery_renudge_once`` (no tail seam at all) also stays green."""
    monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 10_000.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    slug, run_id = "frozentail", "2026-07-11_9202"
    _write_card(ts, slug)
    _depart(env, slug, run_id)

    class FrozenTailDropDriver(DropFirstCONudgeDriver):
        """Eats the first CO prompt AND reports a constant (frozen) tail every poll."""
        def tail(self, role):
            return "opencode\n> idle prompt\n(no change)"

    drv = FrozenTailDropDriver(run_id, {
        "CO": [("done", "work done after re-delivery")],
        "AU": [("verdict", "PASS", "ok")],
        "SU": [("verdict", "PASS", "ship")],
    })
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv,
                       sensor=AlwaysIdleSensor(), clock=FakeClock(step=1.0),
                       sleep=lambda *_: None)
    assert eng.run() == loop.SHIPPED
    co_turns = [c for c in drv.calls if c[0] == "CO" and "Your turn" in c[1]]
    assert len(co_turns) == 2, f"frozen tail must still re-deliver once, got {len(co_turns)}"
    assert co_turns[0][1] == co_turns[1][1]                   # SAME prompt re-sent
    logtext = (runs.run_dir(run_id) / "log.md").read_text(encoding="utf-8")
    assert "re-delivering it once" in logtext


class GateChatterThenLateVerdictDriver(ChangingTailDriver):
    """CO hands off normally; the AU's turn prompt AND the engine's verdict re-nudge post CHATTER
    only (a non-verdict entry). The AU verdict is filed LATE by the sensor — while the AU tail
    keeps changing — so the loop must sit in the changing-tail continue arm and never raise the
    premature 'no verdict yet' operator-pause."""
    def __init__(self, run_id):
        super().__init__(run_id, {"CO": [("done", "done")], "SU": [("verdict", "PASS", "ship")]})

    def nudge(self, role, text):
        self.calls.append((role, text))
        if role == "AU":
            subprocess.run([str(self._bin / "auditor"), "log", "auditing…"], check=True)
        else:
            self._respond(role)
        return {"ok": True, "sent": True}


def _late_gate_verdict_scenario(env, monkeypatch, slug, run_id, *,
                                driver_cls=None):
    """An AU GATE that chatters, then keeps RENDERING (changing tail) for many polls BEYOND the
    verdict re-nudge window before filing its verdict. Shared by the gate guard test and its
    mutation control. The verdict fires on a pane-local POLL COUNT, not an absolute clock reading:
    the old absolute ``after_t`` was already satisfied by the time the AU turn began (the FakeClock
    is shared and had advanced during the CO turn), so the verdict landed on the AU's FIRST poll
    and the pause arm was never even reached (audit finding, run 2026-07-12_0003)."""
    monkeypatch.setattr(config, "CREW_RENUDGE_VERDICT_TIMEOUT_S", 2.0)   # a REAL window to cross
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 10_000.0)    # isolate the PAUSE arm
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    _write_card(ts, slug)
    _depart(env, slug, run_id)
    drv = (driver_cls or GateChatterThenLateVerdictDriver)(run_id)
    sensor = SilentWorkerSensor(runs.run_dir(run_id) / "bin", "AU",
                                ["verdict", "PASS", "verdict after real work"], after_polls=15)
    events = []
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv, sensor=sensor,
                       clock=FakeClock(step=1.0), sleep=lambda *_: None, on_event=events.append)
    return eng, drv, sensor, events


def test_gate_changing_tail_no_premature_operator_pause(env, monkeypatch):
    """(c) an AU GATE turn whose pane posts a non-verdict entry then keeps RENDERING (changing
    tail) well past the verdict window before filing its verdict: the 'no verdict yet — needs
    operator' pause must NOT fire while the tail changes (the gate is actively working). The
    verdict then lands and the run ships. The control below proves this FAILS without the guard."""
    eng, _drv, sensor, events = _late_gate_verdict_scenario(env, monkeypatch, "gatetail",
                                                            "2026-07-11_9203")
    assert eng.run() == loop.SHIPPED
    assert ts.read_card("gatetail")["status"] == "shipped"
    # the AU must really have worked PAST the verdict window — otherwise the pause arm was never
    # reached and the assertion below is vacuous (exactly the hole the audit found).
    assert sensor.fired_at is not None, "the AU never filed its verdict — scenario is broken"
    assert sensor.worked_for > config.CREW_RENUDGE_VERDICT_TIMEOUT_S, (
        f"AU worked only {sensor.worked_for}s — never crossed the "
        f"{config.CREW_RENUDGE_VERDICT_TIMEOUT_S}s verdict window, so no pause was ever possible")
    # the premature operator-pause was NOT raised while the tail was changing
    assert not any("no verdict yet — needs operator" in e for e in events)


class CyclingTailDriver(GateChatterThenLateVerdictDriver):
    """A gate pane whose tail CYCLES a small set of spinner frames, each held for two polls — so
    consecutive captures of a BUSY pane are regularly IDENTICAL.

    This is not hypothetical: probing a REAL opencode pane mid-turn (run 2026-07-12_0003) showed
    the same tail fingerprint recur on consecutive samples (t=30s and t=33s of a running turn),
    because the spinner redraws a fixed frame set. An instantaneous "changed on THIS poll" liveness
    test therefore reads a working pane as frozen on exactly those polls."""
    def tail(self, role):
        self._ticks[role] = self._ticks.get(role, 0) + 1
        frame = (self._ticks[role] // 2) % 3          # each frame HELD for two consecutive polls
        return f"opencode\n· thinking\n> {['⬝⬝⬝', '⬝⬝■', '⬝■■'][frame]}"


def test_gate_cycling_tail_no_premature_operator_pause(env, monkeypatch):
    """A busy gate whose spinner REPEATS a frame between polls must still count as alive: the
    premature 'no verdict yet — needs operator' pause must NOT fire. Regression for the residual
    defect found by probing a live opencode pane — the guard tested liveness instantaneously, so a
    repeated spinner frame read as a frozen pane and false-flagged a working auditor."""
    eng, _drv, sensor, events = _late_gate_verdict_scenario(env, monkeypatch, "cyclingtail",
                                                            "2026-07-11_9206",
                                                            driver_cls=CyclingTailDriver)
    assert eng.run() == loop.SHIPPED
    assert sensor.worked_for > config.CREW_RENUDGE_VERDICT_TIMEOUT_S   # the pause arm WAS reached
    assert not any("no verdict yet — needs operator" in e for e in events), (
        "a repeated spinner frame was mistaken for a stalled gate")


def test_gate_cycling_tail_pauses_once_the_tail_truly_goes_stale(env, monkeypatch):
    """The liveness window must not become a blanket amnesty: with _TAIL_LIVENESS_S collapsed to 0
    (i.e. 'alive' requires a change on this exact poll — the OLD instantaneous rule) the very same
    cycling-spinner pane DOES get false-flagged. This pins the fix: it is the WINDOW, not the tail
    read, that saves the working gate — and a tail that stops changing for real still pauses."""
    monkeypatch.setattr(loop, "_TAIL_LIVENESS_S", 0.0)
    _eng, _drv, _sensor, events = _late_gate_verdict_scenario(env, monkeypatch, "stalecycle",
                                                              "2026-07-11_9207",
                                                              driver_cls=CyclingTailDriver)
    _eng.run()
    assert any("no verdict yet — needs operator" in e for e in events), (
        "with a zero liveness window the old instantaneous rule must reproduce the false pause")


def test_gate_guard_disabled_raises_premature_operator_pause(env, monkeypatch):
    """(c-CONTROL, mutation) — the SAME late-verdict gate input with the guard DISABLED must
    REPRODUCE the premature pause: a working auditor gets flagged 'needs operator' purely because
    its busy render never trips PROCESSING. The run still ships (the pause self-heals when the
    verdict lands), which is why the EVENT — not the outcome — is the assertion that pins the
    guard here."""
    monkeypatch.setattr(ConveyorLoop, "_tail_fp", lambda self, role: None)   # blind the loop
    eng, _drv, _sensor, events = _late_gate_verdict_scenario(env, monkeypatch, "gateoff",
                                                             "2026-07-11_9205")
    assert eng.run() == loop.SHIPPED                       # self-heals — but it cried wolf first
    assert any("no verdict yet — needs operator" in e for e in events), (
        "a blind loop should have raised the premature operator-pause on a working gate")


def test_lazy_spawn_first_turn_skips_prompt_but_renudge_net_rescues(env, monkeypatch):
    """A freshly LAZY-SPAWNED role's bootstrap carries its first turn, so the loop sends NO
    initial turn prompt (it used to land mid-work). The 120s delivery re-nudge stays armed:
    a fresh agent that stalls entry-less still gets the prompt once. A LATER rework turn of
    the same role is NOT fresh and gets its normal prompt immediately."""
    monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 10_000.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    slug, run_id = "freshspawn", "2026-07-11_9003"
    _write_card(ts, slug)
    _depart(env, slug, run_id)
    drv = ScriptDriver(run_id, {
        "CO": [("done", "done after the net re-delivered"), ("done", "rework done")],
        "AU": [("verdict", "NEEDS_FIX", "one more round"), ("verdict", "PASS", "ok")],
        "SU": [("verdict", "PASS", "ship")],
    })
    clock = FakeClock(step=1.0)
    times = []
    orig_nudge = drv.nudge
    def timed_nudge(role, text):
        times.append((role, clock.t, text))
        return orig_nudge(role, text)
    drv.nudge = timed_nudge
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv,
                       sensor=FakeSensor(), clock=clock, sleep=lambda *_: None)
    eng._fresh_spawn = {"CO"}                    # exactly as the lazy-spawn sites set it
    assert eng.run() == "shipped"
    co_turns = [(t, txt) for r, t, txt in times if r == "CO" and "Your turn" in txt]
    assert len(co_turns) == 2, f"expected net re-delivery + rework prompt, got {len(co_turns)}"
    # turn 1: NO initial send — the FIRST CO prompt is the 5s net re-delivery, not an eager one
    assert co_turns[0][0] >= 5.0, f"initial prompt was sent at t={co_turns[0][0]} despite fresh spawn"
    logtext = (runs.run_dir(run_id) / "log.md").read_text(encoding="utf-8")
    assert "re-delivering it once" in logtext    # the net fired (proof the initial send was skipped)
    assert not eng._fresh_spawn                  # flag consumed — rework turn ran the normal path


# ------------------------------- DEPARTURE-spawned first turn (the pane_handles seam)
# The lazy-spawn tests above set ``_fresh_spawn`` by hand, so they could not see the live defect:
# ``departure.depart_and_run`` PRE-spawns CO (roles=["CO"]) and hands the loop its handle at
# CONSTRUCTION, which took neither lazy-spawn path — ``_fresh_spawn`` stayed empty and the coder
# got a redundant turn prompt typed into its composer MID-WORK on every train run, minutes after a
# bootstrap that promised "no separate first turn prompt is coming" (sighting: run 2026-07-13_0013).
# These two drive the REAL seam: the handle map the loop is constructed with.

def _departed_loop(env, slug, run_id, drv, *, clock, roles=("CO",)):
    """A ConveyorLoop constructed the way ``departure.depart_and_run`` constructs it: the panes it
    pre-spawned are passed in as ``pane_handles``. ``transport=None`` ⇒ no lazy spawns, no
    autoclose — the handle map alone is what seeds freshness."""
    handles = {r: panes.PaneHandle(role=r, runtime="claude", session_id=f"sess-{r}",
                                   cwd=str(env / "wt")) for r in roles}
    return ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv,
                        sensor=FakeSensor(), clock=clock, sleep=lambda *_: None,
                        pane_handles=handles)


def test_departure_spawned_coder_gets_no_turn_prompt_on_its_first_turn(env, monkeypatch):
    """(a) The coder's departure bootstrap CARRIED its first turn, so the loop must type NOTHING
    into its pane for that turn. The coder works straight from the bootstrap and files its entry
    with no prompt at all (modeled by a sensor-driven SILENT worker — a nudge-driven one could not
    tell "prompted" from "not prompted"). AU/SU are untouched: not in the departure handle map, so
    they still get their normal turn prompts."""
    monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 10_000.0)      # the net must not mask (a)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 10_000.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    slug, run_id = "departfresh", "2026-07-14_9001"
    _write_card(ts, slug)
    _depart(env, slug, run_id)
    drv = ScriptDriver(run_id, {
        "AU": [("verdict", "PASS", "ok")],
        "SU": [("verdict", "PASS", "ship")],
    })
    # CO files its entry off the BOOTSTRAP, on a poll — never in response to a nudge.
    sensor = SilentWorkerSensor(runs.run_dir(run_id) / "bin", "CO",
                                ["done", "worked straight from the bootstrap"], after_polls=3)
    eng = _departed_loop(env, slug, run_id, drv, clock=FakeClock(step=1.0))
    eng.sensor = sensor
    assert eng.run() == loop.SHIPPED
    assert sensor.fired_at is not None, "the coder never filed — the scenario did not run"
    co_nudges = [c for c in drv.calls if c[0] == "CO"]
    assert co_nudges == [], f"the departure-spawned coder was prompted mid-work: {co_nudges}"
    # ...and the roles the loop did NOT pre-spawn are unchanged — they get their prompt as always.
    assert [r for r, _ in drv.calls] == ["AU", "SU"]
    assert all("Your turn" in txt for _r, txt in drv.calls)


def test_departure_spawned_coder_that_stalls_still_gets_exactly_one_renudge(env, monkeypatch):
    """(b) The 120s delivery net stays ARMED for a departure-fresh coder: one that shows no
    activity and files no entry still gets the turn prompt — exactly ONCE — and the run completes.
    Skipping the first send must not cost a stalled coder its rescue."""
    monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 10_000.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    slug, run_id = "departstall", "2026-07-14_9002"
    _write_card(ts, slug)
    _depart(env, slug, run_id)
    drv = ScriptDriver(run_id, {                 # CO only ever moves when it is nudged = stalled
        "CO": [("done", "done after the net re-delivered")],
        "AU": [("verdict", "PASS", "ok")],
        "SU": [("verdict", "PASS", "ship")],
    })
    clock = FakeClock(step=1.0)
    times = []
    orig_nudge = drv.nudge
    drv.nudge = lambda role, text: (times.append((role, clock.t, text)), orig_nudge(role, text))[1]
    eng = _departed_loop(env, slug, run_id, drv, clock=clock)
    assert eng.run() == loop.SHIPPED
    co_turns = [(t, txt) for r, t, txt in times if r == "CO" and "Your turn" in txt]
    assert len(co_turns) == 1, f"expected exactly ONE re-delivered prompt, got {len(co_turns)}"
    assert co_turns[0][0] >= 5.0, (
        f"prompt landed at t={co_turns[0][0]} — that is the eager first send, not the net")
    logtext = (runs.run_dir(run_id) / "log.md").read_text(encoding="utf-8")
    assert "re-delivering it once" in logtext     # the net fired = the initial send was skipped


def test_a_role_absent_from_the_departure_handles_is_not_marked_fresh(env):
    """(control / mutation guard) Seeding freshness from ``pane_handles`` must seed EXACTLY the
    roles that were pre-spawned. A loop constructed with NO handles (the all-lazy path) owes every
    role its normal turn prompt — if the seed ever widened to 'all roles', this goes red."""
    slug, run_id = "nohandles", "2026-07-14_9003"
    _write_card(ts, slug)
    _depart(env, slug, run_id)
    status, drv = _run(env, slug, run_id, {
        "CO": [("done", "implemented")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS", "ship")],
    })
    assert status == loop.SHIPPED
    assert [r for r, _ in drv.calls] == ["CO", "AU", "SU"]     # CO WAS prompted — nothing seeded


def test_blocker_before_su_spawn_lazy_spawns_the_judge(env, monkeypatch):
    """LIVE GAP (run 2026-07-12_0003): under lazy spawning a blocker raised before the SU's
    first pipeline turn found no judge pane, and the fail-safe ended the run TERMINALLY —
    the overrule lever could never fire for early blockers (0003's circular-gate blocker
    died unheard). The adjudication now lazy-spawns + joins the SU exactly like a pipeline
    turn; an OVERRULED ruling resumes the run and it ships."""
    slug, run_id = "earlyblock", "2026-07-12_9001"
    _write_card(ts, slug)
    _depart(env, slug, run_id)

    class NoSuDriver(ScriptDriver):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.su_spawned = False
            self.handles = {}

        def pane_exists(self, role):
            return True if role != "SU" else self.su_spawned

    drv = NoSuDriver(run_id, {
        "CO": [("blocker", "circular gate: the remaining criterion is the SU's own ship step"),
               ("done", "resumed after the overrule, work done")],
        "AU": [("verdict", "PASS", "clean")],
        "SU": [("adjudicate", "OVERRULED", "post-ship steps belong to the supervisor; proceed"),
               ("verdict", "PASS", "ship")],
    })

    class FakeHandle:
        def __init__(self, sid):
            self.session_id = sid

    spawned = {}

    def fake_spawn(role, card, ctx, transport, briefing_for=None):
        spawned["role"] = role
        drv.su_spawned = True
        return FakeHandle("fake-su-pane")

    monkeypatch.setattr(loop.panes, "spawn_and_brief_role", fake_spawn)

    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv,
                       sensor=FakeSensor(), clock=FakeClock(step=1.0), sleep=lambda *_: None,
                       transport=object(),
                       pane_handles={"CO": FakeHandle("co-pane"), "AU": FakeHandle("au-pane")})
    # SCAFFOLDING, not subject: CO/AU handles are here only to keep those two OFF the lazy-spawn
    # path so the SU's spawn is the only one this test observes. They are NOT freshly-bootstrapped
    # departure panes, so drop the freshness the constructor seeds from the handle map — this
    # harness's roles only act when nudged, and a fresh role is deliberately never nudged. The
    # SU's own spawn/adjudication path (the subject) is untouched by any of this.
    eng._fresh_spawn.clear()
    assert eng.run() == "shipped"
    assert spawned.get("role") == "SU", "the judge must be lazy-spawned for the adjudication"
    log_text = (runs.run_dir(run_id) / "log.md").read_text(encoding="utf-8")
    assert "lazy-spawning pane for SU (adjudication judge)" in log_text
    assert "OVERRULED" in log_text


def _judge_harness(env, monkeypatch, slug, run_id, *, stop_during_boot):
    _write_card(ts, slug)
    _depart(env, slug, run_id)

    class NoSuDriver(ScriptDriver):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.su_spawned = False
            self.handles = {}

        def pane_exists(self, role):
            return True if role != "SU" else self.su_spawned

    drv = NoSuDriver(run_id, {"CO": [("blocker", "need a decision")], "AU": [], "SU": []})

    class FakeHandle:
        def __init__(self, sid):
            self.session_id = sid

    spawned = []

    def fake_spawn(role, card, ctx, transport, briefing_for=None):
        spawned.append(role)
        if stop_during_boot:     # the operator presses ⏹ Stop & clear while the judge boots
            runs.request_stop(run_id, "⏹ Stopped by operator at 2026-10-02T17:00:00+03:00")
        drv.su_spawned = True
        return FakeHandle("su-pane")

    monkeypatch.setattr(loop.panes, "spawn_and_brief_role", fake_spawn)
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv,
                       sensor=FakeSensor(), clock=FakeClock(step=1.0), sleep=lambda *_: None,
                       transport=object(),
                       abort_check=lambda: runs.stop_requested(run_id),
                       abort_reason=lambda: runs.stop_reason(run_id),
                       pane_handles={"CO": FakeHandle("co-pane"), "AU": FakeHandle("au-pane")})
    eng._fresh_spawn.clear()
    return eng, spawned


def test_a_stop_while_the_judge_boots_keeps_the_operators_verdict(env, monkeypatch):
    """Audit 2026-10-02 (reproduced): ⏹ pressed while the SU judge was still booting for a
    BLOCKER — the aboard-wait bailed on the abort and the fail-safe ⛔'d the card with the
    BLOCKER's text, overwriting "⏹ Stopped by operator". The STOP's verdict now stands."""
    eng, spawned = _judge_harness(env, monkeypatch, "stopboot", "2026-10-02_9101",
                                  stop_during_boot=True)
    # the live aboard-wait gives up the moment it sees the STOP (loop._wait_role_aboard's
    # abort_check) — this harness's judge would otherwise "join" instantly
    eng._wait_role_aboard = lambda role: not runs.stop_requested("2026-10-02_9101")
    assert eng.run() == "blocked" and spawned == ["SU"]
    assert ts.read_card("stopboot")["verdict"].startswith("⏹ Stopped by operator")


def test_every_terminal_block_after_a_stop_carries_the_stop_verdict(env, monkeypatch):
    """Audit 2026-10-02 (repro F): with the judge's pane already up, a Stop & clear killed it
    mid-adjudication and the failed nudge ⛔'d the card with the BLOCKER text. Whatever path
    ends the run after a STOP (a failed nudge, a vanished pane, a boot that never joins),
    _terminal_block writes the STOP's verdict."""
    eng, _ = _judge_harness(env, monkeypatch, "stopany", "2026-10-02_9103", stop_during_boot=False)
    runs.request_stop("2026-10-02_9103", "⏹ Stopped by operator at 2026-10-02T17:02:00+03:00")
    eng._terminal_block("BLOCKER: need a decision")
    assert ts.read_card("stopany")["verdict"].startswith("⏹ Stopped by operator")


def test_a_stop_before_the_judge_boots_spawns_no_judge(env, monkeypatch):
    # ⏹ pressed the moment the card goes ⛔ for the BLOCKER — before the judge would boot
    eng, spawned = _judge_harness(env, monkeypatch, "stopfirst", "2026-10-02_9102",
                                  stop_during_boot=False)
    mirror = eng._mirror_block

    def mirror_then_stop(text):
        mirror(text)
        runs.request_stop("2026-10-02_9102", "⏹ Stopped by operator at 2026-10-02T17:01:00+03:00")

    eng._mirror_block = mirror_then_stop
    assert eng.run() == "blocked" and spawned == []
    assert ts.read_card("stopfirst")["verdict"].startswith("⏹ Stopped by operator")


# ============================== PROCESS-TREE LIVENESS (the static-tool-box defect, run …_0002)
# The screen lies in one specific way: a claude CLI running a LONG tool draws a running-tool box
# that does NOT animate. The coder ran 1933 tests (~15 min) inside one Bash call — PaneState said
# IDLE, the tail was byte-identical, and the engine blocked a working turn. The pane's PROCESS TREE
# is the signal that cannot be faked. These tests drive that exact shape.

class StaticToolBoxDriver(ScriptDriver):
    """claude mid-long-tool: a FROZEN tail (the static running-tool box) + a ``pane_busy`` seam.

    The tail seam exists and is READABLE — it simply never changes, which is precisely why the
    tail-change window (the previous liveness fix) cannot save this turn. ``pane_busy`` is the new
    seam :class:`loop.LiveDriver` implements over ``sensing.ProcActivity``; here it is scripted, so
    the loop's consumption of the signal is tested with zero real panes.

    ``busy`` is a bool, or a callable ``(poll_index) -> bool`` to model BURSTY work (real CPU dips
    below the threshold during I/O lulls — observed live on this very run's coder pane)."""
    def __init__(self, run_id, script, *, busy):
        super().__init__(run_id, script)
        self.busy = busy
        self.busy_polls = 0
        self.last_busy = False

    def tail(self, role):
        return "· Running… (esc to interrupt)\n  Bash(pytest -q)\n  ⎿ running…"   # byte-identical forever

    def pane_busy(self, role):
        self.busy_polls += 1
        b = self.busy
        self.last_busy = b(self.busy_polls) if callable(b) else b
        return self.last_busy

    def busy_note(self, role):
        return "0.97 cores across 6 procs" if self.last_busy else "0.01 cores across 2 procs"


def _static_tool_box_scenario(env, monkeypatch, slug, run_id, *, busy):
    """The live defect, reproduced: an always-IDLE pane with a FROZEN tail whose agent works
    silently for ~25 polls — far past BOTH the delivery re-nudge and the turn idle timeout.

    ``busy=True`` models the real case (a test suite burning CPU under the pane); ``busy=False`` is
    the same pane with a DEAD process tree — the control that must still time out exactly as before.
    Shared by both tests so they drive byte-identical input and differ ONLY in the new signal."""
    monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 3.0)          # fires fast if the pane reads dead
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 5.0)   # the OLD deadline the turn must outlive
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)  # isolate the IDLE timeout
    _write_card(ts, slug)
    _depart(env, slug, run_id)
    drv = StaticToolBoxDriver(run_id, {
        "CO": [],                                   # the nudge files NOTHING — the pane works silently
        "AU": [("verdict", "PASS", "ok")],
        "SU": [("verdict", "PASS", "ship it")],
    }, busy=busy)
    sensor = SilentWorkerSensor(runs.run_dir(run_id) / "bin", "CO",
                                ["done", "ran the full suite: 1933 passed"], after_polls=25)
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv, sensor=sensor,
                       clock=FakeClock(step=1.0), sleep=lambda *_: None)
    return eng, drv, sensor


def test_quiet_tail_but_busy_process_keeps_the_turn_alive_past_the_old_deadline(env, monkeypatch):
    """QUIET TAIL + ACTIVE PROCESS ⇒ the turn survives past the old deadline (the goal's case).

    Every screen signal reads dead (settled-IDLE + a byte-identical tail) while the agent runs a
    long tool. Only the process tree says otherwise — and that must be enough to keep the turn."""
    eng, drv, sensor = _static_tool_box_scenario(env, monkeypatch, "toolbox", "2026-07-13_9301",
                                                 busy=True)
    assert eng.run() == loop.SHIPPED, "a working pane behind a static tool box was killed"

    # The turn must really have OUTLIVED the old deadline, or it proves nothing about the signal.
    assert sensor.fired_at is not None, "the silent worker never finished — scenario is broken"
    assert sensor.worked_for > config.CREW_TURN_IDLE_TIMEOUT_S, (
        f"CO worked only {sensor.worked_for}s — never crossed the "
        f"{config.CREW_TURN_IDLE_TIMEOUT_S}s idle timeout, so the turn was never at risk")
    assert drv.busy_polls > 0, "the loop never consulted the pane_busy seam"

    logtext = (runs.run_dir("2026-07-13_9301") / "log.md").read_text(encoding="utf-8")
    assert "timeout" not in logtext.lower()               # never blocked a working turn
    assert "re-delivering it once" not in logtext         # never typed into the busy pane
    co_turns = [c for c in drv.calls if c[0] == "CO" and "Your turn" in c[1]]
    assert len(co_turns) == 1, f"the turn prompt was re-delivered into a working pane: {co_turns}"


def test_the_saved_turn_is_evidenced_in_the_run_log(env, monkeypatch):
    """The rescue must be VISIBLE: the run log says the tail was quiet but the pane was busy.

    Without this line a saved turn is indistinguishable from a turn that never stalled, and the
    next operator debugging a 15-minute tool call has nothing to read."""
    eng, _drv, _sensor = _static_tool_box_scenario(env, monkeypatch, "evidence", "2026-07-13_9302",
                                                   busy=True)
    assert eng.run() == loop.SHIPPED
    logtext = (runs.run_dir("2026-07-13_9302") / "log.md").read_text(encoding="utf-8")
    hits = [ln for ln in logtext.splitlines() if "turn extended" in ln]
    assert hits, f"no extension evidence in the run log:\n{logtext}"
    assert "coder tail quiet" in hits[0] and "but pane busy" in hits[0], hits[0]
    assert "0.97 cores across 6 procs" in hits[0], "the evidence must carry the actual reading"
    # It fires only ONCE per _PROC_EXTEND_NOTE_S — a long tool call leaves a trail, not a flood.
    assert len(hits) == 1, f"the extension note flooded the log ({len(hits)} lines)"


def test_quiet_tail_and_dead_process_still_times_out_exactly_as_before(env, monkeypatch):
    """QUIET TAIL + DEAD PROCESS ⇒ blocked, exactly as today (and the mutation CONTROL).

    Same input as the two tests above, with the ONE difference that the process tree is idle. The
    new signal must only ever SAVE a working pane — a dead one still dies on the old schedule, or
    the timeout has effectively been removed (the goal's explicit do-NOT). This also PINS the tests
    above to the signal: if the loop ever stops consuming ``pane_busy``, they go red while this
    stays green."""
    eng, drv, _sensor = _static_tool_box_scenario(env, monkeypatch, "deadproc", "2026-07-13_9303",
                                                  busy=False)
    assert eng.run() == loop.BLOCKED, "a genuinely stalled pane must still time out"
    card = ts.read_card("deadproc")
    assert card["status"] == "blocked"
    assert "timeout" in card["verdict"].lower()
    logtext = (runs.run_dir("2026-07-13_9303") / "log.md").read_text(encoding="utf-8")
    assert "turn extended" not in logtext, "a dead pane must never be reported as extended"


def test_bursty_work_that_dips_below_the_threshold_still_counts_as_alive(env, monkeypatch):
    """Real work is BURSTY. Sampling this run's own coder pane mid-suite read 0.30 cores, then 1.01,
    then dipped to 0.05 (an I/O lull between test phases) — a single poll of a genuinely working
    pane CAN fall under the busy line. So liveness is a WINDOW (``_PROC_LIVENESS_S``), not a
    per-poll test: a pane busy on only 1 poll in 5 must ride over the lulls and keep its turn."""
    _write_card(ts, "bursty")
    _depart(env, "bursty", "2026-07-13_9305")
    monkeypatch.setattr(loop, "_DELIVERY_RENUDGE_S", 3.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    drv = StaticToolBoxDriver("2026-07-13_9305", {
        "CO": [], "AU": [("verdict", "PASS", "ok")], "SU": [("verdict", "PASS", "ship it")],
    }, busy=lambda poll: poll % 5 == 1)          # busy on 1 poll in 5 — the other 4 are lulls
    sensor = SilentWorkerSensor(runs.run_dir("2026-07-13_9305") / "bin", "CO",
                                ["done", "suite green after a bursty run"], after_polls=25)
    eng = ConveyorLoop(card=ts.read_card("bursty"), ctx=_ctx(env, "2026-07-13_9305"), driver=drv,
                       sensor=sensor, clock=FakeClock(step=2.0), sleep=lambda *_: None)
    assert eng.run() == loop.SHIPPED, "a bursty (dipping) but working pane was killed"
    # The LULLS must really outlast the idle timeout, or the window was never what saved the turn.
    assert sensor.worked_for > config.CREW_TURN_IDLE_TIMEOUT_S


def test_the_liveness_window_still_closes_so_a_pane_that_dies_mid_turn_times_out(env, monkeypatch):
    """The window must not make a pane IMMORTAL: one that works, then dies, must still time out.

    Busy for the first 2 polls, dead forever after — once ``_PROC_LIVENESS_S`` lapses the pane is
    quiet on BOTH signals again and the idle timeout runs exactly as it always did."""
    _write_card(ts, "diedmid")
    _depart(env, "diedmid", "2026-07-13_9306")
    monkeypatch.setattr(loop, "_PROC_LIVENESS_S", 3.0)             # close the window fast in fake time
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 5.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    drv = StaticToolBoxDriver("2026-07-13_9306", {"CO": [], "AU": [], "SU": []},
                              busy=lambda poll: poll <= 2)         # works briefly, then dies
    eng = ConveyorLoop(card=ts.read_card("diedmid"), ctx=_ctx(env, "2026-07-13_9306"), driver=drv,
                       sensor=AlwaysIdleSensor(), clock=FakeClock(step=1.0), sleep=lambda *_: None)
    assert eng.run() == loop.BLOCKED, "the liveness window kept a DEAD pane alive forever"
    assert "timeout" in ts.read_card("diedmid")["verdict"].lower()


def test_busy_gate_with_a_frozen_tail_is_not_flagged_as_a_stalled_gate(env, monkeypatch):
    """The AUDITOR is the seat most likely to sit behind a static tool box (its job IS running the
    suite): a gate that chatters, then works silently with a frozen tail, must not trip the
    premature 'no verdict yet — needs operator' pause while its process tree is busy."""
    monkeypatch.setattr(config, "CREW_RENUDGE_VERDICT_TIMEOUT_S", 2.0)   # a REAL window to cross
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 10_000.0)    # isolate the PAUSE arm
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100_000.0)
    slug, run_id = "busygate", "2026-07-13_9304"
    _write_card(ts, slug)
    _depart(env, slug, run_id)

    class ChatteringBusyGateDriver(StaticToolBoxDriver):
        """The AU answers its turn prompt (and the verdict re-nudge) with CHATTER only; its verdict
        is filed LATE by the sensor while its tail stays frozen and its process tree stays busy."""
        def nudge(self, role, text):
            self.calls.append((role, text))
            if role == "AU":
                subprocess.run([str(self._bin / "auditor"), "log", "running the suite…"], check=True)
            else:
                self._respond(role)
            return {"ok": True, "sent": True}

    drv = ChatteringBusyGateDriver(run_id, {"CO": [("done", "done")],
                                            "SU": [("verdict", "PASS", "ship")]}, busy=True)
    sensor = SilentWorkerSensor(runs.run_dir(run_id) / "bin", "AU",
                                ["verdict", "PASS", "suite green"], after_polls=15)
    events = []
    eng = ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv, sensor=sensor,
                       clock=FakeClock(step=1.0), sleep=lambda *_: None, on_event=events.append)
    assert eng.run() == loop.SHIPPED
    assert sensor.worked_for > config.CREW_RENUDGE_VERDICT_TIMEOUT_S, (
        "the AU never crossed the verdict re-nudge window — the pause arm was never reached")
    assert not [e for e in events if "no verdict yet" in e], (
        f"a busy auditor was false-flagged as a stalled gate: {events}")


# --------------------------------- sensing.ProcActivity against the REAL process table (any OS)
#: Root programs for :func:`_tree` — Python, not bash, so the same trees run on macOS and Windows.
_SLEEP = "import time; time.sleep({})"
_EXIT = "pass"
#: The pane's own process sits BLOCKED in wait() while its CHILD saturates a core. The burner
#: stops by itself after 60 s: a child born after cleanup listed the tree must not spin forever.
_BURNING_CHILD = ("import subprocess, sys; subprocess.Popen([sys.executable, '-c', "
                  "'import time; end = time.monotonic() + 60\\nwhile time.monotonic() < end: pass'"
                  "]).wait()")


@contextlib.contextmanager
def _tree(code):
    """Run python ``code`` as a real process tree; yields the root pid.

    Always kills the WHOLE tree on exit — the CPU burner spawns a grandchild, and a leaked
    busy-loop would outlive the test run. psutil walks the tree, so no process group is needed."""
    proc = subprocess.Popen([sys.executable, "-c", code],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        yield proc.pid
    finally:
        try:
            kids = psutil.Process(proc.pid).children(recursive=True)
        except psutil.Error:
            kids = []                              # already gone (the exit case)
        for kid in kids:
            try:
                kid.kill()
            except psutil.Error:
                pass
        proc.kill()
        proc.wait()
        psutil.wait_procs(kids, timeout=5)


def _cores_over(pid, window=1.0):
    """Sample ProcActivity across a REAL window; returns (first_reading, second_reading, note)."""
    pa = sensing.ProcActivity()
    first = pa.busy(pid, time.monotonic())      # baseline only
    time.sleep(window)
    second = pa.busy(pid, time.monotonic())
    return first, second, pa.note(pid)


def test_procactivity_first_sample_only_baselines():
    """CPU ticks are cumulative — the first reading cannot be a RATE. It must be None ('no signal'),
    so the loop falls back to the screen rather than guessing on a half-read."""
    with _tree(_SLEEP.format(5)) as pid:
        assert sensing.ProcActivity().busy(pid, time.monotonic()) is None


def test_procactivity_sees_cpu_burned_by_a_DESCENDANT_not_just_the_root():
    """The real shape of the defect: the pane's own process (claude/bash) sits BLOCKED waiting while
    its CHILD (pytest) burns the CPU. The signal must walk the tree, not just read the root."""
    with _tree(_BURNING_CHILD) as pid:
        time.sleep(0.3)                                    # let the burner get going
        first, second, note = _cores_over(pid)
        assert first is None                               # first call only baselines
        assert second is True, f"a saturated descendant read as idle (note: {note!r})"
        assert "cores across" in note


def test_procactivity_idle_tree_is_not_busy():
    """A sleeping tree burns no CPU ⇒ not busy ⇒ a parked/dead pane still times out on schedule."""
    with _tree(_SLEEP.format(30)) as pid:
        time.sleep(0.3)
        first, second, _note = _cores_over(pid)
        assert first is None
        assert second is False


def test_procactivity_dead_pid_is_false_never_none():
    """A pane whose process is GONE must read False (definitively not working), NOT None — None
    means 'no signal' and would leave the pane's fate to the screen alone."""
    with _tree(_EXIT) as pid:
        time.sleep(0.2)
    pa = sensing.ProcActivity()                            # the tree is reaped by now
    assert pa.busy(pid, time.monotonic()) is False
    assert pa.busy(pid, time.monotonic() + 1.0) is False   # and stays False


def test_procactivity_threshold_comes_from_config(monkeypatch):
    """The busy line is a calibrated CONFIG knob (idle claude ≈0.013 cores; working ≈0.13-1.0), not
    a magic number buried in the loop — an operator can retune it without touching the engine."""
    monkeypatch.setattr(config, "CREW_PROC_BUSY_CORES", 999.0)
    with _tree(_BURNING_CHILD) as pid:
        time.sleep(0.3)
        first, second, _n = _cores_over(pid)               # threshold raised above any real load
        assert first is None
        assert second is False, "the threshold knob is not being honoured"


# ============================================ TRAINENG-02 / TRAINENG-03 — engine never dies on text
def test_su_pass_with_a_verdict_over_the_card_cap_still_ships(env):
    """A 9000-byte SU PASS used to raise InvalidField out of run(): card stuck in progress, the
    ship lost. The card mirror is now clipped to the cap; the run ships (TRAINENG-02)."""
    _write_card(ts, "longpass")
    _depart(env, "longpass", "2026-07-05_0901")
    status, _drv = _run(env, "longpass", "2026-07-05_0901", {
        "CO": [("done", "implemented")],
        "AU": [("verdict", "PASS", "é" * 4600)],
        "SU": [("verdict", "PASS", "branch-ready " + "x" * 9000)],
    })
    assert status == loop.SHIPPED
    card = ts.read_card("longpass")
    assert card["status"] == "shipped"
    assert len(card["verdict"].encode("utf-8")) <= ts.MAX_TEXT_LEN
    assert card["verdict"].endswith("[clipped — full text in the run log]")
    assert runs.read_run("2026-07-05_0901")["status"] == "shipped"


def test_au_needs_fix_with_a_verdict_over_the_card_cap_routes_back_and_ships(env):
    _write_card(ts, "longfix")
    _depart(env, "longfix", "2026-07-05_0902")
    status, drv = _run(env, "longfix", "2026-07-05_0902", {
        "CO": [("done", "v1"), ("done", "v2")],
        "AU": [("verdict", "NEEDS_FIX", "x" * 9000), ("verdict", "PASS")],
        "SU": [("verdict", "PASS", "branch-ready")],
    })
    assert status == loop.SHIPPED
    assert [r for r, _ in drv.calls] == ["CO", "AU", "CO", "AU", "SU"]


def test_terminal_blocker_with_a_reason_over_the_card_cap_blocks_cleanly(env):
    _write_card(ts, "longblock")
    _depart(env, "longblock", "2026-07-05_0903")
    status, _drv = _run(env, "longblock", "2026-07-05_0903", {
        "CO": [("blocker", "need sudo " + "y" * 9000)],
        "SU": [("adjudicate", "REAL", "real — " + "z" * 9000)],
    })
    assert status == loop.BLOCKED
    card = ts.read_card("longblock")
    assert card["status"] == "blocked"
    assert len(card["verdict"].encode("utf-8")) <= ts.MAX_TEXT_LEN
    assert "SU adjudicated: ADJUDICATION: REAL — real" in card["verdict"]  # ruling survives
    assert runs.read_run("2026-07-05_0903")["status"] == "blocked"


def test_an_undecodable_byte_in_log_md_does_not_kill_the_run(env):
    """An agent's byte-truncated em dash (b'\\xe2') in log.md must not raise out of the loop's
    per-poll log readers (TRAINENG-03)."""
    _write_card(ts, "badbyte")
    _depart(env, "badbyte", "2026-07-05_0904")
    with open(runs.log_path("2026-07-05_0904"), "ab") as fh:
        fh.write(b"[2026-07-05T00:00:01+03:00] Coder (coder): progress: ab \xe2\n")
    status, _drv = _run(env, "badbyte", "2026-07-05_0904", {
        "CO": [("done", "implemented")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS", "branch-ready")],
    })
    assert status == loop.SHIPPED


def test_clip_verdict_keeps_short_text_and_cuts_on_a_character_boundary():
    assert ts.clip_verdict("short") == "short"
    assert ts.clip_verdict(None) == ""
    out = ts.clip_verdict("€" * 5000)                  # 3-byte chars: the cut lands mid-char
    out.encode("utf-8")                                # still valid UTF-8
    assert len(out.encode("utf-8")) <= ts.MAX_TEXT_LEN
    assert "�" not in out
