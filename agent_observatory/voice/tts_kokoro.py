"""Kokoro TTS wrapper — text -> WAV bytes, fully local/offline. The GUARANTEED voice (TTS-2).

Rides ``kokoro-onnx`` (ONNX Runtime), NOT the ``kokoro`` torch package: same Kokoro-82M model and
voices, but no torch / CUDA / spaCy stack (~4.9 GB -> ~120 MB of assets) and cross-platform by
construction — ``espeakng-loader`` ships a prebuilt espeak-ng in the wheel, so there is no system
package and no G2P model to fetch. Two assets on disk do all the work:

  models/kokoro_onnx/kokoro-v1.0.onnx        the voice model — PURE FP32 (~310 MiB)
  models/kokoro_onnx/voices-v1.0.bin         every voice's style vector (an .npz zip, ~27 MB)

The model is fp32 and nothing else ships. The release's "fp16" file contains ZERO float16 tensors —
it is a mixed uint8/int8 quantized graph under an fp16 name (counted in this tree: 709 FLOAT, 128
UINT8, 100 INT8) — and a genuine fp16 graph produces all-NaN output on a host without AVX512-FP16.
The installer therefore counts this file's initializer dtypes on every install and REFUSES a
quantized/mixed artifact, because a checksum proves which bytes you got, never what they are. See
suite_control/assets.py's _kokoro_identity_defect.

Lazy-loads the ``Kokoro`` session ONCE (thread-safe) and synthesizes to an in-memory WAV (24 kHz
mono PCM16) — nothing is written to disk. Imported by ``stt_sidecar.py`` (the ``/speak`` route),
which lives under ``voice/`` (a sibling of ``observatory/``, NOT imported by ``app.py``) so it is
outside the observer's read-only self-check.

The heavy deps (``kokoro_onnx``, ``onnxruntime``, ``numpy``) are imported LAZILY inside the
functions — never at module top — so this byte-compiles + unit-tests where they're absent (the
muxing logic is covered with a fake Kokoro). The assets are fetched
at INSTALL time (``suitectl install --tier voice``); the runtime never downloads, so a missing asset
is an honest failure -> the sidecar 502/503s and the desktop app reports a failed reply.
Voice / language / speed / paths are
env-overridable.
"""
import importlib.util
import io
import os
import threading
import wave
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ASSETS = _HERE / "models" / "kokoro_onnx"

KOKORO_VOICE = os.environ.get("KOKORO_VOICE", "af_heart")   # natural American-English voice
KOKORO_LANG = os.environ.get("KOKORO_LANG", "a")            # 'a' = American English
# The install-provisioned assets (suite_control/assets.py writes exactly these paths).
KOKORO_MODEL = os.environ.get("KOKORO_MODEL", str(_ASSETS / "kokoro-v1.0.onnx"))
KOKORO_VOICES_FILE = os.environ.get("KOKORO_VOICES_FILE", str(_ASSETS / "voices-v1.0.bin"))
try:
    KOKORO_SPEED = float(os.environ.get("KOKORO_SPEED", "1") or "1")
except ValueError:
    KOKORO_SPEED = 1.0
# ONNX Runtime's CPU thread pool. Its default (0) spins one thread per LOGICAL cpu, and on the
# 48-thread Threadripper this suite runs on — under the box's normal load (a local LLM holding
# ~120 GB) — that made a 45-character reply take 1.88 s; 16 threads took 0.70 s (12: 0.80, 24:
# 0.90, 32: 1.30; measured 2026-10-20, talk-voice-live-pipeline-repair). Same model, same voice,
# same audio: only the scheduling changes. Small hosts keep the runtime default. KOKORO_THREADS
# overrides (0 = the runtime default).
try:
    KOKORO_THREADS = int(os.environ.get("KOKORO_THREADS", "") or (16 if (os.cpu_count() or 0) > 16 else 0))
except ValueError:
    KOKORO_THREADS = 0
SAMPLE_RATE = 24000                  # Kokoro emits 24 kHz mono float32
MAX_TEXT = 4000                      # hard cap a single spoken reply (the desktop app caps a reply below this)

# Kokoro's single-letter lang codes -> the espeak codes kokoro-onnx phonemizes with. The torch
# package took 'a'/'b'; keep accepting them (and the en-* aliases) so $KOKORO_LANG keeps working.
_LANG_MAP = {"a": "en-us", "b": "en-gb"}
_DEFAULT_ESPEAK_LANG = "en-us"

_kokoro = None                       # cached Kokoro session (builds an ONNX session — heavy)
_lock = threading.Lock()


def espeak_lang(lang: str = None) -> str:
    """The espeak language code to phonemize with. Maps Kokoro's 'a'/'b', passes an explicit espeak
    code (``en-us``, ``en-gb``, ...) through untouched, and falls back to American English."""
    raw = (lang if lang is not None else KOKORO_LANG) or ""
    raw = raw.strip().lower()
    if not raw:
        return _DEFAULT_ESPEAK_LANG
    if raw in _LANG_MAP:
        return _LANG_MAP[raw]
    return raw.replace("_", "-") if raw.startswith("en") else raw


