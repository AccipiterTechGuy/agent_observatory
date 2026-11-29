"""conveyor_engine — HOLD (a blocker that waits for the operator) and RESUME (an ended run continues).

Run 2026-10-18_0008 is the case this file exists for: an auditor's ``BLOCKER: OPERATOR INPUT
REQUIRED`` was adjudicated REAL (only the operator could waive the card's own rule), the run ENDED,
and the operator's ``OPERATOR RULING`` seven hours later reached a supervisor pane that no loop was
driving any more. The card had to be landed by hand.

Same harness as ``test_conveyor_loop.py`` (imported from it, not copied): a throwaway store + run
dir, a ``FakeSensor`` that always reads settled-idle, and a ``ScriptDriver`` whose ``nudge`` makes
the addressed role post its scripted line through the REAL generated ``bin/<role>`` CLI, so
``normalize`` parses the log for real. Zero panes, zero ptyd, zero LLMs. The operator is scripted
through the loop's injectable ``sleep``: the HOLD wait polls, and the operator writes on poll N.
"""
from __future__ import annotations

import subprocess
import time

import pytest

from common.role_cli import role_command

import train_store as ts
from observatory import config
from conveyor_engine import briefings, loop, runs, sensing, transitions
from conveyor_engine.loop import ConveyorLoop
from test_conveyor_loop import (  # noqa: F401 — `env` is the shared fixture
    FakeClock, FakeSensor, ScriptDriver, _ctx, _depart, _run, _write_card, env)


# ============================================================ decision 1 — the third ruling
@pytest.mark.parametrize("text, kind", [
    ("ADJUDICATION: HOLD — may the 26 substituted cells stand?", "HOLD"),
    ("ADJUDICATION: HOLD (ruling goes to SU) — accept the merge?", "HOLD"),
    ("  ADJUDICATION: HOLD — leading whitespace still counts", "HOLD"),
    ("I would rule ADJUDICATION: HOLD here", None),             # a MENTION mid-sentence
    ("ADJUDICATION: HOLDING — not a ruling kind", None),
    ("ADJUDICATION: REAL — unchanged", "REAL"),
    ("ADJUDICATION: OVERRULED — unchanged", "OVERRULED"),
])
def test_parse_adjudication_knows_hold_leading_token_only(text, kind):
    assert sensing.parse_adjudication(text) == kind


@pytest.mark.parametrize("text, target", [
    ("ADJUDICATION: HOLD — default target", "CO"),
    ("ADJUDICATION: HOLD (ruling goes to CO) — explicit coder", "CO"),
    ("ADJUDICATION: HOLD (ruling goes to SU) — the supervisor lands it", "SU"),
    ("ADJUDICATION: HOLD — prose naming (ruling goes to SU) later is not a target", "CO"),
])
def test_hold_target_reads_the_to_flag_default_co(text, target):
    assert sensing.hold_target(text) == target


