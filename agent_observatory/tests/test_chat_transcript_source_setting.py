"""Conversation transcript source — the operator setting, stage 1 of the provider-source card.

``chat_history.transcript_source`` is ``"screen" | "provider"``, default ``"screen"``. This stage
is a WIRED PLACEHOLDER: the store round-trips it, /api/settings serves and saves it, the Settings
page shows a two-position control — and nothing reads it yet except the spawn path added by the
later stages. The decisive property here is the default: ``screen`` must mean byte-for-byte
today's behaviour, which the full suite proves by simply staying green.

Hermetic: the store binds to a throwaway YAML (same fixture pattern as the wavefront settings
tests).
"""
from __future__ import annotations

import pytest


@pytest.fixture
def store(tmp_path, monkeypatch):
    """The operator_settings store bound to a throwaway YAML file."""
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "s.yaml"))
    from operator_settings import store as _store
    return _store


# --------------------------------------------------------------------------- store round-trip

def test_default_is_screen(store):
    """Fresh install: the source is "screen" — today's behaviour, nothing changes."""
    assert store.load()["chat_history"] == {"transcript_source": "screen"}
    assert store.chat_transcript_source() == "screen"


def test_provider_round_trips(store):
    out = store.save({"chat_history": {"transcript_source": "provider"}})
    assert out["settings"]["chat_history"]["transcript_source"] == "provider"
    assert store.load()["chat_history"]["transcript_source"] == "provider"
    assert store.chat_transcript_source() == "provider"
    # and back — the control is two-position, both positions must stick
    out = store.save({"chat_history": {"transcript_source": "screen"}})
    assert out["settings"]["chat_history"]["transcript_source"] == "screen"
    assert store.chat_transcript_source() == "screen"


@pytest.mark.parametrize("bad", ["vendor", "", "SCREEN", "Provider", 7, None, True, ["provider"]])
def test_save_refuses_anything_outside_the_enum(store, bad):
    """STRICT on write: only the two enum literals save; anything else is a 400, not a coercion."""
    with pytest.raises(ValueError) as ei:
        store.save({"chat_history": {"transcript_source": bad}})
    assert "transcript_source" in str(ei.value)


def test_save_refuses_a_non_object_block(store):
    with pytest.raises(ValueError):
        store.save({"chat_history": "provider"})


def test_load_defaults_a_hand_edited_bad_value_without_raising(store):
    """LENIENT on load: a hand-edited YAML with junk falls back to "screen" — the source that has
    always worked — rather than blocking the whole settings load."""
    from operator_settings.store import _normalize_chat_history
    assert _normalize_chat_history({"transcript_source": "bogus"}) == {"transcript_source": "screen"}
    assert _normalize_chat_history("not-a-dict") == {"transcript_source": "screen"}
    assert _normalize_chat_history({}) == {"transcript_source": "screen"}
    # a valid hand-edit is kept
    assert _normalize_chat_history({"transcript_source": "provider"}) == {"transcript_source": "provider"}


def test_saving_chat_history_preserves_other_blocks(store):
    store.save({"holy_center": {"planning_enabled": False}})
    store.save({"chat_history": {"transcript_source": "provider"}})
    data = store.load()
    assert data["holy_center"]["planning_enabled"] is False   # untouched
    assert data["chat_history"]["transcript_source"] == "provider"


def test_saving_other_blocks_preserves_chat_history(store):
    store.save({"chat_history": {"transcript_source": "provider"}})
    store.save({"holy_center": {"planning_enabled": False}})
    assert store.load()["chat_history"]["transcript_source"] == "provider"


# --------------------------------------------------------------------------- the UI is wired

def _read(rel):
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    return (root / rel).read_text(encoding="utf-8")


def test_settings_page_carries_the_two_position_control():
    html = _read("templates/settings.html")
    assert 'data-section="chat_history"' in html
    assert 'id="ch-source"' in html
    assert 'data-src="screen"' in html
    assert 'data-src="provider"' in html
    assert "Conversation transcript source" in html


def test_settings_js_paints_and_saves_the_setting():
    js = _read("static/settings.js")
    assert "transcript_source" in js
    assert "saveChatSource" in js
    assert "chat_history" in js
