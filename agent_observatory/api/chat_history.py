"""api.chat_history — the History panel: browse, rename, delete and INJECT a past chat.

Moved verbatim out of ``app.py`` (A10, architecture refactor), which re-exports
``_live_pane_ids``, ``_PASTE_START``/``_PASTE_END``, ``_LabUnavailable``, ``_lab_compact``
and ``_compaction_text`` so those names stay reachable under their original ``app.<name>``
spelling. Mount with::

    from api.chat_history import chat_history_router
    app.include_router(chat_history_router)

The one category here is a CHAT — a durable conversation file the ``chat_history``
SIBLING package wrote from the screen sweep:

  * ``GET    /api/chat_history``                   — newest-first metadata (cap 20)
  * ``GET    /api/chat_history/consumer_state``    — ledger-consumer operator surface
                                                    (cursor / gaps / quarantine / overflow /
                                                    error streaks per live agent pane)
  * ``GET    /api/chat_history/{chat_id}``         — one chat, full markdown + turns
  * ``POST   /api/chat_history/{chat_id}/inject``  — paste it into a LIVE pane
  * ``DELETE /api/chat_history/{chat_id}``         — delete it + its tool/code siblings
                                                    (refused while the pane is live; retryable)
  * ``PATCH  /api/chat_history/{chat_id}``         — set/clear the operator display name

This module is INSIDE the startup self-check's scanned set (``api/`` is scanned since A1)
and stays green: every write — the unlink, the frontmatter rewrite, the ``_compacted.md``
sidecar — is delegated to ``chat_history.store``, a sibling package that is never scanned.
What is left here is reads plus the ptyd live-pane gate.

PROTOCOL, do not touch: ``_PASTE_START``/``_PASTE_END`` are the terminal's bracketed-paste
markers. They are wire bytes an agent TUI parses, not formatting — they moved VERBATIM and
must stay byte-identical or a multi-line inject submits itself line by line instead of
landing in the input box for review.

Note for tests: ``app._lab_compact`` is a RE-EXPORT, not the binding the inject handler
reads. A test that stubs the LAB compactor must patch ``api.chat_history._lab_compact``.
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

from observatory import config
from observatory import holo_terminal
from runtime.state import _iso_now

log = logging.getLogger("agent_observatory")

chat_history_router = APIRouter()


def _live_pane_ids() -> set:
    """The set of pane_ids that are currently LIVE in ptyd (best-effort; empty on error).

    Used to flag chat-history rows whose pane is still open (so the panel can disable delete
    while a pane is live — you close the pane first). Read-only."""
    try:
        return {str(p.get("pane_id")) for p in holo_terminal.list_panes_rich() if p.get("pane_id")}
    except Exception:
        return set()


@chat_history_router.get("/api/chat_history")
async def api_chat_history(limit: int = 5):
    """READ-ONLY: newest-first metadata for the most recent chat-history files (cap 20).

    Backs the left-column History panel. Each row carries ``live`` — True when the chat's pane is
    still open in ptyd — so the UI can disable delete on a live pane. The filesystem read lives in
    the chat_history sibling package; app.py only reads."""
    def _build() -> dict:
        try:
            from chat_history import store as chat_history
            rows = chat_history.list_chats(limit=limit, cap=20)
        except Exception as exc:
            log.warning("/api/chat_history failed (%s)", exc)
            return {"chats": [], "generated_at": _iso_now()}
        live = _live_pane_ids()
        for r in rows:
            r["live"] = bool(r.get("pane_id")) and str(r.get("pane_id")) in live
        return {"chats": rows, "generated_at": _iso_now()}

    return JSONResponse(await asyncio.to_thread(_build))


@chat_history_router.get("/api/chat_history/consumer_state")
async def api_chat_history_consumer_state():
    """READ-ONLY: ledger-consumer operator surface for live agent panes.

    Reports per-pane durable cursor, ledger head, gap/quarantine depths, overflow
    queue depth, and the in-process error streak/text. Aggregates sit beside the rows.
    Never drives a consumer tick and never writes. Degrades with a stated ``condition``
    when ptyd is unreachable (or chat history is disabled) rather than a silent empty
    list. Registered before ``/{chat_id}`` so the literal path is not captured as an id.
    """
    def _build() -> dict:
        try:
            from chat_history import ledger_consumer
            return ledger_consumer.report_consumer_state()
        except Exception as exc:  # noqa: BLE001
            log.warning("/api/chat_history/consumer_state failed (%s)", exc)
            return {"ok": False, "condition": "report_failed", "error": str(exc),
                    "generated_at": _iso_now(), "panes": [],
                    "totals": {"panes": 0, "flagged": 0, "behind": 0,
                               "overflow_depth": 0, "quarantine_depth": 0,
                               "gap_count": 0, "gap_lost": 0, "error_streaks": 0}}

    return JSONResponse(await asyncio.to_thread(_build))


@chat_history_router.get("/api/chat_history/vendor_state")
async def api_chat_history_vendor_state():
    """READ-ONLY: can each live agent pane be bound to its CLI's own session file, and what is in it?

    The vendor JSONL is the operator's 2026-08-07 primary source for claude, kimi, qwen and grok,
    and this is where that path becomes visible rather than theoretical: per-CLI file coverage
    (does the declared glob still match anything?) beside per-pane binding status. A pattern that
    silently stops matching is the most likely failure of the whole mechanism and the one thing
    only this surface can show.

    Never ticks, never writes, never reads a chat file. Degrades with a stated ``condition``
    exactly like ``consumer_state`` rather than returning a silent empty list. Registered before
    ``/{chat_id}`` so the literal path is not captured as an id.
    """
    def _build() -> dict:
        try:
            from chat_history import vendor_ingest
            return vendor_ingest.report_vendor_state(_live_panes_for_vendor_state())
        except Exception as exc:  # noqa: BLE001
            log.warning("/api/chat_history/vendor_state failed (%s)", exc)
            return {"ok": False, "condition": "report_failed", "error": str(exc),
                    "generated_at": _iso_now(), "formats": [], "panes": [],
                    "totals": {"panes": 0, "bound": 0, "ambiguous": 0, "unbindable": 0}}

    return JSONResponse(await asyncio.to_thread(_build))


def _live_panes_for_vendor_state():
    """Live agent panes, or ``[]`` when ptyd cannot be reached.

    ``list_panes_rich`` AND NOT ``list_sessions_checked``, because that is the row shape every
    other consumer of a pane list on this box already takes — the ledger consumer's sweep is fed
    from here. A raw ptyd session row keys its identity on ``id``; an enriched pane row keys it on
    ``pane_id``/``addr``, which is what ``report_vendor_state`` reads. The first version took the
    raw list and every live row came back with ``pane_id: None`` — invisible to three passes of
    unit tests, because the fixtures were written in the convention the code expected rather than
    the one the source produces.

    An empty list here means "no pane rows", and the report says so through its totals rather than
    claiming nothing is bindable — the same distinction ``_housekeeping`` draws between an absent
    answer and a negative one, for the same reason.
    """
    try:
        from observatory import holo_terminal
        return holo_terminal.list_panes_rich() or []
    except Exception:  # noqa: BLE001
        return []


@chat_history_router.get("/api/chat_history/{chat_id}")
async def api_chat_history_one(chat_id: str):
    """READ-ONLY: full markdown + parsed turns for one chat (preview / inject source). 404 if unknown.

    Each entry of ``turns_detail`` carries ``source`` — the turn's INGRESS PROVENANCE
    (``chat_history.ingress``: ``observatory_sendbox`` / ``direct_terminal``, ``""`` for an
    assistant turn or a user turn stored before provenance was stamped). It rides beside the
    text, never inside it, so a reader can tell the two doors apart without the visible message
    changing by a byte."""
    def _build():
        try:
            from chat_history import store as chat_history
            rec = chat_history.read_chat(chat_id)
        except Exception as exc:
            log.warning("/api/chat_history/%s failed (%s)", chat_id, exc)
            return None
        if rec is None:
            return None
        rec["live"] = bool(rec.get("pane_id")) and str(rec.get("pane_id")) in _live_pane_ids()
        return rec

    rec = await asyncio.to_thread(_build)
    if rec is None:
        return JSONResponse({"ok": False, "error": "unknown chat id"}, status_code=404)
    return JSONResponse(rec)


# Bracketed-paste markers: agent TUIs (claude/codex/opencode/hermes/grok) buffer the wrapped text
# as a SINGLE multi-line input instead of submitting each line — so a multi-line history paste sits
# in the input box for the operator to review and press Enter (the locked "review-first" behaviour).
_PASTE_START = "\x1b[200~"
_PASTE_END = "\x1b[201~"


class _LabUnavailable(Exception):
    """No Local LLM is loaded/ready on the LAB page — compaction can't run (maps to 409)."""


