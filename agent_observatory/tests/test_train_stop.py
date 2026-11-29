# TRAIN-MODULE: T4-STOP — see /train + docs/archive/CREW_TRAIN_PLAN.md
"""test_train_stop — the ⏹ STOP operator control + the 🚂 IN PROGRESS lock (phase T4-STOP).

Three connected behaviors, all deterministic + OFFLINE (no ptyd, no LLMs, no live :8031):

  1. **The lock** — ``train_store.move_card`` refuses any HUMAN move INTO or OUT of
     ``in_progress`` (the live-drag bug that wedged a run); only the engine (``by="engine"``)
     moves it. ⛔ BLOCKED stays human-movable (resolve workflow unbroken).
  2. **The abort wiring** — a ``.stop`` marker in the run dir makes the loop's ``abort_check``
     fire, the loop terminal-blocks the card with the operator verdict and returns, and the
     caller's ``finally`` releases the run lock.
  3. **The STOP endpoint** — ``POST /api/train/stop`` writes the marker, ESC+halts the run's
     panes (recorded by a fake transport), mirrors ⛔ onto the card, and is idempotent when no
     run is live. Driven over a FastAPI ``TestClient`` whose lifespan is never entered.
"""
from __future__ import annotations

import importlib
import json

import pytest

import train_store as ts
from observatory import config
from conveyor_engine import loop as _loop, panes as _panes, runlock, runs, status as _tstatus, \
    transitions
from conveyor_engine.loop import ConveyorLoop, RunContext