def test_blocker_hold_is_supervisor_only_and_emits_the_parsed_shape(env):
    rid = "2026-10-20_0101"
    runs.prepare_run(rid, card_slug="x", workspace=str(env / "wt"))
    binp = runs.run_dir(rid) / "bin"
    for tok in ("coder", "auditor"):
        r = subprocess.run([str(binp / tok), "blocker-hold", "nope"], capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == 2 and "supervisor-only" in r.stderr
    su = str(binp / "supervisor")
    # a bad target and an empty question are refused, nothing is logged
    for argv in ([su, "blocker-hold", "--to", "AU", "q"], [su, "blocker-hold"],
                 [su, "blocker-hold", "--to", "SU"]):
        r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == 2 and "usage: blocker-hold" in r.stderr
    assert "ADJUDICATION" not in runs.log_path(rid).read_text(encoding="utf-8")
    subprocess.run([su, "blocker-hold", "may the substitute cells stand?"], check=True)
    subprocess.run([su, "blocker-hold", "--to", "SU", "accept the merge order?"], check=True)
    text = runs.log_path(rid).read_text(encoding="utf-8")
    assert ("(supervisor): ADJUDICATION: HOLD (ruling goes to CO) — may the substitute cells "
            "stand?") in text
    assert "(supervisor): ADJUDICATION: HOLD (ruling goes to SU) — accept the merge order?" in text
    hit = sensing.scan_adjudication(runs.log_path(rid), -1)
    assert hit["kind"] == "HOLD" and sensing.hold_target(hit["text"]) == "CO"


def test_adjudication_prompt_names_three_outcomes_on_one_line(env):
    ctx = _ctx(env, "2026-10-20_0102")
    p = briefings.adjudication_prompt(ctx, "BLOCKER: OPERATOR INPUT\nREQUIRED")
    assert "\n" not in p
    assert "OPERATOR INPUT REQUIRED" in p
    for sub in ("blocker-real", "blocker-overruled", "blocker-hold [--to CO|SU]"):
        assert f"{role_command(ctx.run_dir, 'supervisor')} {sub}" in p
    assert "the run cannot succeed" in p                  # REAL
    assert "the blocker is false" in p                    # OVERRULED
    assert "an OPERATOR RULING can clear it" in p         # HOLD


def test_su_briefing_explains_hold(env):
    card = _write_card(ts, "holdbrief")
    md = briefings.render_su_briefing(card, _ctx(env, "2026-10-20_0103"), merge_enabled=False)
    assert f"{role_command('', 'supervisor')} blocker-hold [--to CO|SU]" in md
    assert "HOLD: it is real, but an operator" in md
    assert "A HOLD is not an overrule" in md
    assert "MAX ONE overrule per run" in md               # the REAL/OVERRULE text is still there


# ============================================================== the scripted operator + roles
class HoldDriver(ScriptDriver):
    """``ScriptDriver`` plus the HOLD-era moves. Extra step kinds:

    * ``("hold", "CO"|"SU", question)`` — the SU's ``blocker-hold [--to …]``;
    * ``("rule", text)`` — the OPERATOR's ruling, the exact documented door:
      ``bin/train --dir <run> --role operator --name Operator log "OPERATOR RULING …"``;
    * ``("question", text)`` — ``bin/<role> question``;
    * ``("seq", [step, step, …])`` — several moves in one turn (an eager role);
    * ``("as", ROLE, step)`` — another seat acts in the same instant (an eager judge)."""

    def _respond(self, role):
        actions = self.script.get(role)
        if not actions:
            return
        step = actions[0]
        if step[0] == "seq":
            actions.pop(0)
            for sub in step[1]:
                self.script[role].insert(0, sub)
                self._respond(role)
            return
        if step[0] in ("hold", "rule", "question"):
            actions.pop(0)
            self.act(role, step)
            return
        if step[0] == "as":                      # ("as", ROLE, step): another seat acts now
            actions.pop(0)
            self.script.setdefault(step[1], []).insert(0, step[2])
            self._respond(step[1])
            return
        super()._respond(role)

    def act(self, role, step):
        tok = runs.ROLE_TOKEN[role]
        if step[0] == "hold":
            subprocess.run([str(self._bin / tok), "blocker-hold", "--to", step[1], step[2]],
                           check=True)
        elif step[0] == "rule":
            operator_rules(self.run_id, step[1])
        elif step[0] == "question":
            subprocess.run([str(self._bin / tok), "question", step[1]], check=True)


def operator_rules(run_id, text):
    """The operator logs a ruling through the run's own dispatcher (role ``operator``)."""
    d = runs.run_dir(run_id)
    subprocess.run([str(d / "bin" / "train"), "--dir", str(d), "--role", "operator",
                    "--name", "Operator", "log", text], check=True)


class OperatorAt:
    """An injectable ``sleep`` that plays the operator: on the ``n``-th poll WHILE the run is
    HELD it calls ``act()`` (once). Every held poll first runs ``probe()`` (state snapshots)."""

    def __init__(self, run_id, act=None, *, n=3, probe=None):
        self.run_id, self.act, self.n, self.probe = run_id, act, n, probe
        self.held_polls = 0

    def __call__(self, *_a):
        if runs.is_held(self.run_id):
            self.held_polls += 1
            if self.probe:
                self.probe()
            if self.act is not None and self.held_polls == self.n:
                self.act()


def _engine(env, slug, run_id, drv, *, sleep, clock=None, on_event=None):
    return ConveyorLoop(card=ts.read_card(slug), ctx=_ctx(env, run_id), driver=drv,
                        sensor=FakeSensor(), clock=clock or time.time, sleep=sleep,
                        on_event=on_event)


# ================================================== decision 2 — what HOLD does (and its cap)
def test_hold_keeps_the_run_alive_card_waiting_lane_held_then_cap_is_terminal(env, monkeypatch):
    """SU HOLDs → the card is ⛔ ``WAITING FOR OPERATOR: <question>``, run.json is ``held``, the
    status file and /api/train/state show the lane HELD (its card as the running card); the loop
    polls with NO turn timeout (far past the 30s idle timeout) and only the operator-wait cap
    ends it — as a terminal block whose verdict says so."""
    import api.train as api_train
    from conveyor_engine import status as tstatus
    monkeypatch.setattr(config, "CREW_OPERATOR_WAIT_TIMEOUT_S", 400.0)   # >> the 30s idle timeout
    rid = "2026-10-20_0201"
    _write_card(ts, "waits")
    _depart(env, "waits", rid)
    q = "may the 26 substituted regression cells stand in for the lost YAMLs?"
    drv = HoldDriver(rid, {
        "CO": [("done", "implemented")],
        "AU": [("blocker", "OPERATOR INPUT REQUIRED — only the operator can waive decision 10")],
        "SU": [("hold", "CO", q)],
    })
    seen = []

    def probe():
        if seen:
            return
        card = ts.read_card("waits")
        lanes, _pending = api_train._lane_states(ts.list_cards())
        seen.append({"card": card, "run": runs.read_run(rid), "status": tstatus.build(1),
                     "lane": lanes[0]})

    sleeper = OperatorAt(rid, probe=probe)
    status = _engine(env, "waits", rid, drv, sleep=sleeper, clock=FakeClock(step=1.0)).run()
    assert seen, "the run was never observed HELD"
    snap = seen[0]
    assert snap["card"]["status"] == "blocked"
    assert snap["card"]["verdict"] == f"WAITING FOR OPERATOR: {q}"
    assert snap["run"]["status"] == "held"
    assert snap["run"]["hold"]["question"] == q and snap["run"]["hold"]["to"] == "CO"
    assert snap["status"]["held"] is True and snap["status"]["active_card"] == "waits"
    assert snap["status"]["held_cards"] == {"1": True}
    assert [c["held"] for c in snap["status"]["cards"]] == [True]
    assert snap["lane"]["running_card"] == "waits" and snap["lane"]["held"] is True
    assert snap["lane"]["departing"] is False
    # the wait outlived the 30s idle timeout many times over: the cap (400s) ended it
    assert sleeper.held_polls > 100
    assert status == loop.BLOCKED
    card = ts.read_card("waits")
    assert card["status"] == "blocked"
    assert "operator-wait cap" in card["verdict"] and q in card["verdict"]
    assert runs.read_run(rid)["status"] == "blocked"
    assert not tstatus.build(1)["held"]                   # ended: the lane is idle again
    # nobody was prompted while held: CO, AU, then the SU's one adjudication turn
    assert [r for r, _ in drv.calls] == ["CO", "AU", "SU"]


def test_stop_during_hold_ends_it_with_the_stop_verdict(env):
    rid = "2026-10-20_0202"
    _write_card(ts, "stopheld")
    _depart(env, "stopheld", rid)
    drv = HoldDriver(rid, {"CO": [("blocker", "needs the operator")],
                           "SU": [("hold", "CO", "which of A or B?")]})
    stopped = []
    eng = ConveyorLoop(card=ts.read_card("stopheld"), ctx=_ctx(env, rid), driver=drv,
                       sensor=FakeSensor(), clock=time.time,
                       sleep=OperatorAt(rid, lambda: stopped.append(1), n=2),
                       abort_check=lambda: bool(stopped),
                       abort_reason=lambda: "⏹ Stopped by operator")
    assert eng.run() == loop.BLOCKED
    assert ts.read_card("stopheld")["verdict"] == "⏹ Stopped by operator"
    assert runs.read_run(rid)["status"] == "blocked"


def test_held_run_whose_driver_died_is_ended_blocked_by_the_startup_sweep(env, monkeypatch):
    """Held is a LIVE state. After an observatory restart nothing polls for the ruling, so the
    startup sweep ends a held run with no live lock ``blocked`` — resumable — and says so."""
    from conveyor_engine import autofeed, status as tstatus
    rid = "2026-10-20_0203"
    _write_card(ts, "deadhold")
    _depart(env, "deadhold", rid)
    transitions.block("deadhold", "WAITING FOR OPERATOR: pick one")
    runs.set_hold(rid, {"question": "pick one", "to": "CO", "grant": 3, "index": 4},
                  status=runs.HELD)
    assert tstatus.build(1)["held"] is True
    lines = []
    autofeed._orphan_sweep(lines.append)
    assert runs.read_run(rid)["status"] == "blocked"
    assert "driver died" in ts.read_card("deadhold")["verdict"]
    assert any("lost its driver" in ln for ln in lines)
    assert tstatus.build(1)["held"] is False


# ============================================ decision 3 — an OPERATOR RULING resumes the HOLD
_Q = "may the 26 substituted Card 32 cells stand in for the 13 lost YAMLs?"
_RULING = "OPERATOR RULING (card 40): ACCEPTED — the 26 substituted cells stand; land it."


def test_hold_then_ruling_resumes_at_the_coder_with_the_ruling_verbatim_and_ships(env):
    rid = "2026-10-20_0301"
    _write_card(ts, "rules")
    _depart(env, "rules", rid)
    drv = HoldDriver(rid, {
        "CO": [("done", "implemented"), ("done", "applied the operator ruling")],
        "AU": [("blocker", "OPERATOR INPUT REQUIRED"), ("verdict", "PASS")],
        "SU": [("hold", "CO", _Q), ("verdict", "PASS", "branch-ready")],
    })
    statuses = []

    def on_event(text):
        statuses.append((text, ts.read_card("rules")["status"]))

    sleeper = OperatorAt(rid, lambda: operator_rules(rid, _RULING), n=5)
    status = _engine(env, "rules", rid, drv, sleep=sleeper, on_event=on_event).run()
    assert status == loop.SHIPPED
    assert ts.read_card("rules")["status"] == "shipped"
    # routing: CO → AU(blocker) → SU(HOLD) → [operator] → CO(ruling) → AU(PASS) → SU(PASS)
    assert [r for r, _ in drv.calls] == ["CO", "AU", "SU", "CO", "AU", "SU"]
    co_resume = [t for r, t in drv.calls if r == "CO"][1]
    assert _RULING in co_resume                           # VERBATIM
    assert _Q in co_resume
    # card: ⛔ while held → 🚂 when the ruling lands → ✅
    held_i = next(i for i, (t, _st) in enumerate(statuses) if t.startswith("HOLD —"))
    assert statuses[held_i][1] == "blocked"
    ruled_i = next(i for i, (t, _st) in enumerate(statuses) if t.startswith("OPERATOR RULING"))
    assert ruled_i > held_i and statuses[ruled_i][1] == "in_progress"
    hold = runs.get_hold(rid)
    assert hold["to"] == "CO" and hold["ruling_index"] > hold["index"] > hold["grant"]
    assert sleeper.held_polls == 5                        # it really waited for the operator


def test_hold_to_su_ruling_goes_to_the_supervisor_whose_pass_ships(env):
    rid = "2026-10-20_0302"
    _write_card(ts, "tosu")
    _depart(env, "tosu", rid)
    drv = HoldDriver(rid, {
        "CO": [("done", "implemented")],
        "AU": [("blocker", "needs the operator's go on the merge order")],
        "SU": [("hold", "SU", "merge before or after card 41?"),
               ("verdict", "PASS", "merged per the operator ruling")],
    })
    ruling = "OPERATOR RULING: merge after card 41."
    status = _engine(env, "tosu", rid, drv,
                     sleep=OperatorAt(rid, lambda: operator_rules(rid, ruling), n=2)).run()
    assert status == loop.SHIPPED
    # nobody else was prompted: the ruling went straight to the SU, whose PASS shipped
    assert [r for r, _ in drv.calls] == ["CO", "AU", "SU", "SU"]
    assert ruling in drv.calls[-1][1]


def test_the_0008_replay_su_reads_the_ruling_and_files_needs_fix_which_routes_to_the_coder(env):
    """Run 2026-10-18_0008, step 3, now with a loop listening: the SU pane reads the ruling and
    files NEEDS_FIX (a merge conflict) BEFORE the engine prompts it. That verdict counts — it is
    past the ruling — so the SU is not asked twice, and it routes to the coder as normal."""
    rid = "2026-10-20_0303"
    _write_card(ts, "replay")
    _depart(env, "replay", rid)
    drv = HoldDriver(rid, {
        "CO": [("done", "card 40 implemented"), ("done", "rebased onto main, conflict fixed")],
        "AU": [("blocker", "OPERATOR INPUT REQUIRED; no coder work remains"), ("verdict", "PASS")],
        "SU": [("hold", "SU", _Q), ("verdict", "PASS", "pushed abc1234 — landed")],
    })

    def operator_then_su():
        operator_rules(rid, _RULING)
        subprocess.run([str(runs.run_dir(rid) / "bin" / "supervisor"), "verdict", "NEEDS_FIX",
                        "gates clear; landing blocked by a merge conflict"], check=True)

    status = _engine(env, "replay", rid, drv, sleep=OperatorAt(rid, operator_then_su, n=3)).run()
    assert status == loop.SHIPPED
    # CO, AU(blocker), SU(HOLD) · [ruling + SU NEEDS_FIX, unprompted] · CO, AU(PASS), SU(PASS)
    assert [r for r, _ in drv.calls] == ["CO", "AU", "SU", "CO", "AU", "SU"]
    assert _RULING not in drv.calls[3][1]                     # the SU already acted on the ruling


def test_a_ruling_written_before_the_hold_prompt_is_seen_at_once(env):
    """The T4a.2 race, HOLD edition: the judge HOLDs and the operator rules in the same instant
    as the blocker — before the engine typed the adjudication prompt. Rulings count from the
    blocker entry, so the run resumes without a single held poll."""
    rid = "2026-10-20_0304"
    _write_card(ts, "eager")
    _depart(env, "eager", rid)
    drv = HoldDriver(rid, {
        "CO": [("done", "implemented"), ("done", "applied the ruling")],
        "AU": [("seq", [("blocker", "OPERATOR INPUT REQUIRED"),
                        ("as", "SU", ("hold", "CO", _Q)),
                        ("rule", _RULING)]),
               ("verdict", "PASS")],
        # the judge already ruled, so it answers the (late) adjudication prompt with a note
        "SU": [("log", "already ruled: HOLD"), ("verdict", "PASS", "branch-ready")],
    })
    sleeper = OperatorAt(rid)
    assert _engine(env, "eager", rid, drv, sleep=sleeper).run() == loop.SHIPPED
    assert sleeper.held_polls == 0
    assert _RULING in [t for r, t in drv.calls if r == "CO"][1]


def test_a_blocker_after_a_resumed_hold_gets_a_normal_adjudication_turn(env):
    """A HOLD is not an overrule: after it resumes, a second blocker is adjudicated (here
    OVERRULED) instead of going terminal with "no second adjudication"."""
    rid = "2026-10-20_0305"
    _write_card(ts, "twice")
    _depart(env, "twice", rid)
    drv = HoldDriver(rid, {
        "CO": [("blocker", "which schema, v1 or v2?"), ("blocker", "frivolous second blocker"),
               ("done", "done per both rulings")],
        "AU": [("verdict", "PASS")],
        "SU": [("hold", "CO", "v1 or v2?"), ("adjudicate", "OVERRULED", "the spec says v2"),
               ("verdict", "PASS", "ok")],
    })
    status = _engine(env, "twice", rid, drv,
                     sleep=OperatorAt(rid, lambda: operator_rules(rid, "OPERATOR RULING: v2"),
                                      n=1)).run()
    assert status == loop.SHIPPED
    assert [r for r, _ in drv.calls] == ["CO", "SU", "CO", "SU", "CO", "AU", "SU"]


@pytest.mark.parametrize("who, text", [
    ("coder", "OPERATOR RULING: I rule for myself"),          # not the operator
    ("operator", "the operator says OPERATOR RULING later"),  # not the leading token
])
def test_only_a_leading_operator_ruling_from_the_operator_resumes(env, monkeypatch, who, text):
    monkeypatch.setattr(config, "CREW_OPERATOR_WAIT_TIMEOUT_S", 60.0)
    rid = "2026-10-20_0306"
    _write_card(ts, "fake")
    _depart(env, "fake", rid)
    drv = HoldDriver(rid, {"CO": [("blocker", "needs the operator")],
                           "SU": [("hold", "CO", "A or B?")]})
    d = runs.run_dir(rid)

    def write():
        if who == "operator":
            operator_rules(rid, text)
        else:
            subprocess.run([str(d / "bin" / "coder"), "log", text], check=True)

    status = _engine(env, "fake", rid, drv, sleep=OperatorAt(rid, write, n=2),
                     clock=FakeClock(step=1.0)).run()
    assert status == loop.BLOCKED
    assert "operator-wait cap" in ts.read_card("fake")["verdict"]


# ----------------------------------------------------------------- trainctl rule (the CLI door)
@pytest.fixture
def cli(env, monkeypatch):
    """``train_cli`` over a TestClient of the real app (lifespan never entered) on the same
    throwaway store/run dirs as the loop tests."""
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(env / "operator_settings.yaml"))
    import app as appmod
    import train_cli
    from starlette.testclient import TestClient
    tc = TestClient(appmod.app)

    class _NoCtx:
        def __enter__(self):
            return tc

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(train_cli, "_client", lambda *a, **k: _NoCtx())
    return train_cli


