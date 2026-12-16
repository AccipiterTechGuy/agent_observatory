"""🛤 Crew Train LANES — 1 to 3 trains at once, one per lane, through ONE engine.

Covers the server half of the rail yard: the lane count (``board.json``), the 🎫 colour rule
(same colour, same lane), auto-placement when raising and the refusal when lowering, the picker
per lane, per-lane lock / status / calibration names (lane 1 keeps today's), unique run ids for
concurrent departures, the restart invariants R1–R3 + the restart queue, the pane badge, the
``/api/train/lanes`` + lane-aware move / stop routes, and ``trainctl lanes`` / ``move --lane``.

Every train file is isolated to tmp (store, runs, status, calibration, operator settings), and
no TestClient is entered as a context manager — no lifespan, no autofeed, no orphan sweep.
"""
from __future__ import annotations

import importlib
import io
import json
import os
import sys
import subprocess
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import train_store as ts
from conveyor_engine import (autofeed, landing, panel_error_antigravity as panel_error, picker,
                             restart_queue, runlock, runs, status)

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
    train = tmp_path / "train"
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(train))
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_STATUS_FILE", str(tmp_path / "train_status.json"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_FILE", str(tmp_path / "calibration_error.json"))
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "settings.yaml"))
    monkeypatch.delenv("OBSERVATORY_TRAIN_AUTOFEED", raising=False)
    train.mkdir(parents=True, exist_ok=True)
    (train / "agent_config.json").write_text(json.dumps(_CFG), encoding="utf-8")
    (tmp_path / "repo").mkdir()
    importlib.reload(ts)
    return tmp_path


def _card(env, slug, *, status="on_rails", track=None, lane=None, order=0.0, crew_id=""):
    ts._cards_dir().mkdir(parents=True, exist_ok=True)
    card = {
        "slug": slug, "title": slug, "status": status, "sealed": True, "track": track,
        "lane": lane, "repo_path": str(env / "repo"), "order": order, "crew_id": crew_id,
        "created_at": f"2026-10-02T00:00:{int(order):02d}+03:00",
    }
    ts._card_file(slug).write_text(json.dumps(card), encoding="utf-8")
    return ts.read_card(slug)


def _set_board_lanes(n):
    ts._board_file().parent.mkdir(parents=True, exist_ok=True)
    ts._board_file().write_text(json.dumps({"lanes": n}), encoding="utf-8")


def _lanes_of(*slugs):
    return {s: ts.card_lane(ts.read_card(s)) for s in slugs}


def _rails_in_lane(lane):
    return [c["slug"] for c in ts.list_cards()
            if c["status"] == "on_rails" and ts.card_lane(c) == lane]


# =========================================================================== board.json
def test_board_lanes_default_to_one_and_survive_the_maiden_flag(env):
    assert ts.read_board() == {"maiden_departure_played": False, "lanes": 1}
    assert ts.LANES_SUPPORTED == 3
    ts.set_lanes(3)
    ts.set_maiden_departure_played(True)                  # must not drop the lane count
    assert ts.read_board() == {"maiden_departure_played": True, "lanes": 3}
    ts._board_file().write_text(json.dumps({"lanes": 9}), encoding="utf-8")
    assert ts.board_lanes() == 1                          # garbage reads as today's board


def test_set_lanes_refuses_out_of_range(env):
    for bad in (0, 4, "2", True, None):
        with pytest.raises(ts.InvalidField):
            ts.set_lanes(bad)


# ====================================================================== 🎫 colour rule
def test_colour_rule_forces_the_lane_of_the_same_track_and_says_so(env):
    _set_board_lanes(3)
    _card(env, "a", status="loadout", track=5)
    _card(env, "b", status="loadout", track=5)
    assert ts.move_card("a", status="on_rails", lane=2)["lane"] == 2
    moved = ts.move_card("b", status="on_rails", lane=3)    # asks for 3, T5 rides lane 2
    assert moved["lane"] == 2
    assert "same colour, same lane" in moved["lane_note"] and "lane 2" in moved["lane_note"]
    assert "lane_note" not in ts.read_card("b")              # transient, never stored
    assert _rails_in_lane(2) == ["a", "b"]                   # behind a, in order


@pytest.mark.parametrize("peer_status", ["in_progress", "blocked"])
def test_running_or_blocked_card_pins_its_colour(env, peer_status):
    _set_board_lanes(3)
    _card(env, "head", status=peer_status, track=4, lane=3)
    _card(env, "next", status="loadout", track=4)
    assert ts.move_card("next", status="on_rails", lane=1)["lane"] == 3


def test_untracked_takes_requested_lane_else_least_loaded(env):
    _set_board_lanes(3)
    _card(env, "r1", status="in_progress", lane=1)
    _card(env, "w1", status="on_rails", lane=1, order=0)
    _card(env, "w2", status="on_rails", lane=2, order=1)
    _card(env, "x", status="loadout")
    _card(env, "y", status="loadout")
    assert ts.move_card("x", status="on_rails")["lane"] == 3       # lane 3 is empty
    assert ts.move_card("y", status="on_rails", lane=1)["lane"] == 1
    with pytest.raises(ts.InvalidField):
        _set_board_lanes(2)
        ts.move_card("y", status="on_rails", lane=3)                # no such lane on this board


def test_order_is_the_position_within_the_lane(env):
    _set_board_lanes(2)
    _card(env, "a1", lane=1, order=0)
    _card(env, "b1", lane=2, order=1)
    _card(env, "a2", lane=1, order=2)
    _card(env, "b2", lane=2, order=3)
    _card(env, "n", status="loadout")
    ts.move_card("n", status="on_rails", lane=2, order=0)           # head of lane 2
    assert _rails_in_lane(2) == ["n", "b1", "b2"]
    assert _rails_in_lane(1) == ["a1", "a2"]
    ts.move_card("a1", status="on_rails", order=5)                  # reorder within its lane
    assert _rails_in_lane(1) == ["a2", "a1"]


def test_one_lane_board_keeps_todays_column_order(env):
    _card(env, "a", order=0)
    _card(env, "b", order=1)
    _card(env, "c", status="loadout")
    ts.move_card("c", status="on_rails", order=1)
    assert [c["slug"] for c in ts.list_cards() if c["status"] == "on_rails"] == ["a", "c", "b"]
    assert ts.read_card("c")["lane"] == 1


def test_pulling_back_to_loadout_drops_the_lane(env):
    _set_board_lanes(2)
    _card(env, "a", lane=2)
    assert ts.move_card("a", status="loadout")["lane"] is None


# ============================================================== raise / lower the count
def test_raising_auto_places_other_colours_onto_the_empty_lanes(env):
    _card(env, "run4", status="in_progress", track=4, lane=1)
    _card(env, "t4b", track=4, order=0)
    _card(env, "t2a", track=2, order=1)
    _card(env, "t4c", track=4, order=2)
    _card(env, "t5a", track=5, order=3)
    _card(env, "t2b", track=2, order=4)
    _card(env, "solo", order=5)
    res = ts.set_lanes(3)
    assert res["lanes"] == 3 and res["previous"] == 1
    lanes = _lanes_of("t4b", "t4c", "t2a", "t2b", "t5a", "solo")
    assert lanes["t4b"] == lanes["t4c"] == 1                 # the running colour stays
    assert lanes["t2a"] == lanes["t2b"] == 2                 # one colour per empty lane, in order
    assert lanes["t5a"] == 3
    assert lanes["solo"] == 1                                # no empty lane left for it
    assert {m["slug"] for m in res["moved"]} == {"t2a", "t2b", "t5a"}


def test_lowering_is_refused_while_a_removed_lane_runs(env):
    _set_board_lanes(3)
    _card(env, "r3", status="in_progress", lane=3, crew_id="2026-10-02_0007")
    with pytest.raises(ts.InvalidField) as ei:
        ts.set_lanes(2)
    assert "lane 3" in str(ei.value) and "r3" in str(ei.value)
    with pytest.raises(ts.InvalidField) as ei:
        ts.set_lanes(2, busy={2: "run 2026-10-02_0008"})       # lane 2 departing (lock held)
    assert ts.board_lanes() == 3


