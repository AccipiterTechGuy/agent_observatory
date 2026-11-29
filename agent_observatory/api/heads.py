"""api.heads — the ONE Observatory API the floating heads (HologramChat, ``heads/``) use.

The heads used to reach into endpoints built for other pages (``/api/terminals``,
``/api/session_log/{pane}/latest_reply``, ``/api/pane/{pane}/send``, ``/api/lab/ping`` …). Those
stay exactly as they are for the pages that use them; this module gives the heads their own,
documented surface under ``/api/heads/`` (docs/heads_api.md) and every route DELEGATES to the
same handler the old endpoint runs. Nothing here re-implements reply, guard or spawn logic, so the
heads and ``/talk`` can never drift apart on what "the latest reply" or "a guarded send" means.

    GET  /api/heads                               route index (this surface, self-described)
    GET  /api/heads/status                        is the heads app registered/running, from where
    POST /api/heads/restart                       restart the heads app from the repo
    POST /api/heads/install                       menu entry + hologramchat: handler -> this repo
    GET  /api/heads/assignments                   which gallery head + voice each lane wears,
                                                  plus the canonical speech settings
    GET  /api/heads/voice_settings                the canonical HologramChat speech settings
    POST /api/heads/voice_settings                (engine, STT engine, pause) — the SAME store
                                                  POST /api/settings {"holo": {…}} writes
    GET  /api/heads/voice_engines                 both speaking engines' readiness (read-only)
    POST /api/heads/voice_engines/{engine}/{action}  install|repair|start|restart|stop|cancel|
                                                  validate-legacy as a tracked job
    GET  /api/heads/voice_jobs/{job_id}           one sound job + its log tail
    GET  /api/heads/sessions                      the session list (every live pane)
    POST /api/heads/sessions                      spawn a fixed-argv agent session
    POST /api/heads/sessions/{addr}/send          guarded send (text / key / keys)
    POST /api/heads/sessions/{addr}/stop          server-gated stop (Esc / Ctrl-C)
    GET  /api/heads/sessions/{addr}/reply         the latest COMPLETE reply + its turn identity
    GET  /api/heads/sessions/{addr}/inputs        the committed input ledger after ``?after=``
    GET  /api/heads/sessions/{addr}/image_support can this session take an image turn
    POST /api/heads/sessions/{addr}/attachments   stage images in the session's draft (multipart)
    DEL  /api/heads/sessions/{addr}/attachments/{att_id}   discard one staged image
    GET  /api/heads/lab                           local-model Lab readiness (cheap ping)
    POST /api/heads/lab/thinking                  the shared Thinking toggle
    POST /api/heads/lab/session                   spawn the local-LLM agent on the Lab's model
    POST /api/heads/lab/chat                      persona chat with the Lab model (SSE)

Voice audio does NOT go through here: the heads call the voice sidecar (``/transcribe``,
``/speak``, ``/tts_health``) and the local model router directly. Why, with the measurement, is in
docs/heads_api.md ("Voice and the router stay direct").
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from heads.platform import install_timeout

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from api import head_station
from api.attachments import (api_attachments_discard, api_attachments_upload,
                             api_image_support)
from api.gcg_gallery import api_talk_heads
from api.holy import api_holy_chat
from api.pane_actions import (api_local_agent_lab, api_pane_send, api_pane_stop,
                              api_terminal_new)
from api.pane_live import (api_pane_input_log, api_session_log_latest_reply,
                           api_terminals)
from api.voice_service import api_voice_engine_action, api_voice_engines, api_voice_job

log = logging.getLogger("observatory.heads")

heads_router = APIRouter()

API_VERSION = 1
OBS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAUNCHER = os.path.join(OBS_ROOT, "bin", "heads")


def _lab():
    """llm_lab is mounted only when it imports (app.py); the heads' lab routes say so instead of
    500-ing when it is absent."""
    try:
        from llm_lab import router as lab
        return lab
    except Exception as exc:  # noqa: BLE001
        log.warning("heads api: llm_lab unavailable (%s)", exc)
        return None


_NO_LAB = {"ok": False, "ready": False, "error": "the LLM Lab is not available in this Observatory"}


@heads_router.get("/api/heads")
async def api_heads_index():
    routes = sorted({(m, r.path) for r in heads_router.routes
                     for m in (getattr(r, "methods", None) or ()) if m != "HEAD"},
                    key=lambda mr: (mr[1], mr[0]))
    return {"ok": True, "api": "heads", "version": API_VERSION,
            "doc": "agent_observatory/docs/heads_api.md",
            "routes": [{"method": m, "path": p} for m, p in routes]}


# --------------------------------------------------------------------- the app itself
@heads_router.get("/api/heads/status")
async def api_heads_status(nonce: str = ""):
    """head_station.status (read-only, the same dict the HologramChat tab reads)."""
    return head_station.status(nonce)


@heads_router.post("/api/heads/restart")
async def api_heads_restart(payload: dict = Body(default={})):
    """Restart the heads app from this checkout: ``bin/heads restart`` stops the running instance
    (SIGTERM → its staged clean quit), waits for the instance lock to free, then starts the package
    from the repo again in the presentation it was showing. Detached, so the reply does not wait
    for GTK; poll /api/heads/status for the new pid. Body: {mode?: "heads"|"station"} (default:
    keep the current one)."""
    mode = str((payload or {}).get("mode") or "")
    if mode not in ("", "heads", "station"):
        return JSONResponse({"ok": False, "error": "mode must be heads or station"},
                            status_code=400)
    if not os.access(LAUNCHER, os.X_OK):
        return JSONResponse({"ok": False, "error": f"launcher missing: {LAUNCHER}"},
                            status_code=500)
    argv = [LAUNCHER, "restart"] + ([f"--{mode}"] if mode else [])
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True,
                                close_fds=True)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": f"could not run {LAUNCHER}: {exc}"},
                            status_code=500)
    log.info("heads restart requested (mode=%s) — launcher pid %s", mode or "keep", proc.pid)
    return {"ok": True, "launcher_pid": proc.pid, "command": " ".join(argv),
            "previous_pid": head_station.status().get("pid") or 0}


@heads_router.post("/api/heads/install")
async def api_heads_install():
    """``bin/heads install``: (re)write the menu entry and the hologramchat: link handler so they
    run THIS checkout's launcher (and refresh an opted-in autostart entry). Nothing is copied and
    nothing system-wide changes; the legacy-copy retirement is a CLI-only flag on purpose.

    That is the Linux client. On macOS the same verb compiles the native app and replaces
    ``~/Applications/HologramChat.app`` (per-user, with rollback), so this request can stay open
    for minutes — ``install_timeout()`` gives the bound for the running OS."""
    if not os.access(LAUNCHER, os.X_OK):
        return JSONResponse({"ok": False, "error": f"launcher missing: {LAUNCHER}"},
                            status_code=500)
    try:
        done = await run_in_threadpool(
            subprocess.run, [LAUNCHER, "install"], capture_output=True, text=True,
            timeout=install_timeout(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return JSONResponse({"ok": False, "error": f"{LAUNCHER} install failed: {exc}"},
                            status_code=500)
    try:
        report = json.loads(done.stdout or "{}")
    except ValueError:
        report = {"output": (done.stdout or "")[-2000:]}
    ok = done.returncode == 0
    return JSONResponse({"ok": ok, "report": report,
                         **({} if ok else {"error": (done.stderr or "")[-2000:]
                                           or f"exit {done.returncode}"})},
                        status_code=200 if ok else 500)


# ------------------------------------------------------------- assignment + sessions
@heads_router.get("/api/heads/assignments")
async def api_heads_assignments():
    """The gallery assignments AND the canonical speech settings in one read, so the desktop
    app resolves a lane's voice against the engine from the SAME poll (no torn pair)."""
    resp = await api_talk_heads()
    try:
        data = json.loads(resp.body) if isinstance(resp, JSONResponse) else dict(resp)
    except (TypeError, ValueError):
        return resp
    data["voice_settings"] = await run_in_threadpool(_voice_settings)
    return JSONResponse(data, status_code=getattr(resp, "status_code", 200))


