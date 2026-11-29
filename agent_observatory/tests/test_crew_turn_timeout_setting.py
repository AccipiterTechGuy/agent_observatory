"""The crew TURN timeout is operator-owned.

Train run 2026-07-14_0012 died on a hardcoded limit no setting could reach: the coder was
waiting on a nested validation crew (whose panes hang off ptyd, not off the coder's own
shell), so the engine's liveness sensors — which only see the pane's own screen and process
tree — read the wait as "no progress" and blocked the run at 5 minutes. The operator had a
24h crew timeout on the Settings page, but it governed ALL-ABOARD (how long roles have to
JOIN), not the turn. These tests pin the seam that was missing: the operator's number must
reach BOTH turn limits the engines actually read.
"""
from __future__ import annotations

import pytest

yaml = pytest.importorskip("yaml")

from operator_settings import store  # noqa: E402


@pytest.fixture()
def settings_file(tmp_path, monkeypatch):
    path = tmp_path / "operator_settings.yaml"
    monkeypatch.setattr(store, "settings_path", lambda: path)
    for var in ("OBSERVATORY_CREW_TURN_TIMEOUT_S", "OBSERVATORY_CREW_ALL_ABOARD_S"):
        monkeypatch.delenv(var, raising=False)
    return path


class _Config:
    """Stand-in for observatory.config — apply_to_config only sets attributes."""
    CREW_ALL_ABOARD_S = 0.0
    CREW_TURN_IDLE_TIMEOUT_S = 0.0
    CREW_TURN_TIMEOUT_S = 0.0
    FINISHED_DISPLAY_S = 0.0
    LONG_IDLE_S = 0.0
    THINKING_TIMEOUT_S = 0.0


def test_default_turn_timeout_is_generous_not_five_minutes(settings_file):
    """The old 300s default is what killed 0012 — a role's turn may take hours."""
    assert store.load()["crew"]["turn_timeout_seconds"] == 24 * 60 * 60
    assert store.effective_crew_turn_timeout_seconds() == 24 * 60 * 60


def test_the_operator_number_reaches_BOTH_limits_the_engine_reads(settings_file):
    """The whole bug: a setting that never lands on the constants the loop consults.

    The engines build their turn timer from CREW_TURN_IDLE_TIMEOUT_S (the real limit) and
    CREW_TURN_TIMEOUT_S (the hard backstop). If the operator raises the cap and only the
    idle limit moves, the 60-minute hard cap silently kills the long turn anyway.
    """
    store.save({"crew": {"turn_timeout_seconds": 7200}})
    cfg = _Config()
    store.apply_to_config(cfg)
    assert cfg.CREW_TURN_IDLE_TIMEOUT_S == 7200.0
    assert cfg.CREW_TURN_TIMEOUT_S == 7200.0


def test_turn_timeout_is_independent_of_all_aboard(settings_file):
    """Two different clocks: waiting for roles to JOIN vs. a role's turn RUNNING."""
    store.save({"crew": {"all_aboard_timeout_seconds": 60, "turn_timeout_seconds": 7200}})
    cfg = _Config()
    store.apply_to_config(cfg)
    assert cfg.CREW_ALL_ABOARD_S == 60.0
    assert cfg.CREW_TURN_IDLE_TIMEOUT_S == 7200.0


def test_saving_other_sections_does_not_wipe_the_turn_timeout(settings_file):
    store.save({"crew": {"turn_timeout_seconds": 7200}})
    store.save({"terminal_status": {"thinking_timeout_seconds": 30}})
    assert store.load()["crew"]["turn_timeout_seconds"] == 7200


def test_yaml_written_before_this_setting_existed_still_loads(settings_file):
    """A real operator_settings.yaml on disk has no turn_timeout_seconds key."""
    settings_file.write_text("crew:\n  all_aboard_timeout_seconds: 86400\n", encoding="utf-8")
    assert store.load()["crew"]["turn_timeout_seconds"] == 24 * 60 * 60
    assert store.load()["crew"]["all_aboard_timeout_seconds"] == 86400


def test_env_var_overrides_the_setting(settings_file, monkeypatch):
    store.save({"crew": {"turn_timeout_seconds": 7200}})
    monkeypatch.setenv("OBSERVATORY_CREW_TURN_TIMEOUT_S", "1800")
    assert store.effective_crew_turn_timeout_seconds() == 1800
    assert store.snapshot()["env_overrides"]["crew_turn_timeout"] is True


def test_snapshot_serves_the_ui_what_it_paints(settings_file):
    """settings.js reads effective.crew_turn_timeout_seconds — it must exist."""
    snap = store.snapshot()
    assert snap["effective"]["crew_turn_timeout_seconds"] == 24 * 60 * 60
    assert snap["effective"]["crew_turn_timeout_hours"] == 24
    assert snap["env_overrides"]["crew_turn_timeout"] is False


def test_a_nonsense_turn_timeout_is_rejected(settings_file):
    with pytest.raises(ValueError):
        store.save({"crew": {"turn_timeout_seconds": 0}})
    with pytest.raises(ValueError):
        store.save({"crew": {"turn_timeout_seconds": "soon"}})