def test_lowering_moves_waiting_cards_to_lane_one_in_order(env):
    _set_board_lanes(3)
    _card(env, "a1", lane=1, order=0)
    _card(env, "c1", lane=3, order=1)
    _card(env, "b1", lane=2, order=2)
    _card(env, "c2", lane=3, order=3)
    _card(env, "a2", lane=1, order=4)
    res = ts.set_lanes(1)
    assert {m["slug"] for m in res["moved"]} == {"c1", "c2", "b1"}
    assert _rails_in_lane(1) == ["a1", "a2", "c1", "b1", "c2"]


# ======================================================================== picker per lane
def test_picker_per_lane_a_running_lane_holds_only_itself(env):
    _set_board_lanes(3)
    _card(env, "run1", status="in_progress", lane=1)
    _card(env, "w1", lane=1, order=0)
    _card(env, "w2", lane=2, order=1)
    cards = ts.list_cards()
    assert picker.pick_next(cards, lane=1, lanes=3) == (None, [])
    assert picker.pick_next(cards, lane=2, lanes=3)[0]["slug"] == "w2"
    assert picker.pick_next(cards, lane=3, lanes=3)[0] is None
    assert picker.pick_next(cards)[0] is None                # no lane = today's board-wide rule


def test_picker_blocked_card_freezes_only_its_track(env):
    _set_board_lanes(2)
    _card(env, "blk", status="blocked", track=4, lane=1)
    _card(env, "t4", track=4, lane=1, order=0)
    _card(env, "t1", track=1, lane=1, order=1)
    _card(env, "w2", lane=2, order=2)
    cards = ts.list_cards()
    assert picker.pick_next(cards, lane=1, lanes=2)[0]["slug"] == "t1"
    assert picker.pick_next(cards, lane=2, lanes=2)[0]["slug"] == "w2"


# ================================================================= per-lane file names
def test_lock_names_per_lane_and_lane_one_unchanged(env):
    root = env / "train_runs"
    assert runlock.lock_path() == root / ".active.json"
    assert runlock.lock_path(1) == root / ".active.json"
    assert runlock.lock_path(2) == root / ".active.lane2.json"
    assert runlock.lock_path(3) == root / ".active.lane3.json"
    assert runlock.acquire("r2", 2) and runlock.acquire("r3", 3)
    assert not runlock.lock_path(1).exists()
    assert runlock.peek(1) is None and runlock.peek(2)["run_id"] == "r2"
    assert runlock.peek()["run_id"] == "r2"                  # any lane
    assert set(runlock.live_locks()) == {2, 3}
    assert not runlock.acquire("other", 2)                   # one live run per lane
    assert runlock.force_release("r3") and runlock.peek(3) is None
    assert runlock.peek(2) is not None                       # a bystander lane untouched
    runlock.release("r2")
    assert runlock.live_locks() == {}


def test_status_files_per_lane(env):
    _set_board_lanes(3)
    _card(env, "run2", status="in_progress", lane=2)
    _card(env, "run3", status="in_progress", lane=3)
    first = status.write()
    assert first["active_card"] is None and first["lane"] == 1
    assert first["active_cards"] == {"1": None, "2": "run2", "3": "run3"}
    assert status.status_path(1) == env / "train_status.json"
    assert status.status_path(2) == env / "train_status.lane2.json"
    assert status.read(2)["active_card"] == "run2"
    assert status.read(3)["active_card"] == "run3"
    ts.move_card("run3", status="blocked", by="engine")
    ts.set_lanes(2)
    status.write()
    assert not status.status_path(3).exists()                # a closed lane's file never lies


def test_calibration_error_per_lane(env):
    assert panel_error.path(1) == env / "calibration_error.json"
    assert panel_error.path(2) == env / "calibration_error.lane2.json"
    panel_error.record(kind="model_no_match", detail="lane one", lane=1)
    time.sleep(1.1)
    panel_error.record(kind="setup_failed", detail="lane two", lane=2)
    assert panel_error.read()["detail"] == "lane two"        # newest across lanes
    assert panel_error.read()["lane"] == 2
    panel_error.clear(2)                                     # a clean lane-2 departure
    assert panel_error.read()["detail"] == "lane one"        # lane 1's error still open
    panel_error.clear()
    assert panel_error.read() is None


def test_calibration_slot_follows_the_runs_lane(env):
    rid = runs.new_run_id()
    runs.prepare_run(rid, card_slug="c", workspace="/w", lane=3)
    panel_error.record(kind="setup_failed", detail="x", run_id=rid)
    assert panel_error.read(3)["detail"] == "x" and panel_error.read(1) is None


# =========================================================== run ids, run.json lane
def test_run_ids_are_unique_under_concurrent_minting(env):
    got, barrier = [], threading.Barrier(8)

    def mint():
        barrier.wait()
        got.append(runs.new_run_id())

    threads = [threading.Thread(target=mint) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(got)) == 8
    assert all(runs.run_dir(r).is_dir() for r in got)        # reserved
    assert runs.release_run_id(got[0]) and not runs.run_dir(got[0]).exists()


def test_run_json_carries_its_lane(env):
    rid = runs.new_run_id()
    runs.prepare_run(rid, card_slug="c", workspace="/w", lane=2)
    assert runs.read_run(rid)["lane"] == 2
    runs.set_status(rid, "running")                          # round-trips
    runs.set_panes(rid, {"CO": "p1"})
    assert runs.read_run(rid)["lane"] == 2
    assert runs.run_lane({}) == 1 and runs.run_lane({"lane": "x"}) == 1