def _cli(cli, argv):
    import io
    from contextlib import redirect_stderr, redirect_stdout
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def test_trainctl_rule_appends_exactly_one_operator_ruling_and_says_what_happens(cli, env):
    rid = "2026-10-20_0307"
    _write_card(ts, "ruleme")
    _depart(env, "ruleme", rid)
    runs.set_hold(rid, {"question": "A or B?", "to": "SU"}, status=runs.HELD)
    before = runs.log_path(rid).read_text(encoding="utf-8").count("\n")
    code, out, err = _cli(cli, ["rule", "ruleme", "B, and ship it"])
    assert code == 0, err
    text = runs.log_path(rid).read_text(encoding="utf-8")
    assert text.count("\n") == before + 1
    assert text.rstrip().endswith("Operator (operator): OPERATOR RULING (ruleme): B, and ship it")
    hit = sensing.operator_rulings_after(runs.log_path(rid), -1)
    assert [h["text"] for h in hit] == ["OPERATOR RULING (ruleme): B, and ship it"]
    assert "resumes at the supervisor" in out
    # an ended run: logged, and the CLI points at `trainctl resume`
    runs.set_status(rid, "blocked")
    code, out, _ = _cli(cli, ["rule", "ruleme", "OPERATOR RULING: also C"])
    assert code == 0 and "trainctl resume ruleme" in out
    assert runs.log_path(rid).read_text(encoding="utf-8").rstrip().endswith(
        "(operator): OPERATOR RULING: also C")                  # no doubled token


