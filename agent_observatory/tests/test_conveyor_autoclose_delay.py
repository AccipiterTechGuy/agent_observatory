"""Pane autoclose DELAY — panes close N minutes AFTER ✅ SHIPPED, not at the instant of it.

WHY the delay exists: with ``merge_on_pass``/``push_on_merge`` ON, the supervisor's pane is
still running ``git merge`` / ``git push`` at the moment the run reaches SHIPPED — an instant
close kills it mid-landing. So the loop (which dies at ship, and therefore *cannot* wait) only
STAMPS ``shipped_at``, and the obs-side autofeed tick sweeps shipped runs and closes their
panes once ``crew_train.autoclose_delay_minutes`` (default 15) has passed.

Everything here is DETERMINISTIC and OFFLINE: the sweep is called directly with a fake
transport + sensor and an explicit ``now``, over a tmp ``train_runs/`` root and a tmp operator
settings YAML — no ptyd, no panes, no LLMs, no wall-clock waiting.
"""
from __future__ import annotations

import datetime as dt
import importlib
import time

import pytest
import yaml
from starlette.testclient import TestClient

from conveyor_engine import autofeed, panes, runs, settings

_ENV_DOORS = ("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Tmp run-dir root + tmp settings YAML + both env doors cleared (YAML is the source)."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_STATUS_FILE", str(tmp_path / "train_status.json"))
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "operator_settings.yaml"))
    for k in _ENV_DOORS:
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    import operator_settings.store as op_store
    importlib.reload(op_store)
    return tmp_path


def _crew_train(path, block: dict) -> None:
    path.write_text(yaml.safe_dump({"crew_train": block}), encoding="utf-8")


# ------------------------------------------------------------------- offline fakes
class FakeTransport:
    """Records every close call; ``fail_ids`` sessions always fail to close."""
    def __init__(self, *, fail_ids=frozenset()):
        self.closed_ids = []
        self.fail_ids = fail_ids

    def close(self, handle):
        if handle.session_id in self.fail_ids:
            return {"ok": False, "error": "no such session"}
        self.closed_ids.append(handle.session_id)
        return {"ok": True, "closed": True}


class FakeSensor:
    """Settled-idle for every pane except the ids in ``busy_ids``."""
    def __init__(self, busy_ids=frozenset()):
        self.busy_ids = busy_ids

    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        if pane_id in self.busy_ids:
            return (False, "PROCESSING")
        return (True, "IDLE")


#: The tests' "now". Anchored to the real clock (not an arbitrary epoch) because the autofeed
#: tick calls the sweep with no ``now`` — it uses ``time.time()``, and a run stamped in the
#: FUTURE relative to that would sit in its grace window forever. Every direct sweep call still
#: passes ``now=NOW`` explicitly, so the delay math itself stays deterministic.
NOW = time.time()


def _shipped_run(run_id, *, minutes_ago=0.0, panes_map=None, stamp=True, status="shipped"):
    """Fabricate a run dir whose run.json says: shipped ``minutes_ago`` with these panes."""
    runs.prepare_run(run_id, card_slug="card", workspace="/wt", status="departing")
    if panes_map is None:
        panes_map = {"SU": f"sid-SU-{run_id}", "CO": f"sid-CO-{run_id}",
                     "AU": f"sid-AU-{run_id}"}
    if panes_map:
        runs.set_panes(run_id, panes_map)
    runs.set_status(run_id, status)
    if stamp:
        when = dt.datetime.fromtimestamp(NOW - minutes_ago * 60.0).astimezone()
        runs.set_shipped_at(run_id, when.isoformat(timespec="seconds"))
    return panes_map


# ================================================================ the SETTING itself
def test_delay_defaults_to_15_minutes(env):
    assert settings.autoclose_delay_minutes() == 15
    assert settings.AUTOCLOSE_DELAY_DEFAULT_MIN == 15


def test_delay_is_read_from_the_yaml(env):
    _crew_train(env / "operator_settings.yaml", {"autoclose_delay_minutes": 45})
    assert settings.autoclose_delay_minutes() == 45


def test_env_door_overrides_the_yaml(env, monkeypatch):
    _crew_train(env / "operator_settings.yaml", {"autoclose_delay_minutes": 45})
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "3")
    assert settings.autoclose_delay_minutes() == 3


