"""api.pages — every server-rendered HTML page of the observatory.

Moved verbatim out of ``app.py`` (A8, architecture refactor), which re-exports
``_PLAN_TOMBSTONE`` so that name stays reachable under its original ``app.<name>``
spelling. Mount with::

    from api.pages import pages_router
    app.include_router(pages_router)

The one category here is a PAGE: a Jinja2 template rendered for a browser
navigation, carrying nothing but config knobs and the ``asset_v`` cache-bust token.
No JSON API, no state mutation, no ptyd call — each page's data arrives later over
``/api/*`` and ``/ws`` once the document is loaded.

  /            /live_text  /live_pty   — the Live board (text mirror + xterm grid)
  /gallery     /gallery_legacy         — the CLI Gallery (legacy alias renders the same)
  /gcg-gallery                         — the HoloChat avatar catalog (API: api/gcg_gallery.py)
  /talk                                — HologramChat desktop activation / setup / status
  /closed      /settings               — the archive board and the operator settings
  /plan  /plan/{slug}                  — the 410 tombstone (see below)

DEGRADE, NEVER CRASH: every render is wrapped so a missing or broken template
answers a plain 200 placeholder instead of a 500 — the page frames are not worth
taking the board down for. That behaviour is unchanged here, exception text included.
One deliberate exception: ``/talk`` answers an honest 500 naming the desktop problem,
because its old fallback (the browser conversation product) was retired 2026-10-30.

DO NOT TOUCH (§6 of docs/archive/PLAN_ARCH_REFACTOR.md): the ``/plan`` + ``/plan/{slug}``
410s are deliberate TOMBSTONES, test-guarded by
``tests/test_baker_legacy_gone.py:22-31`` (which asserts the route exists AND that
its endpoint is still named ``plan_tombstone``). A 410 is not a dead route — move
it, never delete it.
"""
from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

import attachment_store
from observatory import config
from runtime.state import _asset_v, _board, templates

log = logging.getLogger("agent_observatory")

pages_router = APIRouter()


@pages_router.get("/", response_class=HTMLResponse)
async def live_page(request: Request):
    """LIVE page: every active ptyd session (list + transcript view + write box)."""
    try:
        return templates.TemplateResponse(
            request,
            "live.html",
            {
                "poll_s": config.HOLO_TERMINAL_POLL_S,
                "live_pane_lines": config.LIVE_PANE_LINES,
                "live_pane_scrollback": config.LIVE_PANE_SCROLLBACK,
                "asset_v": _asset_v(),
            },
        )
    except Exception as exc:
        log.warning("live page render failed (%s)", exc)
        return HTMLResponse(
            "<h1>agent observatory</h1><p>live template unavailable</p>",
            status_code=200,
        )


@pages_router.get("/live_text", response_class=HTMLResponse)
async def live_text_page(request: Request):
    """The classic text-mirror Live page (same as /), kept as an explicit fallback
    alongside the new xterm grid at /live_pty."""
    return await live_page(request)


@pages_router.get("/live_pty", response_class=HTMLResponse)
async def live_pty_page(request: Request):
    """Terminal Page: a grid of REAL xterm.js terminals, one per ptyd session, each attached
    to the live PTY stream over WS /ws/{id} — full ANSI/alt-screen fidelity."""
    try:
        return templates.TemplateResponse(
            request,
            "live_pty.html",
            {"poll_s": config.HOLO_TERMINAL_POLL_S, "asset_v": _asset_v()},
        )
    except Exception as exc:
        log.warning("live_pty page render failed (%s)", exc)
        return HTMLResponse(
            "<h1>agent observatory</h1><p>live_pty template unavailable</p>",
            status_code=200,
        )


@pages_router.get("/gallery", response_class=HTMLResponse)
async def gallery_page(request: Request):
    """CLI Gallery: terminal-agent media sets and bot-target assignments.

    GCG/HologramChat avatar heads live on /gcg-gallery so the two catalogs stay
    visually and operationally separate.
    """
    try:
        return templates.TemplateResponse(
            request,
            "gallery.html",
            {
                "asset_v": _asset_v(),
            },
        )
    except Exception as exc:
        log.warning("gallery page render failed (%s)", exc)
        return HTMLResponse(
            "<h1>agent observatory</h1><p>gallery template unavailable</p>",
            status_code=200,
        )


@pages_router.get("/gcg-gallery", response_class=HTMLResponse)
async def gcg_gallery_page(request: Request):
    """GCG Gallery: HologramChat avatar heads, meshes, and preview images."""
    try:
        return templates.TemplateResponse(
            request,
            "gcg_gallery.html",
            {
                "asset_v": _asset_v(),
                # the voice catalog lives on the speech sidecar; a relocated sidecar
                # (suite.local.toml / STT_PORT) used to leave the page dialling :8178
                "sidecar_port": _sidecar_port(),
            },
        )
    except Exception as exc:
        log.warning("GCG gallery page render failed (%s)", exc)
        return HTMLResponse(
            "<h1>agent observatory</h1><p>GCG gallery template unavailable</p>",
            status_code=200,
        )


