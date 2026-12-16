"""conveyor_engine T3 — AUTO-FEED: the engine departs 🚉 ON RAILS by itself.

Everything here is DETERMINISTIC and OFFLINE: :func:`conveyor_engine.autofeed.tick_once` is
called directly (never the ``asyncio`` wrapper), :func:`conveyor_engine.departure.depart_and_run`
is monkeypatched to a fake recorder (no panes, no ptyd, no LLMs), and the run lock + status
file both point at tmp paths so a test run never touches the real ``train_runs/`` or the
real ``conveyor_engine/train_status.json``.
"""
from __future__ import annotations

import importlib
import json

import pytest
from starlette.testclient import TestClient

import train_store as ts
from conveyor_engine import autofeed, runlock, settings, status, transitions


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Throwaway train store + tmp run-dir root + tmp lock/status files + toggle OFF."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_STATUS_FILE", str(tmp_path / "train_status.json"))
    monkeypatch.delenv("OBSERVATORY_TRAIN_AUTOFEED", raising=False)
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    importlib.reload(ts)
    return tmp_path


def _write_card(store, slug, *, status="on_rails", track=None, sealed=True,
                repo_path="~/x", order=0.0, title=None, verdict="", crew_id=""):
    store._cards_dir().mkdir(parents=True, exist_ok=True)
    card = {
        "slug": slug, "title": title or slug, "status": status, "sealed": sealed,
        "track": track, "repo_path": repo_path, "order": order, "verdict": verdict,
        "crew_id": crew_id,
        "loadout": {
            "SU": {"agent": "claude", "model": "opus", "effort": "high"},
            "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
            "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
        },
        "created_at": "2026-07-05T00:00:00+03:00",
        "updated_at": "2026-07-05T00:00:00+03:00",
    }
    store._card_file(slug).write_text(json.dumps(card), encoding="utf-8")
    return store.read_card(slug)


# ============================================================== toggle OFF is the DEFAULT
def test_toggle_off_default_makes_zero_departures(env, monkeypatch):
    _write_card(ts, "ready")
    calls = []
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, on_event=None, **kw: calls.append(card) or ("shipped", run_id))
    state = autofeed.AutofeedState(swept=True)     # skip the orphan sweep for this check
    run_id = autofeed.tick_once(state, audit=lambda _t: None)
    assert run_id is None
    assert calls == []
    assert ts.read_card("ready")["status"] == "on_rails"       # never touched


def test_env_override_can_flip_autofeed_on(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    assert settings.autofeed_enabled() is True
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "0")
    assert settings.autofeed_enabled() is False