@pytest.mark.parametrize("garbage", ["", "soon", None, True, False, [], {"a": 1}, "15min"])
def test_garbage_falls_back_to_the_15_minute_default(env, garbage):
    """FAIL-SAFE: an unreadable delay must never resolve to 0 (= an instant, racing close)."""
    _crew_train(env / "operator_settings.yaml", {"autoclose_delay_minutes": garbage})
    assert settings.autoclose_delay_minutes() == 15


def test_a_missing_settings_file_falls_back_to_the_default(env):
    assert not (env / "operator_settings.yaml").exists()
    assert settings.autoclose_delay_minutes() == 15


@pytest.mark.parametrize("raw,expected", [
    (-1, 0), (-999, 0), (0, 0), (7, 7), (1440, 1440), (1441, 1440), (99999, 1440),
    ("20", 20), (12.9, 12),
])
def test_clamped_to_0_1440(env, raw, expected):
    _crew_train(env / "operator_settings.yaml", {"autoclose_delay_minutes": raw})
    assert settings.autoclose_delay_minutes() == expected


def test_writer_stores_the_clamped_value_and_round_trips(env):
    path = env / "operator_settings.yaml"
    assert settings.set_autoclose_delay_minutes(30) == 30
    assert settings.autoclose_delay_minutes() == 30
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["crew_train"]["autoclose_delay_minutes"] == 30

    assert settings.set_autoclose_delay_minutes(5000) == 1440      # clamped ON THE WAY IN
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["crew_train"]["autoclose_delay_minutes"] == 1440
    assert settings.autoclose_delay_minutes() == 1440


def test_writing_the_delay_leaves_the_other_crew_train_keys_alone(env):
    path = env / "operator_settings.yaml"
    _crew_train(path, {"autofeed": True, "autoclose_panes": True, "merge_on_pass": True})
    settings.set_autoclose_delay_minutes(20)
    block = yaml.safe_load(path.read_text(encoding="utf-8"))["crew_train"]
    assert block == {"autofeed": True, "autoclose_panes": True, "merge_on_pass": True,
                     "autoclose_delay_minutes": 20}


