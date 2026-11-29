"""Delivery-verdict persistence, serving, and identity-safe late acceptance."""
from __future__ import annotations

import asyncio
import importlib

import httpx
import pytest

from chat_history import delivery_status, store
from observatory import config


PANE_ID = "abcdef123456"
SENDBOX = "observatory_sendbox"


@pytest.fixture
def delivery_env(tmp_path, monkeypatch):
    root = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", root)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    store._DEDUP_CACHE.clear()
    pane = {"pane_id": PANE_ID, "addr": PANE_ID, "pid": 4242,
            "process_start_time": 111.0, "runtime": "antigravity",
            "command": "agy", "cwd": "/tmp/work"}
    yield pane
    store._DEDUP_CACHE.clear()


def _request(app, method, path, **kwargs):
    async def _go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, **kwargs)
    return asyncio.run(_go())


def _failed_result():
    return {
        "ok": True, "sent": True, "submitted": False,
        "session_started_at": 111.0,
        "input_events": [{"seq": 1, "source": SENDBOX, "at": 112.0,
                          "text": "hi", "sources": [SENDBOX]}],
        "submit_error": "message did not submit — no positive session acceptance appeared",
        "submit_verify": {"ledger_event": True, "composer_cleared": None,
                          "session_echo": None, "extra_enters": 0},
    }


def test_failed_delivery_status_survives_reload_and_is_in_session_log(
        delivery_env, monkeypatch):
    appmod = importlib.import_module("app")
    from api import pane_live
    from observatory import actions

    monkeypatch.setattr(actions, "send_to_pane_by_id", lambda *a, **k: _failed_result())
    monkeypatch.setattr(store, "resolve_pane", lambda _sid: delivery_env)
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: "⏺ Welcome\n")
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda _sid: 4242)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes", lambda: [
        {"addr": PANE_ID, "pane_id": PANE_ID, "command": "antigravity"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process",
                        lambda _pid: (4242, "antigravity"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda _cap: False)
    pane_live._CONVO_CACHE.clear()
    pane_live._RESP_BODY_CACHE.clear()

    response = _request(appmod.app, "POST", f"/api/pane/{PANE_ID}/send",
                        json={"pane_id": PANE_ID, "text": "hi", "enter": True})
    assert response.status_code == 200 and response.json()["submitted"] is False

    rows = delivery_status.read(PANE_ID, 111.0)
    assert rows == [{"input_seq": 1, "source": SENDBOX, "state": "failed",
                     "reason": "no_positive_session_acceptance",
                     "observed_at": rows[0]["observed_at"]}]
    assert set(rows[0]) == {"input_seq", "source", "state", "reason", "observed_at"}
    assert delivery_status.read(PANE_ID, 111.0) == rows  # fresh disk read, restart shape

    data = _request(appmod.app, "GET", f"/api/session_log/{PANE_ID}?tools=0").json()
    assert data["delivery_status"] == rows
    user = next(turn for turn in data["turns"] if turn["role"] == "user")
    assert user["delivery"] == rows[0]
    assert data["lines"][:2] == ["❯ user", "hi"]  # visible text is unchanged


def test_failed_delivery_never_creates_or_authorizes_an_assistant_turn(delivery_env):
    added = store.append_user_message(
        delivery_env, "hi", source=SENDBOX, input_seq=1, session_started_at=111.0)
    delivery_status.record(PANE_ID, 111.0, 1, source=SENDBOX, state="failed",
                           reason="no_positive_session_acceptance")
    rec = store.read_chat(added["chat_id"])
    assert [(turn["role"], turn["text"]) for turn in rec["turns_detail"]] == [("user", "hi")]
    # The sidecar is metadata only: reading/annotating it cannot create an assistant section.
    delivery_status.annotate_turns(
        store.conversation_markers_with_turns(added["chat_id"])[1],
        delivery_status.rows_for_chat(added["chat_id"]))
    assert store.read_chat(added["chat_id"])["turns"] == 1


def test_provider_alignment_can_only_mark_the_same_seq_accepted_late(delivery_env):
    delivery_status.record(PANE_ID, 111.0, 1, source=SENDBOX, state="failed",
                           reason="no_positive_session_acceptance")
    assert delivery_status.mark_accepted_late(
        PANE_ID, 111.0, 2, source=SENDBOX)["changed"] is False
    assert delivery_status.mark_accepted_late(
        PANE_ID, 111.0, 1, source="direct_terminal")["changed"] is False
    changed = delivery_status.mark_accepted_late(PANE_ID, 111.0, 1, source=SENDBOX)
    assert changed["changed"] is True
    assert delivery_status.read(PANE_ID, 111.0)[0]["state"] == "accepted_late"


def test_closed_session_chat_view_exposes_failed_delivery(delivery_env):
    import closed_session_history
    added = store.append_user_message(
        delivery_env, "hi", source=SENDBOX, input_seq=1, session_started_at=111.0)
    delivery_status.record(PANE_ID, 111.0, 1, source=SENDBOX, state="failed",
                           reason="no_positive_session_acceptance")
    entries = closed_session_history._read_chat_entries(added["chat_id"])
    assert entries[0]["text"] == "hi"
    assert entries[0]["delivery"]["state"] == "failed"