async def _lab_compact(conversation: str) -> str:
    """One-shot, NON-streaming compaction of ``conversation`` via the active LAB model.

    Resolves the running lab server (``llm_lab.server_ctl.lab_state``) — raises ``_LabUnavailable``
    if nothing is ready — then POSTs a single OpenAI-compat chat completion (``stream:false``) with a
    detailed "keep the key points" prompt and returns the briefing text. Read-only network I/O; any
    model/HTTP error propagates (caller maps to 502)."""
    try:
        from llm_lab import server_ctl as _lab_ctl
        from llm_lab.router import _cfg as _lab_cfg
    except Exception as exc:  # lab package not mounted
        raise _LabUnavailable("Local LLM (LAB) is not available") from exc
    state = await asyncio.to_thread(_lab_ctl.lab_state, _lab_cfg)
    if not state.get("ready"):
        raise _LabUnavailable("no Local LLM loaded — start one on the LAB page")
    base = "http://%s:%s" % (_lab_cfg.server.host, state.get("port"))
    sys_prompt = ("You compact a past human/AI-agent conversation into a briefing another AI agent "
                  "can use to continue the work. Output ONLY the briefing — no preamble, no sign-off.")
    user_prompt = (
        "Compact the conversation below into a tight briefing. PRESERVE: the user's goal/intent, "
        "decisions made, concrete facts (file paths, names, commands, numbers, URLs), what was "
        "actually done, and any open or unfinished tasks. DROP: greetings, repetition, and tool-call "
        "noise. Use short bullets grouped under clear headers.\n\n===== conversation =====\n"
        + conversation)
    payload = {
        "messages": [{"role": "system", "content": sys_prompt},
                     {"role": "user", "content": user_prompt}],
        "temperature": 0.2,
        "max_tokens": int(getattr(config, "CHAT_HISTORY_COMPACT_MAX_TOKENS", 1024)),
        "stream": False,
        # DISABLE the model's reasoning block for this call: a thinking model otherwise spends the
        # whole token budget on <think> and returns an EMPTY ``content`` (the "empty compaction"
        # failure). Same toggle the LAB chat uses (chat_template_kwargs.enable_thinking). We want the
        # full budget on the briefing, not scratch reasoning.
        "chat_template_kwargs": {"enable_thinking": False},
    }
    import httpx
    timeout = httpx.Timeout(connect=5.0, read=120.0, write=10.0, pool=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(base + "/v1/chat/completions", json=payload)
        resp.raise_for_status()
        data = resp.json()
    out = _compaction_text(data)
    if not out:
        raise RuntimeError("Local LLM returned an empty compaction")
    return out


def _compaction_text(data: dict) -> str:
    """Extract the briefing from an OpenAI-compat chat completion. Prefers ``message.content``;
    falls back to ``reasoning_content`` so a thinking model that emptied its content into the
    reasoning channel still yields a compaction instead of failing. ``""`` on a malformed body."""
    try:
        msg = data["choices"][0]["message"]
        return ((msg.get("content") or "").strip()
                or (msg.get("reasoning_content") or msg.get("reasoning") or "").strip())
    except (KeyError, IndexError, TypeError):
        return ""


@chat_history_router.post("/api/chat_history/{chat_id}/inject")
async def api_chat_history_inject(chat_id: str, payload: dict = Body(default={})):
    """Inject a past chat into a LIVE pane's input box for the operator to review + submit.

    Body: ``{pane_id, mode}``. Modes:
      * ``full``      — paste the whole conversation.
      * ``compact``   — run the Local LLM, SAVE the briefing to the chat's ``_compacted.md`` sidecar
                        (the original file is never modified), and paste the fresh briefing.
      * ``compacted`` — paste the ALREADY-SAVED sidecar briefing (no LLM); 404 if none exists.
    The text is wrapped in bracketed paste so it lands as ONE multi-line input WITHOUT pressing Enter
    (review-first). Keystrokes go through the allowlisted ``actions.send_to_pane_by_id``.

    ``pane_id`` is required for every mode that PASTES. ``mode=compact`` may omit it: the Closed
    Sessions viewer's ✦ Compact summarises a session that has no live pane at all, so it asks for
    the compaction + sidecar WITHOUT an inject (``{ok, sent: false, compacted: true, …}``). That
    keeps ONE compaction path — the same ``_lab_compact`` + ``write_compacted_file`` the live
    page's button runs — instead of a second endpoint that would drift from it. Injecting stays
    the LIVE page's job; a compact-only call never touches a pane.

    200 on send (or on a pane-less compaction); 404 unknown chat / no saved compaction; 400 bad
    body; 409 pane closed/refused OR no LAB model for compact; 413 a full chat too big for one
    paste; 502 the LAB compaction failed."""
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "JSON object body required"}, status_code=400)
    pane_id, mode = payload.get("pane_id") or "", payload.get("mode") or "full"
    if not isinstance(pane_id, str) or not isinstance(mode, str):   # a number/list used to 500 on .strip()
        return JSONResponse({"ok": False, "error": "pane_id and mode must be strings"}, status_code=400)
    pane_id = pane_id.strip()
    mode = mode.strip().lower()
    if mode not in ("full", "compact", "compacted"):
        return JSONResponse({"ok": False, "error": "mode must be full|compact|compacted"}, status_code=400)
    if not pane_id and mode != "compact":
        return JSONResponse({"ok": False, "error": "pane_id required"}, status_code=400)

    from chat_history import store as chat_history

    if mode == "compact":
        cap = int(getattr(config, "CHAT_HISTORY_COMPACT_INPUT_MAX_CHARS", 32000))
        convo = await asyncio.to_thread(lambda: chat_history.plain_transcript(chat_id, max_chars=cap))
        if convo is None:
            return JSONResponse({"ok": False, "error": "unknown chat id"}, status_code=404)
        if not convo.strip():
            return JSONResponse({"ok": False, "error": "chat has no content to compact"}, status_code=404)
        try:
            briefing = await _lab_compact(convo)
        except _LabUnavailable as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        except Exception as exc:  # noqa: BLE001
            log.warning("/api/chat_history/%s/inject compact failed (%s)", chat_id, exc)
            return JSONResponse({"ok": False, "error": "compaction failed: %s" % exc}, status_code=502)
        # SAVE the briefing to the chat's _compacted.md sidecar (original untouched). Best-effort
        # ON THE INJECT PATH — a write hiccup never fails it, the fresh briefing is still pasted
        # below. The pane-less branch just underneath judges the same result differently, because
        # there the sidecar is the ONLY result.
        saved_res: dict = {}
        try:
            saved_res = await asyncio.to_thread(
                lambda: chat_history.write_compacted_file(chat_id, briefing)) or {}
        except Exception as exc:  # noqa: BLE001
            log.warning("/api/chat_history/%s write_compacted_file skipped (%s)", chat_id, exc)
            saved_res = {"ok": False, "error": str(exc)}
        if not pane_id:
            # ✦ Compact WITHOUT a pane (the Closed Sessions viewer): the sidecar IS the whole
            # result, so — unlike the inject path above, where a failed write still leaves the
            # operator a pasted briefing — a write failure is reported honestly instead of a
            # cheerful ok. Nothing is sent to any pane on this branch.
            if not saved_res.get("ok"):
                return JSONResponse(
                    {"ok": False, "error": "compaction saved nowhere: %s"
                     % (saved_res.get("error") or "write failed")}, status_code=500)
            return JSONResponse(
                {"ok": True, "sent": False, "compacted": True, "mode": mode, "chat_id": chat_id,
                 "chars": len(briefing), "compacted_at": saved_res.get("compacted_at", ""),
                 "file": saved_res.get("file", "")}, status_code=200)
        built = await asyncio.to_thread(
            lambda: chat_history.format_for_inject(chat_id, body=briefing, compacted=True))
    elif mode == "compacted":
        saved = await asyncio.to_thread(lambda: chat_history.compacted_briefing(chat_id))
        if not saved:
            return JSONResponse(
                {"ok": False, "error": "no saved compaction — run Compact first"}, status_code=404)
        built = await asyncio.to_thread(
            lambda: chat_history.format_for_inject(chat_id, body=saved, compacted=True))
    else:
        built = await asyncio.to_thread(lambda: chat_history.format_for_inject(chat_id))

    if not built or not (built.get("text") or "").strip():
        return JSONResponse({"ok": False, "error": "unknown chat id or nothing to inject"}, status_code=404)
    max_chars = int(getattr(config, "CHAT_HISTORY_INJECT_MAX_CHARS", 100000))
    if mode == "full" and built["chars"] > max_chars:
        return JSONResponse(
            {"ok": False, "error": "chat too large for a full paste (%d chars) — use Compact"
             % built["chars"]}, status_code=413)

    from observatory import actions  # the allowlisted write surface
    wrapped = _PASTE_START + built["text"] + _PASTE_END
    try:
        # A person clicked Inject: their input is never refused by the pop-up guard (it only warns),
        # and it still declares no ledger source — the pasted history is not their typed turn.
        result = actions.send_to_pane_by_id(pane_id, text=wrapped, enter=False, automated=False)
    except Exception as exc:  # never crash on a send
        log.warning("/api/chat_history/%s/inject send crashed (%s)", chat_id, exc)
        return JSONResponse({"ok": False, "sent": False, "error": str(exc)}, status_code=500)
    ok = isinstance(result, dict) and result.get("ok")
    return JSONResponse(
        {"ok": bool(ok), "sent": bool(ok and result.get("sent")), "mode": mode,
         "chars": built["chars"], "chat_id": chat_id,
         "error": None if ok else (result or {}).get("error")},
        status_code=200 if ok else 409)