def test_trainctl_rule_refusals(cli, env):
    _write_card(ts, "neverran")
    code, _o, err = _cli(cli, ["rule", "neverran", "x"])
    assert code == 1 and "never departed" in err
    code, _o, err = _cli(cli, ["rule", "nosuchcard", "x"])
    assert code == 1 and "no card" in err
    rid = "2026-10-20_0308"
    _write_card(ts, "gone")
    _depart(env, "gone", rid)
    runs.set_status(rid, "shipped")
    code, _o, err = _cli(cli, ["rule", "gone", "x"])
    assert code == 1 and "already SHIPPED" in err
    code, _o, err = _cli(cli, ["rule", "gone", " "])
    assert code == 1


# ================================================ decision 4 — RESUME an ENDED blocked run
def _git(*argv, cwd):
    subprocess.run(["git", *argv], cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8")


def _ended_run(env, slug, rid, lines, *, hold=None, panes=None):
    """A card whose last run ENDED blocked, on a REAL git worktree + branch (the resume never
    creates either, so the checks need real ones). ``lines`` are ``(role_token, text)`` log
    entries written through the run's own bin scripts after all three roles joined."""
    repo = env / f"repo_{slug}"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m",
         "base", cwd=repo)
    wt = repo / ".train-worktrees" / rid
    _git("worktree", "add", "-q", "-b", f"train/{rid}", str(wt), cwd=repo)
    _write_card(ts, slug)
    transitions.depart(slug, rid)
    transitions.block(slug, "BLOCKER: something — SU adjudicated: ADJUDICATION: REAL — x")
    runs.prepare_run(rid, card_slug=slug, workspace=str(wt), status="blocked",
                     branch=f"train/{rid}", repo_root=str(repo))
    d = runs.run_dir(rid)
    for tok in ("coder", "auditor", "supervisor"):
        subprocess.run([str(d / "bin" / tok), "join"], check=True)
    for tok, text in lines:
        if tok == "operator":
            operator_rules(rid, text)
        else:
            subprocess.run([str(d / "bin" / tok), "log", text], check=True)
    if hold is not None:
        runs.set_hold(rid, hold)
    if panes is not None:
        runs.set_panes(rid, panes)
    return wt


def _resume(env, slug, drv, *, sleep=lambda *_: None, live_ids=frozenset(), transport=None):
    from conveyor_engine import resume
    plan = resume.claim_resume(slug)
    handles = resume.attach_panes(plan, live_ids=set(live_ids))
    try:
        return plan, resume.drive(plan, driver=drv, transport=transport, pane_handles=handles,
                                  sensor=FakeSensor(), sleep=sleep, merge_enabled=False)
    finally:
        from conveyor_engine import runlock
        runlock.release(plan.run_id, plan.lane)


