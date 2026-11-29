"""api.voice_service — HologramChat speaking-engine readiness and the allowlisted sound operations.

Routes (the desktop Station and web Settings both use them, so they show the same truth):

    GET  /api/voice/engines                     both engines' state + the selected engine
    POST /api/voice/engines/{engine}/{action}   install | repair | start | restart | stop | cancel |
                                                validate-legacy — a tracked job (202)
    GET  /api/voice/jobs/{job_id}               one job's state + its log tail

This module only VALIDATES and DELEGATES. Readiness reads and every mutation (the detached
job runner, its JSON record, the suitectl calls) live in ``suite_control.voice_ops`` — the
sibling owner module — because api/ is inside the startup read-only self-check. Nothing here
takes a command, path or service name: ``engine`` and ``action`` are looked up in that
module's allowlist, and anything else is a 400.

``/api/voice/status`` (api/voice.py) stays what it always was: voice INPUT tools only.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

log = logging.getLogger("agent_observatory")

_SUITE_ROOT = Path(__file__).resolve().parents[2]       # repo root, sibling of agent_observatory/
if str(_SUITE_ROOT) not in sys.path:
    sys.path.insert(0, str(_SUITE_ROOT))

from suite_control import load_config, voice_ops   # noqa: E402  (needs the sys.path insert)

voice_service_router = APIRouter()

CREDITS_URL = "/credits/voice"


def _config():
    return load_config(_SUITE_ROOT)


def _prefs() -> dict:
    try:
        from operator_settings import store as _ops
        return _ops.effective_holo_voice()
    except Exception:  # noqa: BLE001 — readiness must still answer
        return {}


def _selected() -> str:
    return _prefs().get("tts_engine") or "kokoro"


def _engines_payload() -> dict:
    config = _config()
    prefs = _prefs()
    selected = prefs.get("tts_engine") or "kokoro"
    job = voice_ops.latest_job(config.root)
    engines = {name: voice_ops.readiness(name, config, selected=selected, job=job)
               for name in voice_ops.ENGINES}
    try:
        stt = voice_ops.stt_readiness(config, requested=prefs.get("stt_engine") or "")
    except Exception as exc:  # noqa: BLE001 — the speaking engines must still answer
        stt = {"error": str(exc)}
    return {"ok": True, "selected": selected, "engines": engines, "job": job, "stt": stt,
            "credits_url": CREDITS_URL}


@voice_service_router.get("/api/voice/engines")
async def api_voice_engines():
    """Truthful readiness for Kokoro and Chatterbox, plus which one the operator selected.
    Read-only: a page load never installs or starts anything."""
    try:
        return JSONResponse(await asyncio.to_thread(_engines_payload))
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/voice/engines failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@voice_service_router.post("/api/voice/engines/{engine}/{action}")
async def api_voice_engine_action(engine: str, action: str, payload: dict = Body(default={})):
    """Run ONE allowlisted operation as a tracked job. A repeated request while the same job
    runs returns that job (``created: false``) — clicks and polls never stack jobs."""
    if engine not in voice_ops.ENGINES or action not in voice_ops.ACTIONS:
        return JSONResponse({"ok": False, "error": "unknown engine or action"},
                            status_code=400)
    start_after = bool((payload or {}).get("start_after")) if isinstance(payload, dict) else False
    try:
        job, created = await asyncio.to_thread(
            lambda: voice_ops.request(engine, action, _config(), start_after=start_after,
                                      selected=_selected()))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    log.info("voice operation %s %s -> job %s (created=%s)", engine, action,
             job.get("id"), created)
    return JSONResponse({"ok": True, "job": job, "created": created}, status_code=202)


@voice_service_router.get("/api/voice/jobs/{job_id}")
async def api_voice_job(job_id: str):
    try:
        job = await asyncio.to_thread(voice_ops.read_job, _config().root, job_id)
    except ValueError:
        return JSONResponse({"ok": False, "error": "bad job id"}, status_code=400)
    if not job:
        return JSONResponse({"ok": False, "error": "no such job"}, status_code=404)
    return {"ok": True, "job": job}
