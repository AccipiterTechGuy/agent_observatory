"""Train — a card with a backup coder (CO2) moves to it by itself after too many rounds back.

``crew_train.coder_switch_after`` (1 to 5, default 2): at 2, the third time a gate sends the work
back goes to CO2. A card can carry its own number, which wins. Same harness as
``test_train_second_coder.py``.
"""
from __future__ import annotations

import json

import pytest

import train_store as ts
from conveyor_engine import loop, runs, settings
from test_conveyor_autoclose_delay import _crew_train
from test_conveyor_loop import env  # noqa: F401 — `env` fixture
from test_train_second_coder import (CO2, Panes, SeatDriver, _depart, _engine, _log, _roles,
                                     _write_card, co2env)  # noqa: F401 — `co2env` fixture
from test_trainctl import _run as _cli_run, cli  # noqa: F401 — `cli` fixture


@pytest.fixture(autouse=True)
def own_settings(tmp_path, monkeypatch):
    """One settings file per test: conftest's is shared by the session, and these tests write."""
    path = tmp_path / "operator_settings.yaml"
    path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(path))
    monkeypatch.delenv("OBSERVATORY_TRAIN_CODER_SWITCH_AFTER", raising=False)
    return path


def _no(n):
    return ("verdict", "NEEDS_FIX", f"round {n}: still wrong")


def _own_number(slug, value):
    """Put a raw ``coder_switch_after`` in the card's file: a sealed on-rails card is frozen."""
    path = ts._card_file(slug)
    card = json.loads(path.read_text(encoding="utf-8"))
    card["coder_switch_after"] = value
    path.write_text(json.dumps(card), encoding="utf-8")


def _run(co2env, monkeypatch, rid, *, co2=True, co, au, co2_script=(), su=None, own=None):
    _write_card("auto", co2=co2)
    _own_number("auto", own)
    _depart(co2env, "auto", rid)
    world = Panes(monkeypatch, rid)
    drv = SeatDriver(rid, {"CO": list(co), "AU": list(au), "CO2": list(co2_script),
                           "SU": list(su or [("verdict", "PASS", "ok")])})
    return _engine(co2env, "auto", rid, drv, world).run(), drv, world


@pytest.mark.parametrize("raw, expected", [(1, 1), (5, 5), (0, 1), (9, 5), ("3", 3), ("abc", 2), (None, 2)])
def test_the_setting_is_clamped_to_1_5_and_garbage_is_the_default(own_settings, raw, expected):
    _crew_train(own_settings, {"coder_switch_after": raw})
    assert settings.coder_switch_after() == expected


def test_the_default_is_2_and_the_setter_stores_what_it_clamped(co2env):
    assert settings.coder_switch_after() == 2
    assert settings.set_coder_switch_after(9) == 5
    assert settings.coder_switch_after() == 5


def test_the_third_time_back_goes_to_the_backup_coder_at_the_default(co2env, monkeypatch):
    rid = "2026-11-05_0301"
    status, drv, world = _run(
        co2env, monkeypatch, rid,
        co=[("done", "v1"), ("done", "v2"), ("done", "v3")],
        au=[_no(1), _no(2), _no(3), ("verdict", "PASS", "good")],
        co2_script=[("done", "fixed round three")])
    assert status == loop.SHIPPED, _log(rid)
    assert _roles(drv) == ["CO", "AU", "CO", "AU", "CO", "AU", "AU", "SU"]
    assert [(r, lo) for r, _b, lo in world.spawned] == [("CO2", CO2)]
    boot = world.spawned[0][1]
    assert "You take over from coder 1" in boot and "keep what works" in boot
    assert "DECISION: NEEDS_FIX — round 3: still wrong" in boot
    assert "automatic: a gate sent the work back 3 times, the limit is 2" in boot
    assert len(world.stopped) == 1                         # coder 1 stopped once
    sw = runs.read_run(rid)["coder_switch"]
    assert sw["by"] == "conveyor" and sw["reason"].startswith("automatic:")
    assert "coder switch: CO → CO2 — automatic" in _log(rid)


def test_a_limit_of_1_switches_at_the_second_time_back(co2env, monkeypatch):
    settings.set_coder_switch_after(1)
    rid = "2026-11-05_0302"
    status, drv, world = _run(
        co2env, monkeypatch, rid,
        co=[("done", "v1"), ("done", "v2")],
        au=[_no(1), _no(2), ("verdict", "PASS", "good")],
        co2_script=[("done", "fixed")])
    assert status == loop.SHIPPED, _log(rid)
    assert [r for r, _b, _l in world.spawned] == ["CO2"]
    assert _roles(drv) == ["CO", "AU", "CO", "AU", "AU", "SU"]