def test_resume_from_su_needs_fix_continues_at_the_coder_on_the_same_run_and_ships(env):
    rid = "2026-10-20_0401"
    wt = _ended_run(env, "endfix", rid, [
        ("coder", "DONE: implemented"),
        ("auditor", "DECISION: PASS — fine"),
        ("supervisor", "DECISION: NEEDS_FIX — landing blocked by a merge conflict with main"),
    ])
    drv = HoldDriver(rid, {"CO": [("done", "rebased, conflict fixed")],
                           "AU": [("verdict", "PASS")],
                           "SU": [("verdict", "PASS", "branch-ready")]})
    plan, status = _resume(env, "endfix", drv)
    assert (plan.role, plan.reason) == ("CO", "the supervisor's NEEDS_FIX")
    assert status == loop.SHIPPED
    assert ts.read_card("endfix")["status"] == "shipped"
    assert [r for r, _ in drv.calls] == ["CO", "AU", "SU"]
    assert "landing blocked by a merge conflict with main" in drv.calls[0][1]   # verbatim
    # the SAME run: one run dir, its worktree, its branch — never a new run or worktree
    assert runs.list_run_ids() == [rid]
    assert ts.read_card("endfix")["crew_id"] == rid
    run = runs.read_run(rid)
    assert run["status"] == "shipped" and run["workspace"] == str(wt)
    assert run["branch"] == f"train/{rid}"
    assert "RESUMED by the operator" in runs.log_path(rid).read_text(encoding="utf-8")


def test_resume_from_an_operator_ruling_goes_to_the_role_the_hold_named(env):
    """The 0008 shape: the run ended (here: a HOLD whose cap ran out) and the operator ruled
    afterwards. The resume delivers the ruling verbatim to the HOLD's --to role."""
    rid = "2026-10-20_0402"
    ruling = "OPERATOR RULING (card 40): ACCEPTED — the substituted cells stand."
    _ended_run(env, "endrule", rid, [
        ("auditor", "BLOCKER: OPERATOR INPUT REQUIRED"),
        ("supervisor", "ADJUDICATION: HOLD (ruling goes to SU) — may the cells stand?"),
        ("operator", ruling),
    ], hold={"question": "may the cells stand?", "to": "SU", "grant": 4, "index": 5})
    drv = HoldDriver(rid, {"SU": [("verdict", "PASS", "landed per the operator ruling")]})
    plan, status = _resume(env, "endrule", drv)
    assert (plan.role, plan.reason) == ("SU", "an OPERATOR RULING")
    assert status == loop.SHIPPED
    assert [r for r, _ in drv.calls] == ["SU"]
    assert ruling in drv.calls[0][1]


def test_resume_with_nothing_actionable_asks_the_supervisor_to_recheck(env):
    rid = "2026-10-20_0403"
    _ended_run(env, "endnone", rid, [
        ("coder", "DONE: implemented"),
        ("auditor", "DECISION: NEEDS_FIX — one test red"),          # routed …
        ("coder", "BLOCKER: cannot reach the package index"),       # … then the run ended here
        ("supervisor", "ADJUDICATION: REAL — needs network"),
    ])
    drv = HoldDriver(rid, {"SU": [("verdict", "PASS", "re-checked: green")]})
    plan, status = _resume(env, "endnone", drv)
    assert plan.role == "SU" and "nothing actionable" in plan.reason
    assert status == loop.SHIPPED
    assert [r for r, _ in drv.calls] == ["SU"]
    assert "Re-check the branch against the whole goal and file your verdict" in drv.calls[0][1]


def test_resume_re_attaches_live_panes_and_re_spawns_a_gone_one_with_its_briefing(env, monkeypatch):
    """CO's pane is alive → re-attached and prompted; AU's is gone → re-spawned (its bootstrap
    carries the turn) and must post a FRESH join before its turn counts."""
    rid = "2026-10-20_0404"
    _ended_run(env, "panes", rid, [("supervisor", "DECISION: NEEDS_FIX — add the missing test")],
               panes={"CO": "sid-co", "AU": "sid-au-dead", "SU": "sid-su"})
    drv = HoldDriver(rid, {"CO": [("done", "test added")], "AU": [("verdict", "PASS")],
                           "SU": [("verdict", "PASS", "ok")]})
    drv.handles = {}
    alive = {"sid-co", "sid-su"}
    drv.pane_exists = lambda role: drv.pane_id(role) in alive or role in drv.handles
    drv.pane_id = lambda role: {"CO": "sid-co", "SU": "sid-su"}.get(role, f"new-{role}")
    spawned, booting = [], []

    def fake_spawn(role, card, ctx, transport, briefing_for=None):
        spawned.append((role, briefing_for(role, card, ctx)))
        alive.add(f"new-{role}")
        d = runs.run_dir(rid)
        subprocess.run([str(d / "bin" / runs.ROLE_TOKEN[role]), "join"], check=True)
        booting.append(role)                   # the bootstrap IS its turn: it acts once booted
        return panes_mod.PaneHandle(role=role, runtime="claude", session_id=f"new-{role}", cwd="")

    def boot_then_act(*_a):                    # a real pane answers AFTER the turn began
        while booting:
            drv._respond(booting.pop(0))

    from conveyor_engine import panes as panes_mod
    monkeypatch.setattr(loop.panes, "spawn_and_brief_role", fake_spawn)
    plan, status = _resume(env, "panes", drv, sleep=boot_then_act, live_ids=alive,
                           transport=object())
    assert status == loop.SHIPPED, runs.log_path(rid).read_text(encoding="utf-8")
    assert [r for r, _b in spawned] == ["AU"]                 # only the gone seat
    assert "briefing_auditor.md" in spawned[0][1]            # spawned WITH its briefing
    assert [r for r, _ in drv.calls] == ["CO", "SU"]         # AU's turn rode its bootstrap
    assert runs.read_run(rid)["panes"]["AU"] == "new-AU"
    text = runs.log_path(rid).read_text(encoding="utf-8")
    assert "panes re-attached: CO, SU" in text


def test_resume_clears_an_earlier_stop_marker(env):
    rid = "2026-10-20_0405"
    _ended_run(env, "stopped", rid, [("supervisor", "DECISION: NEEDS_FIX — finish it")])
    runs.request_stop(rid, "⏹ Stopped by operator")
    drv = HoldDriver(rid, {"CO": [("done", "finished")], "AU": [("verdict", "PASS")],
                           "SU": [("verdict", "PASS", "ok")]})
    _plan, status = _resume(env, "stopped", drv)
    assert status == loop.SHIPPED and not runs.stop_requested(rid)


# ------------------------------------------------------------------- resume refusals
def test_resume_refused_when_the_run_is_not_blocked(env):
    from conveyor_engine import resume
    rid = "2026-10-20_0410"
    _ended_run(env, "notblocked", rid, [])
    for status, says in (("running", "still running"), ("held", "HELD for the operator"),
                         ("shipped", "already SHIPPED")):
        runs.set_status(rid, status)
        with pytest.raises(resume.ResumeRefused, match=says):
            resume.claim_resume("notblocked")
    _write_card(ts, "fresh")
    with pytest.raises(resume.ResumeRefused, match="never departed"):
        resume.claim_resume("fresh")