# A real-shaped agent_config so a seeded card's loadout does not clamp to auto.
_CFG = {
    "agents": {
        "claude": {"setup_template": ["/model {model}", "/effort {effort}"],
                   "models": ["opus", "sonnet"], "efforts": ["high", "low"]},
        "codex": {"setup_template": ["/model {model}"], "models": ["gpt-5.5"], "efforts": []},
    },
    "role_defaults": {
        "SU": {"agent": "claude", "model": "opus", "effort": "high"},
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    },
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Throwaway store + run-dir + status-file roots, fast loop cadence, no wall-time waits."""
    train = tmp_path / "train"
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(train))
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_STATUS_FILE", str(tmp_path / "train_status.json"))
    # STOP disarms crew_train.autofeed — point the settings file at tmp so a test run can
    # never flip the operator's REAL toggle.
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "settings.yaml"))
    monkeypatch.delenv("OBSERVATORY_TRAIN_AUTOFEED", raising=False)
    train.mkdir(parents=True, exist_ok=True)
    (train / "agent_config.json").write_text(json.dumps(_CFG), encoding="utf-8")
    importlib.reload(ts)
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 120.0)
    return tmp_path


def _write_card(slug, *, status="in_progress", crew_id=""):
    ts._cards_dir().mkdir(parents=True, exist_ok=True)
    card = {
        "slug": slug, "title": slug, "status": status, "sealed": True,
        "track": None, "repo_path": "~/x", "order": 0.0, "spec": "do the thing",
        "crew_id": crew_id,
        "loadout": {
            "SU": {"agent": "claude", "model": "opus", "effort": "high"},
            "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
            "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
        },
        "created_at": "2026-07-05T00:00:00+03:00",
    }
    ts._card_file(slug).write_text(json.dumps(card), encoding="utf-8")
    return ts.read_card(slug)


class _StubDriver:
    """A driver whose pane methods are never reached on an abort-first run."""
    def pane_id(self, role): return f"pane:{role}"
    def pane_exists(self, role): return True
    def nudge(self, role, text): return {"ok": True, "sent": True}


class _FakeSensor:
    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")


# ============================================================ 1) THE LOCK (store guard)
def test_human_cannot_move_out_of_in_progress(env):
    _write_card("c1", status="in_progress")
    for dest in ("loadout", "designing", "on_rails"):
        with pytest.raises(ts.InvalidField) as ei:
            ts.move_card("c1", status=dest)                 # by defaults to "human"
        assert "IN PROGRESS is engine-owned" in str(ei.value)
        assert ts.read_card("c1")["status"] == "in_progress"  # nothing written


def test_human_cannot_move_into_in_progress(env):
    _write_card("c2", status="blocked")
    with pytest.raises(ts.InvalidField):
        ts.move_card("c2", status="in_progress")            # human, target locked
    assert ts.read_card("c2")["status"] == "blocked"


def test_engine_moves_in_progress_both_ways(env):
    _write_card("c3", status="on_rails")
    assert ts.move_card("c3", status="in_progress", by="engine")["status"] == "in_progress"
    assert ts.move_card("c3", status="blocked", by="engine")["status"] == "blocked"
    # blocked -> in_progress (auto_return) is engine-allowed too
    assert ts.move_card("c3", status="in_progress", by="engine")["status"] == "in_progress"


def test_blocked_to_loadout_by_human_still_allowed(env):
    """The resolve-a-blocker workflow must stay unbroken — only IN PROGRESS is locked."""
    _write_card("c4", status="blocked")
    assert ts.move_card("c4", status="loadout")["status"] == "loadout"  # human, allowed


def test_transitions_use_engine_identity(env):
    """The four engine movers all pass by="engine" — a full depart→block→return→ship walks."""
    _write_card("c5", status="on_rails")
    assert transitions.depart("c5", "2026-07-05_0001")["status"] == "in_progress"
    assert transitions.block("c5", "needs fix")["status"] == "blocked"
    assert transitions.auto_return("c5")["status"] == "in_progress"
    assert transitions.ship("c5", "PASS")["status"] == "shipped"


# ============================================================ 2) THE ABORT WIRING (loop)
def test_marker_roundtrip(env):
    rid = "2026-07-05_0009"
    runs.prepare_run(rid, card_slug="c", workspace="/x")
    assert runs.stop_requested(rid) is False
    runs.request_stop(rid, "⏹ Stopped by operator at 2026-07-05T12:00:00+03:00")
    assert runs.stop_requested(rid) is True
    assert "Stopped by operator" in runs.stop_reason(rid)


def _run_loop(rid, *, aborted_after_aboard=False, monkeypatch=None):
    card = ts.read_card("c1")
    ctx = RunContext(run_id=rid, run_dir=str(runs.run_dir(rid)), workspace="/x")
    lp = ConveyorLoop(card=card, ctx=ctx, driver=_StubDriver(), sensor=_FakeSensor(),
                      clock=lambda: 0.0, sleep=lambda _s: None,
                      abort_check=lambda: runs.stop_requested(rid),
                      abort_reason=lambda: runs.stop_reason(rid))
    if aborted_after_aboard:
        monkeypatch.setattr(lp, "_wait_aboard", lambda: True)
    return lp.run()


def test_abort_during_aboard_blocks_card_with_marker_verdict(env):
    rid = "2026-07-05_0010"
    _write_card("c1", status="in_progress", crew_id=rid)
    runs.prepare_run(rid, card_slug="c1", workspace="/x")
    verdict = "⏹ Stopped by operator at 2026-07-05T12:00:00+03:00"
    runs.request_stop(rid, verdict)
    status = _run_loop(rid)
    assert status == _loop.BLOCKED
    card = ts.read_card("c1")
    assert card["status"] == "blocked"
    assert card["verdict"] == verdict                        # marker text, verbatim


def test_abort_in_run_loop_blocks_card(env, monkeypatch):
    """Abort caught at the top of the run() turn loop (aboard already passed)."""
    rid = "2026-07-05_0011"
    _write_card("c1", status="in_progress", crew_id=rid)
    runs.prepare_run(rid, card_slug="c1", workspace="/x")
    runs.request_stop(rid, "⏹ Stopped by operator at T")
    status = _run_loop(rid, aborted_after_aboard=True, monkeypatch=monkeypatch)
    assert status == _loop.BLOCKED
    assert ts.read_card("c1")["status"] == "blocked"


def test_abort_releases_run_lock(env):
    """The caller's finally releases the lock after the loop aborts (autofeed's pattern)."""
    rid = "2026-07-05_0012"
    _write_card("c1", status="in_progress", crew_id=rid)
    runs.prepare_run(rid, card_slug="c1", workspace="/x")
    runs.request_stop(rid, "⏹ stop")
    assert runlock.acquire(rid) is True
    try:
        assert _run_loop(rid) == _loop.BLOCKED
    finally:
        runlock.release(rid)
    assert runlock.peek() is None                            # lock freed for the next run


def test_default_abort_reason_when_no_marker_text(env):
    """A bare abort (empty marker) still blocks with a safe default verdict, never crashes."""
    rid = "2026-07-05_0013"
    _write_card("c1", status="in_progress", crew_id=rid)
    runs.prepare_run(rid, card_slug="c1", workspace="/x")
    runs.request_stop(rid, "")                               # marker present, no text
    assert _run_loop(rid) == _loop.BLOCKED
    assert ts.read_card("c1")["verdict"] == "aborted by operator"


# ============================================================ 3) THE PANE HALT (transport)
def test_stop_run_panes_records_esc_and_halt_for_all_three(env):
    tr = _panes.DryRunTransport()
    panes_map = {"SU": "sid-su", "CO": "sid-co", "AU": "sid-au"}
    touched = _panes.stop_run_panes(panes_map, tr)
    assert touched == ["SU", "CO", "AU"]
    keys = [r for r in tr.records if r["kind"] == "send_key"]
    sends = [r for r in tr.records if r["kind"] == "send"]
    assert [k["key"] for k in keys] == ["escape", "escape", "escape"]
    assert all(s["send_kind"] == "stop" for s in sends)
    assert all("STOP" in s["text"] for s in sends)


def test_stop_run_panes_skips_missing_pane(env):
    tr = _panes.DryRunTransport()
    touched = _panes.stop_run_panes({"SU": "sid-su", "CO": "", "AU": None}, tr)
    assert touched == ["SU"]                                 # only the recorded pane touched


# ============================================================ 4) THE ENDPOINT (idempotent)
@pytest.fixture
def client(env, monkeypatch):
    import app as appmod
    from starlette.testclient import TestClient
    # No real ptyd: the endpoint's LiveTransport() becomes a shared DryRunTransport recorder.
    recorder = _panes.DryRunTransport()
    monkeypatch.setattr(_panes, "LiveTransport", lambda: recorder)
    tc = TestClient(appmod.app)                              # NOT entered → no lifespan/poller
    tc._recorder = recorder
    return tc


def test_stop_endpoint_no_active_run_is_noop(client):
    assert runlock.peek() is None
    r = client.post("/api/train/stop")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["card"] is None
    assert "no active run" in body["note"]


def test_stop_endpoint_halts_active_run(client):
    rid = "2026-07-05_0020"
    _write_card("live", status="in_progress", crew_id=rid)
    runs.prepare_run(rid, card_slug="live", workspace="/x")
    runs.set_panes(rid, {"SU": "sid-su", "CO": "sid-co", "AU": "sid-au"})
    assert runlock.acquire(rid) is True

    r = client.post("/api/train/stop")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    # marker written → the loop (if live) would abort; the endpoint also blocked the card.
    assert runs.stop_requested(rid) is True
    assert "Stopped by operator" in runs.stop_reason(rid)
    card = ts.read_card("live")
    assert card["status"] == "blocked"
    assert "Stopped by operator" in card["verdict"]
    # ESC + halt line reached all three panes.
    keys = [x for x in client._recorder.records if x["kind"] == "send_key"]
    assert len(keys) == 3 and all(k["key"] == "escape" for k in keys)
    # card is now human-movable: blocked -> loadout works.
    assert ts.move_card("live", status="loadout")["status"] == "loadout"
    runlock.release(rid)


def test_stop_disarms_autofeed_even_with_no_active_run(client):
    """⏹ STOP means STOP THE TRAIN: the toggle goes OFF whether or not a run is live.

    Left armed, the next autofeed tick departs the next 🚉 ON RAILS card seconds after the
    halt — the operator's stop silently undoing itself (live, 2026-07-20)."""
    from conveyor_engine import settings as _settings
    _settings.set_autofeed_enabled(True)
    assert runlock.peek() is None

    body = client.post("/api/train/stop").json()
    assert body["ok"] is True and body["card"] is None
    assert _settings.autofeed_enabled() is False
    assert body["autofeed"] is False
    assert "auto-feed disarmed" in body["note"]


