"""api.voice — voice-in readiness for the HoloChat installer badge.

Moved verbatim out of ``app.py`` (A7, architecture refactor). Mount with::

    from api.voice import voice_router
    app.include_router(voice_router)

The one category here is "can this machine do voice INPUT?": ``GET
/api/voice/status`` reports which external voice-in tools (ffmpeg, the VTT
service, the STT sidecar) are MISSING, plus the per-tool install preset the
hidden badge on the HoloChat page offers. It is a thin route over
``observatory.voice_status``, which does all the probing (a PATH scan plus
sub-second HTTP probes on a thread) with zero subprocess / shutil / writes.

This module is INSIDE the startup self-check's scanned set (``api/`` is scanned
since A1) and stays green — it neither mutates the filesystem nor spawns
anything; the probing module is itself scanned (tests/test_p2a_voice_status.py
asserts that directly).
"""
from __future__ import annotations

import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from observatory import voice_status as voice_status_mod

log = logging.getLogger("agent_observatory")

voice_router = APIRouter()


@voice_router.get("/api/voice/status")
async def api_voice_status():
    """P2: which external voice-in tools are MISSING (read-only). Powers the hidden installer
    badge on the HoloChat page. ``voice_status`` does all probing (PATH scan + sub-second HTTP
    probes via to_thread) with zero subprocess / shutil / writes, so the read-only invariant
    holds. Degrades to all-missing on any error."""
    try:
        data = await voice_status_mod.voice_status()
    except Exception as exc:
        log.warning("/api/voice/status failed (%s)", exc)
        data = {"ready": False, "missing": ["vtt", "stt"], "os": "", "pkg_mgr": "", "tools": []}
    return JSONResponse(data)
