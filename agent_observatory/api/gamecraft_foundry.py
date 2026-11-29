"""Filesystem-and-HTTP-only connector to the separately packaged Gamecraft Foundry (the GCF tab).

Three answers, decided on every click (nothing is cached, so dropping the add-on's folder in or
taking it out needs no restart):

    add-on absent                 -> the page says, politely, "coming soon"
    add-on present, bridge down   -> the page says how to start it
    add-on present, bridge up     -> redirect to the Foundry's own HOME page

Flow diagram, page states and debugging steps: docs/architecture/gamecraft_foundry_tab.md
"""
from __future__ import annotations

import asyncio
import logging
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from runtime import gamecraft_foundry as _discovery
from runtime.gamecraft_foundry import (
    GAMECRAFT_FOUNDRY_HOME,
    GAMECRAFT_FOUNDRY_URL,
    gamecraft_foundry_present,
    gamecraft_foundry_start_command,
)
from runtime.state import _asset_v, templates

log = logging.getLogger("agent_observatory")

gamecraft_foundry_router = APIRouter()


async def _bridge_reachable() -> bool:
    """Is THIS Foundry's bridge answering on its port? (HTTP + one file read -- never add-on code)

    The same identity test as the Space Hub tab: ``/health`` answers exactly ``{"ok": true}`` AND
    the bridge serves this install's display page byte-for-byte.  Whatever else holds the port is
    not the Foundry, and the operator is not sent to it."""
    try:
        async with httpx.AsyncClient(timeout=0.8, follow_redirects=False) as client:
            health = await client.get(GAMECRAFT_FOUNDRY_URL + "/health")
            if health.status_code != 200 or health.json() != {"ok": True}:
                return False
            marker = _discovery.GAMECRAFT_FOUNDRY_MARKER   # read at call time: the seam's one truth
            page = await client.get(GAMECRAFT_FOUNDRY_URL + "/" + quote(marker.name))
        if page.status_code != 200:
            return False
        expected = await asyncio.to_thread(marker.read_bytes)
        return page.content == expected
    except (httpx.HTTPError, OSError, ValueError):   # ValueError: /health was not JSON
        return False


def _render_info(request: Request, *, installed: bool) -> HTMLResponse:
    try:
        return templates.TemplateResponse(
            request,
            "gamecraft_foundry.html",
            {
                "asset_v": _asset_v(),
                "installed": installed,
                "start_command": gamecraft_foundry_start_command(),
            },
        )
    except Exception as exc:  # degrade without losing the message
        log.warning("Gamecraft Foundry page render failed (%s)", exc)
        if installed:
            return HTMLResponse(
                "<h1>Gamecraft Foundry is installed but not running</h1>"
                f"<p>Start it with <code>{gamecraft_foundry_start_command()}</code>, then retry.</p>",
                status_code=200,
            )
        return HTMLResponse(
            "<h1>Gamecraft Foundry</h1><p>Gamecraft Foundry is coming soon.</p>",
            status_code=200,
        )


@gamecraft_foundry_router.get("/gcf", response_class=HTMLResponse)
async def gamecraft_foundry_page(request: Request):
    """Open the Foundry when it runs here, otherwise say what the state is."""
    installed = gamecraft_foundry_present()
    if installed and await _bridge_reachable():
        return RedirectResponse(GAMECRAFT_FOUNDRY_HOME, status_code=302)
    return _render_info(request, installed=installed)