@pages_router.get("/gallery_legacy", response_class=HTMLResponse)
async def gallery_legacy_page(request: Request):
    """Legacy alias retained for old browser tabs.

    Historical description: a static showcase of every holographic-bot mode (working, waiting,
    idle, long-idle, finished, exited) playing its clip. Unlike the Live page it is
    NOT connected to agents — it reads no live session data, it just displays the modes."""
    try:
        return templates.TemplateResponse(
            request,
            "gallery.html",
            {
                "asset_v": _asset_v(),
            },
        )
    except Exception as exc:
        log.warning("gallery page render failed (%s)", exc)
        return HTMLResponse(
            "<h1>agent observatory</h1><p>gallery template unavailable</p>",
            status_code=200,
        )


#: The browser HologramChat (the old in-page conversation product, ``talk.html`` +
#: ``startTalk``) was RETIRED on 2026-10-30 (train 2026-10-30_0001). Old bookmarks
#: and saved settings that used to select it — ``/talk?mode=web``, a stored
#: ``holo.talk_mode: web``, ``HOLO_TALK_MODE=web`` — all land on the desktop page
#: below; the query only adds this notice. Never a redirect (no loop is possible).
TALK_BROWSER_RETIRED_NOTICE = (
    "The browser HologramChat was retired on 2026-10-30; HologramChat runs as the "
    "desktop app \u2014 use the Station below.")


@pages_router.get("/talk", response_class=HTMLResponse)
async def talk_page(request: Request, mode: str = ""):
    """HologramChat's web door: the desktop app's ACTIVATION / SETUP / STATUS page.

    HologramChat is the native desktop app (``heads/``: floating heads + Station).
    This page starts or focuses it, sets it up, and shows its live status; the
    conversation, microphone and playback belong to the desktop app alone. Any
    ``mode`` (the retired ``?mode=web`` included) renders this same page, with a
    retirement notice when one was asked for. ``HOLO_TALK_MODE`` is not read.

    If the desktop status cannot be gathered the page says so honestly (HTTP 500,
    the error and the launch command) — it never opens a browser conversation.
    """
    asked = (mode or "").strip().lower()
    notice = TALK_BROWSER_RETIRED_NOTICE if asked and asked != "desktop" else ""
    try:
        from api.head_station import status as _station_status
        station = _station_status()
    except Exception as exc:  # noqa: BLE001 — reported, never swapped for another product
        log.warning("HologramChat desktop status failed (%s)", exc)
        return _talk_status_error(f"desktop status unavailable: {exc}", notice)
    try:
        return templates.TemplateResponse(
            request,
            "talk_station.html",
            {"station": station, "retired_notice": notice, "asset_v": _asset_v()},
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("HologramChat desktop page render failed (%s)", exc)
        return _talk_status_error(f"desktop setup page unavailable: {exc}", notice,
                                  launch=station.get("launch_command") or "")


def _sidecar_port() -> int:
    """The voice sidecar's port as the suite launcher exported it (STT_PORT), else 8178."""
    try:
        port = int(os.environ.get("STT_PORT") or 8178)
    except ValueError:
        return 8178
    return port if 0 < port < 65536 else 8178


def _talk_status_error(problem: str, notice: str, launch: str = "") -> HTMLResponse:
    """The honest failure page for /talk: what broke and how to start the app by hand."""
    import html as _html
    if not launch:
        try:
            from heads import autostart as _autostart
            launch = f"{_autostart.LAUNCHER} --station"
        except Exception:  # noqa: BLE001
            launch = "agent_observatory/bin/heads --station"
    body = ("<h1>HologramChat</h1>"
            + (f"<p>{_html.escape(notice)}</p>" if notice else "")
            + f"<p><strong>{_html.escape(problem)}</strong></p>"
            + "<p>HologramChat is the desktop app. Start it with "
            + f"<code>{_html.escape(launch)}</code> (or from the applications menu).</p>")
    return HTMLResponse(body, status_code=500)


#: The plan desk moved to the Crew Train (M3). /plan/<slug> (and a bare /plan bookmark)
#: answer a cheap, honest 410 tombstone instead of resurrecting the removed review page.
_PLAN_TOMBSTONE = "the plan desk moved to the Crew Train — /train"


@pages_router.get("/plan")
@pages_router.get("/plan/{slug}")
async def plan_tombstone(slug: str = ""):
    """410 tombstone for the retired /plan review desk (M3, the EXCISION).

    The YAML→stamp→/plan flow is gone; the baker puts ideas on /train now. A bookmarked
    /plan or /plan/<slug> gets a plain 410 pointing at the Crew Train — no template
    resurrection."""
    return PlainTextResponse(_PLAN_TOMBSTONE, status_code=410)


@pages_router.get("/closed", response_class=HTMLResponse)
async def closed_page(request: Request):
    """CLOSED page: the archive board (units with no live terminal)."""
    try:
        return templates.TemplateResponse(
            request,
            "closed.html",
            {
                "poll_s": config.HOLO_TERMINAL_POLL_S,
                "generated_at": _board.generated_at,
                "asset_v": _asset_v(),
            },
        )
    except Exception as exc:
        log.warning("closed page render failed (%s)", exc)
        return HTMLResponse(
            "<h1>agent observatory</h1><p>closed template unavailable</p>",
            status_code=200,
        )


@pages_router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    """Operator settings page."""
    try:
        return templates.TemplateResponse(
            request, "settings.html",
            {"asset_v": _asset_v(),
             # the one per-message ceiling, worded in the Screenshots-in-chat note
             "shots_max_per_turn": attachment_store.limits()["max_per_turn"]},
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("settings page render failed (%s)", exc)
        return HTMLResponse("<h1>agent observatory</h1><p>settings template unavailable</p>",
                            status_code=200)