def test_two_lanes_depart_in_the_same_tick_with_their_own_ids(env, monkeypatch):
    """Two lane threads depart side by side: two run ids, each lane its own lock file, lane 1's
    ``.active.json`` untouched, and the card + run carry the lane."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    _set_board_lanes(3)
    _card(env, "snake", track=5, lane=2, order=0)
    _card(env, "ttt", track=6, lane=3, order=1)
    both_in, release = threading.Barrier(3), threading.Event()
    seen = {}

    def fake_depart(card, run_id=None, on_event=None, audit=None, lane=None, **kw):
        from conveyor_engine import transitions
        runs.prepare_run(run_id, card_slug=card["slug"], workspace="/w", lane=lane)
        transitions.depart(card["slug"], run_id, lane=lane)
        seen[lane] = (card["slug"], run_id, runlock.lock_path(lane).exists())
        both_in.wait(timeout=10)
        release.wait(timeout=10)
        return ("shipped", run_id)

    monkeypatch.setattr("conveyor_engine.departure.depart_and_run", fake_depart)
    state = autofeed.AutofeedState(swept=True)
    out = {}
    threads = [threading.Thread(target=lambda n=n: out.__setitem__(n, autofeed.lane_tick(state, n)))
               for n in (2, 3)]
    for t in threads:
        t.start()
    both_in.wait(timeout=10)                                 # both lanes are out at once
    assert runlock.lock_path(2).exists() and runlock.lock_path(3).exists()
    assert not runlock.lock_path(1).exists()
    release.set()
    for t in threads:
        t.join(timeout=10)
    assert out[2] and out[3] and out[2] != out[3]
    assert seen[2][0] == "snake" and seen[3][0] == "ttt" and seen[2][2] and seen[3][2]
    assert runs.read_run(out[2])["lane"] == 2 and runs.read_run(out[3])["lane"] == 3
    assert ts.read_card("snake")["lane"] == 2 and ts.read_card("snake")["status"] == "in_progress"
    assert runlock.live_locks() == {}                        # both released after the run


def test_tick_once_on_a_one_lane_board_is_todays_tick(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    _card(env, "a", order=0)
    _card(env, "b", order=1)
    calls = []
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, lane=None, **kw: calls.append((card["slug"], lane))
                        or ("shipped", run_id))
    assert autofeed.tick_once(autofeed.AutofeedState(swept=True))
    assert calls == [("a", 1)]                               # one departure, lane 1, head first


def test_refused_departure_hands_its_run_id_back(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    _card(env, "a")
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, **kw: ("refused: preflight", None))
    autofeed.tick_once(autofeed.AutofeedState(swept=True))
    assert runs.list_run_ids() == []                         # no empty run dir left behind


def test_orphan_sweep_checks_each_lanes_lock(env):
    _set_board_lanes(3)
    _card(env, "live2", status="in_progress", lane=2, crew_id="2026-10-02_0001")
    _card(env, "dead3", status="in_progress", lane=3, crew_id="2026-10-02_0002")
    assert runlock.acquire("2026-10-02_0001", 2)
    try:
        autofeed._orphan_sweep(lambda _t: None)
        assert ts.read_card("live2")["status"] == "in_progress"
        assert ts.read_card("dead3")["status"] == "blocked"
    finally:
        runlock.release("2026-10-02_0001", 2)


# ============================================================================ R1 – R3
NOW = 1_800_000_000.0


def _iso(ts_):
    import datetime as dt
    return dt.datetime.fromtimestamp(ts_).astimezone().isoformat(timespec="seconds")


def _landing_run(rid, *, lane, repo_root, shipped_ago=60.0):
    runs.prepare_run(rid, card_slug=f"card-{rid[-4:]}", workspace="/w", lane=lane,
                     repo_root=repo_root)
    runs.set_panes(rid, {"SU": f"pane-{rid}"})
    runs.set_status(rid, "shipped")
    runs.set_shipped_at(rid, _iso(NOW - shipped_ago))


@pytest.fixture
def ptyd_alive(monkeypatch):
    monkeypatch.setattr(landing, "_ptyd_live_ids",
                        lambda: {f"pane-2026-10-02_{n:04d}" for n in range(1, 10)})


def test_R3_another_repos_landing_holds_only_its_lane(env, ptyd_alive):
    _set_board_lanes(3)
    _landing_run("2026-10-02_0001", lane=2, repo_root=str(env / "repo"))
    assert landing.landing_hold(now=NOW, lane=2)["run_id"] == "2026-10-02_0001"
    assert landing.landing_hold(now=NOW, lane=2)["scope"] == "lane"
    assert landing.landing_hold(now=NOW, lane=1) is None
    assert landing.landing_hold(now=NOW, lane=3) is None
    assert landing.landing_hold(now=NOW) is not None          # the board-wide reading still sees it


def test_R2_observatory_repo_landing_before_its_restart_holds_every_lane(env, ptyd_alive, monkeypatch):
    _set_board_lanes(3)
    _landing_run("2026-10-02_0001", lane=1, repo_root=str(runs._main_suite_root()))
    monkeypatch.setattr(restart_queue, "observatory_boot_ts", lambda: NOW - 3600)   # booted before ship
    for n in (1, 2, 3):
        hold = landing.landing_hold(now=NOW, lane=n)
        assert hold and hold["scope"] == "all"
    # …and once the observatory has restarted after the ship, it holds only its own lane (R3)
    monkeypatch.setattr(restart_queue, "observatory_boot_ts", lambda: NOW - 5)
    assert landing.landing_hold(now=NOW, lane=1)["scope"] == "lane"
    assert landing.landing_hold(now=NOW, lane=2) is None


def test_R2_a_queued_restart_holds_every_lane(env):
    _set_board_lanes(3)
    restart_queue.request("2026-10-02_0001")
    for n in (1, 2, 3):
        hold = landing.landing_hold(now=NOW, lane=n)
        assert hold["kind"] == "restart" and hold["scope"] == "all"
        assert "QUEUED" in landing.hold_line(hold)


def test_one_lane_board_a_landing_on_a_closed_lane_still_holds_lane_one(env, ptyd_alive):
    _landing_run("2026-10-02_0001", lane=3, repo_root=str(env / "repo"))   # lanes lowered since
    assert landing.landing_hold(now=NOW, lane=1)["run_id"] == "2026-10-02_0001"


def test_landing_sees_an_old_active_run_held_by_a_lane_lock(env, ptyd_alive, monkeypatch):
    _set_board_lanes(3)
    old = "2026-10-02_0001"
    runs.prepare_run(old, card_slug="long", workspace="/w", lane=2, repo_root=str(env / "repo"))
    runs.set_panes(old, {"CO": f"pane-{old}"})
    runs.set_status(old, "running")
    os.utime(runs.run_json_path(old), (NOW - 99999, NOW - 99999))
    for n in range(2, 8):                                    # many newer runs on other lanes
        runs.prepare_run(f"2026-10-02_{n:04d}", card_slug="x", workspace="/w", lane=3)
    assert runlock.acquire(old, 2)
    try:
        assert landing.landing_hold(now=NOW, lane=2)["run_id"] == old
    finally:
        runlock.release(old, 2)


# ============================================================ R1: the restart queue
def test_restart_queue_waits_for_running_lanes_then_fires_once(env):
    rid = runs.new_run_id()
    runs.prepare_run(rid, card_slug="c", workspace="/w")
    restart_queue.request(rid)
    restart_queue.request("someone-else")                    # one restart serves every request
    assert restart_queue.read_pending()["run_id"] == rid
    fired = []
    assert runlock.acquire("2026-10-02_0099", 2)             # lane 2 is running
    try:
        assert restart_queue.service(launcher=lambda: fired.append(1)) == "waiting"
        assert restart_queue.service(launcher=lambda: fired.append(1)) == "waiting"
        assert fired == []                                   # R1: never under a running lane
    finally:
        runlock.release("2026-10-02_0099", 2)
    assert restart_queue.service(launcher=lambda: fired.append(1)) == "fired"
    assert fired == [1]
    assert restart_queue.service(launcher=lambda: fired.append(1)) == "firing"
    assert fired == [1]
    log = runs.log_path(rid).read_text(encoding="utf-8")
    assert "restart QUEUED" in log and "RUNNING NOW" in log
    # a fire that never killed this process is given up (the board must not freeze)
    later = time.time() + restart_queue.FIRE_GRACE_S + 5
    assert restart_queue.service(now=later) == "failed"
    assert restart_queue.read_pending() is None


def test_restart_queue_new_process_clears_a_request_older_than_its_boot(env, monkeypatch):
    rid = runs.new_run_id()
    runs.prepare_run(rid, card_slug="c", workspace="/w")
    restart_queue.request(rid)
    monkeypatch.setattr(restart_queue, "_own_boot_ts", lambda: time.time() + 60)   # booted after
    assert restart_queue.service() == "done"
    assert restart_queue.read_pending() is None
    assert "restart DONE" in runs.log_path(rid).read_text(encoding="utf-8")


def test_housekeeping_performs_a_queued_restart_only_when_no_lane_runs(env, monkeypatch):
    fired = []
    monkeypatch.setattr(restart_queue, "launch_restart", lambda: fired.append(1))
    restart_queue.request("2026-10-02_0001")
    assert runlock.acquire("2026-10-02_0002", 3)
    state = autofeed.AutofeedState(swept=True)
    autofeed.housekeeping_tick(state)
    assert fired == []
    runlock.release("2026-10-02_0002", 3)
    autofeed.housekeeping_tick(state)
    assert fired == [1]


def test_no_lane_departs_while_a_restart_is_queued(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    _set_board_lanes(2)
    _card(env, "a", lane=2)
    restart_queue.request("2026-10-02_0001")
    calls = []
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, **kw: calls.append(card) or ("shipped", run_id))
    assert autofeed.lane_tick(autofeed.AutofeedState(swept=True), 2) is None
    assert calls == [] and ts.read_card("a")["status"] == "on_rails"


# ======================================================= bash: landing-check / queue-restart
def _bin(rid, role):
    return str(runs.run_dir(rid) / "bin" / role)


def test_landing_check_reads_every_lanes_lock(env):
    rid = runs.new_run_id()
    runs.prepare_run(rid, card_slug="c", workspace="/w")
    assert runlock.acquire("2026-10-02_0042", 3)              # a train out on lane 3
    try:
        r = subprocess.run([_bin(rid, "supervisor"), "landing-check"],
                           capture_output=True, text=True, timeout=60, encoding="utf-8")
        assert r.returncode == 3 and "HOLD" in r.stdout
        assert "2026-10-02_0042" in r.stdout and "queue-restart" in r.stdout
    finally:
        runlock.release("2026-10-02_0042", 3)
    r = subprocess.run([_bin(rid, "supervisor"), "landing-check"],
                       capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert r.returncode == 0 and "SAFE" in r.stdout


def test_queue_restart_writes_the_queue_and_logs_it(env):
    rid = runs.new_run_id()
    runs.prepare_run(rid, card_slug="c", workspace="/w")
    r = subprocess.run([_bin(rid, "coder"), "queue-restart"], capture_output=True, text=True,
                       timeout=60, encoding="utf-8")
    assert r.returncode == 2 and restart_queue.read_pending() is None   # supervisor-only
    r = subprocess.run([_bin(rid, "supervisor"), "queue-restart"], capture_output=True,
                       text=True, timeout=60, encoding="utf-8")
    assert r.returncode == 0 and "QUEUED" in r.stdout
    pend = restart_queue.read_pending()
    assert pend["run_id"] == rid and pend["requested_ts"] > 0
    assert "RESTART QUEUED" in runs.log_path(rid).read_text(encoding="utf-8")


def test_another_repos_run_can_never_queue_an_observatory_restart(env):
    """2026-10-02: a worm-game SU queued an observatory restart and the engine performed it.
    Only a card whose repo IS the observatory's may: the script refuses (and landing-check says
    there is nothing to guard), and the engine drops a request that slipped in anyway."""
    rid = runs.new_run_id()
    runs.prepare_run(rid, card_slug="c", workspace="/w", repo_root=str(env / "repo"))
    assert runlock.acquire("2026-10-02_0042", 3)              # a train out on lane 3
    try:
        r = subprocess.run([_bin(rid, "supervisor"), "landing-check"],
                           capture_output=True, text=True, timeout=60, encoding="utf-8")
        assert r.returncode == 0 and "NOT YOURS" in r.stdout and "HOLD" not in r.stdout
    finally:
        runlock.release("2026-10-02_0042", 3)
    r = subprocess.run([_bin(rid, "supervisor"), "queue-restart"], capture_output=True,
                       text=True, timeout=60, encoding="utf-8")
    assert r.returncode == 2 and "refused" in r.stderr
    assert restart_queue.read_pending() is None
    restart_queue.request(rid)                                # e.g. an older run's bin/ script
    fired = []
    assert restart_queue.service(launcher=lambda: fired.append(1)) == "refused"
    assert fired == [] and restart_queue.read_pending() is None
    assert "restart REFUSED" in runs.log_path(rid).read_text(encoding="utf-8")


def test_the_observatory_repos_run_still_queues_its_restart(env):
    rid = runs.new_run_id()
    runs.prepare_run(rid, card_slug="c", workspace="/w", repo_root=str(runs._main_suite_root()))
    r = subprocess.run([_bin(rid, "supervisor"), "queue-restart"], capture_output=True,
                       text=True, timeout=60, encoding="utf-8")
    assert r.returncode == 0 and "QUEUED" in r.stdout
    fired = []
    assert restart_queue.service(launcher=lambda: fired.append(1)) == "fired" and fired == [1]


def test_su_briefing_on_lane_two_names_its_panes(env):
    from conveyor_engine import briefings
    from conveyor_engine.loop import RunContext
    ctx = RunContext(run_id="r", run_dir="/runs/r", workspace="/w", branch="b", base="x",
                     repo_root="/repo", card_slug="c", lane=2)
    for text in (briefings.render_co_briefing({"slug": "c", "spec": "s"}, ctx),
                 briefings.render_su_briefing({"slug": "c", "spec": "s"}, ctx,
                                              merge_enabled=True, push_enabled=True)):
        assert "LANE 2" in text and "Train 2 CO" in text
    ctx1 = RunContext(run_id="r", run_dir="/runs/r", workspace="/w")
    assert "LANE" not in briefings.render_co_briefing({"slug": "c", "spec": "s"}, ctx1)


# ======================================================================== pane badge
def test_pane_badge_names_the_lane(env):
    from conveyor_engine import pane_info
    rid = runs.new_run_id()
    runs.prepare_run(rid, card_slug="c", workspace="/w", lane=2)
    runs.set_panes(rid, {"CO": "pane-x"})
    pane_info.reset_cache()
    info = pane_info.pane_train_info(force=True)
    assert info["pane-x"]["lane"] == 2
    pane_info.reset_cache()


def test_terminals_badge_reads_train_lane_role(monkeypatch):
    from test_train_pane_badge import _install_terminal_fakes, _pane, _terminal_rows
    pane_live = _install_terminal_fakes(
        monkeypatch, [_pane("p2")],
        train_map={"p2": {"run_id": "r", "card_slug": "c", "status": "running", "role": "CO",
                          "pos": 1, "total": 3, "lane": 2}})
    row = _terminal_rows(pane_live)[0]
    assert row["train_owner"] == "Train 2" and row["train_role"] == "CO"   # badge "Train 2 CO"


# ============================================================================ the API
@pytest.fixture
def client(env):
    import app as appmod
    return TestClient(appmod.app)        # NOT a context manager → no lifespan, no autofeed


def test_api_lanes_sets_and_refuses(client, env, monkeypatch):
    r = client.post("/api/train/lanes", json={"lanes": 3})
    assert r.status_code == 200 and r.json()["lanes"] == 3
    assert client.get("/api/train/state").json()["board"]["lanes"] == 3
    assert client.post("/api/train/lanes", json={"lanes": 4}).status_code == 400
    assert client.post("/api/train/lanes", json={"lanes": "2"}).status_code == 400
    monkeypatch.setattr(ts, "LANES_SUPPORTED", 1)
    r = client.post("/api/train/lanes", json={"lanes": 2})
    assert r.status_code == 400 and "preview" in r.json()["error"]


def test_api_lanes_refuses_lowering_under_a_departing_lane(client, env):
    _set_board_lanes(3)
    assert runlock.acquire("2026-10-02_0005", 3)
    try:
        r = client.post("/api/train/lanes", json={"lanes": 2})
        assert r.status_code == 409 and "lane 3" in r.json()["error"]
    finally:
        runlock.release("2026-10-02_0005", 3)
    assert client.post("/api/train/lanes", json={"lanes": 2}).status_code == 200


def test_api_move_with_lane_reports_the_colour_rule(client, env):
    _set_board_lanes(3)
    _card(env, "a", track=5, lane=2)
    _card(env, "b", status="loadout", track=5)
    r = client.post("/api/train/card/b/move", json={"status": "on_rails", "lane": 3})
    body = r.json()
    assert r.status_code == 200 and body["card"]["lane"] == 2
    assert "same colour, same lane" in body["note"] and "lane_note" not in body["card"]
    assert client.post("/api/train/card/b/move",
                       json={"status": "on_rails", "lane": "x"}).status_code == 400


def test_api_state_carries_lanes_and_per_lane_run_state(client, env):
    _set_board_lanes(2)
    _card(env, "run2", status="in_progress", lane=2, crew_id="2026-10-02_0003")
    _card(env, "w1", lane=1)
    d = client.get("/api/train/state").json()
    assert d["board"]["lanes"] == 2 and d["lanes_supported"] == 3
    by = {c["slug"]: c for c in d["cards"]}
    assert by["run2"]["lane"] == 2 and by["w1"]["lane"] == 1
    lanes = {x["lane"]: x for x in d["lanes_state"]}
    assert lanes[2]["running_card"] == "run2" and lanes[2]["run_id"] == "2026-10-02_0003"
    assert lanes[1]["running_card"] is None and lanes[1]["waiting"] == 1
    assert d["restart_pending"] is None


def test_api_stop_one_lane_leaves_the_other_running(client, env, monkeypatch):
    from conveyor_engine import panes as _panes
    monkeypatch.setattr(_panes, "stop_run_panes", lambda *a, **k: [])
    _set_board_lanes(3)
    for lane, rid in ((2, "2026-10-02_0011"), (3, "2026-10-02_0012")):
        runs.prepare_run(rid, card_slug=f"c{lane}", workspace="/w", lane=lane)
        _card(env, f"c{lane}", status="in_progress", lane=lane, crew_id=rid)
        assert runlock.acquire(rid, lane)
    try:
        r = client.post("/api/train/stop", json={"lane": 2}).json()
        assert r["ok"] and [s["lane"] for s in r["stopped"]] == [2]
        assert ts.read_card("c2")["status"] == "blocked"
        assert ts.read_card("c3")["status"] == "in_progress"          # lane 3 keeps running
        assert runlock.peek(2) is None and runlock.peek(3) is not None
        assert runs.stop_requested("2026-10-02_0011") and not runs.stop_requested("2026-10-02_0012")
        r = client.post("/api/train/stop", json={"lane": 2}).json()
        assert r["stopped"] == [] and "no active run on lane 2" in r["note"]
        r = client.post("/api/train/stop").json()                     # no lane = every lane
        assert [s["lane"] for s in r["stopped"]] == [3]
        assert ts.read_card("c3")["status"] == "blocked"
    finally:
        runlock.release("2026-10-02_0012", 3)
    assert client.post("/api/train/stop", json={"lane": 7}).status_code == 400


def _dead_pid() -> int:
    """A pid no process holds. Not a just-exited child's pid: Windows hands a freed pid
    straight to the next new process, so that one can be live again. 4194308 is above
    Linux's PID_MAX_LIMIT and macOS's 99998, and far beyond any pid Windows allocates."""
    return 4_194_308


def test_api_stop_halts_a_run_whose_engine_is_gone(client, env, monkeypatch):
    """2026-10-02 run _0008: a `--live` driver died after its SU's PASS — the card stayed 🚂,
    its panes stayed up, its lock named a dead pid, and ⏹ STOP found "no active run" and did
    nothing. STOP now halts it like any run, and ENDS the run so its lane is free again."""
    from conveyor_engine import panes as _panes
    halted = []
    monkeypatch.setattr(_panes, "stop_run_panes", lambda p, *a, **k: halted.append(p) or ["CO"])
    _set_board_lanes(2)
    rid = "2026-10-02_0021"
    runs.prepare_run(rid, card_slug="gone", workspace="/w", lane=1)
    runs.set_status(rid, "running")
    _card(env, "gone", status="in_progress", lane=1, crew_id=rid)
    runlock.lock_path(1).write_text(json.dumps({"pid": _dead_pid(), "run_id": rid, "lane": 1,
                                                "card_slug": "gone"}), encoding="utf-8")
    assert runlock.live_locks() == {}                         # the lock is stale: nothing live
    r = client.post("/api/train/stop").json()
    assert r["ok"] and [(s["lane"], s["run_id"]) for s in r["stopped"]] == [(1, rid)]
    assert "engine was already gone" in r["note"] and halted
    card = ts.read_card("gone")
    assert card["status"] == "blocked" and "engine was already gone" in card["verdict"]
    assert runs.read_run(rid)["status"] == "orphaned"         # the lane's landing gate lets go
    assert not runlock.lock_path(1).exists()                  # the stale lock is gone too
    r = client.post("/api/train/stop").json()
    assert r["stopped"] == [] and "no active run" in r["note"]


def _live_lane_one(env, rid="2026-10-02_0031"):
    runs.prepare_run(rid, card_slug="lone", workspace="/w", lane=1)
    _card(env, "lone", status="in_progress", lane=1, crew_id=rid)
    assert runlock.acquire(rid, 1, card_slug="lone")
    return rid


def test_api_stop_of_an_engineless_run_without_run_json_never_hits_another_lane(client, env, monkeypatch):
    """Audit 2026-10-02 (reproduced): an engine-gone lane-2 card whose run.json is missing made
    _stop_one fall back to the status file's active_card — LANE 1's live train — and ⛔ it."""
    from conveyor_engine import panes as _panes, status
    monkeypatch.setattr(_panes, "stop_run_panes", lambda *a, **k: [])
    _set_board_lanes(2)
    live = _live_lane_one(env)
    _card(env, "gtwo", status="in_progress", lane=2, crew_id="2026-10-02_0032")   # no run.json
    status.write()
    try:
        r = client.post("/api/train/stop", json={"lane": 2}).json()
        assert [(s["lane"], s["card"]) for s in r["stopped"]] == [(2, "gtwo")]
        assert ts.read_card("gtwo")["status"] == "blocked"
        assert ts.read_card("lone")["status"] == "in_progress"           # lane 1 keeps running
    finally:
        runlock.release(live, 1)


def test_api_lane_stop_during_preflight_names_its_own_card_not_lane_ones(client, env, monkeypatch):
    """Same fallback, older path (reproduced by the audit): lane 2 stopped in its pre-flight —
    lock held, run dir reserved, no run.json yet — used to ⛔ lane 1's live card. The lock's own
    card_slug names the right card."""
    from conveyor_engine import panes as _panes, status
    monkeypatch.setattr(_panes, "stop_run_panes", lambda *a, **k: [])
    _set_board_lanes(2)
    live = _live_lane_one(env, "2026-10-02_0041")
    _card(env, "gtwo", status="on_rails", lane=2)
    rid2 = runs.new_run_id()                                  # reserved, empty run dir
    assert runlock.acquire(rid2, 2, card_slug="gtwo")
    status.write()
    try:
        r = client.post("/api/train/stop", json={"lane": 2}).json()
        assert [s["lane"] for s in r["stopped"]] == [2]
        assert ts.read_card("lone")["status"] == "in_progress"
    finally:
        runlock.release(live, 1)
        runlock.release(rid2, 2)


@pytest.fixture
def killed(monkeypatch):
    """Stub the pane daemon's DELETE: records the session ids a stop & clear closes."""
    from conveyor_engine import panes as _panes
    gone = []
    monkeypatch.setattr(_panes.ptyd_client, "kill", lambda sid, force=False: gone.append(sid) or {"ok": True})
    monkeypatch.setattr(_panes, "stop_run_panes", lambda *a, **k: [])
    return gone