@chat_history_router.get("/api/chat_history/{chat_id}/compacted")
async def api_chat_history_compacted(chat_id: str):
    """READ-ONLY: the saved ``_compacted`` sidecar's briefing TEXT — ``{ok, chat_id, text,
    compacted_at}``; 404 when no sidecar exists.

    The VIEW half of ✦ Compact. The live page only ever re-injects a saved briefing (it needs the
    text in a pane, not on screen), so nothing served it before; the Closed Sessions viewer RENDERS
    it as a ⎘ compacted sub-view. Reads the same sidecar ``compacted_briefing`` injects — one
    file, one naming, no second store."""
    def _build():
        from chat_history import store as chat_history
        text = chat_history.compacted_briefing(chat_id)
        if not text:
            return None
        return {"ok": True, "chat_id": chat_id, "text": text,
                "compacted_at": chat_history._compacted_meta(chat_id).get("compacted_at", "")}

    try:
        rec = await asyncio.to_thread(_build)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/chat_history/%s/compacted failed (%s)", chat_id, exc)
        rec = None
    if rec is None:
        return JSONResponse({"ok": False, "error": "no saved compaction"}, status_code=404)
    return JSONResponse(rec)


@chat_history_router.delete("/api/chat_history/{chat_id}")
async def api_chat_history_delete(chat_id: str):
    """Delete a chat-history file AND its tool/code siblings. REFUSED (409) while the chat's pane is
    still LIVE — close the pane first; only closed-session histories are deletable (the locked
    decision). 404 when the id names NOTHING (invalid, or no chat file and no sibling left).

    RETRYABLE by design: the store unlinks three files that share the chat_id, so a call can succeed
    for the ``.md`` and still report a failed sibling in ``sibling_errors`` (a transient EIO, a
    permission blip). The retry that reaps that orphan arrives with the ``.md`` already gone, so a
    "no chat record -> 404" gate would strand the sibling forever with no way to finish the delete
    from the UI. Hence the 404 is decided AFTER the (idempotent) store call, on whether anything was
    actually there. The live-pane gate is unchanged and now also covers that retry: with no
    frontmatter left to read, the pane_id comes from the registry (``store.pane_id_for_chat``).

    The unlinks themselves happen in the chat_history SIBLING package (``store.delete_chat``), so
    app.py stays read-only for the AST self-check; this endpoint only reads ptyd's live list to gate."""
    def _build():
        from chat_history import store as chat_history
        rec = chat_history.read_chat(chat_id)
        # the chat's own frontmatter first; for a retry whose .md is already gone, the registry
        pane_id = str((rec or {}).get("pane_id") or "") or chat_history.pane_id_for_chat(chat_id)
        if pane_id and pane_id in _live_pane_ids():
            return 409, {"ok": False, "error": "pane is live — close it first"}
        res = chat_history.delete_chat(chat_id)
        if not res.get("ok"):
            err = res.get("error") or "delete failed"
            # an unusable id / a disabled store is "nothing to delete" (404, as before), not a 500
            status = 404 if err in ("invalid chat id", "chat history disabled") else 500
            return status, {"ok": False, "error": err}
        # ``siblings`` reports the tool_calls/code_history unlinks the store performs with the
        # chat (they share its chat_id). Passed through so a caller deleting a whole SESSION's
        # chats can report a partial failure honestly instead of claiming a clean delete.
        siblings = res.get("siblings") or {}
        reaped = bool(res.get("deleted") or siblings.get("tool") or siblings.get("code"))
        if rec is None and not reaped and not siblings.get("errors"):
            # nothing anywhere under this id: no chat file, no sibling, nothing that failed
            return 404, {"ok": False, "error": "unknown chat id"}
        # ``stamp_cleared`` is the send-box provenance stamp item 7 made durable in the id
        # registry: False means the chat is gone but the registry may still report it as
        # send-box driven, and nothing retries that. The text of the failure is already in
        # ``sibling_errors`` and that is what a human reads; this is the flag a programmatic
        # caller branches on, which is what the store's own comment claimed and the HTTP
        # surface did not deliver.
        return 200, {"ok": True, "deleted": bool(res.get("deleted")), "chat_id": chat_id,
                     "siblings": {"tool": bool(siblings.get("tool")),
                                  "code": bool(siblings.get("code"))},
                     "sibling_errors": list(siblings.get("errors") or []),
                     "stamp_cleared": bool(res.get("stamp_cleared", True))}

    try:
        status, body = await asyncio.to_thread(_build)
    except Exception as exc:  # never crash on a delete
        log.warning("/api/chat_history/%s DELETE crashed (%s)", chat_id, exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse(body, status_code=status)


@chat_history_router.patch("/api/chat_history/{chat_id}")
async def api_chat_history_rename(chat_id: str, payload: dict = Body(default={})):
    """Set (or clear) a chat's operator display NAME. Non-destructive — renames the label only, never
    the file/chat_id — so it works for a live OR closed chat (no live-gate). Body ``{name}``; an
    empty/whitespace name CLEARS it (the row falls back to its message preview). 200 ok / 404 unknown
    or invalid id / 400 bad body. The frontmatter rewrite lives in the chat_history SIBLING package
    (``store.set_chat_name``), so app.py stays read-only for the AST self-check."""
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "JSON object body required"}, status_code=400)
    if "name" not in payload:
        return JSONResponse({"ok": False, "error": "name required"}, status_code=400)
    name = payload.get("name")
    if name is not None and not isinstance(name, str):
        return JSONResponse({"ok": False, "error": "name must be a string"}, status_code=400)

    def _build():
        from chat_history import store as chat_history
        return chat_history.set_chat_name(chat_id, name)

    try:
        res = await asyncio.to_thread(_build)
    except Exception as exc:  # never crash on a rename
        log.warning("/api/chat_history/%s PATCH crashed (%s)", chat_id, exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    if res.get("ok"):
        return JSONResponse({"ok": True, "name": res.get("name", ""), "chat_id": chat_id})
    err = res.get("error") or "rename failed"
    status = 404 if err in ("unknown chat id", "invalid chat id") else 400
    return JSONResponse({"ok": False, "error": err}, status_code=status)
