"""Settings → 'Start voice with the suite' (operator_settings suite.start_voice)."""
from __future__ import annotations

import pytest

from operator_settings import store


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    path = tmp_path / "operator_settings.yaml"
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(path))
    return path


def test_defaults_on(settings):
    assert store.load()["suite"]["start_voice"] is True


def test_saves_off_and_on(settings):
    store.save({"suite": {"start_voice": False}})
    assert store.load()["suite"]["start_voice"] is False
    assert "start_voice: false" in settings.read_text(encoding="utf-8")
    store.save({"suite": {"start_voice": True}})
    assert store.load()["suite"]["start_voice"] is True


@pytest.mark.parametrize("bad", ["false", 0, 1, None, "off"])
def test_only_a_real_boolean_is_accepted(settings, bad):
    with pytest.raises(ValueError):
        store.save({"suite": {"start_voice": bad}})
    assert store.load()["suite"]["start_voice"] is True


def test_other_blocks_keep_the_setting(settings):
    store.save({"suite": {"start_voice": False}})
    store.save({"holy_center": {"planning_enabled": False}})
    assert store.load()["suite"]["start_voice"] is False
