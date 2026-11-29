"""Chatterbox zero-shot TTS server — the voice stage of the talking-avatar pipeline.

    text -> [this server] -> 24 kHz mono WAV -> Rhubarb lip sync -> three.js morph head

Serves BOTH English Chatterbox models from Resemble AI (both MIT):

    original   ResembleAI/chatterbox        0.5B   chatterbox.tts.ChatterboxTTS
    turbo      ResembleAI/chatterbox-turbo  350M   chatterbox.tts_turbo.ChatterboxTurboTTS

Both are DUAL-MOUNTED: each is loaded once and stays resident, and every request picks its
model by name (``"model": "turbo"``). No process restart, no engine hot-swap — the eval
compares them back-to-back and the avatar can use a different model per use (see README).

Voices are ZERO-SHOT CLONES from a reference clip — no training. The per-head contract is

    heads/<slug>/voice/ref.wav     10-20 s of clean English speech (gitignored, never committed)
    heads/<slug>/voice/voice.json  optional per-head generation defaults

so ``{"text": "...", "voice": "lumencore"}`` speaks in that head's voice.

Output is ALWAYS 24 kHz mono PCM-16 WAV — the pipeline contract. Both models already emit
24 kHz (``S3GEN_SR``); anything else is resampled rather than trusted.

Runs on 127.0.0.1 only. Port 8095 by default (a free port — see README for the taken list).
The GPU is SHARED with live services (llama-server, the VTT sidecar), so generation is
serialized under one lock and models can be dropped at runtime via POST /unload.

Run:  bash tts/start.sh          (or: CHATTERBOX_PORT=8095 python tts/server.py)
"""

from __future__ import annotations

import functools
import io
import logging
import os
import re
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import numpy as np
import soundfile as sf
import torch
import torchaudio
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from platform_support import (DeviceLoadError, OfflineCacheMissError, device_load_error,
                              is_device_error, offline_load_error, pick_device,
                              runtime_offline)
from pydantic import BaseModel, Field

log = logging.getLogger("chatterbox_server")

# The pipeline contract: Rhubarb + the three.js head consume 24 kHz mono.
TARGET_SR = 24000

# Turbo's documented failure point — it starts hallucinating on very long inputs.
# We do NOT silently clamp (the eval has to measure the real behaviour); we warn, and
# callers can opt into sentence chunking.
TURBO_SAFE_CHARS = 350

MODELS = ("original", "turbo")
ModelName = Literal["original", "turbo"]

_HERE = Path(__file__).resolve().parent
HEADS_DIR = Path(os.environ.get("HEAD_ANIMATOR_HEADS", _HERE.parent / "heads"))

_lock = threading.Lock()  # one GPU, one generation at a time
_models: dict[str, Any] = {}


# --------------------------------------------------------------------------- models


@functools.lru_cache(maxsize=1)
def _device() -> str:
    """cuda -> mps (macOS only) -> cpu — honest per platform (ledger #17).

    Cached so the choice is made once, the cpu RTF warning logs once, and /health
    reports the same device generation actually runs on.
    """
    device, warning = pick_device(torch)
    if warning:
        log.warning("%s", warning)
    return device


def load_model(name: str):
    """Load a model into VRAM (idempotent). Returns the live model object.

    The runtime is OFFLINE by default (HF_HUB_OFFLINE=1 in the spawned env): weights
    come from the repo cache the installer warmed. A cache miss therefore fails HERE,
    honestly and immediately, instead of silently downloading multi-GB weights —
    ``suitectl install --tier gpu-tts`` is the fix, ``CHATTERBOX_ONLINE=1`` the
    explicit opt-back-in to downloads.
    """
    if name not in MODELS:
        raise HTTPException(400, f"unknown model {name!r} (have: {', '.join(MODELS)})")
    if name in _models:
        return _models[name]
    t0 = time.perf_counter()
    try:
        if name == "original":
            from chatterbox.tts import ChatterboxTTS

            model = ChatterboxTTS.from_pretrained(device=_device())
        else:
            from chatterbox.tts_turbo import ChatterboxTurboTTS

            model = ChatterboxTurboTTS.from_pretrained(device=_device())
    except Exception as exc:
        if is_device_error(exc):
            raise device_load_error(name, _device(), exc) from exc
        if runtime_offline():
            raise offline_load_error(name, exc) from exc
        raise
    _models[name] = model
    log.info("loaded %s in %.1fs (sr=%d)", name, time.perf_counter() - t0, model.sr)
    return model


