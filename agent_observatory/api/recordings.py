"""api.recordings — browsing the observatory's own PANE RECORDINGS (feature 1, §7e).

Moved verbatim out of ``app.py`` (A10, architecture refactor), which re-exports
``_screen_parser_for`` and ``_parse_recorded`` so those names stay reachable under their
original ``app.<name>`` spelling. Mount with::

    from api.recordings import recordings_router
    app.include_router(recordings_router)

The one category here is a RECORDING — a captured pane transcript the ``recorder``
sibling package wrote to disk:

  * ``GET /api/recordings``   — every recording's meta, newest first, open/closed flagged
  * ``GET /recordings/{sid}`` — the server-rendered page for ONE recording

Both handlers are additive + READ-ONLY: the ``recorder`` package owns every write, so
nothing here adds a write-AST and this module stays green inside the startup self-check's
scanned set (``api/`` is scanned since A1).

``_screen_parser_for`` + ``_parse_recorded`` travel WITH the recordings page because the
page is what turns a raw capture back into a conversation. They are shared, not private:
``app.py``'s ``/api/session_log`` recording-fallback and live-screen lanes call both, and
``tests/test_talk_picker_all_agents.py`` asserts on ``app._screen_parser_for`` — which is
exactly why they moved as ONE unit instead of being copied (the drift §0's category rule
exists to prevent). Their other caller is now ``api/pane_live.py``, which A11 moved the
session-log lane into (taking ``_no_conversation`` with it).
"""
from __future__ import annotations

import asyncio
import html
import logging
import re

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from observatory import antigravity_transcript as antigravity_transcript_mod
from observatory import claude_transcript as claude_transcript_mod
from observatory import codex_transcript as codex_transcript_mod
from observatory import config
from observatory import grok_transcript as grok_transcript_mod
from observatory import hermes_transcript as hermes_transcript_mod
from observatory import kimi_transcript as kimi_transcript_mod
from observatory import opencode_screen as opencode_screen_mod
from observatory import qwen_transcript as qwen_transcript_mod
from observatory import wavefront_transcript as wavefront_transcript_mod
# The pane recorder is a SIBLING package (like crew/): it owns ALL of its filesystem
# writes, so importing it + calling its functions adds ZERO write-AST to this read-only
# module. The startup self-check never scans recorder/.
from recorder import store as _recorder
from runtime.state import _asset_v, templates

log = logging.getLogger("agent_observatory")

recordings_router = APIRouter()


# ---------------------------------------------------------------------------
# Pane recordings (feature 1 browsing, §7e). Additive + read-only: both handlers
# only READ the observatory's own recording store (the recorder package owns the
# writes), so no write-AST is added here. No route collisions (pass-2 check).
# ---------------------------------------------------------------------------
@recordings_router.get("/api/recordings")
async def api_recordings():
    """All pane recordings' meta, newest first, each flagged open/closed (§7e)."""
    try:
        rows = await asyncio.to_thread(_recorder.list_recordings)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/recordings failed (%s)", exc)
        rows = []
    return JSONResponse({"recordings": rows, "total": len(rows)})