# ================================================================ the SWEEP's delay math
def test_delay_0_closes_at_the_first_tick_after_ship(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    ids = _shipped_run("2026-07-13_0001", minutes_ago=0)
    transport, sensor = FakeTransport(), FakeSensor()
    assert panes.sweep_shipped_panes(transport, sensor, now=NOW) == {
        "2026-07-13_0001": ["SU", "CO", "AU"]}
    assert sorted(transport.closed_ids) == sorted(ids.values())


def test_delay_15_holds_a_young_run_open_and_closes_an_old_one(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "15")
    young = _shipped_run("2026-07-13_0001", minutes_ago=14.5)   # SU may still be pushing
    old = _shipped_run("2026-07-13_0002", minutes_ago=15.5)
    transport, sensor = FakeTransport(), FakeSensor()

    swept = panes.sweep_shipped_panes(transport, sensor, now=NOW)
    assert list(swept) == ["2026-07-13_0002"]                   # only the one past its delay
    assert sorted(transport.closed_ids) == sorted(old.values())
    for sid in young.values():
        assert sid not in transport.closed_ids

    # ...and the young run closes on a later tick, once ITS delay has elapsed.
    panes.sweep_shipped_panes(transport, sensor, now=NOW + 60.0)
    assert sorted(transport.closed_ids) == sorted(list(old.values()) + list(young.values()))


def test_the_delay_is_measured_from_shipped_at_not_from_the_last_run_json_write(env, monkeypatch):
    """A later run.json write (a pane mark, a status refresh) must not push the deadline out."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "15")
    _shipped_run("2026-07-13_0001", minutes_ago=20)
    stamp = runs.get_shipped_at("2026-07-13_0001")
    runs.set_status("2026-07-13_0001", "shipped")               # rewrites updated_at, NOT the stamp
    assert runs.get_shipped_at("2026-07-13_0001") == stamp
    assert runs.set_shipped_at("2026-07-13_0001") == stamp      # idempotent — never re-stamped

    transport = FakeTransport()
    assert panes.sweep_shipped_panes(transport, FakeSensor(), now=NOW) != {}


def test_autoclose_toggle_off_means_the_sweep_never_closes_anything(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "0")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    _shipped_run("2026-07-13_0001", minutes_ago=999)
    transport = FakeTransport()
    assert panes.sweep_shipped_panes(transport, FakeSensor(), now=NOW) == {}
    assert transport.closed_ids == []


def test_a_run_that_never_shipped_is_never_swept(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    _shipped_run("2026-07-13_0001", minutes_ago=999, stamp=False, status="blocked")
    _shipped_run("2026-07-13_0002", minutes_ago=999, stamp=False, status="running")
    transport = FakeTransport()
    assert panes.sweep_shipped_panes(transport, FakeSensor(), now=NOW) == {}
    assert transport.closed_ids == []


def test_a_shipped_run_with_no_shipped_at_stamp_is_never_closed_on_a_guess(env, monkeypatch):
    """A pre-delay run.json (shipped before this feature) has no stamp — we cannot know when its
    delay would expire, so we leave its panes alone rather than close them on a guess."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    _shipped_run("2026-07-13_0001", stamp=False)
    transport = FakeTransport()
    assert panes.sweep_shipped_panes(transport, FakeSensor(), now=NOW) == {}
    assert transport.closed_ids == []


def test_only_panes_recorded_in_run_json_are_ever_touched(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    _shipped_run("2026-07-13_0001", minutes_ago=99, panes_map={"CO": "sid-CO-only"})
    _shipped_run("2026-07-13_0002", minutes_ago=99, panes_map={})       # nothing recorded
    transport = FakeTransport()
    assert panes.sweep_shipped_panes(transport, FakeSensor(), now=NOW) == {
        "2026-07-13_0001": ["CO"]}
    assert transport.closed_ids == ["sid-CO-only"]             # not one id more


def test_a_busy_pane_is_retried_next_tick_and_the_closed_ones_are_not_reclosed(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    ids = _shipped_run("2026-07-13_0001", minutes_ago=99)
    transport = FakeTransport()

    busy = panes.sweep_shipped_panes(transport, FakeSensor(busy_ids={ids["SU"]}), now=NOW)
    assert busy == {"2026-07-13_0001": ["CO", "AU"]}
    assert ids["SU"] not in transport.closed_ids               # still working — left alone

    again = panes.sweep_shipped_panes(transport, FakeSensor(), now=NOW + 5.0)
    assert again == {"2026-07-13_0001": ["SU"]}                # RETRIED, not skipped forever
    assert transport.closed_ids.count(ids["CO"]) == 1          # the closed two are not re-closed
    assert transport.closed_ids.count(ids["AU"]) == 1


def test_a_close_that_keeps_failing_is_given_up_on_after_3_attempts(env, monkeypatch):
    """A close usually only fails because the pane is ALREADY gone. Without a retry cap the
    sweep would re-try — and re-log — it on every 5s tick, forever."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    ids = _shipped_run("2026-07-13_0001", minutes_ago=99, panes_map={"CO": "gone"})
    transport = FakeTransport(fail_ids={"gone"})

    for tick in range(6):
        assert panes.sweep_shipped_panes(transport, FakeSensor(), now=NOW + tick) == {}
    rec = runs.read_run("2026-07-13_0001")["panes_close_failed"]["CO"]
    assert rec["attempts"] == 3                                # capped — not 6
    assert rec["error"] == "no such session"
    logtext = (runs.run_dir("2026-07-13_0001") / "log.md").read_text(encoding="utf-8")
    assert "gave up after 3 attempts" in logtext
    assert "sid" not in transport.closed_ids


def test_a_settings_change_applies_to_a_run_that_already_shipped(env, monkeypatch):
    """Settings are read PER TICK: shortening the delay closes panes that are already waiting."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    _crew_train(env / "operator_settings.yaml",
                {"autoclose_panes": True, "autoclose_delay_minutes": 60})
    _shipped_run("2026-07-13_0001", minutes_ago=20)
    transport = FakeTransport()
    assert panes.sweep_shipped_panes(transport, FakeSensor(), now=NOW) == {}    # 20 < 60

    settings.set_autoclose_delay_minutes(15)                   # operator shortens it in Settings
    assert panes.sweep_shipped_panes(transport, FakeSensor(), now=NOW) != {}    # 20 >= 15


# ================================================ the AUTOFEED TICK is the sweep's owner
def test_the_autofeed_tick_sweeps_even_while_autofeed_itself_is_off(env, monkeypatch):
    """The two toggles are independent: a card the HUMAN departed (``--live``, autofeed OFF)
    must still get its panes closed."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "0")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    ids = _shipped_run("2026-07-13_0001", minutes_ago=99)
    transport, sensor = FakeTransport(), FakeSensor()
    state = autofeed.AutofeedState(swept=True, sensor=sensor, transport=transport)

    assert autofeed.tick_once(state, audit=lambda _t: None) is None   # no departure (autofeed OFF)
    assert sorted(transport.closed_ids) == sorted(ids.values())       # ...but the panes DID close


def test_the_tick_reuses_one_sensor_across_ticks(env, monkeypatch):
    """A sensor rebuilt per tick has no idle history — every pane would read busy forever."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "0")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN", "0")
    state = autofeed.AutofeedState(swept=True)
    autofeed.tick_once(state, audit=lambda _t: None)
    first_sensor, first_transport = state.sensor, state.transport
    assert first_sensor is not None and first_transport is not None

    autofeed.tick_once(state, audit=lambda _t: None)
    assert state.sensor is first_sensor                        # the SAME object, tick after tick
    assert state.transport is first_transport


def test_the_tick_builds_no_transport_at_all_while_autoclose_is_off(env, monkeypatch):
    """Default OFF ⇒ the sweep is a silent no-op that never even reaches for ptyd."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "0")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "0")
    state = autofeed.AutofeedState(swept=True)
    autofeed.tick_once(state, audit=lambda _t: None)
    assert state.transport is None and state.sensor is None


def test_a_sweep_error_never_kills_the_tick(env, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOFEED", "0")
    monkeypatch.setenv("OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "1")
    monkeypatch.setattr(panes, "sweep_shipped_panes",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ptyd is down")))
    state = autofeed.AutofeedState(swept=True)
    assert autofeed.tick_once(state, audit=lambda _t: None) is None   # tick survives


# ============================================================ /api/train/settings round-trip
@pytest.fixture
def client(env):
    import app as appmod
    return TestClient(appmod.app)


def test_api_get_reports_the_default_delay(client):
    body = client.get("/api/train/settings").json()
    assert body["ok"] is True
    assert body["autoclose_delay_minutes"] == 15
    assert body["autoclose_panes"] is False


def test_api_post_then_get_round_trips_and_the_yaml_carries_the_key(client, env):
    r = client.post("/api/train/settings", json={"autoclose_delay_minutes": 25})
    assert r.status_code == 200 and r.json()["autoclose_delay_minutes"] == 25
    assert client.get("/api/train/settings").json()["autoclose_delay_minutes"] == 25
    block = yaml.safe_load((env / "operator_settings.yaml").read_text(encoding="utf-8"))["crew_train"]
    assert block["autoclose_delay_minutes"] == 25              # crew_train.autoclose_delay_minutes


def test_api_post_clamps_and_reports_what_it_actually_stored(client, env):
    assert client.post("/api/train/settings",
                       json={"autoclose_delay_minutes": 99999}).json()["autoclose_delay_minutes"] == 1440
    assert client.post("/api/train/settings",
                       json={"autoclose_delay_minutes": -5}).json()["autoclose_delay_minutes"] == 0
    assert yaml.safe_load((env / "operator_settings.yaml").read_text(encoding="utf-8")
                          )["crew_train"]["autoclose_delay_minutes"] == 0


def test_api_rejects_a_non_numeric_delay_instead_of_silently_defaulting(client, env):
    r = client.post("/api/train/settings", json={"autoclose_delay_minutes": "soon"})
    assert r.status_code == 400
    assert "number" in r.json()["error"]
    assert client.get("/api/train/settings").json()["autoclose_delay_minutes"] == 15   # unchanged


def test_api_saves_the_toggle_and_the_delay_together_without_clobbering_each_other(client):
    r = client.post("/api/train/settings",
                    json={"autoclose_panes": True, "autoclose_delay_minutes": 5})
    assert r.json()["autoclose_panes"] is True
    assert r.json()["autoclose_delay_minutes"] == 5
    body = client.get("/api/train/settings").json()
    assert body["autoclose_panes"] is True and body["autoclose_delay_minutes"] == 5