def test_rounds_from_the_supervisor_count_too(co2env, monkeypatch):
    rid = "2026-11-05_0303"
    status, drv, world = _run(
        co2env, monkeypatch, rid,
        co=[("done", "v1"), ("done", "v2"), ("done", "v3")],
        au=[_no(1), ("verdict", "PASS", "a"), ("verdict", "PASS", "b"), ("verdict", "PASS", "c")],
        co2_script=[("done", "fixed")],
        su=[("verdict", "NEEDS_FIX", "su two"), ("verdict", "NEEDS_FIX", "su three"), ("verdict", "PASS", "ok")])
    assert status == loop.SHIPPED, _log(rid)
    assert [r for r, _b, _l in world.spawned] == ["CO2"]
    assert "DECISION: NEEDS_FIX — su three" in world.spawned[0][1]


def test_under_the_limit_coder_1_keeps_the_card(co2env, monkeypatch):
    settings.set_coder_switch_after(5)
    rid = "2026-11-05_0304"
    status, drv, world = _run(
        co2env, monkeypatch, rid,
        co=[("done", f"v{i}") for i in range(1, 5)],
        au=[_no(1), _no(2), _no(3), ("verdict", "PASS", "good")])
    assert status == loop.SHIPPED, _log(rid)
    assert world.spawned == [] and world.stopped == []
    assert not runs.read_run(rid).get("coder_switch")


def test_a_card_with_no_backup_coder_never_switches(co2env, monkeypatch):
    rid = "2026-11-05_0305"
    status, drv, world = _run(
        co2env, monkeypatch, rid, co2=False,
        co=[("done", f"v{i}") for i in range(1, 6)],
        au=[_no(1), _no(2), _no(3), _no(4), ("verdict", "PASS", "good")])
    assert status == loop.SHIPPED, _log(rid)
    assert world.spawned == [] and "coder switch" not in _log(rid)


def test_a_resumed_run_counts_the_rounds_already_in_the_log(co2env, monkeypatch):
    rid = "2026-11-05_0306"
    _write_card("auto", co2=True)
    _depart(co2env, "auto", rid)
    world = Panes(monkeypatch, rid)
    eng = _engine(co2env, "auto", rid, SeatDriver(rid, {}), world)
    for n in (1, 2, 3):
        eng._audit(f"NEEDS_FIX from AU — routing back to coder (rework #{n})")
    eng.rework = 1                                         # a resumed engine starts counting again
    assert eng._auto_coder_switch(7)["index"] == 7
    assert eng._auto_coder_switch(None) is None            # not a verdict: no round back


def test_trainctl_settings_reads_and_sets_it(cli):
    code, out, err = _cli_run(cli, ["settings"])
    assert code == 0 and "coder_switch_after:       2" in out
    code, out, err = _cli_run(cli, ["settings", "coder-switch-after", "4"])
    assert code == 0 and "coder_switch_after: 4" in out
    code, out, err = _cli_run(cli, ["settings", "coder-switch-after", "abc"])
    assert code != 0 and "1 to 5" in (out + err)