def available() -> bool:
    """True if ``kokoro_onnx`` is importable AND both assets are on disk.

    Uses ``find_spec`` so it does NOT import onnxruntime / build the session on a health probe (the
    session is built lazily on the first synth). The DISK check matters: the package alone used to
    report "available" while the model was absent, so /speak picked Kokoro and then 502'd instead of
    reporting itself usable while it cannot speak — the health probe now tells the truth."""
    try:
        if importlib.util.find_spec("kokoro_onnx") is None:
            return False
        return Path(KOKORO_MODEL).is_file() and Path(KOKORO_VOICES_FILE).is_file()
    except Exception:
        return False


def voices() -> list:
    """Voice ids actually INSTALLED, sorted — the style-vector names inside the voices file.

    That file is an ``.npz`` (a plain zip of ``<voice>.npy`` members), so the ids are read with
    stdlib ``zipfile``: disk-only, never imports numpy/onnxruntime and never touches the network,
    so the sidecar's /tts_catalog can call it on every Settings render. ``[]`` when the file isn't
    there."""
    import zipfile
    try:
        with zipfile.ZipFile(KOKORO_VOICES_FILE) as zf:
            return sorted(
                name[:-4] for name in zf.namelist() if name.endswith(".npy")
            )
    except Exception:
        return []


def _load():
    global _kokoro
    if _kokoro is not None:
        return _kokoro
    with _lock:
        if _kokoro is None:
            model, voices_file = Path(KOKORO_MODEL), Path(KOKORO_VOICES_FILE)
            # Fail CLOSED on a missing asset: the runtime never downloads (the install provisions
            # these), so raising here is what makes /speak fail honestly. kokoro-onnx
            # would raise FileNotFoundError itself, but its message points at a wget command — ours
            # names the installer the suite actually uses.
            for path, what in ((model, "model"), (voices_file, "voices file")):
                if not path.is_file():
                    raise RuntimeError(
                        f"kokoro-onnx {what} missing at {path}; run "
                        f"`suitectl install --tier voice` to provision it — refusing to download "
                        f"at synth time"
                    )
            from kokoro_onnx import Kokoro          # heavy (onnxruntime); lazy import
            # espeak-ng resolves from the espeakng-loader wheel (no system package, no config).
            # (a kokoro-onnx without `from_session` builds its own default-threaded session)
            if KOKORO_THREADS > 0 and callable(getattr(Kokoro, "from_session", None)):
                import onnxruntime as ort
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = KOKORO_THREADS
                providers = [os.environ.get("ONNX_PROVIDER") or "CPUExecutionProvider"]   # as Kokoro() does
                session = ort.InferenceSession(str(model), opts, providers=providers)
                _kokoro = Kokoro.from_session(session, str(voices_file))
            else:
                _kokoro = Kokoro(str(model), str(voices_file))
    return _kokoro


def _resolve_voice(voice: str = None) -> str:
    """The voice id to synthesize with: the per-head request when its style vector is installed,
    else the configured default (``KOKORO_VOICE``). A per-head voice that isn't in the voices file
    degrades to the default instead of failing the whole ``/speak`` (§G-S4) — kokoro-onnx would
    otherwise assert on an unknown id."""
    name = (voice or "").strip()
    if name and name in voices():
        return name
    return KOKORO_VOICE


def _render(kokoro, text, voice, np):
    """Run one synth and return the float audio (empty array when it produced none)."""
    audio, _rate = kokoro.create(text, voice=voice, speed=KOKORO_SPEED, lang=espeak_lang())
    if audio is None:
        return np.zeros(0, dtype=np.float32)
    return np.asarray(audio, dtype=np.float32).reshape(-1)


def synthesize_wav(text: str, voice: str = None) -> bytes:
    """Synthesize ``text`` -> WAV bytes (24 kHz mono PCM16) in the given ``voice`` (a Kokoro voice
    id; falls back to the default if that voice can't be loaded). Blocking — caller should use
    ``asyncio.to_thread``. Returns ``b""`` for empty / no-audio text (caller -> 204)."""
    text = (text or "").strip()[:MAX_TEXT]
    if not text:
        return b""
    import numpy as np                          # lazy (kokoro-onnx dep); present in the sidecar venv
    kokoro = _load()
    use_voice = _resolve_voice(voice)           # §G-S4 per-head voice (empty/unknown -> default)
    try:
        au = _render(kokoro, text, use_voice, np)
    except Exception:
        # A per-head voice the engine still rejects must not fail the whole /speak — degrade to the
        # default voice. Re-raise if the DEFAULT itself failed (a real engine fault).
        if use_voice == KOKORO_VOICE:
            raise
        au = _render(kokoro, text, KOKORO_VOICE, np)
    if not au.size:
        return b""
    pcm = (np.clip(au, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm)
    data = buf.getvalue()
    return data if len(data) > 44 else b""     # < a full RIFF header == no audio