# ==================================================== toggle ON + railed card departs ONCE
def test_toggle_on_departs_exactly_one_railed_card(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    ready_repo = env / "ready_repo"
    ready_repo.mkdir()
    _write_card(ts, "ready", order=0.0, repo_path=str(ready_repo))
    calls = []

    def fake_depart(card, run_id=None, on_event=None, **kw):
        calls.append((card.get("slug"), run_id))
        return ("shipped", run_id)

    monkeypatch.setattr("conveyor_engine.departure.depart_and_run", fake_depart)
    state = autofeed.AutofeedState(swept=True)
    run_id = autofeed.tick_once(state, audit=lambda _t: None)
    assert run_id is not None
    assert len(calls) == 1
    assert calls[0][0] == "ready"
    assert calls[0][1] == run_id
    # the lock was released after the (faked) departure finished
    assert runlock.peek() is None


def test_toggle_on_with_no_eligible_card_makes_zero_departures(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    calls = []
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, on_event=None, **kw: calls.append(card))
    state = autofeed.AutofeedState(swept=True)
    assert autofeed.tick_once(state, audit=lambda _t: None) is None
    assert calls == []


# ============================================================ lock held → no 2nd departure
def test_lock_held_prevents_a_second_departure(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    _write_card(ts, "ready")
    calls = []
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, on_event=None, **kw: calls.append(card) or ("shipped", run_id))
    assert runlock.acquire("2026-07-06_9999")           # some OTHER driver already departing
    state = autofeed.AutofeedState(swept=True)
    run_id = autofeed.tick_once(state, audit=lambda _t: None)
    assert run_id is None
    assert calls == []
    assert ts.read_card("ready")["status"] == "on_rails"
    runlock.release("2026-07-06_9999")


# ================================================================ __main__ --live refuses
def test_live_cli_refuses_under_an_active_lock(env, monkeypatch):
    from conveyor_engine import __main__ as cli
    ready_repo = env / "ready_repo_cli"
    ready_repo.mkdir()
    _write_card(ts, "readycard", order=0.0, repo_path=str(ready_repo))
    assert runlock.acquire("2026-07-06_8888")
    rc = cli.main(["--once", "--live", "--train-dir", str(ts._train_dir())])
    assert rc == 3
    assert ts.read_card("readycard")["status"] == "on_rails"   # untouched — never departed
    runlock.release("2026-07-06_8888")


# ==================================================================== runlock stale reclaim
def test_runlock_stale_lock_is_reclaimable(env):
    assert runlock.acquire("owner-a")
    # simulate the holder having died: rewrite the lock with an impossible pid
    p = runlock.lock_path()
    data = json.loads(p.read_text(encoding="utf-8"))
    data["pid"] = 999999999   # essentially certain not to be a live pid
    p.write_text(json.dumps(data), encoding="utf-8")
    assert runlock.peek() is None                       # stale ⇒ reported free
    assert runlock.acquire("owner-b")                    # reclaimed cleanly
    assert runlock.peek()["run_id"] == "owner-b"
    runlock.release("owner-b")


def test_runlock_release_only_releases_its_own(env):
    assert runlock.acquire("mine")
    runlock.release("someone-elses-run-id")   # not ours — must be a no-op
    assert runlock.peek() is not None
    runlock.release("mine")
    assert runlock.peek() is None


# ======================================================== startup orphan sweep
def test_orphan_sweep_blocks_stale_in_progress_card_with_no_lock(env):
    _write_card(ts, "orphan", status="in_progress", crew_id="2026-07-05_0099")
    seen = []
    autofeed._orphan_sweep(seen.append)
    card = ts.read_card("orphan")
    assert card["status"] == "blocked"
    assert "orphaned by observatory restart" in card["verdict"]
    assert any("orphan-swept orphan" in line for line in seen)


def test_orphan_sweep_ends_the_run_so_its_lane_departs_again(env):
    # a run.json left `running` with its panes up is a ceiling-less landing hold — the swept
    # card's run is stamped `orphaned`, as ⟳ unstick does (2026-10-02 run _0008)
    from conveyor_engine import runs
    rid = "2026-07-05_0098"
    runs.prepare_run(rid, card_slug="orphan2", workspace="/w")
    runs.set_status(rid, "running")
    _write_card(ts, "orphan2", status="in_progress", crew_id=rid)
    autofeed._orphan_sweep(lambda _t: None)
    assert ts.read_card("orphan2")["status"] == "blocked"
    assert runs.read_run(rid)["status"] == "orphaned"


def test_orphan_sweep_leaves_a_genuinely_locked_run_alone(env):
    _write_card(ts, "active", status="in_progress", crew_id="2026-07-05_0100")
    assert runlock.acquire("2026-07-05_0100")           # a real lock IS held for this run
    autofeed._orphan_sweep(lambda _t: None)
    assert ts.read_card("active")["status"] == "in_progress"   # untouched
    runlock.release("2026-07-05_0100")


def test_tick_once_runs_the_orphan_sweep_only_on_the_first_call(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "0")       # toggle OFF — no departures
    _write_card(ts, "orphan", status="in_progress", crew_id="2026-07-05_0101")
    state = autofeed.AutofeedState()                            # swept=False — first tick
    autofeed.tick_once(state, audit=lambda _t: None)
    assert ts.read_card("orphan")["status"] == "blocked"
    assert state.swept is True
    # re-orphan it by hand and tick again — the SECOND tick must NOT sweep again
    transitions.auto_return("orphan")
    autofeed.tick_once(state, audit=lambda _t: None)
    assert ts.read_card("orphan")["status"] == "in_progress"    # left alone this time


# =================================================== loud-skip audit — dedup across ticks
def test_loud_skip_audit_fires_once_then_stays_silent_until_the_set_changes(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    _write_card(ts, "deadrepo", repo_path=str(env / "does_not_exist"))
    audited = []
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, on_event=None, **kw: (_ for _ in ()).throw(
                            AssertionError("should never depart an unfixable loud-skip")))
    state = autofeed.AutofeedState(swept=True)
    autofeed.tick_once(state, audit=audited.append)
    autofeed.tick_once(state, audit=audited.append)      # same skip set — must NOT re-log
    skip_lines = [a for a in audited if "loud-skip" in a]
    assert len(skip_lines) == 1
    assert "deadrepo" in skip_lines[0]

    # Fix the card (it becomes departure-ready) — the skip set changes to EMPTY, no new skip
    # line. Fixed the ONLY way a queued card can be: pulled back off the rails, re-fitted,
    # re-sealed, re-queued. A card on the rails is frozen (train_store's sealed-on-rails
    # invariant), so an in-place repo_path edit is refused by design.
    ready_dir = env / "now_exists"
    ready_dir.mkdir()
    monkeypatch.setenv("HOME", str(env))
    ts.move_card("deadrepo", status="loadout")           # pull back → unseals, re-opens fitting
    ts.update_card("deadrepo", repo_path=f"~/{ready_dir.name}")
    ts.update_card("deadrepo", sealed=True)
    ts.move_card("deadrepo", status="on_rails")          # re-queued, armed
    calls = []
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, on_event=None, **kw: calls.append(card) or ("shipped", run_id))
    autofeed.tick_once(state, audit=audited.append)
    assert len(calls) == 1
    assert [a for a in audited if "loud-skip" in a] == skip_lines   # no NEW skip line logged


