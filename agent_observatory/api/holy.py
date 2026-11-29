"""api.holy — Holy Center: the idea-baker persona + the /talk local-chat tool loop.

Moved verbatim out of ``app.py`` (A5, architecture refactor), which re-exports
``_holy`` so its existing name stays reachable. Mount with::

    from api.holy import holy_router
    app.include_router(holy_router)

Post-BAKER→TRAIN (M3, the EXCISION): the cooked-plans list, the /plan review desk, the
STAMP gate, and every ``/api/holy/specs*`` stamp route went out with the stamp/plan
legacy. The baker now ships an idea onto the Crew Train by CALLING ``inject_train_card``
(a card lands in DESIGNING on /train) and stops there. What SURVIVES is the chat/
completion side: the editable persona (system-prompt get/set), the two operator lanes,
and the persona-wired tool-loop chat. These routes are pure glue: they call holy_api and
return its JSON. NOTHING here mutates the filesystem, so the read-only startup self-check
(which DOES scan ``api/`` since A1) stays green. See Local_AI_Chat/BAKER_TO_TRAIN_MIGRATION.md.

The ``/plan`` 410 tombstone did NOT move with these routes: it is a page route, not a
Holy Center route, and it stays in app.py until the pages card (A8). It is deliberate and
test-guarded (``test_baker_legacy_gone.py``) — a 410 is not a dead route.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, List

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse

from observatory import config

from Local_AI_Chat import holy_api as _holy  # write-capable sibling (not self-checked)

log = logging.getLogger("agent_observatory")

holy_router = APIRouter()


@holy_router.get("/api/holy/lanes")
async def api_holy_lanes():
    """The two Holy Center operator lanes (``planning_enabled`` / ``crew_sending_enabled``,
    + ``env_floor`` flagging a HOLY_CENTER_ARM_LAUNCH=0 forced-off), read fresh so the
    /settings switches reflect state without a restart.

    Post-BAKER→TRAIN (M3): the baker's plan/stamp/launch tools these lanes once gated are
    gone (its reach ends at DESIGNING), so the lanes currently gate nothing in the baker
    path. They are retained as the operator settings surface + a hook for a future phase."""
    from Local_AI_Chat import lanes as _lanes
    return JSONResponse(await asyncio.to_thread(_lanes.state))


@holy_router.get("/api/holy/system-prompt")
async def api_holy_system_prompt_get():
    """Read the active idea-baker prompt (local override or built-in default)."""
    data = await asyncio.to_thread(_holy.get_persona)
    return JSONResponse(data, status_code=200 if data.get("ok") else 500)


@holy_router.get("/api/holy/system-prompt/default")
async def api_holy_system_prompt_default_get():
    """Read the immutable built-in idea-baker prompt for the Load default action."""
    data = await asyncio.to_thread(_holy.get_default_persona)
    return JSONResponse(data, status_code=200 if data.get("ok") else 500)


@holy_router.put("/api/holy/system-prompt/default")
async def api_holy_system_prompt_default_restore():
    """Replace the active saved prompt with the immutable built-in default."""
    data = await asyncio.to_thread(_holy.restore_default_persona)
    return JSONResponse(data, status_code=200 if data.get("ok") else 400)


@holy_router.put("/api/holy/system-prompt")
async def api_holy_system_prompt_set(payload: dict = Body(default={})):
    """Persist the active local override; never modify the built-in default."""
    text = (payload or {}).get("text")
    if not isinstance(text, str) or not text.strip():
        return JSONResponse({"ok": False, "error": "persona text must not be empty"}, status_code=400)
    data = await asyncio.to_thread(_holy.set_persona, text)
    return JSONResponse(data, status_code=200 if data.get("ok") else 400)


@holy_router.post("/api/holy/chat")
async def api_holy_chat(req: Request):
    """Persona-wired local chat WITH the allowlisted tool loop.

    Same Lab-selected model + shared runs store as /api/lab/chat, but the ASSEMBLED
    /talk system prompt (persona + tool rules, from Local_AI_Chat/) is injected
    server-side FRESH per request, and the model may call its allowlisted tools —
    ``inject_train_card`` (BAKER→TRAIN M3, bakes an idea into a ✏ DESIGNING card on /train;
    a human fits the loadout + runs it from the board) and the READ-ONLY
    ``list_train_cards`` / ``get_train_card`` (so the model can answer questions about
    any card on the board, any status). All tool logic + the completion + the loop live
    in the capability folder; this route is glue: assemble the prompt, bind the model
    call, encode frames to SSE, persist. The Lab's own /api/lab/chat is untouched, so
    /lab behavior is unchanged.
    """
    from llm_lab import server_ctl as _lab_ctl
    from llm_lab.chat import sse_response
    from llm_lab.config import load_config as _load_lab_cfg
    from llm_lab.runs import append_event, check_session_id, new_session_id

    from Local_AI_Chat.chat_tools import (
        complete_once,
        run_tool_chat,
    )

    body = await req.json()
    messages = list(body.get("messages") or [])
    if not messages:
        raise HTTPException(400, "messages[] required")

    cfg = _load_lab_cfg()
    session_id = body.get("session_id") or new_session_id()
    try:
        check_session_id(session_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    # Assemble the FULL /talk system prompt (persona + tool rules + examples), fresh
    # from disk each request so persona/example edits take effect with no restart.
    system_prompt = await asyncio.to_thread(_holy.load_talk_prompt)
    if system_prompt:
        if messages and messages[0].get("role") == "system":
            messages[0] = {"role": "system", "content": system_prompt}
        else:
            messages = [{"role": "system", "content": system_prompt}, *messages]

    lab = _lab_ctl.lab_state(cfg)
    if not lab["ready"]:
        raise HTTPException(503, "Lab server is not ready. Start a model from the Lab page first.")

    try:
        temperature = float(body.get("temperature", cfg.chat.temperature))
        top_p = float(body.get("top_p", cfg.chat.top_p))
        max_tokens = int(body.get("max_tokens", cfg.chat.max_tokens))
    except (TypeError, ValueError):
        raise HTTPException(400, "temperature/top_p must be numbers and max_tokens an integer")
    enable_thinking = bool(body.get("enable_thinking", False))

    new_user_content = ""
    for m in reversed(messages):
        if m.get("role") == "user":
            new_user_content = m.get("content") or ""
            break
    append_event(cfg.runs_dir, session_id, {
        "event": "user_message",
        "role": "user",
        "content": new_user_content,
        "source": "holo",
        "sampling": {
            "temperature": temperature, "top_p": top_p,
            "max_tokens": max_tokens, "enable_thinking": enable_thinking,
        },
    })

    port = lab.get("port") or cfg.server.port
    base = f"http://{cfg.server.host}:{port}"

    # BAKER→TRAIN: inject_train_card posts to our OWN /api/train over the loopback — the
    # SAME base trainctl uses (observatory HOST/PORT), so the tool and the page share one
    # store/one server. Passed in (not imported inside the Holy lane) to keep the module
    # separation the migration doc calls for.
    train_base_url = f"http://{config.HOST}:{config.PORT}"

    async def _complete(convo):
        return await complete_once(
            base, convo, temperature=temperature, top_p=top_p,
            max_tokens=max_tokens, enable_thinking=enable_thinking,
        )

    async def _gen():
        buf: List[str] = []
        usage_frame: Dict[str, Any] = {}
        async for frame in run_tool_chat(
            messages,
            complete=_complete,
            train_base_url=train_base_url,
        ):
            ftype = frame.get("type")
            if ftype == "delta":
                buf.append(frame.get("content") or "")
            elif ftype == "usage":
                usage_frame = frame
            elif ftype in ("tool_call", "tool_result"):
                # best-effort audit trail in the shared runs store (never fatal)
                try:
                    append_event(cfg.runs_dir, session_id,
                                 {"event": ftype,
                                  **{k: v for k, v in frame.items() if k != "type"}})
                except Exception:  # noqa: BLE001
                    pass
            yield (f"data: {json.dumps(frame, ensure_ascii=False)}\n\n").encode()

        text = "".join(buf).strip()
        if text:
            try:
                append_event(cfg.runs_dir, session_id, {
                    "event": "assistant_message",
                    "role": "assistant",
                    "content": text,
                    "usage": {k: v for k, v in usage_frame.items() if k != "type"},
                })
            except Exception:  # noqa: BLE001
                pass

    response = sse_response(_gen())
    response.headers["X-Session-Id"] = session_id
    return response