@recordings_router.get("/recordings/{sid}", response_class=HTMLResponse)
async def recording_page(request: Request, sid: str, tools: int = 1, view: str = ""):
    """Server-rendered minimal page for one recording. SINGLE-SOURCE view rule (2026-07-24):
    when the recording maps to a SEND-BOX-DRIVEN chat, the conversation body is the clean durable
    .md (``conversation_markers`` — the same feed /api/session_log serves), marked "conversation
    view (whole chat)"; otherwise today's faithful PTY parse (pty-parsed transcript if parseable,
    else raw), marked "raw replay (pane-driven)". ``?view=raw`` forces the raw replay (the raw
    transcript stays reachable). Template only — NO new JS (§7e/Q5).

    In the conversation view each turn's marker line carries a small "when said" time chip
    (server-rendered from the ``turns`` stamp array — ``body_rows``; the marker-line text itself
    is byte-identical to the plain stream). The raw replay has no stamps → no chips."""
    include_tools = str(tools) != "0"

    def _load():
        rec = _recorder.get_recording(sid)
        if rec is None:
            return None
        meta = rec.get("meta") or {}
        # Wherever a send-box-driven chat maps, the durable .md IS the view — never re-parse PTY
        # user rows for it. Accepted + stated on the page: a recording segment shows the WHOLE
        # chat's conversation (a partial-scope positional merge is the rejected overlay design).
        if view != "raw":
            convo, turns, chat_id = _conversation_for_recording(sid, meta)
            if convo:
                # Per-line rows for the template: every marker line's text stays
                # byte-identical (the provider-pairing pass can only re-ORDER lines, never
                # rewrite one), and each turn's "when said" stamp rides as a small chip ON
                # its marker line (server-rendered from the turns array — no JS, §7e).
                chip_at = {t.get("i"): t for t in turns if isinstance(t, dict)}
                rows = []
                for idx, ln in enumerate(convo):
                    t = chip_at.get(idx)
                    delivery = (t or {}).get("delivery") or {}
                    delivery_note = (
                        "delivery failed: the CLI did not accept this submitted turn"
                        if delivery.get("state") == "failed"
                        else "delivery accepted late: provider transcript confirmed this turn"
                        if delivery.get("state") == "accepted_late" else "")
                    rows.append({"text": ln,
                                 "chip": _chip_time(t.get("ts")) if t else "",
                                 "chip_title": (t.get("ts") or "") if t else "",
                                 "delivery_note": delivery_note})
                return {"meta": meta, "open": rec.get("open"), "body": "\n".join(convo),
                        "body_rows": rows, "parsed": True, "view": "conversation",
                        "chat_id": chat_id}
        raw = rec.get("lines") or []
        parsed = _parse_recorded(raw, meta.get("kind"), include_tools)
        body = "\n".join(parsed) if parsed else "\n".join(raw)
        return {"meta": meta, "open": rec.get("open"),
                "body": body, "body_rows": None, "parsed": bool(parsed), "view": "raw",
                "chat_id": ""}

    try:
        data = await asyncio.to_thread(_load)
    except Exception as exc:  # noqa: BLE001
        log.warning("/recordings/%s failed (%s)", sid, exc)
        data = None
    if data is None:
        return HTMLResponse(
            f"<h1>agent observatory</h1><p>no recording for <code>{html.escape(sid)}</code></p>",
            status_code=404)
    try:
        return templates.TemplateResponse(
            request, "recordings.html",
            {"sid": sid, "meta": data["meta"], "is_open": data["open"],
             "body": data["body"], "body_rows": data["body_rows"], "parsed": data["parsed"],
             "asset_v": _asset_v(),
             "view": data["view"], "chat_id": data["chat_id"]},
        )
    except Exception as exc:  # noqa: BLE001 — never let a template issue 500 a read-only page
        log.warning("recordings page render failed (%s)", exc)
        return HTMLResponse(
            "<h1>agent observatory</h1><p>recordings template unavailable</p>",
            status_code=200)