def test_stop_disarms_autofeed_while_halting_a_live_run(client):
    from conveyor_engine import settings as _settings
    _settings.set_autofeed_enabled(True)
    rid = "2026-07-05_0022"
    _write_card("live3", status="in_progress", crew_id=rid)
    runs.prepare_run(rid, card_slug="live3", workspace="/x")
    runs.set_panes(rid, {"SU": "s1"})
    assert runlock.acquire(rid) is True

    body = client.post("/api/train/stop").json()
    assert body["ok"] is True
    assert _settings.autofeed_enabled() is False            # rails disarmed…
    assert runs.stop_requested(rid) is True                 # …and the run still halted
    assert ts.read_card("live3")["status"] == "blocked"
    assert "auto-feed disarmed" in body["note"]
    runlock.release(rid)


def test_stop_still_halts_when_the_autofeed_disarm_fails(client, monkeypatch):
    """A settings-write failure must NOT swallow the halt — and must be reported, not hidden."""
    from conveyor_engine import settings as _settings

    def _boom(_enabled):
        raise OSError("settings file is read-only")

    monkeypatch.setattr(_settings, "set_autofeed_enabled", _boom)
    rid = "2026-07-05_0023"
    _write_card("live4", status="in_progress", crew_id=rid)
    runs.prepare_run(rid, card_slug="live4", workspace="/x")
    runs.set_panes(rid, {"SU": "s1"})
    assert runlock.acquire(rid) is True

    body = client.post("/api/train/stop").json()
    assert body["ok"] is True
    assert runs.stop_requested(rid) is True                 # the halt landed anyway
    assert ts.read_card("live4")["status"] == "blocked"
    assert "AUTO-FEED STILL ARMED" in body["note"]          # loud, never silent
    runlock.release(rid)


