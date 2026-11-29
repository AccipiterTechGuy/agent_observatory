"""THE DEPARTURE GATE — no train leaves the rails while another one is LANDING.

THE SIGHTING THIS LOCKS DOWN (live, 2026-07-13): with autofeed ON and two sealed cards queued,
run 0011 SHIPPED at 17:49:41 → autofeed departed run 0012 at 17:49 (the loop releases the run
lock AT the ship) → 0011's supervisor, still landing, deploy-restarted the observatory at
17:51:18 → 0012's in-memory conveyor engine died before its first pane was recorded → the new
obs flagged the card ⛔ "orphaned by observatory restart". Every ship killed the next run BY
CONSTRUCTION; only hand-feeding cards one at a time had hidden it.

The gate (:mod:`conveyor_engine.landing`) holds a departure while any OTHER run is inside its
LANDING WINDOW — shipped, panes not yet closed, within the PANE AUTOCLOSE ceiling — and departs
by itself the moment that window clears. The supervisor ends the window EARLY by signing its
landing off (``bin/supervisor landed`` → the ``.landed`` marker), which is what makes the gap
between trains the actual landing time instead of the ceiling.

Everything here is DETERMINISTIC and OFFLINE: the autofeed tick is called directly (never its
asyncio wrapper), ``depart_and_run`` is monkeypatched to a recorder (no panes, no ptyd, no
LLMs), and the store / run dirs / lock / status file / settings YAML all live in tmp paths.
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import subprocess
import time

import pytest

from common.role_cli import role_command
import yaml
from starlette.testclient import TestClient

import train_store as ts
from conveyor_engine import autofeed, briefings, landing, panes, runlock, runs, settings

_ENV_DOORS = ("OBSERVATORY_TRAIN_AUTOFEED", "OBSERVATORY_TRAIN_AUTOCLOSE_PANES",
              "OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN")

#: The tests' "now" — anchored to the real clock because the gate reads ``time.time()`` when no
#: ``now`` is passed (an autofeed tick does exactly that), and it stats run.json mtimes.
NOW = time.time()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Throwaway train store + tmp run-dir root + tmp lock/status/settings, every door cleared."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_STATUS_FILE", str(tmp_path / "train_status.json"))
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "operator_settings.yaml"))
    for k in _ENV_DOORS:
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    import operator_settings.store as op_store
    importlib.reload(op_store)
    importlib.reload(ts)
    return tmp_path


@pytest.fixture(autouse=True)
def _no_real_ptyd(monkeypatch):
    """Every landing-gate test is deterministic and OFFLINE — never let ``open_panes`` reach a
    real ptyd (this host may well have one live on the default port). Default: the query
    "fails" (the FAIL-SAFE branch), which reproduces this whole file's PRE-T4c behavior —
    every recorded-and-unclosed pane counts as open — so none of the existing assertions here
    had to change. The T4c tests below override this per-test to exercise the other branches."""
    monkeypatch.setattr(landing.ptyd_client, "list_sessions_checked", lambda: None)


def _card(slug, *, status="on_rails", repo_path="~/x", order=0.0, track=None):
    ts._cards_dir().mkdir(parents=True, exist_ok=True)
    card = {
        "slug": slug, "title": slug, "status": status, "sealed": True, "track": track,
        "repo_path": repo_path, "order": order, "verdict": "", "crew_id": "",
        "loadout": {"SU": {"agent": "claude", "model": "opus", "effort": "high"},
                    "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
                    "AU": {"agent": "codex", "model": "auto", "effort": "auto"}},
        "created_at": "2026-07-13T00:00:00+03:00", "updated_at": "2026-07-13T00:00:00+03:00",
    }
    ts._card_file(slug).write_text(json.dumps(card), encoding="utf-8")
    return ts.read_card(slug)


def _landing_run(run_id, *, minutes_ago=0.5, panes_map=None, closed=None, stamp=True,
                 status="shipped", card_slug="shipped-card"):
    """A run dir in (or out of) its LANDING WINDOW: shipped ``minutes_ago`` with open panes."""
    runs.prepare_run(run_id, card_slug=card_slug, workspace="/wt", status="departing")
    if panes_map is None:
        panes_map = {"SU": f"sid-SU-{run_id}", "CO": f"sid-CO-{run_id}", "AU": f"sid-AU-{run_id}"}
    if panes_map:
        runs.set_panes(run_id, panes_map)
    runs.set_status(run_id, status)
    if stamp:
        when = dt.datetime.fromtimestamp(NOW - minutes_ago * 60.0).astimezone()
        runs.set_shipped_at(run_id, when.isoformat(timespec="seconds"))
    for role in (closed or []):
        runs.mark_pane_closed(run_id, role)
    return run_id


@pytest.fixture
def departs(monkeypatch):
    """Records every departure the tick makes instead of spawning anything."""
    calls = []
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, on_event=None, **kw:
                            calls.append((card.get("slug"), run_id)) or ("shipped", run_id))
    return calls


# =============================================================== the gate: HOLD while landing
def test_gate_holds_while_a_run_is_shipped_with_panes_open(env, monkeypatch, departs):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    repo = env / "repo"; repo.mkdir()
    _card("next-card", repo_path=str(repo))
    _landing_run("2026-07-13_0011", minutes_ago=0.5)          # shipped 30s ago, 3 panes open

    hold = landing.landing_hold(now=NOW)
    assert hold is not None
    assert hold["run_id"] == "2026-07-13_0011"
    assert hold["waiting_on"] == ["supervisor", "coder", "auditor"]

    state = autofeed.AutofeedState(swept=True)
    assert autofeed.tick_once(state, audit=lambda _t: None) is None      # HELD — no departure
    assert departs == []
    assert ts.read_card("next-card")["status"] == "on_rails"             # card kept its place
    assert runlock.peek() is None                                        # nothing was claimed


def test_gate_opens_when_the_shipped_runs_panes_close(env, monkeypatch, departs):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    repo = env / "repo"; repo.mkdir()
    _card("next-card", repo_path=str(repo))
    _landing_run("2026-07-13_0011", minutes_ago=0.5, closed=["SU", "CO", "AU"])

    assert landing.landing_hold(now=NOW) is None                # panes all closed → window over
    state = autofeed.AutofeedState(swept=True)
    assert autofeed.tick_once(state, audit=lambda _t: None) is not None
    assert [slug for slug, _ in departs] == ["next-card"]


def test_the_sign_off_marker_alone_never_opens_the_gate(env):
    """AUDIT 2026-07-13_0014 (auditor NEEDS_FIX #1): a ``.landed`` marker is NOT a gate bypass.

    The rails open when the panes are CLOSED — never merely because the supervisor wrote a marker
    while SU/CO/AU are still on screen. That state (open panes + open gate) is exactly the one
    that orphans the next run."""
    _landing_run("2026-07-13_0011", minutes_ago=0.5)
    runs.mark_landed("2026-07-13_0011")                         # SU: `bin/supervisor landed`
    hold = landing.landing_hold(now=NOW)
    assert hold is not None                                     # STILL HELD — panes are open
    assert hold["waiting_on"] == ["supervisor", "coder", "auditor"]


def test_the_sign_off_opens_the_gate_by_CLOSING_the_panes_early(env, monkeypatch, departs):
    """The SU's early release, end to end: sign-off → the sweep closes the panes on THIS tick
    (not at the ceiling) → the panes are recorded closed → the gate opens. The marker's whole
    job is to make the close happen early; the CLOSE is what opens the rails."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    repo = env / "repo"; repo.mkdir()
    _card("next-card", repo_path=str(repo))
    _landing_run("2026-07-13_0011", minutes_ago=1.0)            # 14 min of grace still to run

    state = autofeed.AutofeedState(swept=True, transport=_FakeTransport(), sensor=_FakeSensor())
    assert autofeed.tick_once(state, audit=lambda _t: None) is None      # held; sweep closes nothing
    assert state.transport.closed_ids == []
    assert departs == []

    runs.mark_landed("2026-07-13_0011")                         # SU: `bin/supervisor landed`
    run_id = autofeed.tick_once(state, audit=lambda _t: None)   # the SAME tick: close, then depart
    assert len(state.transport.closed_ids) == 3                 # panes really were closed…
    assert set(runs.read_run("2026-07-13_0011")["panes_closed"]) == {"SU", "CO", "AU"}
    assert landing.landing_hold(now=NOW) is None                # …which is what opened the gate
    assert run_id is not None
    assert [slug for slug, _ in departs] == ["next-card"]


def test_gate_opens_at_the_autoclose_ceiling_for_a_stuck_landing(env, monkeypatch, departs):
    """A landing that never signs off (and never closes its panes) must NOT freeze the board:
    the PANE AUTOCLOSE timer — the ONE timer — is the fallback ceiling."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    repo = env / "repo"; repo.mkdir()
    _card("next-card", repo_path=str(repo))
    _landing_run("2026-07-13_0011", minutes_ago=16.0)           # default ceiling is 15 min

    assert settings.autoclose_delay_minutes() == 15
    assert landing.landing_hold(now=NOW) is None                # ceiling passed → never blocks
    state = autofeed.AutofeedState(swept=True)
    assert autofeed.tick_once(state, audit=lambda _t: None) is not None
    assert [slug for slug, _ in departs] == ["next-card"]


def test_ceiling_follows_the_settings_delay(env, monkeypatch):
    """The gate reads the SAME timer the operator tunes — no second knob."""
    _landing_run("2026-07-13_0011", minutes_ago=20.0)
    assert landing.landing_hold(now=NOW) is None                # past the 15-min default
    settings.set_autoclose_delay_minutes(45)                    # operator widens the ONE timer
    assert landing.landing_hold(now=NOW)["run_id"] == "2026-07-13_0011"
    settings.set_autoclose_delay_minutes(0)                     # 0 ⇒ no landing window at all
    assert landing.landing_hold(now=NOW) is None


# ================================================================ the gate: NO hold otherwise
def test_no_gate_when_the_board_is_idle(env, monkeypatch, departs):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    repo = env / "repo"; repo.mkdir()
    _card("next-card", repo_path=str(repo))
    assert landing.landing_hold(now=NOW) is None                # no runs at all
    state = autofeed.AutofeedState(swept=True)
    assert autofeed.tick_once(state, audit=lambda _t: None) is not None
    assert [slug for slug, _ in departs] == ["next-card"]


def test_a_blocked_run_is_not_a_landing(env):
    """An ENDED run lands nothing — its SU never merged, no restart is coming from it. This is
    what keeps real ⛔ blocks flowing by track instead of freezing the whole board."""
    _landing_run("2026-07-13_0011", minutes_ago=0.5, status="blocked", stamp=False)
    assert landing.landing_hold(now=NOW) is None


def test_regression_a_running_run_with_open_panes_holds_the_board(env):
    """THE 2026-07-19 RESTART HOLE (run 0006 → 0007). A run whose SU is mid-landing is still
    ``running`` — the deploy-restart it fires wipes the run lock, the orphan sweep flips its
    card ⛔, and the picker's lenient track rule frees every other lane. The gate must hold on
    the ACTIVE run's open panes, status-blind, or the next card departs INTO the landing."""
    _landing_run("2026-07-19_0006", minutes_ago=0.5, status="running", stamp=False)
    hold = landing.landing_hold(now=NOW)
    assert hold is not None
    assert hold["run_id"] == "2026-07-19_0006"
    assert hold["waiting_on"] == ["supervisor", "coder", "auditor"]
    assert hold["seconds_left"] is None                         # active window has no ceiling
    assert "ACTIVE" in landing.hold_line(hold)                  # and says so loudly


def test_a_departing_run_with_open_panes_holds_the_board(env):
    """``departing`` is as ACTIVE as ``running`` — a restart mid-spawn leaves the same hole."""
    _landing_run("2026-07-19_0006", minutes_ago=0.5, status="departing", stamp=False)
    assert landing.landing_hold(now=NOW) is not None


def test_a_running_run_whose_panes_are_closed_does_not_hold(env):
    """The panes are the WHOLE window for an active run — recorded closed ⇒ nothing landing."""
    _landing_run("2026-07-19_0006", minutes_ago=0.5, status="running", stamp=False,
                 closed=["SU", "CO", "AU"])
    assert landing.landing_hold(now=NOW) is None


def test_a_running_runs_hold_survives_an_old_run_json_mtime(env):
    """The incident's second half: 0006 ran 3h and nothing writes run.json mid-run, so the
    mtime prefilter alone would drop exactly the run the gate exists to see. The newest run
    ids are considered UNCONDITIONALLY — an active run is necessarily among them — and the
    active window has no mtime/ceiling bound."""
    import os
    _landing_run("2026-07-19_0006", minutes_ago=0.5, status="running", stamp=False)
    old = NOW - 3 * 3600
    os.utime(runs.run_json_path("2026-07-19_0006"), (old, old))  # run.json 3h stale
    hold = landing.landing_hold(now=NOW)
    assert hold is not None
    assert hold["run_id"] == "2026-07-19_0006"


def test_an_unstamped_shipped_run_never_holds_the_board(env):
    """Fail-OPEN: a legacy/unreadable run.json (no shipped_at) must not freeze the rails forever."""
    _landing_run("2026-07-13_0011", stamp=False)
    assert landing.landing_hold(now=NOW) is None


def test_a_run_with_no_recorded_panes_never_holds(env):
    _landing_run("2026-07-13_0011", minutes_ago=0.5, panes_map={})
    assert landing.landing_hold(now=NOW) is None                # nothing open ⇒ nothing landing


def test_a_corrupt_run_json_does_not_freeze_the_board(env):
    _landing_run("2026-07-13_0011", minutes_ago=0.5)
    runs.run_json_path("2026-07-13_0011").write_text("{not json", encoding="utf-8")
    assert landing.landing_hold(now=NOW) is None                # skipped, never fatal


# ============================================================== the LOUD holding line (once)
def test_hold_is_announced_loudly_once_then_clears_loudly(env, monkeypatch, departs):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    repo = env / "repo"; repo.mkdir()
    _card("next-card", repo_path=str(repo))
    _landing_run("2026-07-13_0011", minutes_ago=0.5)

    audited = []
    state = autofeed.AutofeedState(swept=True)
    autofeed.tick_once(state, audit=audited.append)
    autofeed.tick_once(state, audit=audited.append)             # same hold — must NOT re-log
    holds = [a for a in audited if "holding:" in a]
    assert len(holds) == 1
    assert "2026-07-13_0011" in holds[0]
    assert "is landing" in holds[0]
    assert "next-card" in holds[0]                              # names the card that is waiting
    assert departs == []

    for role in ("SU", "CO", "AU"):                             # the panes close → window clears
        runs.mark_pane_closed("2026-07-13_0011", role)
    autofeed.tick_once(state, audit=audited.append)
    assert any("landing window clear" in a for a in audited)
    assert [slug for slug, _ in departs] == ["next-card"]       # departed BY ITSELF, unattended


# ================================================================= manual --live is gated too
def test_live_cli_refuses_to_depart_into_a_landing(env, monkeypatch, capsys):
    from conveyor_engine import __main__ as cli
    repo = env / "repo"; repo.mkdir()
    _card("next-card", repo_path=str(repo))
    _landing_run("2026-07-13_0011", minutes_ago=0.5)
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda *a, **k: pytest.fail("a manual departure must be gated too"))

    rc = cli.main(["--once", "--live", "--train-dir", str(ts._train_dir())])
    assert rc == 3
    err = capsys.readouterr().err
    assert "REFUSING to depart next-card" in err
    assert "2026-07-13_0011 is landing" in err
    assert ts.read_card("next-card")["status"] == "on_rails"    # untouched — still queued
    assert runlock.peek() is None


