"""STT + TTS sidecar — voice-in (mic -> transcription) and voice-out (text -> Kokoro speech).
Runs OUTSIDE the read-only observer.

The desktop HologramChat (``heads/``) records mic audio and POSTs the clip here (loopback). The
VTT service only accepts JSON ``{"url": "<local-path>"}`` — it reads the file itself and has NO
upload route — so a client cannot hand it audio directly. This sidecar bridges: it saves
the uploaded blob to a temp file, calls :8077 with that PATH (via ``vtt_client``), returns
``{ok, text}``, and ALWAYS deletes the temp file.

Voice-OUT: ``POST /speak {"text": ...}`` synthesizes WAV bytes with local Kokoro (``tts_kokoro``)
and returns ``audio/wav``; ``engine=chatterbox`` is proxied to the Chatterbox server.
``GET /tts_health`` reports which engines are usable (the IMPLICIT default engine is not the
operator's choice — that lives in the Observatory's speech settings). Nothing is written to disk
for TTS. (The browser HologramChat and its ``speechSynthesis`` fallback were retired 2026-10-30.)

It deliberately lives under ``voice/`` (a sibling of ``observatory/``, NOT imported by ``app.py``),
so it is NOT bound by the observer's read-only self-check — it legitimately writes a temp file. The
pure bridge logic is in ``vtt_client`` (no fastapi) so it stays unit-testable where the sidecar's
``python-multipart`` dep isn't installed. Binds 127.0.0.1 only; CORS limited to the page origin;
every request passes the Host + Origin guard in ``sidecar_guard`` (audit 2026-11-14).

Run:  bash voice/run_sidecar.sh   (or: uvicorn stt_sidecar:app --host 127.0.0.1 --port 8078)
"""
import asyncio
import json
import os
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, File, Form, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

from sidecar_guard import ResponseHeaders, SidecarGuard, wrap_outermost   # guard + headers (stdlib)
import speak_log     # rolling record of the last N /speak requests (GET /speak_log observability)
import tts_chatterbox  # local Chatterbox server bridge (:8095) — EXPLICIT-ONLY, never in the chain
import tts_kokoro   # local Kokoro-82M neural TTS — the guaranteed voice (CPU, no disk writes)
import vtt_client   # pure stdlib bridge to the VTT service (:8077)

_MAX_BYTES = 25 * 1024 * 1024        # 25 MB upload cap
_MAX_TTS_CHARS = 6000                # reject absurd /speak text early (the wrapper also caps at 4000)
# CORS locked to the observatory page origin (never a wildcard). Env-driven so the
# V2 suite (default web port 8131) is accepted; override via ALLOWED_ORIGINS.
_ORIGIN_PORT = os.environ.get("OBSERVATORY_PORT", "8131")
_ALLOWED_ORIGINS = (
    [o.strip() for o in os.environ["ALLOWED_ORIGINS"].split(",") if o.strip()]
    if os.environ.get("ALLOWED_ORIGINS")
    else [f"http://127.0.0.1:{_ORIGIN_PORT}", f"http://localhost:{_ORIGIN_PORT}"]
)

# TTS engines: kokoro is the GUARANTEED voice and the only implicit one. TTS-2 (2026-07-16) removed
# piper — kokoro-onnx matched its weight and beat its quality, so a second CPU engine was pure
# redundancy. (Upstream also went MIT -> GPL-3.0; that mattered while this repo was MIT and no
# longer does, so redundancy is the whole reason now -- see docs/architecture/voice.md.) Kokoro
# failing is an HONEST 502/503 rather than a silent demotion to a worse voice; the desktop app
# reports it as a failed reply (it has no substitute voice).
# CHATTERBOX is EXPLICIT-ONLY (docs/archive/PLAN_TTS_VOICE_SETTINGS.md D4): reachable only when a /speak
# names it in `engine` — it is NEVER in the implicit chain, because it needs its ~6.5 GB GPU
# server (head_animator/tts/start.sh) and that must never be hit by surprise.
# All wrappers share the same (available(), synthesize_wav()) contract.
_TTS_ENGINE = (os.environ.get("TTS_ENGINE", "kokoro") or "kokoro").strip().lower()
_ENGINES = {"kokoro": tts_kokoro, "chatterbox": tts_chatterbox}
_CHAIN_ENGINES = ("kokoro",)                     # the implicit pool — kokoro alone since TTS-2


