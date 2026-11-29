"""api.ws — the two WebSockets: the board delta feed and the live terminal relay.

Moved verbatim out of ``app.py`` (A8, architecture refactor). Mount with::

    from api.ws import ws_router
    app.include_router(ws_router)

The one category here is a long-lived SOCKET, the only push surface the observatory
has — everything else in ``api/`` answers one request and is done:

  * ``/ws``       — the single delta-broadcast socket. Handshake, first-paint
                    snapshot, then the poller pushes upsert/remove deltas to every
                    client held in ``_board.clients``. The client never sends; the
                    read loop exists only to notice the disconnect.
  * ``/ws/{sid}`` — the live terminal relay behind the xterm.js grid: this browser
                    socket bridged both ways to ptyd's ``/attach/{sid}``.

Read-only in the observatory's sense: no file is opened here and no subprocess is
run. ``/ws/{sid}`` does carry keystrokes, but only through ptyd (loopback HTTP/WS,
the audited write path) and only after the gate-on-connect existence check —
destructive ops still go through /api/pane/{id}/close|stop.

LOAD-BEARING, do not "simplify" (each encodes an incident):
  * the ``FIRST_COMPLETED`` wait + the always-close ``finally`` — an
    ``asyncio.gather()`` here parked the sibling leg forever and leaked one ptyd
    subscription per vanished browser (reload / tab-switch / laptop sleep);
  * the 15s bounded sends — a half-open browser otherwise pinned the relay until
    the OS TCP timeout;
  * the 128KB first-frame replay cap, applied BOTH as ``?replay=`` and as a tail
    trim, so it works against an old ptyd that ignores the query param;
  * the scrollback-inject task for zero-LF absolute-positioned feeds (grok): the
    replay goes out FIRST (first paint never waits on the reconstruction), the
    stitched history is then written to the buffer bottom with LF scrolls under
    ``send_lock``, and a resize nudge forces the app's repaint. Conventional
    scrollers: no task, byte stream bit-identical to before;
  * the resize back to the spawn geometry on detach — xterm's FitAddon shrinks the
    real PTY to the tile and the shrink outlives the viewer, starving the history
    sweep of any reply that scrolled off a 17-row PTY.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from observatory import config
from observatory import holo_terminal
from observatory import scrollback_recon
from runtime.state import _board, _iso_now

log = logging.getLogger("agent_observatory")

ws_router = APIRouter()


@ws_router.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    """Single delta-broadcast socket.

    On connect: send ``{"Ready": true}`` then a full snapshot
    ``{"type": "snapshot", "units": [...]}``. Thereafter the client receives
    ``{"type": "upsert"|"remove", "id", "payload"}`` deltas pushed by the poller.
    The client never needs to send anything; we read to detect disconnect.
    """
    await ws.accept()
    _board.clients.add(ws)
    try:
        # Handshake first, then first-paint snapshot.
        await ws.send_json({"Ready": True})
        try:
            payload = _board.snapshot_payload()
        except Exception:
            payload = {"units": [], "generated_at": _iso_now()}
        await ws.send_json({"type": "snapshot", "units": payload.get("units", [])})

        # Keep the connection open; the poller pushes deltas via broadcast().
        # We await receive only to learn when the client goes away.
        while True:
            try:
                await ws.receive_text()
            except WebSocketDisconnect:
                break
            except Exception:
                break
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        log.warning("ws error (%s)", exc)
    finally:
        _board.clients.discard(ws)


@ws_router.websocket("/ws/{sid}")
async def ws_terminal_relay(ws: WebSocket, sid: str):
    """Live terminal relay for the NEW xterm.js grid: bridge this browser socket to
    ptyd's WS ``/attach/{sid}`` (the real PTY stream), both directions.

    Gate-on-connect: refuse unless the session currently exists in ptyd (the same
    existence identity gate the write endpoints use). Destructive ops (Kill/STOP) still
    go through the audited /api/pane/{id}/close|stop endpoints — this socket only carries
    keystrokes/resize and the live output. ptyd is loopback-only; this is the read+type
    surface for a single session, full ANSI fidelity.
    """
    import websockets

    await ws.accept()
    # gate: session must exist right now
    if await asyncio.to_thread(holo_terminal.ptyd_client.get_session, sid) is None:   # blocking ptyd HTTP
        with contextlib.suppress(Exception):
            await ws.send_json({"type": "error", "error": "no such session"})
            await ws.close()
        return

    # ?replay=131072: cap ptyd's on-connect ring replay to the last 128KB instead of the
    # full 2MB ring. The grid re-attaches every visible pane on each page swap; an unbounded
    # replay × a dozen panes is ~24MB of ANSI rendered in one burst (the swap-lag). 128KB
    # repaints a full alt-screen TUI with margin; the deep scrollback is wasted on it.
    upstream_url = f"{config.PTYD_WS_BASE}/attach/{sid}?replay=131072"
    try:
        upstream = await websockets.connect(upstream_url, max_size=None)
    except Exception as exc:
        with contextlib.suppress(Exception):
            await ws.send_json({"type": "error", "error": f"ptyd attach failed: {exc}"})
            await ws.close()
        return

    from observatory import actions, input_hold, line_mirror

    async def _forward(payload, typed: bytes):
        # A guarded Station message may be checked and placed in this pane right now; a keystroke
        # forwarded inside that window would be joined to it in the line editor. Hold it
        # (bounded, in order), mirror it BEFORE it is forwarded — so the route's draft precheck
        # never misses a key that reached the pane — and count it in flight until it is sent.
        await asyncio.to_thread(input_hold.begin_key, sid)
        try:
            if typed:
                line_mirror.feed(sid, typed, line_mirror.DIRECT)
                # a person's keystroke: whatever the machine typed into this pane is no longer
                # its own pending text (the pop-up guard's ownership — audit rework #7)
                actions.forget_machine_typing(sid)
            await upstream.send(payload)
        finally:
            input_hold.end_key(sid)

    async def browser_to_ptyd():
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes") is not None:
                await _forward(msg["bytes"], msg["bytes"])
            elif msg.get("text") is not None:
                # Track the tile's live geometry for the scrollback injection's
                # scroll math (it lands after the fit-down, so the buffer is the
                # TILE's size then, not the spawn size). Forward unchanged.
                resize = False
                typed = msg["text"]
                try:
                    m = json.loads(msg["text"])
                    typed = str(m.get("d", "")) if m.get("t") == "i" else ""
                    if m.get("t") == "r":
                        resize = True
                        tile_geom["cols"] = int(m.get("cols") or 0) or tile_geom["cols"]
                        tile_geom["rows"] = int(m.get("rows") or 0) or tile_geom["rows"]
                except Exception:
                    pass
                if resize:
                    await upstream.send(msg["text"])
                else:
                    await _forward(msg["text"], typed.encode() if typed else b"")

    # Replay-cap (works WITHOUT a ptyd restart): ptyd sends the whole ring as the FIRST
    # frame on attach (one send_bytes -> one ws message). Old ptyd ignores the ?replay=
    # query param above, so we also trim that first frame to its tail here. ~24MB of ANSI
    # (full 2MB ring × a dozen re-attached panes per page swap) is the swap-lag; 128KB
    # repaints a full alt-screen TUI with margin. Live chunks after the first are tiny and
    # pass through untouched.
    REPLAY_CAP = 131072
    first_frame = True
    send_lock = asyncio.Lock()
    tile_geom = {"cols": config.PANE_SPAWN_COLS, "rows": config.PANE_SPAWN_ROWS}

    async def _scrollback_inject_later(replay_frame: bytes):
        """Reconstructed-scrollback injection for zero-LF absolute-positioned feeds.

        Runs AFTER the first paint, never before it (auditor finding 2): the replay
        goes to the browser immediately like today, the (up to several seconds, once
        per ring state, fingerprint-cached) reconstruction happens in the background,
        and the stitched visual history is then written at the buffer bottom with
        LF scrolls — xterm moves it into its scrollback — followed by a one-row
        resize nudge upstream so the app repaints the live screen (an idle pane
        would otherwise sit scrolled). If reconstruction fails or the pane is a
        conventional scroller, nothing is sent and the attach is byte-identical to
        before (the card's hard gate).
        """
        if not config.SCROLLBACK_INJECT:
            return
        if not scrollback_recon.looks_absolute_positioned(replay_frame):
            return
        try:
            sess = await asyncio.to_thread(holo_terminal.ptyd_client.get_session, sid)
            if sess is None:
                return
            raw = await asyncio.to_thread(holo_terminal.ptyd_client.snapshot_bytes, sid)
            if not raw:
                return
            block = await asyncio.to_thread(
                scrollback_recon.injectable,
                raw, sess.get("cols") or 80, sess.get("rows") or 24,
                tile_geom["rows"])
            if not block:
                return
            async with send_lock:
                await asyncio.wait_for(ws.send_bytes(block), timeout=15)
            # repaint nudge: one row off and back, two SIGWINCHs — the same trick
            # pty_grid.js nudgeRepaint plays from the browser side.
            c, r = tile_geom["cols"], tile_geom["rows"]
            with contextlib.suppress(Exception):
                await upstream.send(json.dumps({"t": "r", "cols": c, "rows": max(1, r - 1)}))
                await asyncio.sleep(0.15)
                await upstream.send(json.dumps({"t": "r", "cols": c, "rows": r}))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("scrollback inject for %s failed (%s); attach stays plain", sid, exc)

    async def ptyd_to_browser():
        nonlocal first_frame
        async for frame in upstream:
            # Bounded send: a half-open browser (slept laptop, network blip) blocks
            # the write until the OS TCP timeout — seconds-to-minutes — and the ptyd
            # subscription leaks for that whole window. Cap it so a dead consumer
            # tears the relay down fast instead of pinning a subscriber.
            if isinstance(frame, (bytes, bytearray)):
                b = bytes(frame)
                if first_frame:
                    first_frame = False
                    if len(b) > REPLAY_CAP:
                        b = b[-REPLAY_CAP:]   # tail; a torn leading escape is overwritten on the TUI's next repaint
                    if scrollback_recon.looks_absolute_positioned(b):
                        asyncio.ensure_future(_scrollback_inject_later(b))
                async with send_lock:
                    await asyncio.wait_for(ws.send_bytes(b), timeout=15)
            else:
                first_frame = False
                async with send_lock:
                    await asyncio.wait_for(ws.send_text(frame), timeout=15)

    # FIRST_COMPLETED: the instant either leg ends (clean close, error, or the send
    # timeout above on a dead browser) we cancel the sibling and ALWAYS close both
    # upstream and the browser socket — so ptyd releases the subscriber every time.
    # The old asyncio.gather() left the sibling parked forever on an idle pane, which
    # leaked one ptyd subscription per vanished browser (reload / tab-switch / sleep).
    t1 = asyncio.ensure_future(browser_to_ptyd())
    t2 = asyncio.ensure_future(ptyd_to_browser())
    try:
        await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (t1, t2):
            if not t.done():
                t.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(t1, t2, return_exceptions=True)
        # Restore the PTY to the full CAPTURE geometry on detach. While a browser views this pane on
        # the Terminal Page, xterm's FitAddon shrinks the PTY to the (small) tile — and that shrink
        # PERSISTS after the viewer leaves, starving the history sweep, which captures the rendered
        # screen and can't see a reply that scrolled off a 17-row PTY. Resizing back to the spawn
        # geometry the instant the viewer detaches keeps the sweep full-height for every agent (the
        # Conversation view never attaches an xterm, so it never shrinks the PTY in the first place).
        with contextlib.suppress(Exception):
            await upstream.send(json.dumps({"t": "r",
                                            "cols": config.PANE_SPAWN_COLS,
                                            "rows": config.PANE_SPAWN_ROWS}))
            await asyncio.sleep(0.05)   # let ptyd apply the SIGWINCH before we drop the socket
        with contextlib.suppress(Exception):
            await upstream.close()
        with contextlib.suppress(Exception):
            await ws.close()