def test_api_stop_card_halts_a_blocker_awaiting_the_su_and_frees_its_lane(client, env, killed):
    """A coder BLOCKER shows the card ⛔ while its run is ALIVE, paused for the SU's ruling.
    ⏹ Stop & clear on that card halts the engine, releases ITS lane's lock and closes its panes
    — the live train on another lane is untouched."""
    _set_board_lanes(2)
    live = _live_lane_one(env, "2026-10-02_0051")
    rid = "2026-10-02_0052"
    runs.prepare_run(rid, card_slug="blk", workspace="/w", lane=2)
    data = runs.read_run(rid); runs._rewrite(data, panes={"CO": "co52", "SU": "su52"}, status="running")
    _card(env, "blk", status="blocked", lane=2, crew_id=rid)
    assert runlock.acquire(rid, 2, card_slug="blk")
    try:
        r = client.post("/api/train/stop", json={"card": "blk"}).json()
        assert r["ok"] and r["stopped"] == [{"lane": 2, "run_id": rid, "lock_freed": True, "card": "blk"}]
        assert "engine halted" in r["note"] and "closed 2 pane(s)" in r["note"]
        assert runlock.peek(2) is None and runlock.peek(1) is not None          # only ITS lane
        assert runs.stop_requested(rid) and sorted(killed) == ["co52", "su52"]
        assert ts.read_card("blk")["status"] == "blocked"
        assert ts.read_card("lone")["status"] == "in_progress"
        assert set(runs.read_run(rid)["panes_closed"]) == {"CO", "SU"}
        # a LIVE run is ended by its own loop's abort — never stamped orphaned under its driver
        assert runs.read_run(rid)["status"] != "orphaned"
    finally:
        runlock.release(live, 1)