def _engine_order():
    """CHAIN engine names in preference order: the configured one first, then any others. Since
    TTS-2 the pool is kokoro alone, so this is ["kokoro"] — the shape is kept because the /speak
    fallback loop and a future second CPU engine both read it. Chatterbox is deliberately absent —
    explicit-only, see _ENGINES."""
    primary = _TTS_ENGINE if _TTS_ENGINE in _CHAIN_ENGINES else "kokoro"
    return [primary] + [e for e in _CHAIN_ENGINES if e != primary]


def _engine_chain():
    """Ordered (name, module) for EVERY engine currently ``available()`` — used so /speak can fall
    back to the next engine if the preferred one fails AT SYNTH time (not just at availability)."""
    return [(name, _ENGINES[name]) for name in _engine_order() if _ENGINES[name].available()]


def _tts_engine():
    """The active engine (first available), or (preferred_name, None) if none — for /tts_health."""
    chain = _engine_chain()
    return chain[0] if chain else (_engine_order()[0], None)


def _engine_voice(name, mod):
    """The configured voice id for an engine (informational, for /tts_health)."""
    if mod is None:
        return None
    if name == "chatterbox":
        return None                                # its "voices" are head slugs; no single default
    return getattr(mod, "KOKORO_VOICE", None)


# ---- START-DISTORTION FIX (item 8): warm the configured voices at boot ------------------------
# Each per-head voice loads a cold ONNX model on its FIRST /speak (tts_kokoro._load, under lock).
# On the LOCAL lane that first synth fires the instant local-LLM
# inference finishes, so the cold model build + first synth run under CPU contention (measured
# ~1.3-1.6s extra vs a warm voice) — that is what garbles the start of speech, then it smooths out
# once the model is cached. Warming every configured voice at boot with a throwaway in-memory synth
# populates the caches BEFORE any user-audible speech, so the first real /speak is already warm.
_HEADS_DIR = Path(__file__).resolve().parent.parent / "head_animator" / "heads"
_WARM_TEXT = "Warming up the local voice."   # short, non-empty so it actually phonemizes to audio


def _head_voice(cfg, engine):
    """This head.json's ``voice`` id FOR ``engine`` — the per-engine map contract (the gallery
    writes ``{"kokoro": id, "chatterbox": id}``; an absent/empty entry means that engine's own
    default). Two OLDER shapes still load here too (this sidecar runs in its own venv and cannot
    import head_animator.heads.normalize_voice, so the read is duplicated, matching its upgrade
    rule): the flat ``{"engine": ..., "id": ...}`` pair, and the LEGACY flat string. A pair naming
    a CURRENT engine counts only for that engine; a pair naming no engine (or one that no longer
    exists) and a bare legacy string both have no real engine to credit, so they count for KOKORO
    — the always-available engine — same as head_animator.heads.normalize_voice. Anything else
    -> ""."""
    raw = cfg.get("voice")
    if isinstance(raw, str):
        voice_id = raw.strip()
        return voice_id if engine == "kokoro" and voice_id else ""
    if isinstance(raw, dict):
        if "engine" in raw or "id" in raw:
            legacy_engine = raw.get("engine")
            legacy_engine = legacy_engine.strip().lower() if isinstance(legacy_engine, str) else ""
            voice_id = raw.get("id")
            voice_id = voice_id.strip() if isinstance(voice_id, str) else ""
            if not voice_id:
                return ""
            owner = legacy_engine if legacy_engine in ("kokoro", "chatterbox") else "kokoro"
            return voice_id if owner == engine else ""
        v = raw.get(engine)
        return v.strip() if isinstance(v, str) else ""
    return ""


