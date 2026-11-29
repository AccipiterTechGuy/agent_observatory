"""Filesystem-and-HTTP-only connector to the separately packaged Space Hub.

Flow diagrams, page states and debugging steps: docs/architecture/space_hub_tab.md
"""
from __future__ import annotations

import asyncio
import logging
import subprocess
import time

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from runtime.space_hub import (
    SPACE_HUB_MARKER,
    SPACE_HUB_URL,
    space_hub_present,
    space_hub_start_command,
    space_hub_start_spawn,
)
from runtime.state import _asset_v, templates

log = logging.getLogger("agent_observatory")

space_hub_router = APIRouter()

_START_POLL_DEADLINE = 8.0
_START_POLL_INTERVAL = 0.25


async def _bridge_reachable() -> bool:
    """Is THIS Space Hub's bridge answering on its port? (HTTP + one file read — never add-on code)

    Any 2xx/3xx used to count, so whatever else held 127.0.0.1:8787 got the operator redirected
    to it and suppressed the Start button (HUB-05). This applies the same identity test as the
    add-on's own ``hubctl serve status``: ``/health`` answers exactly ``{"ok": true}`` AND ``/``
    serves this install's HUD page byte-for-byte."""
    try:
        async with httpx.AsyncClient(timeout=0.8, follow_redirects=False) as client:
            health = await client.get(SPACE_HUB_URL + "/health")
            if health.status_code != 200 or health.json() != {"ok": True}:
                return False
            page = await client.get(SPACE_HUB_URL + "/")
        if page.status_code != 200:
            return False
        expected = await asyncio.to_thread(SPACE_HUB_MARKER.read_bytes)
        return page.content == expected
    except (httpx.HTTPError, OSError, ValueError):   # ValueError: /health was not JSON
        return False


async def _render_info(
    request: Request, *, installed: bool, start_error: str | None = None
) -> HTMLResponse:
    try:
        return templates.TemplateResponse(
            request,
            "space_hub.html",
            {
                "asset_v": _asset_v(),
                "installed": installed,
                "start_error": start_error,
                "start_command": space_hub_start_command(),
                "start_wait_s": f"{_START_POLL_DEADLINE:g}",
            },
        )
    except Exception as exc:  # degrade without losing the actionable command
        log.warning("Space Hub connector page render failed (%s)", exc)
        if installed:
            return HTMLResponse(
                "<h1>Space Hub is installed but its bridge is not running</h1>"
                f"<p>Start it with <code>{space_hub_start_command()}</code>, then retry.</p>",
                status_code=200,
            )
        return HTMLResponse(
            "<h1>Space Hub</h1><p>The optional Space Hub package is not installed.</p>",
            status_code=200,
        )


@space_hub_router.get("/space-hub", response_class=HTMLResponse)
async def space_hub_page(request: Request):
    """Open the live HUD when possible, otherwise explain the exact next step."""
    installed = space_hub_present()
    if installed and await _bridge_reachable():
        return RedirectResponse(SPACE_HUB_URL, status_code=302)
    return await _render_info(request, installed=installed)


async def _wait_for_bridge() -> bool:
    """Give a freshly spawned bridge a short window to start answering."""
    deadline = time.monotonic() + _START_POLL_DEADLINE
    while time.monotonic() < deadline:
        await asyncio.sleep(_START_POLL_INTERVAL)
        if await _bridge_reachable():
            return True
    return False


@space_hub_router.post("/space-hub/start", response_class=HTMLResponse)
async def space_hub_start(request: Request):
    """Start the bridge by spawning the add-on's own CLI as a subprocess.

    The legal seam is a process boundary: public code may exec ``hubctl`` but
    never imports or loads add-on code into this process.
    """
    if not space_hub_present():
        return HTMLResponse("Space Hub is not installed.", status_code=404)
    if await _bridge_reachable():
        return RedirectResponse("/space-hub", status_code=302)
    argv, cwd = space_hub_start_spawn()
    try:
        subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        log.warning("Space Hub bridge spawn failed (%s)", exc)
        return await _render_info(
            request, installed=True, start_error=f"Automatic start failed: {exc}"
        )
    if not await _wait_for_bridge():
        log.warning("Space Hub bridge did not answer within %gs", _START_POLL_DEADLINE)
        return await _render_info(
            request,
            installed=True,
            start_error=f"The bridge did not answer within {_START_POLL_DEADLINE:g} seconds.",
        )
    return RedirectResponse("/space-hub", status_code=302)