def test_resume_refused_when_the_worktree_or_branch_is_gone(env):
    import shutil
    from conveyor_engine import resume
    rid = "2026-10-20_0411"
    wt = _ended_run(env, "gonewt", rid, [])
    shutil.rmtree(wt)
    with pytest.raises(resume.ResumeRefused, match="worktree is gone"):
        resume.claim_resume("gonewt")
    rid2 = "2026-10-20_0412"
    _ended_run(env, "gonebr", rid2, [])
    data = runs.read_run(rid2)
    runs.write_run_json(rid2, card_slug="gonebr", workspace=data["workspace"],
                        status="blocked", branch="train/no-such-branch")
    with pytest.raises(resume.ResumeRefused, match="branch is gone"):
        resume.claim_resume("gonebr")


def test_resume_refused_when_the_lane_is_busy(env):
    from conveyor_engine import resume, runlock
    rid = "2026-10-20_0413"
    _ended_run(env, "busy", rid, [])
    assert runlock.acquire("2026-10-20_0999", 1, card_slug="other")    # a live run on lane 1
    try:
        with pytest.raises(resume.ResumeRefused, match="lane 1 is busy"):
            resume.claim_resume("busy")
    finally:
        runlock.release("2026-10-20_0999", 1)
    _write_card(ts, "running-card", status="in_progress")
    with pytest.raises(resume.ResumeRefused, match="running-card is IN PROGRESS"):
        resume.claim_resume("busy")


def test_resume_refused_while_an_observatory_restart_is_pending(env):
    from conveyor_engine import restart_queue, resume, runlock
    rid = "2026-10-20_0414"
    _ended_run(env, "pending", rid, [])
    restart_queue.request("2026-10-20_0998")
    with pytest.raises(resume.ResumeRefused, match="observatory restart is pending"):
        resume.claim_resume("pending")
    assert runlock.peek(1) is None                         # a refusal claims nothing


def test_resume_takes_the_lane_lock_so_a_second_resume_is_refused(env):
    from conveyor_engine import resume, runlock
    rid = "2026-10-20_0415"
    _ended_run(env, "once", rid, [])
    plan = resume.claim_resume("once")
    try:
        assert runlock.peek(1)["run_id"] == rid and runlock.claimed_by("once")
        with pytest.raises(resume.ResumeRefused, match="lane 1 is busy"):
            resume.claim_resume("once")
    finally:
        runlock.release(plan.run_id, plan.lane)


def test_trainctl_resume_refusal_and_start(cli, env, monkeypatch):
    """The CLI door: a refusal is printed with its rule (exit 1); an accepted resume answers at
    once with where it resumes, and the run is driven off-thread (stubbed here)."""
    from conveyor_engine import resume
    code, _o, err = _cli(cli, ["resume", "nosuch"])
    assert code == 1 and "no card" in err
    rid = "2026-10-20_0416"
    _ended_run(env, "viacli", rid, [("supervisor", "DECISION: NEEDS_FIX — fix it")])
    runs.set_status(rid, "shipped")
    code, _o, err = _cli(cli, ["resume", "viacli"])
    assert code == 1 and "already SHIPPED" in err
    runs.set_status(rid, "blocked")
    driven = []
    monkeypatch.setattr(resume, "run_claimed", lambda plan, audit=None: driven.append(plan.run_id))
    code, out, err = _cli(cli, ["resume", "viacli"])
    assert code == 0, err
    assert f"resumed run {rid} on lane 1 at the coder" in out
    assert "the supervisor's NEEDS_FIX" in out
    from conveyor_engine import runlock
    runlock.release(rid, 1)                                # the stub never drove (or released)


def test_a_re_spawned_resume_seat_gets_the_verdict_in_its_bootstrap(env, monkeypatch):
    """Every pane is gone: the resumed coder is re-spawned, and since its bootstrap carries the
    turn (no separate prompt), the verdict it resumes from rides the bootstrap verbatim."""
    from conveyor_engine import panes as panes_mod
    rid = "2026-10-20_0406"
    _ended_run(env, "allgone", rid, [("supervisor", "DECISION: NEEDS_FIX — README is stale")],
               panes={"CO": "dead-co", "AU": "dead-au", "SU": "dead-su"})
    drv = HoldDriver(rid, {"CO": [("done", "README updated")], "AU": [("verdict", "PASS")],
                           "SU": [("verdict", "PASS", "ok")]})
    drv.handles = {}
    drv.pane_exists = lambda role: role in drv.handles
    briefs, booting = {}, []

    def fake_spawn(role, card, ctx, transport, briefing_for=None):
        briefs[role] = briefing_for(role, card, ctx)
        subprocess.run([str(runs.run_dir(rid) / "bin" / runs.ROLE_TOKEN[role]), "join"],
                       check=True)
        booting.append(role)
        return panes_mod.PaneHandle(role=role, runtime="claude", session_id=f"new-{role}", cwd="")

    def boot_then_act(*_a):
        while booting:
            drv._respond(booting.pop(0))

    monkeypatch.setattr(loop.panes, "spawn_and_brief_role", fake_spawn)
    _plan, status = _resume(env, "allgone", drv, sleep=boot_then_act, transport=object())
    assert status == loop.SHIPPED
    assert sorted(briefs) == ["AU", "CO", "SU"]
    assert "README is stale" in briefs["CO"] and "briefing_coder.md" in briefs["CO"]
    assert "RESUMED" not in briefs["AU"] and "RESUMED" not in briefs["SU"]
    assert drv.calls == []                              # every turn rode its seat's bootstrap


def test_python_m_conveyor_engine_resume_refuses_with_exit_3(env, capsys):
    from conveyor_engine import __main__ as cli_main
    _write_card(ts, "neverran2")
    assert cli_main.main(["--resume", "neverran2"]) == 3
    assert "REFUSING to resume" in capsys.readouterr().err


# ========================================= decision 5 — an operator QUESTION holds, never loops
@pytest.mark.parametrize("text, yes", [
    ("QUESTION: OPERATOR: may I drop the 13 lost YAMLs?", True),
    ("QUESTION:OPERATOR: tight spacing", True),
    ("  QUESTION: OPERATOR: leading whitespace", True),
    ("QUESTION: Operator exception needed (decision 10)", False),   # 0008's words — no prefix
    ("QUESTION: which flag does the spec mean?", False),            # an ordinary question
    ("I will ask QUESTION: OPERATOR: later", False),                # a mention
])
def test_is_operator_question_leading_tokens_only(text, yes):
    assert sensing.is_operator_question(text) is yes


