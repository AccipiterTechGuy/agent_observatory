"""Chatterbox TTS adapter — text -> WAV bytes via the local Chatterbox server (:8095).

Same module contract as ``tts_kokoro`` (``available()`` +
``synthesize_wav(text, voice) -> wav bytes``) so ``stt_sidecar.py`` can route to it like any
other engine — but Chatterbox is EXPLICIT-ONLY (plan D4): it is never part of the implicit
implicit kokoro chain, because reaching it means a ~6.5 GB GPU server must be running
(``head_animator/tts/start.sh``) and that must never happen by surprise. The sidecar only
sends here when a request names ``engine: "chatterbox"`` (the desktop app does, when the
operator selected Chatterbox).

``voice`` here is a HEAD SLUG (``heads/<slug>/voice/ref.wav``), not a model id — the server
resolves it; an unknown/absent slug uses the server's default behavior. stdlib urllib only:
this module must not add dependencies to the sidecar venv.
"""
import json
import os
import time
import urllib.error
import urllib.request

CHATTERBOX_URL = os.environ.get("CHATTERBOX_URL", "http://127.0.0.1:8095").rstrip("/")
MAX_TEXT = 4000                      # mirror the other engines' per-reply cap
_HEALTH_TIMEOUT_S = 0.5              # health must stay cheap — it rides on /tts_health probes
_HEALTH_TTL_S = 5.0                  # cache so a burst of probes is one socket, not many
_SYNTH_TIMEOUT_S = 120               # long lines at RTF ~1.3 (original) need real headroom

_health_cache = {"t": 0.0, "ok": False}


def available() -> bool:
    """True when the Chatterbox server answers ``GET /health`` with ok — cached ``_HEALTH_TTL_S``.

    The server is started manually by the operator; down simply means unavailable (the Settings
    page shows it greyed, /speak degrades to the normal chain) — never an error."""
    now = time.monotonic()
    if now - _health_cache["t"] < _HEALTH_TTL_S:
        return _health_cache["ok"]
    ok = False
    try:
        with urllib.request.urlopen(CHATTERBOX_URL + "/health", timeout=_HEALTH_TIMEOUT_S) as resp:
            ok = resp.status == 200 and bool(json.loads(resp.read() or b"{}").get("ok"))
    except Exception:
        ok = False
    _health_cache.update(t=now, ok=ok)
    return ok


def voices() -> list:
    """Head slugs the server can speak as (its ``/voices`` inventory), ``[]`` when down/odd —
    used by the sidecar's ``/tts_catalog`` so the Settings page lists only real voices."""
    try:
        with urllib.request.urlopen(CHATTERBOX_URL + "/voices", timeout=2) as resp:
            data = json.loads(resp.read() or b"{}")
    except Exception:
        return []
    out = []
    for v in data.get("voices") or []:
        # Real shape (server.py list_voices): {"head": slug, "has_ref": bool, ...} — only a head
        # WITH a reference clip is speakable. Tolerate a bare string entry as always-offerable.
        name = v.get("head") if isinstance(v, dict) else v
        if isinstance(name, str) and name and (not isinstance(v, dict) or v.get("has_ref")):
            out.append(name)
    return out


def synthesize_wav(text: str, voice: str = None) -> bytes:
    """Synthesize ``text`` -> WAV bytes through ``POST /tts``. Blocking — the sidecar calls it
    via ``asyncio.to_thread`` like every engine. Returns ``b""`` for empty text (caller -> 204);
    raises on server/transport errors (the sidecar's /speak converts that into chain fallback).

    ``chunk`` is always on: the eval (docs/TTS_ZERO_SHOT_EVAL.md) showed unchunked long text is
    where turbo collapses, and chunking is a no-op for short lines."""
    text = (text or "").strip()[:MAX_TEXT]
    if not text:
        return b""
    payload = {"text": text, "chunk": True}
    if (voice or "").strip():
        payload["voice"] = voice.strip()
    req = urllib.request.Request(
        CHATTERBOX_URL + "/tts",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=_SYNTH_TIMEOUT_S) as resp:
        body = resp.read()
    return body if len(body) > 44 else b""       # < a full RIFF header == no audio