def _voice_settings() -> dict:
    from operator_settings import store as _ops
    return _ops.effective_holo_voice()


@heads_router.get("/api/heads/voice_settings")
async def api_heads_voice_settings():
    """Which engine speaks, which engine transcribes and how long a pause sends — the ONE
    server-owned preference Station, the floating heads, the HGC Gallery and web Settings all
    read. ``revision`` bumps on every change; ``conflicts`` lists legacy values that lost."""
    return await run_in_threadpool(_voice_settings)


@heads_router.post("/api/heads/voice_settings")
async def api_heads_voice_settings_save(payload: dict = Body(default={})):
    """The Station's Settings writes: {tts_engine?, stt_engine?, silence_ms?}. Delegates to
    the operator settings store (strict validation; a refused value writes nothing)."""
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "body must be an object"}, status_code=400)
    from operator_settings import store as _ops
    try:
        await run_in_threadpool(_ops.save, {"holo": dict(payload, updated_by="station")})
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return await run_in_threadpool(_voice_settings)


@heads_router.get("/api/heads/voice_engines")
async def api_heads_voice_engines():
    return await api_voice_engines()


@heads_router.post("/api/heads/voice_engines/{engine}/{action}")
async def api_heads_voice_engine_action(engine: str, action: str,
                                        payload: dict = Body(default={})):
    return await api_voice_engine_action(engine, action, payload)