# ============================================================== train_status.json
def test_status_write_schema_and_atomic_heartbeat(env):
    _write_card(ts, "railed", status="on_rails")
    _write_card(ts, "running", status="in_progress", crew_id="2026-07-06_0001", verdict="")
    _write_card(ts, "done", status="shipped", verdict="branch-ready")
    first = status.write()
    assert set(first.keys()) == {"last_updated", "active_card", "cards",
                                 "lane", "lanes", "active_cards",          # 🛤 + per-lane view
                                 "held", "held_cards"}                     # HOLD: waiting for the operator
    assert first["active_card"] == "running"                               # kept for old readers
    assert first["lane"] == 1 and first["lanes"] == 1
    assert first["active_cards"] == {"1": "running"}
    assert first["held"] is False and first["held_cards"] == {"1": False}
    by_slug = {c["slug"]: c for c in first["cards"]}
    assert by_slug["running"]["status"] == "in_progress"
    assert by_slug["done"]["finished_at"]                 # shipped card carries a finish stamp
    assert by_slug["railed"]["finished_at"] == ""
    assert by_slug["done"]["verdict_tail"] == "branch-ready"

    # atomic + a fresh write is a real heartbeat (timestamp advances or at least round-trips)
    on_disk = json.loads(status.status_path().read_text(encoding="utf-8"))
    assert on_disk == first
    second = status.write()
    assert second["active_card"] == "running"


def test_status_read_returns_empty_dict_when_absent(env):
    assert status.read() == {}


