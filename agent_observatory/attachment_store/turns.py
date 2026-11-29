"""An image turn: the claim → line → settle lifecycle of one ``/send`` that carries images.

Moved out of ``api/pane_actions.py``. Nothing here does HTTP or ptyd I/O: the route resolves the
pane's support verdict (``adapters.support`` over its /api/terminals row) and passes it in, and
hands back the send result for settlement, so the whole lifecycle is testable without a server.

    turn, refusal = prepare_turn(pane_id, ids, caption, sup)   # claims the images (staged→sending)
    ... the route types turn["line"] ...
    settle_turn(turn, result)                                   # sent if bytes crossed, else back

A refusal is ``{"error", "status", **extra}`` — the route wraps it in its own JSON envelope.
``settle_turn`` is idempotent, and calling it with an empty result releases an unsettled claim.
"""
from __future__ import annotations

import logging

from attachment_store import adapters, store

log = logging.getLogger("agent_observatory")


def _refusal(msg: str, status: int = 409, **extra) -> tuple[None, dict]:
    return None, {"error": msg, "status": status, **extra}


def prepare_turn(pane_id: str, att_ids, caption: str, sup: dict):
    """``(turn, None)`` or ``(None, refusal)``. ``sup`` is the pane's ``adapters.support`` verdict
    (plus ``pane_missing`` when the pane is gone). Blocking — run it off the event loop."""
    caption = caption or ""
    if not isinstance(att_ids, list) or not all(isinstance(i, str) for i in att_ids):
        return _refusal("attachment_ids must be a list of attachment id strings", 400)
    sup = sup or {}
    if not sup.get("enabled"):
        return _refusal(sup.get("reason") or "image paste not supported for this terminal yet",
                        404 if sup.get("pane_missing") else 409, image_unsupported=True,
                        cli=sup.get("cli"))
    try:
        paths = store.claim(pane_id, list(att_ids))
    except store.AttachmentError as exc:
        return _refusal(str(exc), exc.status)
    reason = adapters.check(sup, paths, caption)
    if reason:
        store.release(att_ids)
        return _refusal(reason, 409, image_unsupported=not sup.get("enabled"), cli=sup.get("cli"))
    line = adapters.build_line(sup["cli"], paths, caption)
    log.info("/api/pane/%s/send: image turn for %s (%d image(s), %s)", pane_id, sup["cli"],
             len(paths), sup.get("delivery"))
    return {"ids": list(att_ids), "cli": sup["cli"], "delivery": sup.get("delivery"),
            "line": line, "caption": caption.strip(), "settled": False}, None


def settle_turn(turn: dict, result) -> None:
    """Bytes crossed the PTY → the images belong to that turn (never typed again); nothing was
    written → back to the draft. Adds ``image_turn`` to a dict ``result`` for the client."""
    r = result if isinstance(result, dict) else {}
    if not turn.get("settled"):
        events = [e for e in (r.get("input_events") or []) if isinstance(e, dict)]
        written = bool(r.get("sent") or r.get("delivered") or events)
        if written:
            seq = next((e.get("seq") for e in events if isinstance(e.get("seq"), int)), None)
            store.mark_sent(turn["ids"], input_seq=seq,
                            delivered_unverified=r.get("submitted") is not True)
        else:
            store.release(turn["ids"])
        turn["settled"] = True
    if isinstance(result, dict):
        result["image_turn"] = {"cli": turn["cli"], "delivery": turn["delivery"],
                                "attachment_ids": turn["ids"], "images": len(turn["ids"]),
                                "caption": turn["caption"]}