def test_stop_frees_the_run_lock_so_the_rails_reopen(client):
    """The rails must be OPEN the moment STOP returns — not whenever the loop gets around to it.

    A stopped run's loop thread can wedge mid-turn and never reach its ``finally``; staleness
    can't reclaim the lock either, because its holder pid is alive (it IS the observatory). The
    lock then blocks every future departure: re-arm auto-feed and nothing moves (live, 2026-07-20)."""
    rid = "2026-07-05_0024"
    _write_card("live5", status="in_progress", crew_id=rid)
    runs.prepare_run(rid, card_slug="live5", workspace="/x")
    runs.set_panes(rid, {"SU": "s1"})
    assert runlock.acquire(rid) is True
    assert runlock.peek() is not None                        # lock held by THIS live pid

    body = client.post("/api/train/stop").json()
    assert body["ok"] is True and body["lock_freed"] is True
    assert runlock.peek() is None                            # rails open, no restart needed
    assert "run lock freed" in body["note"]
    # …and the next departure can actually take the lock.
    assert runlock.acquire("2026-07-05_0025") is True
    runlock.release("2026-07-05_0025")


def test_stop_targets_the_lock_holder_not_some_other_in_progress_card(client):
    """"The active run" is defined by the LOCK, not by whatever card looks in_progress.

    So the run whose lock gets freed is always the one the endpoint actually identified and
    halted — there is no bystander at this level. ``force_release``'s run-id scoping is what
    protects a foreign lock, and is unit-tested directly in
    :func:`test_force_release_leaves_a_foreign_run_id_alone`."""
    holder = "2026-07-05_0030"
    _write_card("live6", status="in_progress", crew_id=holder)
    runs.prepare_run(holder, card_slug="live6", workspace="/x")
    assert runlock.acquire(holder) is True

    body = client.post("/api/train/stop").json()
    assert body["ok"] is True and body["lock_freed"] is True
    assert f"stopped run {holder}" in body["note"]           # the LOCK named the run it halted
    assert runlock.peek() is None
    assert ts.read_card("live6")["status"] == "blocked"


def test_force_release_leaves_a_foreign_run_id_alone(env):
    assert runlock.acquire("2026-07-05_0040") is True
    assert runlock.force_release("2026-07-05_0041") is False   # different run — untouched
    assert runlock.peek()["run_id"] == "2026-07-05_0040"
    assert runlock.force_release("2026-07-05_0040") is True    # ours — dropped
    assert runlock.peek() is None
    assert runlock.force_release("2026-07-05_0040") is False   # idempotent: already gone


def test_stop_endpoint_idempotent_when_loop_already_blocked(client):
    """If the loop won the race and already blocked the card, the endpoint refreshes, not crash."""
    rid = "2026-07-05_0021"
    _write_card("live2", status="blocked", crew_id=rid)     # loop already terminal-blocked it
    runs.prepare_run(rid, card_slug="live2", workspace="/x")
    runs.set_panes(rid, {"SU": "s1", "CO": "s2", "AU": "s3"})
    assert runlock.acquire(rid) is True
    r = client.post("/api/train/stop")
    assert r.status_code == 200 and r.json()["ok"] is True
    card = ts.read_card("live2")
    assert card["status"] == "blocked"
    assert "Stopped by operator" in card["verdict"]
    runlock.release(rid)


def test_stop_run_panes_halts_a_second_coder_seat_too(env):
    """A run that switched to its second coder records a ``CO2`` pane: ⏹ STOP halts it like any
    other seat (runs.SEAT_KEYS), in the fixed order after the three roles."""
    tr = _panes.DryRunTransport()
    touched = _panes.stop_run_panes(
        {"SU": "sid-su", "CO": "sid-co", "AU": "sid-au", "CO2": "sid-co2"}, tr)
    assert touched == ["SU", "CO", "AU", "CO2"]
    assert [r["role"] for r in tr.records if r["kind"] == "send_key"] == ["SU", "CO", "AU", "CO2"]


def test_stop_run_panes_roles_narrows_the_walk_and_its_log(env):
    """A coder switch stops coder 1 alone: ``roles=("CO",)`` touches only it and logs no
    "no pane recorded … skipped" line for the other seats."""
    tr = _panes.DryRunTransport()
    lines = []
    touched = _panes.stop_run_panes({"CO": "sid-co"}, tr, roles=("CO",), audit=lines.append)
    assert touched == ["CO"]
    assert lines == ["stop: ESC + halt line sent to coder (sid-co)"]
