"""api.attachments — screenshot paste/drop into agent chat: the upload half (never a PTY write).

  * ``GET    /api/pane/{pane_id}/image_support``         — can this pane take an image turn? (the
                                                          Phase-0 adapter table, with the reason)
  * ``POST   /api/pane/{pane_id}/attachments``           — multipart ``files``: validate + store
  * ``DELETE /api/pane/{pane_id}/attachments/{att_id}``  — drop a STAGED upload from the draft
  * ``GET    /api/attachments/{att_id}/thumbnail?pane_id=`` — the preview, by id, to its owning
                                                          pane only (``nosniff``)
  * ``GET    /api/attachments/summary``                  — what the store holds (Settings readout)
  * ``POST   /api/attachments/clear_sent``               — delete every SENT image now (Settings)

Sending is NOT here: ``POST /api/pane/{id}/send`` takes ``attachment_ids`` and builds the line
server-side (``api/pane_actions.py``, through ``attachment_store.prepare_turn``). Uploading only
ever writes the private store (``attachment_store``, outside every checkout) — it never touches a
terminal. This module imports the unit's FACADE only (``from attachment_store import …``).

READ-ONLY AST, like every module in ``api/``: the store's writes live in ``attachment_store``.
The loopback Host/Origin guard (``runtime/request_guard.py``) covers these routes like any other.
"""
from __future__ import annotations

import asyncio
import email.parser
import email.policy
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

import attachment_store
from observatory import holo_terminal

log = logging.getLogger("agent_observatory")

attachments_router = APIRouter()


def _pane_row(pane_id: str):
    """``(row, error)`` — the pane's /api/terminals row, or why there is none."""
    try:
        rows = holo_terminal.list_panes()
    except Exception as exc:  # noqa: BLE001
        return None, f"could not enumerate panes ({exc})"
    row = next((r for r in rows or [] if str(r.get("pane_id") or "") == str(pane_id)), None)
    if row is None:
        return None, f"pane {pane_id} no longer exists"
    if row.get("alive") is False:
        return None, f"pane {pane_id} process has exited"
    return row, ""


def pane_support(pane_id: str) -> dict:
    """The adapter verdict for ``pane_id`` (blocking; run off the event loop)."""
    row, err = _pane_row(pane_id)
    if row is None:
        return {"enabled": False, "cli": "", "reason": err, "pane_missing": True}
    return attachment_store.support(row)


def _incarnation(pane_id: str) -> str:
    """ptyd's session start for the pane — the store's per-session directory."""
    try:
        from observatory import ptyd_client
        led = ptyd_client.input_log(pane_id, after=2 ** 31 - 1) or {}
        started = led.get("session_started_at")
        if isinstance(started, (int, float)) and not isinstance(started, bool):
            return str(int(started))
    except Exception:  # noqa: BLE001
        pass
    return "0"


def _parse_multipart(content_type: str, body: bytes) -> list:
    """``[(field, filename, bytes)]`` from a multipart/form-data body (stdlib parser — the
    service carries no python-multipart dependency)."""
    if "multipart/form-data" not in (content_type or "").lower() or "boundary=" not in content_type:
        raise ValueError("send the image as multipart/form-data (field “files”)")
    head = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(head + body)
    if not msg.is_multipart():
        raise ValueError("malformed multipart body")
    out = []
    for part in msg.iter_parts():
        field = part.get_param("name", header="content-disposition") or ""
        filename = part.get_filename() or ""
        data = part.get_payload(decode=True) or b""
        out.append((str(field), str(filename), data))
    return out


@attachments_router.get("/api/pane/{pane_id}/image_support")
async def api_image_support(pane_id: str):
    sup = await asyncio.to_thread(pane_support, pane_id)
    sup.setdefault("limits", attachment_store.limits())
    return JSONResponse({"ok": True, "pane_id": pane_id, **sup})


@attachments_router.post("/api/pane/{pane_id}/attachments")
async def api_attachments_upload(pane_id: str, request: Request, surface: str = "",
                                 gesture: str = ""):
    """Store images for this pane's draft (all or nothing). Returns ids + thumbnail URLs; never
    types."""
    from api.upload_body import BodyTooLarge, read_capped
    sup = await asyncio.to_thread(pane_support, pane_id)
    if not sup.get("enabled"):
        return JSONResponse({"ok": False, "image_unsupported": True, "cli": sup.get("cli"),
                             "error": sup.get("reason")},
                            status_code=404 if sup.get("pane_missing") else 409)
    try:
        body = await read_capped(request, attachment_store.limits()["max_request_bytes"],
                                 what="upload")
    except BodyTooLarge as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=413)
    try:
        parts = _parse_multipart(request.headers.get("content-type", ""), body)
    except Exception as exc:  # noqa: BLE001 — any parse failure is the client's
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    files = [(name, data) for field, name, data in parts if field in ("files", "file")]
    if not files:
        return JSONResponse({"ok": False, "error": "no image in the upload (field “files”)"},
                            status_code=400)
    incarnation = await asyncio.to_thread(_incarnation, pane_id)
    try:
        saved = await asyncio.to_thread(attachment_store.save_batch, pane_id, incarnation, files,
                                        surface=surface, gesture=gesture)
    except attachment_store.AttachmentError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=exc.status)
    for att in saved:
        att["thumbnail_url"] = (f"/api/attachments/{att['id']}/thumbnail?pane_id="
                                + _quote(pane_id))
    log.info("attachments: stored %d image(s) for pane %s (%s/%s)", len(saved), pane_id,
             surface or "-", gesture or "-")
    return JSONResponse({"ok": True, "pane_id": pane_id, "cli": sup.get("cli"),
                         "delivery": sup.get("delivery"), "attachments": saved})


def _quote(value: str) -> str:
    from urllib.parse import quote
    return quote(str(value), safe="")


@attachments_router.delete("/api/pane/{pane_id}/attachments/{att_id}")
async def api_attachments_discard(pane_id: str, att_id: str):
    ok = await asyncio.to_thread(attachment_store.discard, att_id, pane_id)
    return JSONResponse({"ok": ok, "discarded": ok}, status_code=200 if ok else 404)


@attachments_router.get("/api/attachments/{att_id}/thumbnail")
async def api_attachment_thumbnail(att_id: str, pane_id: str = ""):
    data = await asyncio.to_thread(attachment_store.thumbnail, att_id, pane_id)
    if data is None:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404,
                            headers={"X-Content-Type-Options": "nosniff"})
    return Response(content=data, media_type="image/png",
                    headers={"X-Content-Type-Options": "nosniff",
                             "Cache-Control": "private, max-age=3600",
                             "Content-Security-Policy": "default-src 'none'"})


@attachments_router.get("/api/attachments/summary")
async def api_attachments_summary():
    """What the store holds — read-only (the Settings 'Screenshots in chat' readout)."""
    data = await asyncio.to_thread(attachment_store.summary)
    return JSONResponse({"ok": True, **data}, headers={"Cache-Control": "no-store"})


@attachments_router.post("/api/attachments/clear_sent")
async def api_attachments_clear_sent():
    """Delete every SENT image now. Staged drafts and in-flight sends are never touched."""
    out = await asyncio.to_thread(attachment_store.clear_sent)
    log.info("attachments: cleared %d sent image(s) (%d bytes freed, %d failed)", out["deleted"],
             out["bytes"], out["failed"])
    return JSONResponse({"ok": True, **out}, headers={"Cache-Control": "no-store"})
