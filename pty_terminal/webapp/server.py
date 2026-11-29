"""
Web app (port 8021) — a THIN proxy + static host. It holds no PTY state; ptyd
(port 8022) owns the sessions, so restarting this process never kills an agent.

  REST  /api/*           -> proxied to ptyd
  WS    /ws/{id}         <-> ptyd WS /attach/{id} (bidirectional byte relay)
  /                      -> the xterm.js renderer (static/index.html)

Bind 127.0.0.1 only (PLAN.md "Security"), and every request passes ptyd's Host + Origin
guard (ptyd/request_guard.py, audit 2026-11-14). Wiring map for future readers:
  - renderer:   static/index.html + static/app.js + static/vendor/xterm*
  - daemon:     ptyd/daemon.py   (PTYD_URL / PTYD_WS_URL below)
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path

import httpx
import websockets
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from ptyd.request_guard import (WEBAPP_PAGE_CSP, LoopbackGuard, ResponseHeaders, csp_for,
                                wrap_outermost)

PTYD_HOST = os.environ.get("PTYD_HOST", "127.0.0.1")
# V2 standalone defaults (8122/8121). Suite ptyd is 8132 and is always set by the launcher.
PTYD_PORT = os.environ.get("PTYD_PORT", "8122")
PTYD_URL = f"http://{PTYD_HOST}:{PTYD_PORT}"
PTYD_WS_URL = f"ws://{PTYD_HOST}:{PTYD_PORT}"

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

app = FastAPI(title="pty_terminal web", docs_url=None, redoc_url=None)
# The same Host + Origin guard as ptyd (ptyd/request_guard.py): this app relays /api to ptyd's
# spawn endpoint and /ws to a live shell, so it is the same RCE surface. Its own page (WEB_PORT)
# calls it same-origin; the proxied requests it makes to ptyd carry no Origin.
app.add_middleware(LoopbackGuard, own_port_env="WEB_PORT")
# Security headers on every response; the page's CSP allows only its own files + WebSocket.
# Wrapped around the WHOLE app, outside Starlette's ServerErrorMiddleware, so a relay 500 gets
# them too (see ptyd/request_guard.wrap_outermost).
wrap_outermost(app, ResponseHeaders, page_csp=WEBAPP_PAGE_CSP)
_client: httpx.AsyncClient | None = None


@app.on_event("startup")
async def _startup() -> None:
    global _client
    _client = httpx.AsyncClient(base_url=PTYD_URL, timeout=10.0)


@app.on_event("shutdown")
async def _shutdown() -> None:
    if _client is not None:
        await _client.aclose()


# ---- REST proxy ----------------------------------------------------------

async def _proxy(method: str, path: str, request: Request) -> Response:
    assert _client is not None
    body = await request.body()
    try:
        r = await _client.request(
            method, path, content=body or None,
            params=dict(request.query_params),
            headers={"content-type": request.headers.get("content-type", "application/json")},
        )
    except httpx.ConnectError:
        return JSONResponse(
            {"error": "ptyd unreachable", "hint": "start_ptyd.sh not running?"},
            status_code=502,
        )
    return Response(content=r.content, status_code=r.status_code,
                    media_type=r.headers.get("content-type", "application/json"))


@app.get("/api/health")
async def api_health(request: Request) -> Response:
    return await _proxy("GET", "/health", request)


@app.get("/api/sessions")
async def api_list(request: Request) -> Response:
    return await _proxy("GET", "/sessions", request)


@app.post("/api/sessions")
async def api_spawn(request: Request) -> Response:
    return await _proxy("POST", "/sessions", request)


@app.delete("/api/sessions/{sid}")
async def api_kill(sid: str, request: Request) -> Response:
    return await _proxy("DELETE", f"/sessions/{sid}", request)


@app.post("/api/sessions/{sid}/resize")
async def api_resize(sid: str, request: Request) -> Response:
    return await _proxy("POST", f"/sessions/{sid}/resize", request)


# ---- WS relay ------------------------------------------------------------

@app.websocket("/ws/{sid}")
async def ws_relay(browser: WebSocket, sid: str) -> None:
    await browser.accept()
    upstream_url = f"{PTYD_WS_URL}/attach/{sid}"
    try:
        upstream = await websockets.connect(upstream_url, max_size=None)
    except Exception as e:
        with contextlib.suppress(Exception):
            await browser.send_json({"type": "error", "error": f"ptyd attach failed: {e}"})
            await browser.close()
        return

    async def browser_to_ptyd() -> None:
        try:
            while True:
                msg = await browser.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    await upstream.send(msg["bytes"])
                elif msg.get("text") is not None:
                    await upstream.send(msg["text"])
        except WebSocketDisconnect:
            pass
        finally:
            with contextlib.suppress(Exception):
                await upstream.close()

    async def ptyd_to_browser() -> None:
        try:
            async for frame in upstream:
                if isinstance(frame, (bytes, bytearray)):
                    await browser.send_bytes(bytes(frame))
                else:
                    await browser.send_text(frame)
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                await browser.close()

    await asyncio.gather(browser_to_ptyd(), ptyd_to_browser())


# ---- static (mounted last so /api and /ws win) ---------------------------

class _StaticFiles(StaticFiles):
    """StaticFiles whose 304 carries the CSP its 200 gets (2026-11-22). The header layer adds no
    CSP to a 304 (it has no Content-Type), and a browser cache merges a 304's headers into the
    stored 200, so the page's 304 carries the page CSP: that also repairs a cached page an older
    build sandboxed. The type is the one FileResponse itself picks for the file (the 304 drops
    its Content-Type, so it is read from a FileResponse built the way StaticFiles builds it)."""

    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        if response.status_code == 304:
            media_type = FileResponse(full_path, stat_result=stat_result).media_type or ""
            response.headers["content-security-policy"] = csp_for(
                media_type.encode("latin-1"), WEBAPP_PAGE_CSP).decode("latin-1")
        return response


app.mount("/", _StaticFiles(directory=str(STATIC_DIR), html=True), name="static")


def main() -> None:
    import uvicorn

    host = os.environ.get("WEB_HOST", "127.0.0.1")
    port = int(os.environ.get("WEB_PORT", "8121"))
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