def test_api_stop_card_tidies_an_ended_run_and_keeps_its_block_reason(client, env, killed):
    """A ⛔ card whose run is over (its `--live` driver died, or the SU ruled it terminal): its
    stale lock, its run.json left `running` (a ceiling-less lane hold) and its open panes are
    cleared — and its BLOCK REASON is kept and AUTO-FEED untouched (audit 2026-10-02: the tidy-up
    used to overwrite the reason with "its engine was already gone" and disarm the board)."""
    from conveyor_engine import settings as _settings
    _settings.set_autofeed_enabled(True)
    _set_board_lanes(3)
    rid = "2026-10-02_0053"
    runs.prepare_run(rid, card_slug="dead", workspace="/w", lane=3)
    data = runs.read_run(rid); runs._rewrite(data, panes={"CO": "co53"}, status="running")
    _card(env, "dead", status="blocked", lane=3, crew_id=rid)
    ts.update_card("dead", verdict="BLOCKER: the real reason")
    runlock.lock_path(3).write_text(json.dumps({"pid": _dead_pid(), "run_id": rid, "lane": 3,
                                                "card_slug": "dead"}), encoding="utf-8")
    r = client.post("/api/train/stop", json={"card": "dead"}).json()
    assert r["ok"] and "already ended (block reason kept)" in r["note"] and killed == ["co53"]
    assert ts.read_card("dead")["verdict"] == "BLOCKER: the real reason"
    assert _settings.autofeed_enabled() and not runs.stop_requested(rid)
    assert not runlock.lock_path(3).exists()
    assert runs.read_run(rid)["status"] == "orphaned"
    r = client.post("/api/train/stop", json={"card": "dead"}).json()       # idempotent
    assert r["ok"] and "closed 0 pane(s)" in r["note"]