# ============ THE SIGHTING, END TO END: two sealed cards, A ships, B waits out A's landing ====
def test_regression_two_queued_cards_b_waits_for_a_to_land_then_departs_unattended(
        env, monkeypatch):
    """Run A ships → B must NOT depart while A is landing → B departs by itself once A's panes
    close. This is exactly the 0011 → 0012 sequence that orphaned a run in production."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    repo = env / "repo"; repo.mkdir()
    _card("card-a", repo_path=str(repo), order=0.0)
    _card("card-b", repo_path=str(repo), order=1.0)

    departed = []

    def fake_depart(card, run_id=None, on_event=None, **kw):
        """Depart card A for real-ish: mark it shipped with OPEN panes, exactly like the loop
        does (ship → stamp shipped_at → the loop ends and the lock is released while the SU is
        still landing)."""
        slug = card.get("slug")
        departed.append((slug, run_id))
        from conveyor_engine import transitions
        runs.prepare_run(run_id, card_slug=slug, workspace="/wt", status="departing")
        transitions.depart(slug, run_id)
        runs.set_panes(run_id, {"SU": f"sid-SU-{run_id}", "CO": f"sid-CO-{run_id}",
                                "AU": f"sid-AU-{run_id}"})
        transitions.ship(slug, "DECISION: PASS — shipped", merge_hash="")
        runs.set_status(run_id, "shipped")
        runs.set_shipped_at(run_id)
        return ("shipped", run_id)

    monkeypatch.setattr("conveyor_engine.departure.depart_and_run", fake_depart)
    state = autofeed.AutofeedState(swept=True)

    run_a = autofeed.tick_once(state, audit=lambda _t: None)    # A departs and ships
    assert [slug for slug, _ in departed] == ["card-a"]
    assert ts.read_card("card-a")["status"] == "shipped"

    for _ in range(3):                                          # B must NOT depart while A lands
        assert autofeed.tick_once(state, audit=lambda _t: None) is None
    assert [slug for slug, _ in departed] == ["card-a"]
    assert ts.read_card("card-b")["status"] == "on_rails"
    assert landing.landing_hold()["run_id"] == run_a            # …because A is landing

    for role in ("SU", "CO", "AU"):                             # A's panes close (the sweep)
        runs.mark_pane_closed(run_a, role)

    run_b = autofeed.tick_once(state, audit=lambda _t: None)    # …and B departs unattended
    assert run_b is not None and run_b != run_a
    assert [slug for slug, _ in departed] == ["card-a", "card-b"]


# ============================================ the SU releases its pane EARLY (the close sweep)
class _FakeTransport:
    def __init__(self):
        self.closed_ids = []

    def close(self, handle):
        self.closed_ids.append(handle.session_id)
        return {"ok": True}


class _FailingTransport:
    """Every close FAILS — the pane cannot be closed (ptyd hiccup, a wedged pane)."""
    def __init__(self):
        self.attempts = 0

    def close(self, handle):
        self.attempts += 1
        return {"ok": False, "error": "ptyd close failed"}


class _FakeSensor:
    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")


def test_failed_closes_keep_holding_the_rails_they_are_not_evidence_of_a_close(env, monkeypatch,
                                                                               departs):
    """AUDIT 2026-07-13_0014 (auditor NEEDS_FIX #2): a pane the sweep GAVE UP on is still OPEN.

    ``panes.pending_close_roles`` drops a role after _MAX_CLOSE_ATTEMPTS — that is the sweep's
    retry budget ("stop trying"), NOT a statement that the pane closed; the sweep itself logs
    'gave up… close the pane by hand'. Gating on it turned three FAILED closes into "all panes
    closed" and departed the next card onto a live landing. The gate now reads recorded panes
    MINUS panes_closed, so an unclosable pane keeps holding until the ceiling."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    repo = env / "repo"; repo.mkdir()
    _card("next-card", repo_path=str(repo))
    _landing_run("2026-07-13_0011", minutes_ago=1.0)
    runs.mark_landed("2026-07-13_0011")                     # a VALID sign-off — but the closes fail

    transport = _FailingTransport()
    state = autofeed.AutofeedState(swept=True, transport=transport, sensor=_FakeSensor())
    for tick in (1, 2, 3, 4):                              # burn the whole retry budget and beyond
        assert autofeed.tick_once(state, audit=lambda _t: None) is None, f"departed on tick {tick}"

    data = runs.read_run("2026-07-13_0011")
    assert data["panes_closed"] == {}                      # nothing actually closed…
    assert [r["attempts"] for r in data["panes_close_failed"].values()] == [3, 3, 3]  # …budget spent
    assert panes.pending_close_roles(data) == []           # the SWEEP is done trying (by design)
    hold = landing.landing_hold(now=NOW)
    assert hold is not None                                # …but the GATE still holds: panes are OPEN
    assert hold["waiting_on"] == ["supervisor", "coder", "auditor"]
    assert departs == []

    # …and only the ceiling releases it (an unclosable pane can't freeze the board forever).
    assert landing.landing_hold(now=NOW + 15 * 60) is None


def test_landed_marker_closes_the_panes_without_waiting_out_the_ceiling(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    _landing_run("2026-07-13_0011", minutes_ago=1.0)            # 1 min in — 14 min of delay left
    transport, sensor = _FakeTransport(), _FakeSensor()

    assert panes.sweep_shipped_panes(transport, sensor, now=NOW) == {}   # still in the window
    assert transport.closed_ids == []

    runs.mark_landed("2026-07-13_0011")                         # the SU signs its landing off
    out = panes.sweep_shipped_panes(transport, sensor, now=NOW)
    assert out == {"2026-07-13_0011": ["SU", "CO", "AU"]}       # …panes close on THIS tick
    assert len(transport.closed_ids) == 3
    assert set(runs.read_run("2026-07-13_0011")["panes_closed"]) == {"SU", "CO", "AU"}


def test_autoclose_off_holds_the_rails_to_the_ceiling_even_after_a_sign_off(env, monkeypatch):
    """With autoclose OFF (the default) NOTHING closes a pane — so the panes stay open and the
    rails stay SHUT until the ceiling, sign-off or no sign-off.

    This is the auditor's fix gate: an open pane must never coexist with an open gate. The cost
    (the next train waits out the delay) is the honest price of keeping a shipped run's panes, and
    the delay is the one knob that tunes it."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "0")
    _landing_run("2026-07-13_0011", minutes_ago=1.0)
    transport, sensor = _FakeTransport(), _FakeSensor()
    runs.mark_landed("2026-07-13_0011")

    assert panes.sweep_shipped_panes(transport, sensor, now=NOW) == {}   # toggle OFF ⇒ no close
    assert transport.closed_ids == []
    assert runs.read_run("2026-07-13_0011")["panes_closed"] == {}        # panes are still OPEN…
    assert landing.landing_hold(now=NOW)["run_id"] == "2026-07-13_0011"  # …so the rails stay shut

    later = NOW + 15 * 60                                                # the ceiling passes
    assert landing.landing_hold(now=later) is None                       # …and only then, open


# ======================================================== the run CLI: landed + landing-check
def _bin(run_id, role):
    return str(runs.run_dir(run_id) / "bin" / role)


def test_landed_command_refuses_before_the_run_has_shipped(env, monkeypatch):
    _landing_run("2026-07-13_0011", status="running", stamp=False)
    monkeypatch.setenv("TRAIN_LANDED_WAIT_S", "2")     # the real wait is 60s — don't burn it here
    r = subprocess.run([_bin("2026-07-13_0011", "supervisor"), "landed"],
                       capture_output=True, text=True, timeout=120, encoding="utf-8")
    assert r.returncode == 2
    assert "has not SHIPPED" in r.stderr
    assert not runs.landed("2026-07-13_0011")


def test_landed_command_writes_the_marker_and_logs_it(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    _landing_run("2026-07-13_0011", minutes_ago=0.5)
    r = subprocess.run([_bin("2026-07-13_0011", "supervisor"), "landed"],
                       capture_output=True, text=True, timeout=120, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    assert runs.landed("2026-07-13_0011")
    assert runs.landed_at("2026-07-13_0011")
    assert "LANDED" in runs.log_path("2026-07-13_0011").read_text(encoding="utf-8")
    # the marker alone is NOT a release: the rails open only once the sweep has CLOSED the panes
    assert landing.landing_hold(now=NOW)["run_id"] == "2026-07-13_0011"
    panes.sweep_shipped_panes(_FakeTransport(), _FakeSensor(), now=NOW)
    assert landing.landing_hold(now=NOW) is None


def test_landed_is_supervisor_only(env):
    _landing_run("2026-07-13_0011", minutes_ago=0.5)
    r = subprocess.run([_bin("2026-07-13_0011", "coder"), "landed"],
                       capture_output=True, text=True, timeout=120, encoding="utf-8")
    assert r.returncode == 2
    assert "supervisor-only" in r.stderr
    assert not runs.landed("2026-07-13_0011")


def test_landing_check_says_SAFE_when_no_other_run_holds_the_lock(env):
    _landing_run("2026-07-13_0011", minutes_ago=0.5)
    r = subprocess.run([_bin("2026-07-13_0011", "supervisor"), "landing-check"],
                       capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert r.returncode == 0
    assert "SAFE" in r.stdout


def test_landing_check_says_HOLD_while_another_run_is_departing(env):
    """The SU RESTART GUARD: a deploy-restart while another run is running would kill ITS engine."""
    _landing_run("2026-07-13_0011", minutes_ago=0.5)
    assert runlock.acquire("2026-07-13_0012")                   # another run IS departing (live pid)
    try:
        r = subprocess.run([_bin("2026-07-13_0011", "supervisor"), "landing-check"],
                           capture_output=True, text=True, timeout=60, encoding="utf-8")
        assert r.returncode == 3
        assert "HOLD" in r.stdout
        assert "2026-07-13_0012" in r.stdout
        assert "Do NOT restart" in r.stdout
    finally:
        runlock.release("2026-07-13_0012")


def test_landing_check_ignores_this_runs_own_lock(env):
    _landing_run("2026-07-13_0011", minutes_ago=0.5)
    assert runlock.acquire("2026-07-13_0011")                   # our OWN run — not "another run"
    try:
        r = subprocess.run([_bin("2026-07-13_0011", "supervisor"), "landing-check"],
                           capture_output=True, text=True, timeout=60, encoding="utf-8")
        assert r.returncode == 0
        assert "SAFE" in r.stdout
    finally:
        runlock.release("2026-07-13_0011")


# ============================================================== the SU briefing carries both
def _su_briefing(*, merge=True, push=True, repo_root="/repo"):
    from conveyor_engine.loop import RunContext
    ctx = RunContext(run_id="2026-07-13_0011", run_dir="/runs/2026-07-13_0011",
                     workspace="/wt", branch="train/x", base="abc", repo_root=repo_root,
                     card_slug="c")
    return briefings.render_su_briefing({"slug": "c", "spec": "do it"}, ctx,
                                        merge_enabled=merge, push_enabled=push)


def test_su_briefing_orders_the_rails_release_in_every_landing_arm(env):
    for merge, push in ((False, False), (True, False), (True, True)):
        text = _su_briefing(merge=merge, push=push)
        assert "RELEASE THE RAILS" in text
        assert f"{role_command('2026-07-13_0011', 'supervisor')} landed" in text


def test_su_briefing_guards_the_deploy_restart_when_pushing(env):
    # the guard is for a card whose repo IS the observatory's — its landing restarts the process
    # every lane's engine lives in
    text = _su_briefing(merge=True, push=True, repo_root=str(runs._main_suite_root()))
    assert "RESTART GUARD" in text
    assert f"{role_command('2026-07-13_0011', 'supervisor')} landing-check" in text
    assert f"{role_command('2026-07-13_0011', 'supervisor')} queue-restart" in text   # HOLD → queue, not skip
    # the guard belongs to the arm that actually restarts anything
    assert "RESTART GUARD" not in _su_briefing(merge=False, push=False)


def test_su_briefing_of_another_repo_never_restarts_the_observatory(env):
    """2026-10-02: a worm-game SU (repo /srv/example/train_lane_tests/…) followed the generic
    guard, queued an observatory restart, and the engine performed it. Any other repo's SU is
    told the observatory is not its to restart, and gets no landing-check / queue-restart."""
    text = _su_briefing(merge=True, push=True, repo_root="/srv/elsewhere/worm")
    assert "RESTART GUARD" not in text and "queue-restart refuses" in text
    assert "bin/supervisor queue-restart`" not in text
    assert "THE OBSERVATORY IS NOT YOURS TO RESTART" in text


# ======================================================================== the board says it
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "operator_settings.yaml"))
    for k in _ENV_DOORS:
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    import operator_settings.store as op_store
    importlib.reload(op_store)
    importlib.reload(ts)
    import app as appmod
    return TestClient(appmod.app)      # not entered as a context manager → no lifespan tasks


def test_board_state_reports_the_landing_hold(client, tmp_path):
    assert client.get("/api/train/state").json()["landing_hold"] is None      # rails open
    _landing_run("2026-07-13_0011", minutes_ago=0.5, card_slug="shipped-card")
    hold = client.get("/api/train/state").json()["landing_hold"]
    assert hold["run_id"] == "2026-07-13_0011"
    assert hold["card_slug"] == "shipped-card"
    assert hold["waiting_on"] == ["supervisor", "coder", "auditor"]
    assert "is landing" in hold["line"]
    for role in ("SU", "CO", "AU"):                                           # the panes close…
        runs.mark_pane_closed("2026-07-13_0011", role)
    assert client.get("/api/train/state").json()["landing_hold"] is None      # …and only then clear


# ======================================================= T4c: ptyd ground truth (session GONE)
def _sessions(*ids):
    return [{"id": sid} for sid in ids]


#: The REAL list_sessions_checked, captured before any test monkeypatches it away — used by the
#: schema-validation regression below to exercise the actual function (not a stand-in) through a
#: faked HTTP client, restoring it over the file's autouse fail-safe-by-default patch.
_REAL_LIST_SESSIONS_CHECKED = landing.ptyd_client.list_sessions_checked


class _FakeHTTPResp:
    def __init__(self, body):
        self.status_code = 200
        self._body = body

    def json(self):
        return self._body


class _FakeHTTPClient:
    def __init__(self, body):
        self._body = body

    def get(self, path, **kw):
        return _FakeHTTPResp(self._body)


def test_a_pane_whose_session_is_gone_self_heals_and_clears_the_gate(env, monkeypatch):
    """A1 — the exact run-0008 shape (live, 2026-07-14): one recorded CO pane whose ptyd session
    is already gone (closed by hand, a crashed CLI, or the run's own engine dying mid-run without
    ever sweeping). ptyd's existence answer alone closes it: ``panes_closed`` gets stamped and
    ``landing_hold`` clears — no sweep, no sign-off, needed."""
    _landing_run("2026-07-14_0008", minutes_ago=0.5, panes_map={"CO": "sid-CO-gone"})
    monkeypatch.setattr(landing.ptyd_client, "list_sessions_checked", lambda: _sessions())  # nothing alive

    data = runs.read_run("2026-07-14_0008")
    assert landing.open_panes(data) == []
    assert "CO" in runs.read_run("2026-07-14_0008")["panes_closed"]           # self-healed on the spot
    assert landing.landing_hold(now=NOW) is None                              # the window clears


def test_a_pane_whose_session_is_still_present_keeps_holding(env, monkeypatch):
    """A2 — ptyd confirms the session IS alive: stays open and the hold stands, even for a pane
    the sweep already burned its whole retry budget on (audit 2026-07-13_0014, auditor
    NEEDS_FIX #2 — a FAILED close is not evidence of a close; ptyd's presence answer overrides
    nothing about that, it just adds a second, independent reason to keep holding)."""
    run_id = "2026-07-13_0011"
    _landing_run(run_id, minutes_ago=0.5)
    for _ in range(3):
        runs.mark_pane_close_failed(run_id, "SU", "ptyd close failed")
    monkeypatch.setattr(
        landing.ptyd_client, "list_sessions_checked",
        lambda: _sessions(f"sid-SU-{run_id}", f"sid-CO-{run_id}", f"sid-AU-{run_id}"))

    data = runs.read_run(run_id)
    assert landing.open_panes(data) == ["SU", "CO", "AU"]
    hold = landing.landing_hold(now=NOW)
    assert hold is not None
    assert hold["waiting_on"] == ["supervisor", "coder", "auditor"]


def test_ptyd_unreachable_fails_safe_and_never_self_heals(env, monkeypatch):
    """A3 — the query itself fails: every recorded-and-unclosed pane counts as OPEN, and nothing
    gets self-healed on a guess. An unreachable ptyd must never be the reason the rails open."""
    run_id = "2026-07-13_0011"
    _landing_run(run_id, minutes_ago=0.5)
    monkeypatch.setattr(landing.ptyd_client, "list_sessions_checked", lambda: None)

    data = runs.read_run(run_id)
    assert landing.open_panes(data) == ["SU", "CO", "AU"]
    assert runs.read_run(run_id)["panes_closed"] == {}                        # no self-heal on a guess
    assert landing.landing_hold(now=NOW)["run_id"] == run_id


def test_the_listing_surface_raising_still_fails_safe(env, monkeypatch):
    """AUDIT 2026-07-14_0014, auditor NEEDS_FIX #1: A3 must hold even when the ptyd query
    RAISES rather than returning an already-normalized ``None`` — a malformed/undecodable body
    used to escape uncaught and land on ``landing_hold``'s per-run ``except Exception`` instead,
    which SKIPS the whole run (fail-OPEN) rather than failing safe on just this check. Prove the
    raise never reaches that boundary: every candidate stays open, nothing self-heals, and the
    hold survives."""
    run_id = "2026-07-13_0011"
    _landing_run(run_id, minutes_ago=0.5)

    def _boom():
        raise ValueError("bad body")           # e.g. a malformed JSON decode from ptyd

    monkeypatch.setattr(landing.ptyd_client, "list_sessions_checked", _boom)

    data = runs.read_run(run_id)
    assert landing.open_panes(data) == ["SU", "CO", "AU"]
    assert runs.read_run(run_id)["panes_closed"] == {}                        # no self-heal on a raise
    hold = landing.landing_hold(now=NOW)
    assert hold is not None                                                   # NOT skipped — still held
    assert hold["run_id"] == run_id
    assert hold["waiting_on"] == ["supervisor", "coder", "auditor"]


def test_a_malformed_but_200_response_never_reads_as_proof_of_absence(env, monkeypatch):
    """AUDIT 2026-07-14_0014, auditor NEEDS_FIX #2: a 200 status is not, by itself, proof of
    what's alive. Two ways a "successful" response can still be untrustworthy — a body with NO
    ``sessions`` key at all (``.get("sessions", [])`` used to default that to "confirmed empty",
    the same claim a real empty daemon makes), and a session entry with no usable ``id`` (silently
    dropping just that one entry could vanish the recorded pane's OWN session from the id set).
    Runs the REAL ``list_sessions_checked`` (via a faked HTTP client, not a stubbed ``None``) so
    the schema validation itself is under test end to end through ``landing_hold``."""
    run_id = "2026-07-13_0011"
    _landing_run(run_id, minutes_ago=0.5)
    monkeypatch.setattr(landing.ptyd_client, "list_sessions_checked", _REAL_LIST_SESSIONS_CHECKED)

    # (a) a well-formed 200 body, but with NO 'sessions' key at all.
    monkeypatch.setattr(landing.ptyd_client, "_c", lambda: _FakeHTTPClient({}))
    data = runs.read_run(run_id)
    assert landing.open_panes(data) == ["SU", "CO", "AU"]
    assert runs.read_run(run_id)["panes_closed"] == {}
    assert landing.landing_hold(now=NOW) is not None

    # (b) an explicit sessions list, but one entry has no usable id.
    monkeypatch.setattr(landing.ptyd_client, "_c",
                        lambda: _FakeHTTPClient({"sessions": [{"label": "no id field"}]}))
    data = runs.read_run(run_id)
    assert landing.open_panes(data) == ["SU", "CO", "AU"]
    assert runs.read_run(run_id)["panes_closed"] == {}
    hold = landing.landing_hold(now=NOW)
    assert hold is not None
    assert hold["waiting_on"] == ["supervisor", "coder", "auditor"]


def test_open_panes_queries_ptyd_at_most_once_per_call(env, monkeypatch):
    """A4 — one ptyd query per call, regardless of how many roles are recorded (open_panes is
    polled on every autofeed/picker tick — it must stay cheap)."""
    run_id = "2026-07-13_0011"
    _landing_run(run_id, minutes_ago=0.5)
    calls = []

    def _counted():
        calls.append(1)
        return _sessions(f"sid-SU-{run_id}", f"sid-CO-{run_id}", f"sid-AU-{run_id}")

    monkeypatch.setattr(landing.ptyd_client, "list_sessions_checked", _counted)
    data = runs.read_run(run_id)
    assert landing.open_panes(data) == ["SU", "CO", "AU"]
    assert len(calls) == 1


# ============================================ the ⟳ Restart-obs UNSTICK: heal a dead-driver freeze
# (2026-07-21) A run whose DRIVER DIED mid-flight stays run.json-ACTIVE ('running') with its panes
# alive; landing_hold reads that as an infinite, ceiling-less hold and the board freezes. The
# /api/train/unstick primitives — runs.mark_orphaned + runlock.clear_if_stale — free it, and both
# key off liveness so a HEALTHY board is never harmed.
def test_unstick_frees_a_board_frozen_by_a_dead_driver_run(env):
    _landing_run("2026-07-21_0002", panes_map={"CO": "sid-CO"}, stamp=False, status="running")
    assert landing.landing_hold(now=NOW) is not None                      # frozen: infinite hold

    assert runs.mark_orphaned("2026-07-21_0002") is True                  # the unstick's core move
    assert landing.landing_hold(now=NOW) is None                          # rails freed
    assert runs.mark_orphaned("2026-07-21_0002") is False                 # idempotent, terminal-safe


def test_mark_orphaned_never_touches_a_terminal_run(env):
    _landing_run("2026-07-21_0009", status="shipped")
    assert runs.mark_orphaned("2026-07-21_0009") is False
    assert runs.read_run("2026-07-21_0009")["status"] == "shipped"        # left exactly as it was


def test_clear_if_stale_removes_only_a_dead_holder(env, monkeypatch):
    monkeypatch.setattr(runlock, "_pid_alive", lambda pid: False)         # holder is DEAD
    runlock.lock_path().parent.mkdir(parents=True, exist_ok=True)
    runlock.lock_path().write_text(json.dumps({"pid": 999999, "run_id": "x", "started": 0}),
                                   encoding="utf-8")
    assert runlock.clear_if_stale() is True
    assert not runlock.lock_path().exists()

    monkeypatch.setattr(runlock, "_pid_alive", lambda pid: True)          # holder is ALIVE
    runlock.lock_path().write_text(json.dumps({"pid": 1, "run_id": "y", "started": 0}),
                                   encoding="utf-8")
    assert runlock.clear_if_stale() is False                             # a live run is never freed
    assert runlock.lock_path().exists()


def test_a_second_coder_pane_holds_the_landing_like_any_seat(env, monkeypatch):
    """A run that switched coder records a ``CO2`` pane: while ptyd says it is alive it counts in
    the landing gate (runs.SEAT_KEYS), and once it is gone it self-heals closed like the rest."""
    run_id = "2026-07-13_0011"
    _landing_run(run_id, minutes_ago=0.5, panes_map={
        "SU": f"sid-SU-{run_id}", "CO": f"sid-CO-{run_id}", "AU": f"sid-AU-{run_id}",
        "CO2": f"sid-CO2-{run_id}"}, closed=["SU", "CO", "AU"])
    monkeypatch.setattr(landing.ptyd_client, "list_sessions_checked",
                        lambda: _sessions(f"sid-CO2-{run_id}"))
    assert landing.open_panes(runs.read_run(run_id)) == ["CO2"]
    assert landing.landing_hold(now=NOW)["run_id"] == run_id
    monkeypatch.setattr(landing.ptyd_client, "list_sessions_checked", lambda: _sessions())
    assert landing.open_panes(runs.read_run(run_id)) == []
    assert "CO2" in runs.read_run(run_id)["panes_closed"]