def _conversation_for_recording(sid: str, meta: dict) -> "tuple[list, list, str]":
    """(``conversation_markers`` lines, per-turn stamps, chat_id) when this recording maps to a
    SEND-BOX-DRIVEN chat, else ``([], [], "")`` — the routing half of the single-source view rule.

    The stamps (``conversation_markers_with_turns``) index into the lines — one stamp per
    marker line, so the template can render each turn's "when said" chip server-side. The
    served stream passes through the SAME identity pairing /api/session_log applies (each
    settled provider reply placed under the ledger prompt the coordinator aligned it to, an
    under-identified stream left in durable append order) — the pairing re-indexes the stamps
    with the lines, so they still align one-to-one after it.

    Two identity candidates, strongest first:
      * the LIVE ptyd session (an open recording's pane) — ``resolve_pane`` recovers the full
        pid+start identity from ptyd;
      * the ``pid``+``started_at`` the recorder meta stamped at record time — a CLOSED pane's
        chat survives in the durable pane registry under exactly that strong identity (verified
        against the live store 2026-07-24). An old recording without the link simply yields
        nothing here and the caller keeps the raw replay — graceful, never an error.

    Read-only: ``lookup_chat_id`` never mints a chat. ``sendbox_seen`` is the durable proof the
    .md holds real send-box user turns (a chat without it — e.g. crew/engine-typed — deliberately
    has none, so its .md must NOT replace the PTY replay that carries the only user context).
    """
    try:
        from chat_history import store as ch
    except Exception:
        return [], [], ""
    candidates = []
    try:
        candidates.append(ch.resolve_pane(sid))       # live pane (open recording)
    except Exception:
        pass
    pid = (meta or {}).get("pid")
    start = (meta or {}).get("started_at")
    if pid not in (None, "") and start not in (None, ""):
        candidates.append({"pane_id": sid, "pid": pid, "process_start_time": start})
    for pane in candidates:
        try:
            chat_id = ch.lookup_chat_id(pane)
            if not chat_id or not ch.sendbox_seen(chat_id):
                continue
            lines, turns = ch.conversation_markers_with_turns(
                chat_id, max_lines=getattr(config, "SESSION_LOG_MAX_LINES", 5000))
            if lines:
                # The same display join /api/session_log applies (pane_live): place each
                # settled provider reply under the ledger prompt the coordinator aligned it
                # to, so this view and the live Conversation can never disagree about turn
                # order. All-or-nothing: any under-identified stream keeps the durable
                # append order untouched. Lazy import — pane_live imports THIS module at
                # module scope (line 77), so a top-level import here would close a cycle.
                try:
                    from api.pane_live import _order_provider_conversation
                    lines, turns = _order_provider_conversation(
                        lines, turns, ch.provider_turn_alignment(chat_id))
                except Exception:
                    pass
                try:
                    from chat_history import delivery_status
                    turns = delivery_status.annotate_turns(
                        turns, delivery_status.rows_for_chat(chat_id))
                except Exception:
                    pass
                return lines, turns, chat_id
        except Exception:
            continue
    return [], [], ""


def _chip_time(ts: str) -> str:
    """The short clock form of a section-heading stamp (``2026-07-24 13:27:50 Europe/Athens``
    → ``13:27:50``) for the recordings-page time chips. The full stamp stays on the chip's
    title (hover). Anything unexpected passes through whole — display-only, never raises."""
    parts = (ts or "").split()
    if len(parts) >= 2 and re.match(r"^\d{4}-\d\d-\d\d$", parts[0]):
        return parts[1]
    return ts or ""


def _screen_parser_for(agent_kind, command_kind):
    """Phase E: map a pane's kind to its (screen chat parser fn, source tag).

    Screen-only — every runtime is parsed from the rendered terminal, never from durable storage.
    Returns ``(None, "none")`` for a non-agent pane (a shell). hermes routes through the shared
    pty_transcript parser but keeps its own "hermes" source tag.
    """
    k = (agent_kind or "").lower()
    c = (command_kind or "").lower()

    def m(*names):
        return k in names or c in names

    if m("antigravity") or c == "agy":
        return antigravity_transcript_mod.parse, "antigravity"
    if m("qwen"):
        return qwen_transcript_mod.parse, "qwen"
    if m("grok"):
        return grok_transcript_mod.parse, "grok"
    if m("kimi"):
        return kimi_transcript_mod.parse, "kimi"
    if m("claude"):
        return claude_transcript_mod.parse, "claude"
    if m("codex"):
        return codex_transcript_mod.parse, "codex"
    if m("opencode"):
        return opencode_screen_mod.parse, "opencode"
    if m("wavefront") or c == "local":
        return wavefront_transcript_mod.parse, "wavefront"
    if m("hermes"):
        return hermes_transcript_mod.parse, "hermes"
    return None, "none"


def _parse_recorded(raw, kind, include_tools):
    """Parse recorder raw lines with the kind's DEDICATED screen parser (every AI has one). An unknown
    kind — e.g. a recorded SHELL pane — has no conversation grammar, so return [] and let the caller
    render the raw terminal (the right thing for a shell)."""
    fn = None
    if kind:
        fn, _ = _screen_parser_for(kind, kind)
    if fn is None:
        return []
    try:
        return fn(raw, include_tools=include_tools)
    except Exception:
        return []
