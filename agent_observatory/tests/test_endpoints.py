"""The UI endpoints WORK.

The named UI surfaces + health are exercised IN-PROCESS via httpx's ASGITransport
(no live server, deterministic — we prime the module-level board with a real snapshot so
`/api/workflows` doesn't depend on the async poller). The WebSocket handshake is verified
against the live :8011 server when it's up (skips otherwise).

(starlette 0.36's TestClient is incompatible with httpx 0.28's removed `app=` kwarg, so we
drive the ASGI app through httpx.ASGITransport directly.)

All read-only: the endpoints only read files + PTY captures; no fixture is written.
"""
from __future__ import annotations

import asyncio
import importlib
from datetime import datetime, timezone

import pytest

_APP = None


def _app():
    """Import app once and prime its board with a real snapshot (no poller dependency)."""
    global _APP
    if _APP is None:
        appmod = importlib.import_module("app")
        from observatory import snapshot as snap
        appmod._board.units = snap.build_snapshot(now=datetime.now(timezone.utc))
        appmod._board.generated_at = "2026-01-01T00:00:00+00:00"
        _APP = appmod
    return _APP


def _get(path, **kw):
    """In-process GET against the ASGI app via httpx.ASGITransport."""
    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")
    appmod = _app()

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get(path, **kw)

    return asyncio.run(_go())


def _post(path, json=None, **kw):
    """In-process POST against the ASGI app via httpx.ASGITransport."""
    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")
    appmod = _app()

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post(path, json=json, **kw)

    return asyncio.run(_go())


# ---- (1) Board: GET / + GET /api/workflows ---------------------------------

def test_board_page_renders():
    r = _get("/")
    assert r.status_code == 200
    assert "agent observatory" in r.text.lower()


def test_api_workflows_shape():
    # The legacy workflow board is RETIRED (the observatory is fully terminal-data-driven and reads
    # NO ~/.claude), so the board is empty. The endpoint must still respond 200 with {units:[...]}.
    r = _get("/api/workflows")
    assert r.status_code == 200
    d = r.json()
    assert isinstance(d.get("units"), list)
    assert d["units"] == []   # board retired — no agent-folder reads


# ---- (2) Workflow detail: GET /api/workflows/{id} ---------------------------

def test_workflow_detail_degrades_when_board_empty():
    # No workflows exist (board retired) — the detail endpoint degrades gracefully, never crashes.
    r = _get("/api/workflows/any-id")
    assert r.status_code == 200
    d = r.json()
    assert {"unit", "agents"} <= set(d.keys())
    assert d["unit"] is None and d["agents"] == []


# ---- (3) Live pane: GET /api/pane/{addr} ------------------------------------

def test_api_pane_shape():
    # A non-existent pane → empty lines, still 200 (degrade, never crash).
    r = _get("/api/pane/shared:99.99?lines=5")
    assert r.status_code == 200
    d = r.json()
    assert d["addr"] == "shared:99.99"
    assert isinstance(d["lines"], list)


# ---- health -----------------------------------------------------------------

def test_api_health():
    r = _get("/api/health")
    assert r.status_code == 200
    d = r.json()
    for k in ("ok", "pairs", "workflows", "live_panes", "poll_s"):
        assert k in d
    assert d["ok"] is True


def test_api_health_counts_live_terminal_source(monkeypatch):
    appmod = _app()
    monkeypatch.setattr(
        appmod.holo_terminal,
        "list_panes",
        lambda: [
            {"addr": "pane-a", "pane_id": "pane-a", "command": "claude"},
            {"addr": "pane-b", "pane_id": "pane-b", "command": "codex"},
        ],
    )

    r = _get("/api/health")
    assert r.status_code == 200
    assert r.json()["live_panes"] == 2


def test_settings_page_and_api(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "settings.yaml"))
    appmod = _app()
    monkeypatch.setattr(appmod.config, "CREW_ALL_ABOARD_S", 86400.0)

    r = _get("/settings")
    assert r.status_code == 200
    assert "Operator Settings" in r.text

    r = _get("/api/settings")
    assert r.status_code == 200
    d = r.json()
    assert d["settings"]["crew"]["all_aboard_timeout_seconds"] == 86400
    assert d["settings"]["terminal_status"] == {
        "finished_display_seconds": 12,
        "long_idle_after_seconds": 2700,
        "thinking_timeout_seconds": 45,
    }

    r = _post("/api/settings", json={
        "crew": {"all_aboard_timeout_seconds": 7200},
        "terminal_status": {
            "finished_display_seconds": 15,
            "long_idle_after_seconds": 3600,
            "thinking_timeout_seconds": 60,
        },
    })
    assert r.status_code == 200
    d = r.json()
    assert d["settings"]["crew"]["all_aboard_timeout_seconds"] == 7200
    assert d["settings"]["terminal_status"]["finished_display_seconds"] == 15
    assert d["settings"]["terminal_status"]["long_idle_after_seconds"] == 3600
    assert d["settings"]["terminal_status"]["thinking_timeout_seconds"] == 60
    assert appmod.config.CREW_ALL_ABOARD_S == 7200.0
    assert appmod.config.FINISHED_DISPLAY_S == 15.0
    assert appmod.config.LONG_IDLE_S == 3600.0
    assert appmod.config.THINKING_TIMEOUT_S == 60.0
    assert (tmp_path / "settings.yaml").exists()

    r = _post("/api/settings", json={
        "terminal_status": {"long_idle_after_seconds": 30},
    })
    assert r.status_code == 400
    assert "at least 60 seconds" in r.json()["error"]


# ---- WS (against the live server; skip if it isn't running) -----------------

def test_ws_handshake_then_snapshot():
    try:
        import websockets  # noqa: F401
    except Exception:
        pytest.skip("websockets lib unavailable")

    async def _go():
        import websockets
        import json
        import os
        _port = os.environ.get("OBSERVATORY_PORT", "8131")
        try:
            ws = await asyncio.wait_for(websockets.connect(f"ws://127.0.0.1:{_port}/ws"), 3)
        except Exception as exc:
            pytest.skip(f"live :{_port} server not running ({exc})")
        # An already-awaited connect() result is a bare WebSocketClientProtocol on this installed
        # websockets version (10.4) — it does not support `async with` itself (only
        # `websockets.connect(...)` used AS the context manager does, a different call shape).
        # Close explicitly instead of relying on that protocol version difference.
        try:
            first = json.loads(await asyncio.wait_for(ws.recv(), 5))
            second = json.loads(await asyncio.wait_for(ws.recv(), 5))
            return first, second
        finally:
            await ws.close()

    first, second = asyncio.run(_go())
    assert first.get("Ready") is True
    assert second.get("type") == "snapshot"
    assert isinstance(second.get("units"), list)
