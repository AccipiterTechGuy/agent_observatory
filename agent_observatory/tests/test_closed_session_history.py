"""closed_session_history.py + /api/closed/session_history* — the Closed Sessions tab's
per-session "history ▸" viewer (read-only), beside 🚂 Train History.

Fixtures are built with the REAL writers (chat_history.store / tool_calls.store /
code_history.store) so the on-disk shapes stay honest, all pointed at a tmp pane_logs via
monkeypatched ``observatory.config`` dir attributes (they're read fresh per-call, so
``monkeypatch.setattr`` — not an env var, which the config module only reads once at
import — actually takes effect). The API half drives the ASGI app in-process (httpx
ASGITransport, mirroring test_train_history.py).
"""
from __future__ import annotations

import asyncio
import importlib
from pathlib import Path

import pytest

from chat_history import store as chat_store
from code_history import store as code_store
from tool_calls import store as tool_store
import closed_session_history as csh

PANE_ID = "0123456789ab"
OTHER_PANE_ID = "abcdef012345"


@pytest.fixture
def pane_logs(tmp_path, monkeypatch):
    from observatory import config
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat_history")
    monkeypatch.setattr(config, "TOOL_CALLS_DIR", tmp_path / "tool_calls")
    monkeypatch.setattr(config, "CODE_HISTORY_DIR", tmp_path / "code_history")
    return tmp_path


def _pane(pane_id=PANE_ID, pid=111, start=100.0):
    return {"pane_id": pane_id, "pid": pid, "process_start_time": start,
            "runtime": "claude", "command": "claude", "cwd": "/tmp"}


def _seed_full_session(pane_id=PANE_ID):
    pane = _pane(pane_id)
    chat_store.append_user_message(pane, "hi there")
    chat_store.append_assistant_message(pane, "hello back")
    tool_store.append_tool_call(pane, {"tool": "Write", "target": "x.py", "status": "done"})
    code_store.append_code_change(pane, {"tool": "Write", "file_path": "x.py", "diff": "+print(1)"})
    return chat_store.lookup_chat_id(pane)


def _seed_chat_only(pane_id):
    pane = _pane(pane_id)
    chat_store.append_user_message(pane, "just chat, no tools")
    return chat_store.lookup_chat_id(pane)


# ------------------------------------------------------------------- session_meta
def test_session_meta_all_kinds_present(pane_logs):
    _seed_full_session()
    meta = csh.session_meta(PANE_ID)
    assert meta["session_id"] == PANE_ID
    assert meta["kinds"] == {"chat": True, "code": True, "tool": True}
    assert meta["has_history"] is True
    assert meta["chat_ids"]


def test_session_meta_unknown_session_has_no_history(pane_logs):
    meta = csh.session_meta("ffffffffffff")
    assert meta["has_history"] is False
    assert meta["kinds"] == {"chat": False, "code": False, "tool": False}
    assert meta["chat_ids"] == []


def test_session_meta_partial_kinds(pane_logs):
    _seed_chat_only(OTHER_PANE_ID)
    meta = csh.session_meta(OTHER_PANE_ID)
    assert meta["kinds"] == {"chat": True, "code": False, "tool": False}
    assert meta["has_history"] is True


# ------------------------------------------------------------------- read_session_history
def test_read_chat_entries(pane_logs):
    _seed_full_session()
    data = csh.read_session_history(PANE_ID, "chat")
    assert data is not None
    texts = [e["text"] for e in data["entries"]]
    assert "hi there" in texts
    assert "hello back" in texts
    assert data["truncated"] is False


def test_read_tool_entries(pane_logs):
    _seed_full_session()
    data = csh.read_session_history(PANE_ID, "tool")
    assert data["entries"][0]["tool"] == "Write"
    assert data["entries"][0]["target"] == "x.py"


def test_read_code_entries(pane_logs):
    _seed_full_session()
    data = csh.read_session_history(PANE_ID, "code")
    assert "x.py" in data["entries"][0]["heading"]
    assert "print(1)" in data["entries"][0]["body"]


def test_read_missing_kind_returns_none(pane_logs):
    _seed_chat_only(OTHER_PANE_ID)
    assert csh.read_session_history(OTHER_PANE_ID, "tool") is None
    assert csh.read_session_history(OTHER_PANE_ID, "code") is None


def test_read_unknown_session_returns_none(pane_logs):
    assert csh.read_session_history("ffffffffffff", "chat") is None


def test_read_unknown_kind_value_returns_none(pane_logs):
    _seed_full_session()
    assert csh.read_session_history(PANE_ID, "bogus") is None


def test_read_tail_limit(pane_logs):
    pane = _pane("aaaaaaaaaaaa")
    for i in range(csh.TAIL_LIMIT + 20):
        tool_store.append_tool_call(pane, {"tool": "Bash", "target": "cmd%d" % i, "status": "ok"})
    data = csh.read_session_history("aaaaaaaaaaaa", "tool")
    assert data["truncated"] is True
    assert len(data["entries"]) == csh.TAIL_LIMIT
    assert data["tail_limit"] == csh.TAIL_LIMIT
    # tail-limited to the MOST RECENT entries
    assert data["entries"][-1]["target"] == "cmd%d" % (csh.TAIL_LIMIT + 19)


# ------------------------------------------------------------------- session id safety
@pytest.mark.parametrize("bad_id", [
    "../../etc/passwd", "..", "", "not-hex", "0123456789ab/../x",
    "0123456789AB",       # uppercase not allowed
    "0123456789a",        # 11 chars, too short
    "0123456789abc",      # 13 chars, too long
    "0123456789ab; rm -rf /",
])
def test_invalid_session_id_rejected(pane_logs, bad_id):
    with pytest.raises(csh.InvalidSessionId):
        csh.session_meta(bad_id)
    with pytest.raises(csh.InvalidSessionId):
        csh.read_session_history(bad_id, "chat")


# ==================================================================== HTTP API
def _app():
    return importlib.import_module("app").app


def _req(method, path, **kw):
    import httpx

    async def _go():
        transport = httpx.ASGITransport(app=_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.request(method, path, **kw)

    return asyncio.run(_go())


def test_api_meta(pane_logs):
    _seed_full_session()
    r = _req("GET", "/api/closed/session_history/" + PANE_ID)
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["kinds"] == {"chat": True, "code": True, "tool": True}
    assert d["has_history"] is True


def test_api_meta_no_history_is_200_not_error(pane_logs):
    r = _req("GET", "/api/closed/session_history/ffffffffffff")
    assert r.status_code == 200
    d = r.json()
    assert d["has_history"] is False


def test_api_kind_content(pane_logs):
    _seed_full_session()
    r = _req("GET", "/api/closed/session_history/" + PANE_ID, params={"kind": "chat"})
    assert r.status_code == 200
    d = r.json()
    assert d["kind"] == "chat"
    assert any(e["text"] == "hi there" for e in d["entries"])


def test_api_kind_missing_is_404(pane_logs):
    _seed_chat_only(OTHER_PANE_ID)
    r = _req("GET", "/api/closed/session_history/" + OTHER_PANE_ID, params={"kind": "tool"})
    assert r.status_code == 404


@pytest.mark.parametrize("bad_id", ["not-hex", "..", "../../etc/passwd", "0123456789AB"])
def test_api_traversal_refused(pane_logs, bad_id):
    r = _req("GET", "/api/closed/session_history/" + bad_id)
    assert r.status_code in (400, 404)  # 404 if starlette's own path normalization eats it first
    assert r.status_code != 200
