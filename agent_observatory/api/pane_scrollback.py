"""api.pane_scrollback — the reconstructed-scrollback READ endpoint.

Mount with::

    from api.pane_scrollback import pane_scrollback_router
    app.include_router(pane_scrollback_router)

One route: ``GET /api/pane/{addr}/scrollback`` — a human-readable scrollback for a
live pane, reconstructed observatory-side from the raw ptyd ring by
``observatory/scrollback_recon.py`` (see that module's docstring for the why/how and
the cost). For a conventional scroller (claude/codex/kimi/qwen/hermes/antigravity/
opencode/wavefront) this is the emulator's own scrollback — the SAME rows the xterm
tile shows — so the view cannot disagree with the live terminal. For a zero-LF
absolute-positioned feed (grok) it is the stitched visual history: every row the
terminal ever displayed, in display order.

The raw ring is never touched: ptyd still owns it, per-CLI parsers still read it,
and this route is a pure read (``api/`` stays inside the startup read-only
self-check: no subprocess, no file writes — the only I/O is loopback HTTP via
``observatory.ptyd_client``).

Query params:
  * ``fmt=json`` (default) — {ok, mode, rows, ring_bytes, ring_newlines,
    recon_newlines, text}. ``ring_newlines`` is the card's before/after metric:
    0 for a grok ring; ``recon_newlines`` is what the reconstruction made of it.
  * ``fmt=html`` — the same text in a bare <pre> page (the tile's "Scroll" button
    opens this in a tab).

Degrades like every pane read here: a gone/unreadable pane yields ok=false, never
a 500. The reconstruction runs sync-in-threadpool (a plain ``def`` handler) because
a 2 MB ring is ~1-3 s of pyte CPU; it is fingerprint-cached in scrollback_recon, so
repeat views of an unchanged ring are instant.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from observatory import ptyd_client
from observatory import scrollback_recon

log = logging.getLogger("agent_observatory")

pane_scrollback_router = APIRouter()

_HTML_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<title>scrollback {addr}</title>
<style>
 body {{ background:#0b0e14; color:#cdd6f4; font:12px ui-monospace,Menlo,Consolas,monospace; margin:0; }}
 .bar {{ position:sticky; top:0; background:#161b26; padding:6px 10px; border-bottom:1px solid #2a3140;
        white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
 pre {{ margin:0; padding:10px; white-space:pre-wrap; word-break:break-all; }}
</style></head><body>
<div class="bar">{addr} · mode={mode} · ring {ring_bytes} B / {ring_newlines} LF → {n_rows} reconstructed rows</div>
<pre>{text}</pre>
</body></html>"""


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@pane_scrollback_router.get("/api/pane/{addr}/scrollback")
def api_pane_scrollback(addr: str, fmt: str = "json", tail: int = 0):
    sess = ptyd_client.get_session(addr)
    if sess is None:
        return JSONResponse({"ok": False, "error": "no such session", "addr": addr},
                            status_code=404)
    raw = ptyd_client.snapshot_bytes(addr)
    if not raw:
        return JSONResponse({"ok": False, "error": "ring unreadable", "addr": addr})
    res = scrollback_recon.reconstruct_cached(
        raw, sess.get("cols") or 80, sess.get("rows") or 24)
    rows = res.rows
    try:
        t = int(tail)
    except (TypeError, ValueError):
        t = 0
    if t > 0:
        rows = rows[-t:]
    text = "\n".join(rows)
    if fmt == "html":
        page = _HTML_PAGE.format(
            addr=_esc(addr), mode=res.mode, ring_bytes=res.ring_bytes,
            ring_newlines=res.ring_newlines, n_rows=len(rows), text=_esc(text))
        return Response(content=page, media_type="text/html")
    return JSONResponse({
        "ok": True, "addr": addr, "mode": res.mode,
        "rows": len(rows),
        "ring_bytes": res.ring_bytes,
        "ring_newlines": res.ring_newlines,
        "recon_newlines": text.count("\n"),
        "text": text,
    })