def _configured_voices(engine=""):
    """The per-head TTS voice ids configured in ``head_animator/heads/*/head.json`` for ``engine``
    (read-only, best-effort). Dedup, first-seen order; ``[]`` if the heads dir is absent/unreadable
    or engine is empty. These are exactly the voices /talk asks THIS engine for, so warming them
    covers every user-audible voice on the engine being warmed."""
    out = []
    engine = str(engine or "").strip().lower()
    if not engine:
        return out
    try:
        if not _HEADS_DIR.is_dir():
            return out
        for folder in sorted(p for p in _HEADS_DIR.iterdir() if p.is_dir()):
            cfg_path = folder / "head.json"
            if not cfg_path.is_file():
                continue
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            v = _head_voice(cfg, engine)
            if v and v not in out:
                out.append(v)
    except Exception:
        return out
    return out


def _warm_voices():
    """Pre-build the ACTIVE engine's model + each configured per-head voice's session with a
    throwaway in-memory synth (nothing played, nothing written to disk), so the FIRST user-audible
    /speak never pays the cold-load latency. Warms only the active engine (what /speak uses first);
    a voice whose model isn't on disk degrades to the default INSIDE the wrapper — harmless here.
    Best-effort and fully guarded: warming must never break boot or a request."""
    try:
        chain = _engine_chain()
        if not chain:
            return                                   # no engine installed -> nothing (and /speak 503s)
        name, mod = chain[0]                          # the engine /speak reaches first
        voices = [""]                                 # "" -> the engine's default model (always warm it)
        for v in _configured_voices(name):            # only the voices THIS engine is asked to speak
            if v not in voices:
                voices.append(v)
        for v in voices:
            try:
                mod.synthesize_wav(_WARM_TEXT, v or None)
            except Exception:
                pass                                  # a bad/absent voice is not fatal at boot
    except Exception:
        pass


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Warm the configured voices in a BACKGROUND thread at boot so the server binds and answers
    /health|/tts_health immediately — a blocking warm would delay the readiness probe and make a
    starting sidecar look down. Gated by ``$TTS_WARM`` (default on)."""
    flag = (os.environ.get("TTS_WARM", "1") or "1").strip().lower()
    if flag not in ("0", "false", "no", "off"):
        threading.Thread(target=_warm_voices, name="tts-warm", daemon=True).start()
    yield


app = FastAPI(title="holo-stt-sidecar", docs_url=None, redoc_url=None, lifespan=_lifespan)
# CORS restricted to the observatory page origin; the middleware also answers preflight OPTIONS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],   # GET for the HGC Gallery's /tts_catalog read
    allow_headers=["*"],
    expose_headers=["X-TTS-Engine"],            # so a caller can READ which engine really ran
)
# Host + Origin guard (voice/sidecar_guard.py, audit 2026-11-14): a foreign Host (DNS rebinding)
# is refused on every request, and an unsafe request whose Origin is not on the CORS list above is
# refused before it runs. Added AFTER CORSMiddleware so it runs before it (only the stateless
# _cap_body size check below, an @app.middleware registered later, runs earlier still).
app.add_middleware(SidecarGuard, allowed_origins=_ALLOWED_ORIGINS)
# nosniff / no-referrer / no framing / inert CSP on every response (audit item 7), wrapped around
# the WHOLE app: outside Starlette's ServerErrorMiddleware (its 500) and outside _cap_body (its
# 413), which both skipped the headers when this was an add_middleware() layer.
wrap_outermost(app, ResponseHeaders)


@app.middleware("http")
async def _cap_body(request: Request, call_next):
    """Reject an oversize upload by Content-Length BEFORE the multipart parser spools the whole
    body to disk (defense-in-depth; the in-handler read cap still covers chunked / no-length)."""
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > _MAX_BYTES:
        return JSONResponse({"ok": False, "error": "audio too large"}, status_code=413)
    return await call_next(request)


@app.get("/health")
async def health():
    return {"ok": True, "service": "holo-stt-sidecar", "vtt": vtt_client.VTT_TRANSCRIBE_URL}


@app.post("/transcribe")
async def transcribe(audio: UploadFile = File(...), engine: str = Form("")):
    """Save the uploaded blob to a temp file, transcribe via :8077, return ``{ok, text}``.

    Caps the body, checks the MIME, and ALWAYS removes the temp file in ``finally``."""
    ct = (audio.content_type or "").lower()
    if not (ct.startswith("audio/") or ct == "application/octet-stream"):
        return JSONResponse({"ok": False, "error": "expected audio/* upload"}, status_code=415)
    data = await audio.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        return JSONResponse({"ok": False, "error": "audio too large"}, status_code=413)
    if not data:
        return JSONResponse({"ok": False, "error": "empty audio"}, status_code=400)

    fd, path = tempfile.mkstemp(prefix="holo-rec-", suffix=".webm")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        result = await asyncio.to_thread(vtt_client.transcribe_path_result, path, engine=engine)
        return JSONResponse({
            "ok": True,
            "text": result["text"],
            "engine": result.get("engine") or "",
            "requested_engine": result.get("requested_engine") or "",
            "model": result.get("model") or "",
        })
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


@app.post("/warm_stt")
async def warm_stt(payload: dict = Body(...)):
    """Pre-load the given voice-IN ``engine`` (parakeet|nemotron) on :8077 ahead of
    the next /transcribe. The HoloChat Settings page calls this the instant the
    voice-engine selector changes, so a swap's cold model load happens BEFORE the
    user's next utterance instead of during it (where it can be slow enough to look
    like the sidecar is down). Fail-soft: always 200 with ``{ok, engine, error}`` —
    a genuine load failure (missing model / deps / CUDA) is reported, never raised."""
    engine = (payload or {}).get("engine")
    if not isinstance(engine, str) or not engine:
        return JSONResponse({"ok": False, "error": "engine required"}, status_code=400)
    result = await asyncio.to_thread(vtt_client.warm_engine, engine)
    return JSONResponse(result)


@app.get("/tts_health")
async def tts_health():
    """Report whether local neural voice-out is usable, per engine, and the IMPLICIT default
    engine (what an engine-less /speak gets — never the operator's selection)."""
    name, mod = _tts_engine()
    return {
        "ok": True,
        "engine": name,
        "available": mod is not None,
        "voice": _engine_voice(name, mod),
        "kokoro": tts_kokoro.available(),
        "chatterbox": tts_chatterbox.available(),   # explicit-only engine; here for the Settings UI
    }


@app.get("/tts_catalog")
async def tts_catalog():
    """Per-engine voice inventory for the Settings page (docs/archive/PLAN_TTS_VOICE_SETTINGS.md D5) —
    every list enumerated from what actually EXISTS (disk / the Chatterbox server), never a
    hardcoded list that rots. ``default`` is what an empty voice resolves to."""
    def entry(name, mod):
        try:
            avail = mod.available()
        except Exception:
            avail = False
        try:
            vs = mod.voices()
        except Exception:
            vs = []
        return {"available": avail, "default": _engine_voice(name, mod), "voices": vs}

    return {
        "ok": True,
        "active": _tts_engine()[0],
        "engines": {name: entry(name, mod) for name, mod in _ENGINES.items()},
    }


@app.post("/speak")
async def speak(payload: dict = Body(...)):
    """Synthesize ``{"text": ..., "voice": ...}`` -> ``audio/wav`` via the active local engine
    (Kokoro — the guaranteed voice). The optional per-head ``voice`` (§G-S4) lets each /talk lane
    speak in its own voice so two heads talking at once are distinguishable; with no explicit
    engine an unknown/absent voice degrades to the engine default (never a hard failure). An
    explicit ``engine`` WITH a voice is a per-head custom assignment and is never silently
    substituted — see the honest-failure rule below.

    503 if no engine is available (reported as a failed reply, never substituted); 204 for empty /
    no-audio text; 400 for a non-string body. Synthesis runs off the event loop (``asyncio.to_thread``)."""
    t0 = time.time()                                # request start — with the elapsed ms in the ring
                                                    # entry this is the SYNTH WINDOW, so two overlapping
                                                    # voices are readable straight off GET /speak_log.
    text = (payload or {}).get("text")
    if not isinstance(text, str):
        speak_log.record(started=t0, status=400, error="text must be a string")
        return JSONResponse({"ok": False, "error": "text must be a string"}, status_code=400)
    voice = (payload or {}).get("voice")
    if not isinstance(voice, str):
        voice = ""                                  # tolerate missing / null / non-string -> engine default
    lane = (payload or {}).get("lane")              # which /talk channel asked (agent|local); observability
    lane = lane.strip()[:16] if isinstance(lane, str) else ""   # only — never affects synthesis
    if len(text) > _MAX_TTS_CHARS:
        text = text[:_MAX_TTS_CHARS]
    # Optional explicit engine (plan D2): the Settings pick rides on every request. When it names
    # an available engine it is TRIED FIRST; the normal chain stays behind it as fallback, so a
    # user's pick can degrade but never hard-fail the reply. Absent/unknown -> exactly the old
    # chain. This is the ONLY door to chatterbox (explicit-only, D4).
    requested = (payload or {}).get("engine")
    requested = requested.strip().lower() if isinstance(requested, str) else ""
    # HONEST-FAILURE RULE (operator ruling 2026-07-16): an explicit engine + explicit VOICE pair —
    # a per-head custom assignment riding the request — must never be answered by a different
    # engine/voice. Such a request gets NO fallback chain behind it: if its engine is down or the
    # synth fails, the answer is a 502 naming exactly what broke (+ the same truth in speak_log),
    # not a silent substitution. Engine-only or voice-only requests keep the old degrade-never-
    # hard-fail chain byte-for-byte (speech never breaks where no specific voice was promised).
    pinned = bool(requested in _ENGINES and voice)
    chain = _engine_chain()
    if requested in _ENGINES and _ENGINES[requested].available():
        head = [(requested, _ENGINES[requested])]
        chain = head if pinned else head + [c for c in chain if c[0] != requested]
    elif pinned:
        err = ("%s is not available right now (its server may be down) — voice %r was NOT "
               "silently substituted" % (requested, voice))
        speak_log.record(started=t0, requested_engine=requested, voice=voice, lane=lane, text=text,
                         status=502, error=err)
        return JSONResponse({"ok": False, "error": err}, status_code=502)
    if not chain:
        speak_log.record(started=t0, requested_engine=requested, voice=voice, lane=lane, text=text,
                         status=503, error="no TTS engine available")
        return JSONResponse({"ok": False, "error": "no TTS engine available"}, status_code=503)
    # Try the first engine, then FALL BACK to the next available one if it fails AT SYNTH time
    # (e.g. Kokoro imports but its model/G2P assets aren't loadable) — 502 only if every engine
    # fails, so an ENGINE-LESS request never gets a stuck 502 while a working fallback exists.
    # (A pinned engine+voice never reaches this fallback — see the honest-failure rule.)
    last_err = None
    for name, mod in chain:
        try:
            wav = await asyncio.to_thread(mod.synthesize_wav, text, voice or None)
        except Exception as exc:
            last_err = "%s: %s" % (name, exc)
            continue
        if not wav:
            speak_log.record(started=t0, requested_engine=requested, ran_engine=name, voice=voice,
                             lane=lane, text=text, status=204, error=last_err or "")
            return Response(status_code=204)        # engine ran but produced no audio (empty text)
        # X-TTS-Engine: the engine that ACTUALLY ran (plan D2) — the page's mirror of the STT
        # "the transcript shows which engine ran" affordance, honest even after a fallback.
        # The ring gets the SAME truth (plus any error that made the pick degrade to this engine).
        speak_log.record(started=t0, requested_engine=requested, ran_engine=name, voice=voice,
                         lane=lane, text=text, status=200, error=last_err or "")
        return Response(content=wav, media_type="audio/wav", headers={"X-TTS-Engine": name})
    speak_log.record(started=t0, requested_engine=requested, voice=voice, lane=lane, text=text,
                     status=502, error=last_err or "synthesis failed")
    return JSONResponse({"ok": False, "error": last_err or "synthesis failed"}, status_code=502)


@app.get("/speak_log")
async def speak_log_route():
    """The last ``RING_MAX`` /speak requests — voice-out observability (in-memory, loopback only).

    Each entry names what was REQUESTED (engine/voice/lane), what actually RAN (post-fallback
    truth), the text's head + length, and the synth window (``ts`` + ``ms``) — so "two voices at
    once" is a question the log ANSWERS (overlapping windows / mismatched texts) instead of one
    the operator has to guess at. Same CORS as every other route on this sidecar."""
    items = speak_log.entries()
    return {"ok": True, "max": speak_log.RING_MAX, "count": len(items), "entries": items}