def test_question_dash_dash_operator_emits_the_prefix(env):
    rid = "2026-10-20_0501"
    runs.prepare_run(rid, card_slug="x", workspace=str(env / "wt"))
    co = str(runs.run_dir(rid) / "bin" / "coder")
    r = subprocess.run([co, "question", "--operator"], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 2 and "usage: question --operator" in r.stderr
    subprocess.run([co, "question", "--operator", "may I drop the lost YAMLs?"], check=True)
    subprocess.run([co, "question", "an ordinary one"], check=True)
    text = runs.log_path(rid).read_text(encoding="utf-8")
    assert "(coder): QUESTION: OPERATOR: may I drop the lost YAMLs?" in text
    assert "(coder): QUESTION: an ordinary one" in text
    hit = sensing.scan_operator_question(runs.log_path(rid), -1)
    assert hit["role"] == "coder"
    assert sensing.operator_question_text(hit["text"]) == "may I drop the lost YAMLs?"


def test_a_coders_operator_question_holds_instead_of_looping_then_the_ruling_resumes_it(env):
    """0008's step 1, fixed: the coder asks the operator and hands off in the same breath. The
    run HOLDS on the question (the auditor is never sent round the loop), and the ruling comes
    back to the coder, whose next DONE goes on to AU and SU as normal."""
    rid = "2026-10-20_0502"
    _write_card(ts, "asks")
    _depart(env, "asks", rid)
    q = "decision 10 needs an exception: may 26 substituted cells stand?"
    drv = HoldDriver(rid, {
        "CO": [("seq", [("question", f"OPERATOR: {q}"), ("done", "all but decision 10")]),
               ("done", "decision 10 per the ruling")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS", "ok")],
    })
    seen = []
    sleeper = OperatorAt(rid, lambda: operator_rules(rid, "OPERATOR RULING: yes, they stand"),
                         n=2, probe=lambda: seen.append(ts.read_card("asks")["verdict"]))
    status = _engine(env, "asks", rid, drv, sleep=sleeper).run()
    assert status == loop.SHIPPED
    assert seen and seen[0] == f"WAITING FOR OPERATOR: {q}"
    assert [r for r, _ in drv.calls] == ["CO", "CO", "AU", "SU"]   # no AU lap around the question
    assert "OPERATOR RULING: yes, they stand" in drv.calls[1][1]
    assert runs.get_hold(rid)["source"] == "question"


@pytest.mark.parametrize("asker, back_to", [("AU", "CO"), ("SU", "SU")])
def test_a_gates_operator_question_holds_and_the_ruling_goes_to_the_right_seat(env, asker, back_to):
    rid = "2026-10-20_0503" if asker == "AU" else "2026-10-20_0504"
    slug = f"gate-asks-{asker.lower()}"
    _write_card(ts, slug)
    _depart(env, slug, rid)
    script = {"CO": [("done", "implemented"), ("done", "per the ruling")],
              "AU": [("verdict", "PASS"), ("verdict", "PASS")],
              "SU": [("verdict", "PASS", "ok")]}
    script[asker].insert(0, ("question", "OPERATOR: merge now or wait for card 41?"))
    drv = HoldDriver(rid, script)
    status = _engine(env, slug, rid, drv, sleep=OperatorAt(
        rid, lambda: operator_rules(rid, "OPERATOR RULING: wait for card 41"), n=1)).run()
    assert status == loop.SHIPPED
    calls = [r for r, _ in drv.calls]
    first_after_hold = calls[calls.index(asker) + 1]
    assert first_after_hold == back_to
    log_text = runs.log_path(rid).read_text(encoding="utf-8")
    assert "routing back to coder (rework" not in log_text      # a held question is no rework
    assert "HOLD — the run WAITS FOR THE OPERATOR" in log_text


def test_an_ordinary_question_keeps_todays_routing(env):
    """Unchanged: an auditor's plain QUESTION routes back to the coder as rework, no HOLD."""
    rid = "2026-10-20_0505"
    _write_card(ts, "plainq")
    _depart(env, "plainq", rid)
    drv = HoldDriver(rid, {"CO": [("done", "v1"), ("done", "v2 answers it")],
                           "AU": [("question", "which flag does the spec mean?"),
                                  ("verdict", "PASS")],
                           "SU": [("verdict", "PASS", "ok")]})
    status = _engine(env, "plainq", rid, drv, sleep=OperatorAt(rid)).run()
    assert status == loop.SHIPPED
    assert [r for r, _ in drv.calls] == ["CO", "AU", "CO", "AU", "SU"]
    text = runs.log_path(rid).read_text(encoding="utf-8")
    assert "QUESTION from auditor — routing back to coder (rework #1)" in text
    assert "HOLD" not in text and runs.get_hold(rid) == {}


# ============================== rework #1 — the auditor's three resume findings (regressions)
def test_resume_refused_when_the_card_now_rides_another_lane(env):
    """P1: the card was moved to lane 2 (supported move APIs) after its lane-1 run ended, and lane
    2 is busy. The resume must refuse — never take lane 1's lock for a card that now rides lane
    2, never put a second card IN PROGRESS there — and change nothing."""
    from conveyor_engine import resume, runlock
    rid = "2026-10-20_0601"
    _ended_run(env, "lanemoved", rid, [("supervisor", "DECISION: NEEDS_FIX — finish it")])
    ts.set_lanes(2)
    ts.move_card("lanemoved", status="on_rails", lane=2)
    ts.move_card("lanemoved", status="blocked", by="engine")
    _write_card(ts, "otherlive", status="in_progress")
    ts.update_card("otherlive", lane=2)
    assert runlock.acquire("2026-10-20_0999", 2, card_slug="otherlive")
    try:
        before = {c["slug"]: (c["status"], c.get("lane")) for c in ts.list_cards()}
        with pytest.raises(resume.ResumeRefused, match="on lane 2 now, but run .* rode lane 1"):
            resume.claim_resume("lanemoved")
        assert {c["slug"]: (c["status"], c.get("lane")) for c in ts.list_cards()} == before
        assert runlock.peek(1) is None                           # lane 1 was never claimed
        assert runlock.peek(2)["run_id"] == "2026-10-20_0999"    # lane 2's lock untouched
        assert runs.read_run(rid)["status"] == "blocked"
    finally:
        runlock.release("2026-10-20_0999", 2)
    # same refusal with lane 2 idle: a resume never drives another lane
    with pytest.raises(resume.ResumeRefused, match="never drives another lane"):
        resume.claim_resume("lanemoved")


@pytest.mark.parametrize("damage, says", [
    ("switch", "has unrelated checked out, not the run's branch"),
    ("detach", "has a detached HEAD"),
    ("replace", "belongs to another repository|is not the top of a git worktree"),
    ("subdir", "is not the top of a git worktree"),
])
def test_resume_refused_when_the_worktree_is_not_the_runs_own(env, damage, says):
    """P1: the worktree must be the run's OWN worktree with the run's branch checked out. A
    switched branch, a detached HEAD, a directory replaced by another repo, or a recorded path
    that is merely inside some checkout are refused — and nothing is checked out or created."""
    import shutil
    from conveyor_engine import resume, runlock
    rid = "2026-10-20_0602"
    wt = _ended_run(env, "wtdamaged", rid, [("supervisor", "DECISION: NEEDS_FIX — x")])
    if damage == "switch":
        _git("switch", "-q", "-c", "unrelated", cwd=wt)
    elif damage == "detach":
        _git("checkout", "-q", "--detach", cwd=wt)
    elif damage == "replace":
        shutil.rmtree(wt)
        wt.mkdir()
        _git("init", "-q", "-b", f"train/{rid}", cwd=wt)
        _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m",
             "impostor", cwd=wt)
    else:                                   # the recorded workspace is a folder INSIDE the worktree
        (wt / "sub").mkdir()
        data = runs.read_run(rid)
        runs.write_run_json(rid, card_slug="wtdamaged", workspace=str(wt / "sub"),
                            status="blocked", branch=data["branch"], repo_root=data["repo_root"])
    head_before = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"],
                                 capture_output=True, text=True, encoding="utf-8").stdout
    with pytest.raises(resume.ResumeRefused, match=says):
        resume.claim_resume("wtdamaged")
    assert runlock.peek(1) is None
    assert subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"],
                          capture_output=True, text=True, encoding="utf-8").stdout == head_before
    assert ts.read_card("wtdamaged")["status"] == "blocked"