# ---- heartbeat: train_status.json is refreshed on EVERY tick, not just a departure ----
def test_tick_heartbeat_advances_even_when_toggle_is_off(env, monkeypatch):
    """The default (OFF) state is the COMMON case — a supervisor polling for 'is the
    dispatcher alive' must see last_updated move even when nothing departs this tick."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "0")
    assert status.read() == {}                          # nothing written yet
    state = autofeed.AutofeedState(swept=True)
    run_id = autofeed.tick_once(state, audit=lambda _t: None)
    assert run_id is None
    first = status.read()
    assert first.get("last_updated")                    # the heartbeat fired despite toggle OFF


def test_tick_heartbeat_advances_when_toggle_on_but_no_eligible_card(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    state = autofeed.AutofeedState(swept=True)
    assert autofeed.tick_once(state, audit=lambda _t: None) is None
    assert status.read().get("last_updated")


def test_tick_heartbeat_advances_when_lock_already_held(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    assert runlock.acquire("2026-07-06_7777")
    state = autofeed.AutofeedState(swept=True)
    assert autofeed.tick_once(state, audit=lambda _t: None) is None
    assert status.read().get("last_updated")
    runlock.release("2026-07-06_7777")


# ============================================================ maiden-departure flag (API)
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "operator_settings.yaml"))
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    import app as appmod
    return TestClient(appmod.app)         # not entered as a context manager -> no lifespan tasks


def test_maiden_played_endpoint_is_idempotent(client):
    r1 = client.post("/api/train/maiden_played")
    assert r1.status_code == 200
    assert r1.json()["board"]["maiden_departure_played"] is True
    r2 = client.post("/api/train/maiden_played")            # second call — no-op, no error
    assert r2.status_code == 200
    assert r2.json()["board"]["maiden_departure_played"] is True


def test_autofeed_settings_get_default_off_and_save_round_trips(client, tmp_path, monkeypatch):
    monkeypatch.delenv("OBSERVATORY_TRAIN_AUTOFEED", raising=False)
    r = client.get("/api/train/settings")
    assert r.status_code == 200
    assert r.json()["autofeed"] is False

    r2 = client.post("/api/train/settings", json={"autofeed": True})
    assert r2.status_code == 200
    assert r2.json()["autofeed"] is True

    r3 = client.get("/api/train/settings")
    assert r3.json()["autofeed"] is True


def test_an_observatory_start_clears_every_lanes_old_departure_alert():
    """The operator, 2026-11-19: a lane-3 "settings drift" alert from 18 hours earlier (raised
    before its fix, on a lane that never departed again) came back after every restart. The
    autofeed's start empties every slot; a problem that is still real is written again by the
    next departure on its lane."""
    from conveyor_engine import autofeed, panel_error_antigravity as panel_error
    for lane in (1, 3):
        panel_error.record(kind="settings_drift", detail=f"old drift on lane {lane}", lane=lane)
    assert panel_error.read(lane=3) is not None
    assert autofeed.clear_departure_alerts_at_boot() == 2
    assert all(panel_error.read(lane=n) is None for n in (1, 2, 3))
    assert panel_error.read() is None
    assert autofeed.clear_departure_alerts_at_boot() == 0      # nothing open: a no-op


def test_the_autofeed_loop_clears_them_when_it_starts(monkeypatch):
    import asyncio
    import contextlib
    import time
    from conveyor_engine import autofeed, panel_error_antigravity as panel_error, restart_queue
    monkeypatch.setattr(restart_queue, "stamp_boot", lambda: None)
    panel_error.record(kind="settings_drift", detail="old drift", lane=2)

    async def start_then_stop():
        task = asyncio.create_task(autofeed.autofeed_loop(interval=3600))
        # A deadline, not a count of sleeps: the clear runs after two hops to a worker thread,
        # which outlasted 100 x 0.02 s on a loaded Windows runner.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            await asyncio.sleep(0.02)
            if panel_error.read(lane=2) is None:
                break
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(start_then_stop())
    assert panel_error.read(lane=2) is None