def test_api_stop_card_of_a_running_card_whose_engine_is_gone_stops_it(client, env, killed):
    rid = "2026-10-02_0054"
    runs.prepare_run(rid, card_slug="zombie", workspace="/w", lane=1)
    data = runs.read_run(rid); runs._rewrite(data, panes={"CO": "co54"}, status="running")
    _card(env, "zombie", status="in_progress", lane=1, crew_id=rid)
    r = client.post("/api/train/stop", json={"card": "zombie"}).json()
    assert r["ok"] and "its engine was already gone" in r["note"] and killed == ["co54"]
    assert ts.read_card("zombie")["status"] == "blocked"
    assert runs.read_run(rid)["status"] == "orphaned"


def test_api_stop_card_refuses_a_run_that_belongs_to_another_card(client, env, killed):
    """Audit 2026-10-02 (reproduced): a ⛔ card whose crew_id named ANOTHER card's live run
    halted that train. The run must belong to the card: run.json's and the lock's card_slug."""
    _set_board_lanes(2)
    live = _live_lane_one(env, "2026-10-02_0055")             # card "lone" owns it
    _card(env, "thief", status="blocked", lane=1, crew_id=live)
    r = client.post("/api/train/stop", json={"card": "thief"}).json()
    assert r["ok"] is False and "refused" in r["error"] and killed == []
    assert runlock.peek(1) is not None and not runs.stop_requested(live)
    runlock.release(live, 1)


def test_api_stop_card_refuses_a_crew_id_that_names_no_run(client, env, killed):
    """Audit 2026-10-02 (reproduced): crew_id "crew 7" made the stop 500; a safe-looking id
    with no run dir made a phantom train_runs/<id>/.stop. Both are refused, nothing written."""
    _card(env, "odd", status="blocked", crew_id="crew 7")
    r = client.post("/api/train/stop", json={"card": "odd"})
    assert r.status_code == 200 and r.json()["ok"] is False
    _card(env, "ghost", status="blocked", crew_id="2026-10-02_0999")
    r = client.post("/api/train/stop", json={"card": "ghost"}).json()
    assert r["ok"] is False and "names no run" in r["error"]
    assert not runs.run_dir("2026-10-02_0999").exists() and killed == []


def test_close_run_panes_closes_only_open_recorded_panes(env, monkeypatch):
    """⏹ Stop & clear's closer (also run by the departure once the loop exits, for a pane recorded
    after the endpoint ran — a judge still booting): every recorded, not-yet-closed pane; a pane
    the daemon refuses stays unrecorded."""
    from conveyor_engine import panes as _panes
    rid = "2026-10-02_0056"
    runs.prepare_run(rid, card_slug="c", workspace="/w")
    data = runs.read_run(rid)
    runs._rewrite(data, panes={"CO": "a", "AU": "b", "SU": "c"}, panes_closed={"CO": "x"})
    replies = {"b": {"ok": True}, "c": {"ok": False, "error": "daemon busy"}}
    monkeypatch.setattr(_panes.ptyd_client, "kill", lambda sid, force=False: replies[sid])
    assert _panes.close_run_panes(rid) == 1
    assert set(runs.read_run(rid)["panes_closed"]) == {"CO", "AU"}            # SU not marked
    assert not runs.clear_requested(rid)
    runs.request_clear(rid)
    assert runs.clear_requested(rid)
    src = (Path(__file__).resolve().parents[1] / "conveyor_engine" / "departure.py").read_text(encoding="utf-8")
    after_loop = src.split("on_event=hook).run()", 1)[1].split('hook("finished")', 1)[0]
    assert "runs.clear_requested(run_id)" in after_loop and "panes.close_run_panes(run_id)" in after_loop


def test_api_stop_card_refusals(client, env, killed):
    _card(env, "idea", status="designing")
    assert client.post("/api/train/stop", json={"card": "idea", "lane": 1}).status_code == 400
    assert client.post("/api/train/stop", json={"card": ""}).status_code == 400
    assert client.post("/api/train/stop", json={"card": "nope"}).json()["ok"] is False
    r = client.post("/api/train/stop", json={"card": "idea"}).json()
    assert r["ok"] and r["stopped"] == [] and "no run to stop" in r["note"] and killed == []


def test_api_lane_stop_leaves_another_lanes_engineless_run_alone(client, env, monkeypatch):
    from conveyor_engine import panes as _panes
    monkeypatch.setattr(_panes, "stop_run_panes", lambda *a, **k: [])
    _set_board_lanes(2)
    rid = "2026-10-02_0022"
    runs.prepare_run(rid, card_slug="gone2", workspace="/w", lane=2)
    _card(env, "gone2", status="in_progress", lane=2, crew_id=rid)
    r = client.post("/api/train/stop", json={"lane": 1}).json()
    assert r["stopped"] == [] and ts.read_card("gone2")["status"] == "in_progress"
    r = client.post("/api/train/stop", json={"lane": 2}).json()
    assert [s["lane"] for s in r["stopped"]] == [2] and ts.read_card("gone2")["status"] == "blocked"


# ============================================================================ trainctl
@pytest.fixture
def cli(client, monkeypatch):
    import train_cli

    class _NoCtx:
        def __enter__(self):
            return client

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(train_cli, "_client", lambda *a, **k: _NoCtx())
    return train_cli


def _run(cli, argv):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def test_trainctl_lanes_prints_and_sets(cli, env):
    code, out, _ = _run(cli, ["lanes"])
    assert code == 0 and "lanes: 1" in out and "supports 3" in out
    code, out, _ = _run(cli, ["lanes", "3"])
    assert code == 0 and "1 → 3" in out
    assert ts.board_lanes() == 3
    code, _, _ = _run(cli, ["lanes", "4"])
    assert code != 0


def test_trainctl_move_with_lane(cli, env):
    _set_board_lanes(3)
    _card(env, "a", track=5, lane=2)
    _card(env, "b", status="loadout", track=5)
    _card(env, "c", status="loadout")
    code, out, err = _run(cli, ["move", "c", "on_rails", "--lane", "3"])
    assert code == 0, err
    assert "lane 3" in out and ts.read_card("c")["lane"] == 3
    code, out, err = _run(cli, ["move", "b", "on_rails", "--lane", "3"])
    assert code == 0, err
    assert ts.read_card("b")["lane"] == 2 and "same colour, same lane" in out
    code, _, err = _run(cli, ["move", "c", "loadout", "--lane", "2"])
    assert code == 1 and "--lane only applies" in err


def test_api_board_strip_shows_only_holds_that_stop_every_lane(client, env, ptyd_alive, monkeypatch):
    _set_board_lanes(3)
    _landing_run("2026-10-02_0001", lane=1, repo_root=str(env / "repo"))
    # shipped a minute ago in REAL time (the route asks the gate with now = time.time())
    runs._rewrite(runs.read_run("2026-10-02_0001"), shipped_at=_iso(time.time() - 60))
    d = client.get("/api/train/state").json()
    assert d["landing_hold"] is None                          # R3: lane 1 only — no board strip
    lanes = {x["lane"]: x for x in d["lanes_state"]}
    assert lanes[1]["landing_hold"]["run_id"] == "2026-10-02_0001"
    assert lanes[2]["landing_hold"] is None
    restart_queue.request("2026-10-02_0001")                  # R2: a queued restart stops all
    d = client.get("/api/train/state").json()
    assert d["landing_hold"]["kind"] == "restart" and d["restart_pending"]["run_id"]