def unload_model(name: str) -> bool:
    """Drop a model and give the VRAM back — the GPU is shared with live services."""
    model = _models.pop(name, None)
    if model is None:
        return False
    del model
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    return True


# ----------------------------------------------------------------------------- vram


def gpu_stats() -> dict:
    """VRAM as the whole box sees it (nvidia-smi) and as this process sees it (torch)."""
    out: dict[str, Any] = {"device": _device(), "loaded": sorted(_models)}
    if not torch.cuda.is_available():
        return out
    out["torch_allocated_mib"] = round(torch.cuda.memory_allocated() / 2**20, 1)
    out["torch_reserved_mib"] = round(torch.cuda.memory_reserved() / 2**20, 1)
    try:
        q = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total,memory.used,memory.free",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True,
        )
        total, used, free = (int(x) for x in q.stdout.strip().split(", "))
        out |= {"gpu_total_mib": total, "gpu_used_mib": used, "gpu_free_mib": free}
    except Exception as exc:  # nvidia-smi missing/slow — not fatal
        out["nvidia_smi_error"] = str(exc)
    return out


# --------------------------------------------------------------------------- voices


def voice_dir(slug: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", slug):
        raise HTTPException(400, f"bad head slug {slug!r}")
    return HEADS_DIR / slug / "voice"


def ref_for(slug: str) -> Path:
    ref = voice_dir(slug) / "ref.wav"
    if not ref.is_file():
        raise HTTPException(
            404,
            f"head {slug!r} has no voice reference at {ref} — drop a 10-20s clean English "
            f"clip there (see tts/README.md) or run: python tts/voice_tool.py standin --head " + slug,
        )
    return ref


def head_defaults(slug: str) -> dict:
    """Optional per-head generation defaults (heads/<slug>/voice/voice.json)."""
    cfg = voice_dir(slug) / "voice.json"
    if not cfg.is_file():
        return {}
    import json

    try:
        data = json.loads(cfg.read_text())
    except json.JSONDecodeError as exc:
        raise HTTPException(500, f"{cfg} is not valid JSON: {exc}") from exc
    allowed = {"model", "exaggeration", "cfg_weight", "temperature"}
    return {k: v for k, v in data.items() if k in allowed}


def list_voices() -> list[dict]:
    voices = []
    if not HEADS_DIR.is_dir():
        return voices
    for head in sorted(p for p in HEADS_DIR.iterdir() if p.is_dir()):
        ref = head / "voice" / "ref.wav"
        entry: dict[str, Any] = {"head": head.name, "has_ref": ref.is_file()}
        if entry["has_ref"]:
            try:
                info = sf.info(str(ref))
                entry |= {
                    "ref_seconds": round(info.duration, 2),
                    "ref_sr": info.samplerate,
                    "ref_channels": info.channels,
                }
            except Exception as exc:
                entry["ref_error"] = str(exc)
            entry |= head_defaults(head.name)
        voices.append(entry)
    return voices


# ----------------------------------------------------------------------- generation


def _chunks(text: str, budget: int) -> list[str]:
    """Split on sentence boundaries into pieces under `budget` chars (never mid-word)."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]
    out: list[str] = []
    for sentence in sentences:
        while len(sentence) > budget:  # a single monster sentence — break on a space
            cut = sentence.rfind(" ", 0, budget)
            cut = cut if cut > 0 else budget
            out.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if not sentence:
            continue
        if out and len(out[-1]) + 1 + len(sentence) <= budget:
            out[-1] = f"{out[-1]} {sentence}"
        else:
            out.append(sentence)
    return out or [text.strip()]


def to_pipeline_wav(wav: torch.Tensor, sr: int) -> tuple[np.ndarray, float]:
    """Model output -> the pipeline contract: 24 kHz, mono, float32 in [-1, 1]."""
    if sr != TARGET_SR:
        wav = torchaudio.functional.resample(wav, sr, TARGET_SR)
    audio = wav.detach().cpu().float()
    if audio.ndim > 1:  # (channels, samples) -> mono
        audio = audio.mean(dim=0)
    audio = audio.squeeze().numpy()
    peak = float(np.abs(audio).max()) if audio.size else 0.0
    if peak > 1.0:  # never ship a clipped WAV
        audio = audio / peak
    return audio, len(audio) / TARGET_SR


def generate_wav(req: "TTSRequest") -> tuple[bytes, dict]:
    """text -> 24 kHz mono PCM-16 WAV bytes + timing/VRAM metadata."""
    defaults = head_defaults(req.voice) if req.voice else {}
    # Turbo is the default because the eval says so, not because it is smaller: it beat
    # Original on intelligibility (0.8% vs 2.0% WER), on voice stability, on speed (RTF 2.5
    # vs 1.3), and above all on short interjections, where Original invents words 70% of the
    # time. See docs/TTS_ZERO_SHOT_EVAL.md. Ask for "original" explicitly for 500+ char
    # passages you are not going to chunk.
    model_name = req.model or defaults.get("model") or "turbo"
    if model_name not in MODELS:
        raise HTTPException(400, f"unknown model {model_name!r} (have: {', '.join(MODELS)})")

    if req.ref_path:
        ref = Path(req.ref_path)
        if not ref.is_file():
            raise HTTPException(404, f"ref_path not found: {ref}")
    elif req.voice:
        ref = ref_for(req.voice)
    else:
        raise HTTPException(400, "give a 'voice' (head slug) or a 'ref_path'")

    text = req.text.strip()
    if not text:
        raise HTTPException(400, "text is empty")

    # Only pass params the caller actually set — Original and Turbo have DIFFERENT
    # defaults (turbo: exaggeration=0.0, cfg_weight=0.0) and we must not cross them.
    kwargs = {}
    for key in ("exaggeration", "cfg_weight", "temperature"):
        value = getattr(req, key)
        if value is None:
            value = defaults.get(key)
        if value is not None:
            kwargs[key] = value

    pieces = _chunks(text, req.chunk_chars) if req.chunk else [text]

    with _lock:  # one GPU, shared with live services
        model = load_model(model_name)
        if req.seed is not None:
            torch.manual_seed(req.seed)
            if torch.cuda.is_available():
                torch.cuda.manual_seed_all(req.seed)
        if torch.cuda.is_available():
            torch.cuda.reset_peak_memory_stats()

        t0 = time.perf_counter()
        segments = []
        for piece in pieces:
            wav = model.generate(piece, audio_prompt_path=str(ref), **kwargs)
            audio, _ = to_pipeline_wav(wav, model.sr)
            segments.append(audio)
        gen_seconds = time.perf_counter() - t0

        peak_mib = (
            round(torch.cuda.max_memory_allocated() / 2**20, 1)
            if torch.cuda.is_available() else None
        )

    if len(segments) > 1:  # a short breath between chunks, not a hard splice
        gap = np.zeros(int(0.12 * TARGET_SR), dtype=np.float32)
        audio = np.concatenate([s for seg in segments for s in (seg, gap)][:-1])
    else:
        audio = segments[0]

    buf = io.BytesIO()
    sf.write(buf, audio, TARGET_SR, subtype="PCM_16", format="WAV")

    audio_seconds = len(audio) / TARGET_SR
    meta = {
        "model": model_name,
        "sr": TARGET_SR,
        "channels": 1,
        "chars": len(text),
        "chunks": len(pieces),
        "gen_seconds": round(gen_seconds, 3),
        "audio_seconds": round(audio_seconds, 3),
        # realtime factor: audio produced per second of compute (>1 = faster than realtime)
        "rtf": round(audio_seconds / gen_seconds, 2) if gen_seconds > 0 else None,
        "peak_vram_mib": peak_mib,
        "ref": str(ref),
    }
    if model_name == "turbo" and not req.chunk and len(text) > TURBO_SAFE_CHARS:
        meta["warning"] = (
            f"{len(text)} chars is past turbo's {TURBO_SAFE_CHARS}-char safe limit; expect "
            f"hallucination/truncation. Pass chunk=true to split on sentence boundaries."
        )
    return buf.getvalue(), meta


# ------------------------------------------------------------------------------ api


class TTSRequest(BaseModel):
    text: str
    voice: str | None = Field(None, description="head slug -> heads/<slug>/voice/ref.wav")
    ref_path: str | None = Field(None, description="explicit reference clip (overrides voice)")
    model: ModelName | None = None
    exaggeration: float | None = None
    cfg_weight: float | None = None
    temperature: float | None = None
    seed: int | None = Field(None, description="set for reproducible generation")
    chunk: bool = Field(False, description="split long text on sentence boundaries")
    chunk_chars: int = Field(TURBO_SAFE_CHARS, ge=80, le=2000)


@asynccontextmanager
async def lifespan(_: FastAPI):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    preload = [m for m in os.environ.get("CHATTERBOX_PRELOAD", "original,turbo").split(",") if m.strip()]
    for name in preload:
        try:
            load_model(name.strip())
        except OfflineCacheMissError:
            # The honest fail-fast (P3): with an offline runtime and no usable local
            # weights, refusing to start beats a server that 500s every request —
            # and infinitely beats silently downloading GBs.
            log.exception("preload of %s refused — startup aborted", name)
            raise
        except DeviceLoadError as exc:
            # installed weights, unusable device (e.g. CUDA out of memory): starting a server
            # that answers health but fails every request would read as "ready"
            log.error("preload of %s failed on the device — startup aborted: %s", name, exc)
            raise
        except Exception:
            log.exception("preload of %s failed — it will load lazily on first request", name)
    log.info("ready — %s", gpu_stats())
    yield


app = FastAPI(title="Chatterbox zero-shot TTS", version="1.0", lifespan=lifespan)


@app.get("/health")
def health() -> dict:
    return {
        "ok": True,
        "device": _device(),
        "offline": runtime_offline(),
        "sr": TARGET_SR,
        "models_available": list(MODELS),
        "models_loaded": sorted(_models),
        "heads_dir": str(HEADS_DIR),
    }


@app.get("/vram")
def vram() -> dict:
    return gpu_stats()


@app.get("/voices")
def voices() -> dict:
    return {"heads_dir": str(HEADS_DIR), "voices": list_voices()}


@app.post("/load/{model}")
def load(model: str) -> dict:
    with _lock:
        load_model(model)
    return {"ok": True, "loaded": sorted(_models), "vram": gpu_stats()}


@app.post("/unload/{model}")
def unload(model: str) -> dict:
    with _lock:
        dropped = unload_model(model)
    return {"ok": True, "dropped": dropped, "loaded": sorted(_models), "vram": gpu_stats()}


@app.post("/gc")
def gc() -> dict:
    """Hand torch's cached (but unused) VRAM back to the GPU, keeping the models loaded.

    Long generations make torch's caching allocator reserve a big working set and hold it.
    That is not a leak — `torch_allocated` stays flat — but on a GPU shared with live
    services the reservation is still memory nobody else can have. This drops it.
    """
    with _lock:
        before = gpu_stats()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        after = gpu_stats()
    return {"ok": True, "before": before, "after": after,
            "freed_mib": round(before.get("torch_reserved_mib", 0)
                               - after.get("torch_reserved_mib", 0), 1)}


def _header_safe(value: object) -> str:
    """HTTP headers are latin-1. Anything else here 500s the request AFTER the audio was
    generated — a smart quote or an em-dash in a message must never cost us a generation."""
    return str(value).encode("latin-1", "replace").decode("latin-1")


@app.post("/tts")
def tts(req: TTSRequest) -> Response:
    wav_bytes, meta = generate_wav(req)
    headers = {f"x-{k.replace('_', '-')}": _header_safe(v)
               for k, v in meta.items() if v is not None}
    return Response(content=wav_bytes, media_type="audio/wav", headers=headers)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("CHATTERBOX_HOST", "127.0.0.1"),
        port=int(os.environ.get("CHATTERBOX_PORT", "8095")),
        log_level="info",
    )