def test_the_api_reads_saves_clamps_and_refuses_garbage(co2env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.train import train_router
    app = FastAPI()
    app.include_router(train_router)
    c = TestClient(app)
    assert c.get("/api/train/settings").json()["coder_switch_after"] == 2
    assert c.post("/api/train/settings", json={"coder_switch_after": 9}).json()["coder_switch_after"] == 5
    assert c.post("/api/train/settings", json={"coder_switch_after": True}).status_code == 400
    assert c.post("/api/train/settings", json={"coder_switch_after": "abc"}).status_code == 400
    assert c.get("/api/train/settings").json()["coder_switch_after"] == 5


# ---- a card's own number ---------------------------------------------------------------------
def test_a_cards_own_lower_number_beats_settings(co2env, monkeypatch):
    settings.set_coder_switch_after(5)
    rid = "2026-11-06_0301"
    status, drv, world = _run(
        co2env, monkeypatch, rid, own=1,
        co=[("done", "v1"), ("done", "v2")],
        au=[_no(1), _no(2), ("verdict", "PASS", "good")],
        co2_script=[("done", "fixed")])
    assert status == loop.SHIPPED, _log(rid)
    assert _roles(drv) == ["CO", "AU", "CO", "AU", "AU", "SU"]
    assert [r for r, _b, _l in world.spawned] == ["CO2"]
    assert "automatic: a gate sent the work back 2 times, the limit is 1" in _log(rid)


def test_a_cards_own_higher_number_beats_settings(co2env, monkeypatch):
    settings.set_coder_switch_after(1)
    rid = "2026-11-06_0302"
    status, drv, world = _run(
        co2env, monkeypatch, rid, own=3,
        co=[("done", f"v{i}") for i in range(1, 5)],
        au=[_no(1), _no(2), _no(3), ("verdict", "PASS", "good")])
    assert status == loop.SHIPPED, _log(rid)
    assert world.spawned == [] and world.stopped == []


def test_a_cards_own_number_still_needs_a_backup_coder(co2env, monkeypatch):
    rid = "2026-11-06_0303"
    status, drv, world = _run(
        co2env, monkeypatch, rid, co2=False, own=1,
        co=[("done", "v1"), ("done", "v2"), ("done", "v3")],
        au=[_no(1), _no(2), ("verdict", "PASS", "good")])
    assert status == loop.SHIPPED, _log(rid)
    assert world.spawned == [] and "coder switch" not in _log(rid)


def test_the_store_and_settings_share_one_range():
    assert (ts.SWITCH_AFTER_MIN, ts.SWITCH_AFTER_MAX) == (settings.CODER_SWITCH_AFTER_MIN,
                                                          settings.CODER_SWITCH_AFTER_MAX)


def test_a_new_card_follows_settings(co2env):
    assert ts.create_card(title="fresh", spec="s")["coder_switch_after"] is None


@pytest.mark.parametrize("raw", [0, 6, "3", 1.5, True, [2]])
def test_garbage_on_disk_reads_as_following_settings(co2env, raw):
    _write_card("own", status="loadout")
    _own_number("own", raw)
    assert ts.read_card("own")["coder_switch_after"] is None


@pytest.mark.parametrize("bad", [0, 6, "3", 1.5, True, "abc"])
def test_the_store_refuses_anything_but_1_to_5_or_null(co2env, bad):
    _write_card("own", status="loadout")
    with pytest.raises(ts.InvalidField, match="coder_switch_after"):
        ts.update_card("own", coder_switch_after=bad)
    assert ts.read_card("own")["coder_switch_after"] is None


def test_setting_it_unseals_and_null_goes_back_to_settings(co2env):
    _write_card("own", status="loadout")
    card = ts.update_card("own", coder_switch_after=3)
    assert card["coder_switch_after"] == 3 and card["sealed"] is False
    assert ts.read_card("own")["coder_switch_after"] == 3
    assert ts.update_card("own", coder_switch_after=None)["coder_switch_after"] is None


@pytest.mark.parametrize("status", ["on_rails", "in_progress"])
def test_a_queued_or_running_cards_number_is_frozen(co2env, status):
    _write_card("own", status=status)
    with pytest.raises(ts.InvalidField, match="cannot change coder_switch_after"):
        ts.update_card("own", coder_switch_after=3)


def test_the_api_saves_a_cards_number_and_the_board_gets_the_default(co2env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.train import train_router
    app = FastAPI()
    app.include_router(train_router)
    c = TestClient(app)
    _write_card("own", status="loadout")
    settings.set_coder_switch_after(4)
    state = c.get("/api/train/state").json()
    assert state["coder_switch_after"] == 4
    assert (state["switch_after_min"], state["switch_after_max"]) == (1, 5)
    res = c.post("/api/train/card/own/update", json={"coder_switch_after": 3})
    assert res.status_code == 200 and res.json()["card"]["coder_switch_after"] == 3
    assert c.post("/api/train/card/own/update", json={"coder_switch_after": 9}).status_code == 400
    assert ts.read_card("own")["coder_switch_after"] == 3


def test_trainctl_loadout_sets_shows_and_clears_it(cli):
    code, out, err = _cli_run(cli, ["add", "--title", "own card", "--spec", "s"])
    assert code == 0, err
    code, out, err = _cli_run(cli, ["loadout", "own-card", "CO2=claude:opus:high"])
    assert code == 0, err
    code, out, err = _cli_run(cli, ["show", "own-card"])
    assert "CO2 takes over after the Settings number of times back" in out
    code, out, err = _cli_run(cli, ["loadout", "own-card", "--switch-after", "3"])
    assert code == 0 and "CO2 takes over after 3 times back (this card)" in out
    code, out, err = _cli_run(cli, ["show", "own-card"])
    assert "CO2 takes over after 3 times back (this card)" in out
    code, out, err = _cli_run(cli, ["loadout", "own-card", "--switch-after", "9"])
    assert code != 0 and "coder_switch_after" in (out + err)
    code, out, err = _cli_run(cli, ["loadout", "own-card", "--switch-after", "default"])
    assert code == 0 and "the Settings number" in out