# ============================================ audit rework #1: claims + the running anchor
def test_a_card_departing_on_one_lane_cannot_be_moved_and_departed_on_another(client, env, monkeypatch):
    """Auditor P1: lane 1 picks a card and is still in its pre-flight (card still 🚉) — moving
    that card to lane 2 is refused, and a lane-2 tick never departs it a second time."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    _set_board_lanes(2)
    _card(env, "waiting", lane=1)
    in_preflight, finish = threading.Event(), threading.Event()
    calls = []

    def fake_depart(card, run_id=None, lane=None, **kw):
        calls.append((card["slug"], lane, run_id))
        if lane == 1:
            in_preflight.set()
            finish.wait(timeout=10)                       # paused BEFORE transitions.depart
        return ("refused: test", None)

    monkeypatch.setattr("conveyor_engine.departure.depart_and_run", fake_depart)
    state = autofeed.AutofeedState(swept=True)
    t = threading.Thread(target=lambda: autofeed.lane_tick(state, 1))
    t.start()
    try:
        assert in_preflight.wait(timeout=10)
        assert runlock.claimed_by("waiting")["lane"] == 1
        r = client.post("/api/train/card/waiting/move", json={"status": "on_rails", "lane": 2})
        assert r.status_code == 400 and "departing on lane 1" in r.json()["error"]
        r = client.post("/api/train/card/waiting/move", json={"status": "loadout"})
        assert r.status_code == 400
        assert client.post("/api/train/card/waiting/delete").status_code == 400
        assert ts.read_card("waiting")["lane"] == 1
        # even a direct store move (bypassing the route) cannot make lane 2 depart it twice
        ts.move_card("waiting", status="on_rails", lane=2)
        assert autofeed.lane_tick(state, 2) is None
    finally:
        finish.set()
        t.join(timeout=10)
    assert [c[:2] for c in calls] == [("waiting", 1)]       # departed ONCE
    assert runlock.claimed_by("waiting") is None              # released with the lock
    assert client.post("/api/train/card/waiting/move",
                       json={"status": "on_rails", "lane": 1}).status_code == 200


def test_lane_tick_revalidates_a_card_that_moved_after_the_pick(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    _set_board_lanes(2)
    _card(env, "a", lane=1)
    calls = []
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, **kw: calls.append(card) or ("shipped", run_id))
    real_pick = picker.pick_next

    def pick_then_move(cards, lane=None, lanes=None):
        got = real_pick(cards, lane=lane, lanes=lanes)
        if got[0] is not None:
            ts.move_card("a", status="on_rails", lane=2)  # moved between the pick and the claim
        return got

    monkeypatch.setattr(picker, "pick_next", pick_then_move)
    assert autofeed.lane_tick(autofeed.AutofeedState(swept=True), 1) is None
    assert calls == [] and runs.list_run_ids() == []          # nothing departed, no stray dir


def test_raising_moves_waiting_colours_off_a_lane_whose_runner_has_no_waiting_peer(env):
    """Auditor P2: running T4 on lane 1 + waiting T2 on lane 1 → T2 goes to an empty lane."""
    _card(env, "run4", status="in_progress", track=4, lane=1)
    _card(env, "t2", track=2, order=0)
    _card(env, "t6", track=6, order=1)
    _card(env, "solo", order=2)
    res = ts.set_lanes(3)
    assert {m["slug"]: m["lane"] for m in res["moved"]} == {"t2": 2, "t6": 3}
    assert ts.card_lane(ts.read_card("solo")) == 1           # no empty lane left — stays behind


def test_raising_treats_an_untracked_runner_as_its_lanes_colour(env):
    _card(env, "run", status="in_progress", lane=1)           # untracked runner
    _card(env, "w", order=0)                                  # untracked waiting card
    res = ts.set_lanes(2)
    assert res["moved"] == [{"slug": "w", "lane": 2}]


# ============================================ audit rework #2: claims vs the lane count + --live
def _pause_lane1_departure(env, monkeypatch, slug):
    """Start a lane-1 departure of ``slug`` that pauses in its pre-flight (card still 🚉, lock
    claiming it), and finishes with a real transitions.depart on lane 1 once released."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    in_preflight, finish = threading.Event(), threading.Event()

    def fake_depart(card, run_id=None, lane=None, **kw):
        from conveyor_engine import transitions
        in_preflight.set()
        finish.wait(timeout=10)
        transitions.depart(card["slug"], run_id, lane=lane)
        return ("shipped", run_id)

    monkeypatch.setattr("conveyor_engine.departure.depart_and_run", fake_depart)
    t = threading.Thread(target=lambda: autofeed.lane_tick(autofeed.AutofeedState(swept=True), 1))
    t.start()
    assert in_preflight.wait(timeout=10)
    assert runlock.claimed_by(slug)["lane"] == 1
    return t, finish


@pytest.mark.parametrize("via", ["store", "route"])
def test_raising_never_splits_the_colour_of_a_claimed_card(client, env, monkeypatch, via):
    """Auditor rework #2: blocked T4 + waiting A/B (T2) on lane 1; A is claimed (pre-flight) when
    the count is raised — T2 must stay on lane 1 with A, never be split onto lane 2."""
    _card(env, "blk", status="blocked", track=4, lane=1)
    _card(env, "a", track=2, order=0)
    _card(env, "b", track=2, order=1)
    _card(env, "c", track=6, order=2)
    t, finish = _pause_lane1_departure(env, monkeypatch, "a")
    try:
        if via == "store":
            res = ts.set_lanes(3)                             # direct call reads the claims itself
        else:
            res = client.post("/api/train/lanes", json={"lanes": 3}).json()
        assert {m["slug"]: m["lane"] for m in res["moved"]} == {"c": 2}   # only the other colour
    finally:
        finish.set()
        t.join(timeout=10)
    a, b = ts.read_card("a"), ts.read_card("b")
    assert a["status"] == "in_progress" and a["lane"] == 1
    assert b["status"] == "on_rails" and ts.card_lane(b) == 1         # same colour, same lane


def _live_cli_picks_then(env, monkeypatch, between):
    """Run ``__main__._run_live`` for lane 1 on a card picked as on lane 1, with ``between()``
    applied after the pick and before the claim. Returns (rc, depart calls)."""
    from conveyor_engine import __main__ as cli
    calls = []
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, lane=None, **kw:
                        calls.append((card["slug"], card.get("lane"), lane)) or ("shipped", run_id))
    cards = ts.list_cards()
    card, skipped = picker.pick_next(cards, lane=1, lanes=ts.board_lanes())
    assert card is not None
    between()
    return cli._run_live(card, skipped, cards, 1), calls


def test_live_cli_refuses_a_card_moved_to_another_lane_after_the_pick(env, monkeypatch):
    _set_board_lanes(2)
    _card(env, "a", lane=1)
    rc, calls = _live_cli_picks_then(env, monkeypatch,
                                     lambda: ts.move_card("a", status="on_rails", lane=2))
    assert rc == 3 and calls == [] and runs.list_run_ids() == []


def test_live_cli_refuses_when_its_lane_closed_after_the_pick(env, monkeypatch):
    _set_board_lanes(2)
    _card(env, "a", lane=2)
    from conveyor_engine import __main__ as cli
    calls = []
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, lane=None, **kw: calls.append(card) or ("shipped", run_id))
    cards = ts.list_cards()
    card, skipped = picker.pick_next(cards, lane=2, lanes=2)
    ts.set_lanes(1)                                          # lane 2 closed under the picker
    assert cli._run_live(card, skipped, cards, 2) == 3 and calls == []


def test_live_cli_claim_then_move_is_refused(client, env, monkeypatch):
    """The other interleaving: --live claims first; a move to lane 2 is then refused, and the
    departure runs with the card as it stood at the claim (lane 1)."""
    _set_board_lanes(2)
    _card(env, "a", lane=1)
    from conveyor_engine import __main__ as cli
    seen = []

    def fake_depart(card, run_id=None, lane=None, **kw):
        r = client.post("/api/train/card/a/move", json={"status": "on_rails", "lane": 2})
        seen.append((r.status_code, card.get("lane"), lane))
        return ("shipped", run_id)

    monkeypatch.setattr("conveyor_engine.departure.depart_and_run", fake_depart)
    cards = ts.list_cards()
    card, skipped = picker.pick_next(cards, lane=1, lanes=2)
    assert cli._run_live(card, skipped, cards, 1) == 0
    assert seen == [(400, 1, 1)]
    assert ts.read_card("a")["lane"] == 1