@heads_router.get("/api/heads/voice_jobs/{job_id}")
async def api_heads_voice_job(job_id: str):
    return await api_voice_job(job_id)


@heads_router.get("/api/heads/sessions")
async def api_heads_sessions():
    return await api_terminals()


@heads_router.post("/api/heads/sessions")
async def api_heads_spawn(payload: dict = Body(default={})):
    return await api_terminal_new(payload)


@heads_router.post("/api/heads/sessions/{addr}/send")
async def api_heads_send(addr: str, payload: dict = Body(default={})):
    return await api_pane_send(addr, payload)


@heads_router.post("/api/heads/sessions/{addr}/stop")
async def api_heads_stop(addr: str, payload: dict = Body(default={})):
    return await api_pane_stop(addr, payload)


@heads_router.get("/api/heads/sessions/{addr}/reply")
async def api_heads_reply(addr: str):
    return await api_session_log_latest_reply(addr)


@heads_router.get("/api/heads/sessions/{addr}/inputs")
async def api_heads_inputs(addr: str, after: int = 0):
    return await api_pane_input_log(addr, after)


# ------------------------------------------------------------------- image turns
# The Station's pasted/dropped screenshots: the SAME attachment store and Phase-0 adapter table
# the Live composer uses (api/attachments.py); a send then carries ``attachment_ids`` through
# /send above, built server-side under the line guard.
@heads_router.get("/api/heads/sessions/{addr}/image_support")
async def api_heads_image_support(addr: str):
    return await api_image_support(addr)


@heads_router.post("/api/heads/sessions/{addr}/attachments")
async def api_heads_attachments_upload(addr: str, request: Request, surface: str = "",
                                       gesture: str = ""):
    return await api_attachments_upload(addr, request, surface, gesture)


@heads_router.delete("/api/heads/sessions/{addr}/attachments/{att_id}")
async def api_heads_attachments_discard(addr: str, att_id: str):
    return await api_attachments_discard(addr, att_id)


# ------------------------------------------------------------------- local-model Lab
@heads_router.get("/api/heads/lab")
async def api_heads_lab():
    lab = _lab()
    if lab is None:
        return JSONResponse(_NO_LAB, status_code=503)
    return await run_in_threadpool(lab.api_lab_ping)     # sync handler: off the event loop


@heads_router.post("/api/heads/lab/thinking")
async def api_heads_lab_thinking(req: Request):
    lab = _lab()
    if lab is None:
        return JSONResponse(_NO_LAB, status_code=503)
    return await lab.api_lab_thinking_set(req)


@heads_router.post("/api/heads/lab/session")
async def api_heads_lab_session():
    return await api_local_agent_lab()


@heads_router.post("/api/heads/lab/chat")
async def api_heads_lab_chat(req: Request):
    return await api_holy_chat(req)