def test_resume_keeps_the_runs_spent_overrule(env):
    """P2: MAX ONE overrule per RUN — a resume is the same run. History: a blocker OVERRULED
    (accepted by the engine), a second blocker ruled REAL, then the SU's NEEDS_FIX. The resumed
    coder files a third blocker: it goes TERMINAL with no second adjudication; the SU is never
    asked and no second OVERRULED is accepted."""
    rid = "2026-10-20_0603"
    _ended_run(env, "spent", rid, [
        ("coder", "BLOCKER: first"),
        ("supervisor", "ADJUDICATION: OVERRULED — the spec answers it"),
        ("coder", "BLOCKER: second"),
        ("supervisor", "ADJUDICATION: REAL — needs a human"),
        ("supervisor", "DECISION: NEEDS_FIX — finish the rest"),
    ])
    drv = HoldDriver(rid, {"CO": [("blocker", "third")],
                           "SU": [("adjudicate", "OVERRULED", "again?"), ("verdict", "PASS", "x")],
                           "AU": [("verdict", "PASS")]})
    plan, status = _resume(env, "spent", drv)
    assert plan.overruled is True
    assert status == loop.BLOCKED
    assert [r for r, _ in drv.calls] == ["CO"]
    assert "no second adjudication" in ts.read_card("spent")["verdict"]
    text = runs.log_path(rid).read_text(encoding="utf-8")
    assert text.count("ADJUDICATION: OVERRULED") == 1


def test_resume_keeps_the_spent_overrule_from_the_engines_acceptance_line(env):
    """The engine's own acceptance line is the primary record of a spent overrule."""
    from conveyor_engine import resume
    rid = "2026-10-20_0604"
    _ended_run(env, "spentsys", rid, [("supervisor", "DECISION: NEEDS_FIX — x")])
    assert resume.overrule_spent(rid) is False
    runs.append_log(rid, "conveyor", "system",
                    "SU overruled the blocker — resuming from the coder with the ruling: y")
    assert resume.overrule_spent(rid) is True


def test_a_resumed_hold_leaves_the_overrule_unspent(env):
    """A HOLD never spends the overrule — after resuming a run whose history holds only a HOLD,
    a new blocker gets a normal adjudication and an OVERRULED is accepted (once)."""
    rid = "2026-10-20_0605"
    _ended_run(env, "heldonly", rid, [
        ("auditor", "BLOCKER: OPERATOR INPUT REQUIRED"),
        ("supervisor", "ADJUDICATION: HOLD (ruling goes to CO) — A or B?"),
        ("operator", "OPERATOR RULING: B"),
    ], hold={"question": "A or B?", "to": "CO", "grant": 3, "index": 4})
    drv = HoldDriver(rid, {"CO": [("blocker", "frivolous"), ("done", "B, done")],
                           "AU": [("verdict", "PASS")],
                           "SU": [("adjudicate", "OVERRULED", "the ruling covers it"),
                                  ("verdict", "PASS", "ok")]})
    plan, status = _resume(env, "heldonly", drv)
    assert plan.overruled is False
    assert status == loop.SHIPPED
    assert [r for r, _ in drv.calls] == ["CO", "SU", "CO", "AU", "SU"]


def test_resume_from_an_engine_error_ruling_never_pastes_the_guard_dump(env):
    """Run 2026-11-18_0048: an ENGINE ERROR's hold "question" is the guard's screen dump. Pasted
    into the resumed role's turn it made a 1,638-char turn agy's box could not show whole."""
    rid = "2026-10-20_0409"
    ruling = "OPERATOR RULING (rf7): engine error fixed, do the rework."
    dump = "pop-up guard: the coder pane — refused: the pane shows: ⏎ ── ⏎ > Your turn on"
    _ended_run(env, "enginerr", rid, [("operator", ruling)],
               hold={"question": dump, "to": "CO", "grant": 4, "index": 1, "source": "popup"})
    drv = HoldDriver(rid, {"CO": [("done", "reworked")], "AU": [("verdict", "PASS")],
                           "SU": [("verdict", "PASS", "branch-ready")]})
    plan, status = _resume(env, "enginerr", drv)
    assert (plan.role, plan.reason) == ("CO", "an OPERATOR RULING")
    turn = drv.calls[0][1]
    assert ruling in turn and "ENGINE ERROR" in turn
    assert dump not in turn and "pop-up guard" not in turn


def test_resume_from_an_engine_error_on_the_auditor_starts_at_the_auditor(env):
    """Run 2026-11-18_0048: the guard stopped the AUDITOR's turn; the resume went to the coder
    first (only CO and SU were accepted as a hold's target), which redid its finished turn."""
    rid = "2026-10-20_0410"
    ruling = "OPERATOR RULING (au): engine error fixed, re-audit the rework."
    _ended_run(env, "auerr", rid, [("coder", "DONE: reworked"), ("operator", ruling)],
               hold={"question": "pop-up guard: the auditor pane", "to": "AU", "grant": 4,
                     "index": 2, "source": "popup"})
    drv = HoldDriver(rid, {"AU": [("verdict", "PASS")],
                           "SU": [("verdict", "PASS", "branch-ready")]})
    plan, status = _resume(env, "auerr", drv)
    assert plan.role == "AU"
    assert status == loop.SHIPPED
    assert [r for r, _ in drv.calls] == ["AU", "SU"]
    assert ruling in drv.calls[0][1]