# ================================ audit rework #3: the claim is atomic ACROSS PROCESSES too
_CHILD_LIVE = r'''
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, os.getcwd())
sig = Path(sys.argv[1])
import train_store as ts
from conveyor_engine import __main__ as cli, picker, runlock

real_acquire = runlock.acquire
def paused_acquire(run_id, lane=1, card_slug=""):
    (sig / "child_ready").write_text("1")          # checks passed, inside the store lock
    while not (sig / "child_go").exists():
        time.sleep(0.02)
    return real_acquire(run_id, lane, card_slug=card_slug)
runlock.acquire = paused_acquire

def fake_depart(card, run_id=None, lane=None, **kw):
    (sig / "child_departed").write_text(json.dumps([card["slug"], lane, run_id]))
    while not (sig / "child_finish").exists():     # keep the claim live while the parent probes
        time.sleep(0.02)
    return ("shipped", run_id)
import conveyor_engine.departure as dep
dep.depart_and_run = fake_depart

cards = ts.list_cards()
card, skipped = picker.pick_next(cards, lane=1, lanes=ts.board_lanes())
sys.exit(cli._run_live(card, skipped, cards, 1))
'''


def test_live_cli_and_the_observatory_never_claim_one_card_twice(client, env, monkeypatch):
    """Auditor rework #3 (cross-process): a ``--live`` PROCESS has passed its claim checks and is
    paused right before taking the lane-1 lock. The observatory (this process) then tries to move
    that card to lane 2 and depart it there. The board lock is inter-process, so the move waits
    for the child's claim, is then refused, and lane 2 departs nothing — one card, one claim."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "1")
    _set_board_lanes(2)
    _card(env, "a", lane=1)
    sig = env / "sig"
    sig.mkdir()
    script = env / "child_live.py"
    script.write_text(_CHILD_LIVE, encoding="utf-8")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    child = subprocess.Popen([sys.executable, str(script), str(sig)], cwd=root, env=dict(os.environ),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
    lane2_calls = []
    monkeypatch.setattr("conveyor_engine.departure.depart_and_run",
                        lambda card, run_id=None, lane=None, **kw:
                        lane2_calls.append((card["slug"], lane)) or ("shipped", run_id))
    try:
        deadline = time.time() + 30
        while not (sig / "child_ready").exists():
            assert child.poll() is None, child.stdout.read()
            assert time.time() < deadline, "child never reached its claim"
            time.sleep(0.02)
        moved = {}
        mover = threading.Thread(target=lambda: moved.setdefault(
            "r", client.post("/api/train/card/a/move", json={"status": "on_rails", "lane": 2})))
        mover.start()
        mover.join(timeout=1.0)
        assert mover.is_alive()                       # blocked on the child's board lock
        (sig / "child_go").write_text("1", encoding="utf-8")
        mover.join(timeout=30)
        r = moved["r"]
        assert r.status_code == 400 and "departing on lane 1" in r.json()["error"]
        deadline = time.time() + 30
        while not (sig / "child_departed").exists():
            assert time.time() < deadline
            time.sleep(0.02)
        assert json.loads((sig / "child_departed").read_text(encoding="utf-8"))[:2] == ["a", 1]
        assert autofeed.lane_tick(autofeed.AutofeedState(swept=True), 2) is None
        assert lane2_calls == []
        assert {n: lk.get("card_slug") for n, lk in runlock.live_locks().items()} == {1: "a"}
    finally:
        (sig / "child_go").write_text("1", encoding="utf-8")
        (sig / "child_finish").write_text("1", encoding="utf-8")
        out, _ = child.communicate(timeout=60)
    assert child.returncode == 0, out
    assert runlock.live_locks() == {}


# ========================= audit rework #4: the queued restart vs a --live departure (R1/R2)
_CHILD_LIVE_PAUSE = r'''
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, os.getcwd())
sig, where, lane = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
import train_store as ts
from conveyor_engine import __main__ as cli, picker, runlock

def pause():
    (sig / "child_ready").write_text("1")
    while not (sig / "child_go").exists():
        time.sleep(0.02)

if where == "peek":                                  # BEFORE the claim (outside the board lock)
    real_peek = runlock.peek
    def paused_peek(lane=None):
        pause()
        return real_peek(lane)
    runlock.peek = paused_peek
else:                                                # INSIDE the claim, holding the board lock
    real_acquire = runlock.acquire
    def paused_acquire(run_id, lane=1, card_slug=""):
        pause()
        return real_acquire(run_id, lane, card_slug=card_slug)
    runlock.acquire = paused_acquire

def fake_depart(card, run_id=None, lane=None, **kw):
    (sig / "child_departed").write_text(json.dumps([card["slug"], lane, run_id]))
    while not (sig / "child_finish").exists():
        time.sleep(0.02)
    return ("shipped", run_id)
import conveyor_engine.departure as dep
dep.depart_and_run = fake_depart

cards = ts.list_cards()
card, skipped = picker.pick_next(cards, lane=lane, lanes=ts.board_lanes())
sys.exit(cli._run_live(card, skipped, cards, lane))
'''


def _spawn_live_child(env, where, lane):
    sig = env / f"sig-{where}"
    sig.mkdir()
    script = env / "child_live_pause.py"
    script.write_text(_CHILD_LIVE_PAUSE, encoding="utf-8")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    child = subprocess.Popen([sys.executable, str(script), str(sig), where, str(lane)], cwd=root,
                             env=dict(os.environ), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, encoding="utf-8")
    deadline = time.time() + 30
    while not (sig / "child_ready").exists():
        assert child.poll() is None, child.stdout.read()
        assert time.time() < deadline, "child never reached its pause"
        time.sleep(0.02)
    return child, sig


def _finish_child(child, sig):
    (sig / "child_go").write_text("1", encoding="utf-8")
    (sig / "child_finish").write_text("1", encoding="utf-8")
    out, _ = child.communicate(timeout=60)
    return child.returncode, out


def test_restart_fired_before_a_live_claim_stops_that_departure(env):
    """Auditor rework #4, first order: a --live PROCESS has passed its early landing check and is
    paused before claiming; the restart is queued and FIRES (no lane is running yet). The child's
    claim then re-asks the departure gate under the board lock, sees the queued restart (R2), and
    refuses — the departure never happens."""
    _set_board_lanes(2)
    _card(env, "a", lane=2)
    child, sig = _spawn_live_child(env, "peek", 2)
    fired = []
    try:
        restart_queue.request("2026-10-02_0001")
        assert restart_queue.service(launcher=lambda: fired.append(1)) == "fired"
        assert fired == [1]
    finally:
        rc, out = _finish_child(child, sig)
    assert rc == 3 and "QUEUED" in out, out                 # refused by the queued restart
    assert not (sig / "child_departed").exists()
    assert ts.read_card("a")["status"] == "on_rails" and runlock.live_locks() == {}
    assert runs.list_run_ids() == []                          # its reserved run id was handed back


def test_restart_service_waits_for_a_live_claim_in_progress(env):
    """Second order: the --live PROCESS is INSIDE its claim (holding the board lock) when the
    restart is queued. The service blocks on the board lock until the claim lands, then sees the
    lane running and WAITS (R1) — the launcher is never called while the train is out."""
    _set_board_lanes(2)
    _card(env, "a", lane=2)
    child, sig = _spawn_live_child(env, "acquire", 2)
    fired, result = [], {}
    try:
        restart_queue.request("2026-10-02_0001")
        svc = threading.Thread(target=lambda: result.setdefault(
            "r", restart_queue.service(launcher=lambda: fired.append(1))))
        svc.start()
        svc.join(timeout=1.0)
        assert svc.is_alive()                                 # blocked on the child's board lock
        (sig / "child_go").write_text("1", encoding="utf-8")
        svc.join(timeout=30)
        assert result["r"] == "waiting" and fired == []
        deadline = time.time() + 30
        while not (sig / "child_departed").exists():
            assert time.time() < deadline
            time.sleep(0.02)
        assert json.loads((sig / "child_departed").read_text(encoding="utf-8"))[:2] == ["a", 2]
        assert restart_queue.service(launcher=lambda: fired.append(1)) == "waiting"
    finally:
        rc, out = _finish_child(child, sig)
    assert rc == 0, out
    assert restart_queue.service(launcher=lambda: fired.append(1)) == "fired"   # lane free now
    assert fired == [1]
