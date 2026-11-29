"""Nemotron ASR engine - NVIDIA Nemotron 3.5 ASR via NeMo on CUDA.

This is the GPU/NeMo comparison engine for the HoloChat voice path. It mirrors
vtt.parakeet's fail-soft shape: NeMo and torch are soft-imported, the model
directory is resolved lazily, and a clear NemotronUnavailable exception carries
the real reason for the router/server to report honestly (there is no fallback
engine) instead of crashing the whole transcript.

The default checkpoint is the already-downloaded local model:
  /home/user/models/nemotron-asr/nemotron-3.5-asr-streaming-0.6b

Override it with --nemotron-model-dir or VTT_NEMOTRON_DIR. The module never
downloads or copies model weights into this repo.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from .util import log

_DEFAULT_MODEL_DIR = Path("/home/user/models/nemotron-asr/nemotron-3.5-asr-streaming-0.6b")
_MODEL_ID = "nvidia/nemotron-3.5-asr-streaming-0.6b"
_CACHE: dict = {}


class NemotronUnavailable(Exception):
    """Raised when Nemotron cannot run in this environment."""


class Seg:
    """The shared vtt Segment shape for the existing writers."""
    __slots__ = ("start", "end", "text", "words", "avg_logprob", "no_speech_prob")

    def __init__(self, start: float, end: float, text: str, words=None) -> None:
        self.start = start
        self.end = end
        self.text = text
        self.words = words
        self.avg_logprob = None
        self.no_speech_prob = None


class Info:
    """The shared vtt info shape for write_transcript()."""
    __slots__ = ("language", "language_probability", "duration", "model_label")

    def __init__(self, language: str = "en", duration=None,
                 model_label: str = "nemotron-3.5-asr-streaming-0.6b") -> None:
        self.language = language
        self.language_probability = None
        self.duration = duration
        self.model_label = model_label


def _resolve_model_dir(opts) -> Path:
    """The Nemotron model directory: explicit opt > env > default."""
    override = getattr(opts, "nemotron_model_dir", None) or os.environ.get("VTT_NEMOTRON_DIR")
    return Path(override).expanduser() if override else _DEFAULT_MODEL_DIR


def _resolve_checkpoint(model_dir: Path) -> Path:
    """Return the local .nemo checkpoint, raising a clear hint if it is absent."""
    if not model_dir.is_dir():
        raise NemotronUnavailable(
            f"nemotron: model dir not found: {model_dir} - pass --nemotron-model-dir "
            "or set VTT_NEMOTRON_DIR")
    matches = sorted(model_dir.glob("*.nemo"))
    if not matches:
        raise NemotronUnavailable(
            f"nemotron: no .nemo checkpoint found in {model_dir} - expected the "
            "downloaded nemotron-3.5-asr-streaming-0.6b bundle")
    preferred = [p for p in matches if "nemotron" in p.name.lower()]
    return preferred[0] if preferred else matches[0]


def warm(opts) -> None:
    """Pre-load the NeMo model for `opts` into `_nemo_model`'s cache without
    transcribing anything, so a later transcribe() for the same checkpoint is
    instant. Raises NemotronUnavailable on failure — same shape as
    transcribe(), so a caller can surface the real reason (missing checkpoint,
    torch/NeMo not installed, CUDA unavailable, ...)."""
    model_dir = _resolve_model_dir(opts)
    checkpoint = _resolve_checkpoint(model_dir)
    _nemo_model(checkpoint, opts)


def _nemo_model(checkpoint: Path, opts):
    """Load the NeMo ASRModel once on CUDA."""
    device_name = "cuda"
    key = (str(checkpoint), device_name)
    if key in _CACHE:
        return _CACHE[key]

    try:
        import torch
    except Exception as exc:
        raise NemotronUnavailable(
            "nemotron: torch is not installed - use an isolated NeMo venv or install "
            "the production Nemotron deps") from exc
    try:
        import nemo.collections.asr as nemo_asr
    except Exception as exc:
        raise NemotronUnavailable(
            "nemotron: nemo_toolkit[asr] is not installed - install NVIDIA NeMo "
            "before selecting engine=nemotron") from exc

    if not torch.cuda.is_available():
        raise NemotronUnavailable("nemotron: CUDA is not available to torch")

    log(f"loading nemotron model={checkpoint.name} device=cuda")
    try:
        device = torch.device(device_name)
        # Restore on CPU first to avoid a CUDA state-dict load spike. The local
        # 3090 often has a resident LLM, so move only the eval model to GPU.
        model = nemo_asr.models.ASRModel.restore_from(
            restore_path=str(checkpoint), map_location=torch.device("cpu"))
        try:
            model.half()
        except Exception as exc:
            log(f"nemotron: fp16 conversion skipped ({exc})")
        model.to(device)
        model.eval()
    except Exception as exc:
        raise NemotronUnavailable(f"nemotron: could not load NeMo checkpoint ({exc})") from exc

    _CACHE[key] = model
    return model


def _decode_16k_mono(media: Path):
    """Decode ANY container (webm/opus, mp4, wav, ...) to 16 kHz mono float samples with the
    vtt-owned PyAV decoder. The ONE decode door in this module: both the duration probe and
    the NeMo transcode go through it, so they can never disagree about what a clip is."""
    from vtt.audio_decode import decode_audio

    return decode_audio(str(media), sampling_rate=16000)


def _duration_s(media: Path):
    """Best-effort clip duration via the shared vtt PyAV audio decoder."""
    try:
        return len(_decode_16k_mono(media)) / 16000.0
    except Exception:
        return None


def _target_lang(opts) -> str:
    lang = (getattr(opts, "language", None) or "en").strip()
    if not lang:
        return "en"
    if lang.lower() in ("en", "english"):
        return "en-US"
    return lang


def _accepts_kwargs(fn) -> tuple[set[str], bool]:
    try:
        import inspect

        sig = inspect.signature(fn)
        params = sig.parameters
        names = set(params)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        return names, has_var_kw
    except Exception:
        return set(), True


def _transcribe_raw(model, media: Path, target_lang: str):
    """Call NeMo's transcribe API across current and older signatures."""
    names, has_var_kw = _accepts_kwargs(model.transcribe)

    def allowed(name: str) -> bool:
        return has_var_kw or name in names

    extra = {}
    override_config = _prompt_override_config(target_lang)
    if override_config is not None and allowed("override_config"):
        extra["override_config"] = override_config
    for key, value in (
        ("batch_size", 1),
        ("return_hypotheses", False),
        ("num_workers", 0),
        ("verbose", False),
        ("target_lang", target_lang),
    ):
        if key == "target_lang" and override_config is not None:
            continue
        if allowed(key):
            extra[key] = value

    media_arg_names = ("audio", "paths2audio_files", "audio_files")
    for arg_name in media_arg_names:
        if allowed(arg_name):
            try:
                return model.transcribe(**{arg_name: [str(media)]}, **extra)
            except TypeError:
                pass

    try:
        return model.transcribe([str(media)], **extra)
    except TypeError:
        # Last-resort compatibility path for older NeMo builds that reject the
        # streaming-specific keyword arguments.
        if any(k in extra for k in ("target_lang", "att_context_size", "strip_lang_tags")):
            slim = {k: v for k, v in extra.items()
                    if k not in ("target_lang", "att_context_size", "strip_lang_tags")}
            return model.transcribe([str(media)], **slim)
        raise


def _prompt_override_config(target_lang: str):
    """Build the prompt-aware NeMo override config when this model class is present."""
    try:
        from nemo.collections.asr.models.rnnt_bpe_models_prompt import RNNTPromptTranscribeConfig

        return RNNTPromptTranscribeConfig(
            use_lhotse=False,
            batch_size=1,
            return_hypotheses=False,
            num_workers=0,
            verbose=False,
            target_lang=target_lang,
        )
    except Exception:
        return None


def _first_prediction(raw):
    """Extract the first prediction from NeMo's version-dependent return types."""
    if raw is None:
        return None
    if isinstance(raw, tuple) and raw:
        raw = raw[0]
    if isinstance(raw, list):
        return raw[0] if raw else None
    return raw


def _prediction_text(pred) -> str:
    """Normalize strings, dicts, and NeMo Hypothesis objects to plain text."""
    pred = _first_prediction(pred)
    if pred is None:
        return ""
    if isinstance(pred, str):
        return _clean_text(pred)
    if isinstance(pred, dict):
        for key in ("text", "pred_text", "hypothesis"):
            if pred.get(key):
                return _clean_text(str(pred[key]))
        return ""
    # A recognised hypothesis whose transcript is EMPTY is a real result — "nothing was heard" —
    # not an unknown object. Testing `if value:` alone treated '' as "attribute absent" and fell
    # through to str(pred), which printed the whole NeMo Hypothesis repr into the chat as if the
    # user had said it (live 2026-07-19 /talk: "Hypothesis(score=0.0, y_sequence=tensor([]...",
    # text=''). Prefer the first NON-empty attribute, but once any known attribute is PRESENT the
    # answer is that attribute's value — empty included. Only a genuinely foreign object, carrying
    # none of these, may fall back to its string form.
    known_attr_present = False
    for attr in ("text", "pred_text", "hypothesis"):
        value = getattr(pred, attr, None)
        if value:
            return _clean_text(str(value))
        if value is not None:
            known_attr_present = True
    if known_attr_present:
        return ""
    return _clean_text(str(pred))


_LANG_TAG_RE = re.compile(r"\s*<[-A-Za-z]{2,8}(?:[-_][A-Za-z0-9]{2,8})?>\s*$")


def _clean_text(text: str) -> str:
    """Strip NeMo language tags and normalize whitespace."""
    text = _LANG_TAG_RE.sub("", text.strip())
    return " ".join(text.split())


def _is_wav(media: Path) -> bool:
    """True if the file's BYTES are a RIFF/WAVE container — the suffix is not evidence.

    The mic clip the STT sidecar hands us is named ``.webm`` and the pipeline's own extracts are
    real ``.wav``s, so name and content normally agree. They need not: a ``.wav``-named webm would
    take the passthrough below and hit libsndfile's 'Format not recognised' — the exact silent
    engine-fallback hole this function exists to kill. An unreadable file reads as "wav" on purpose:
    there is nothing to transcode, so NeMo raises the REAL error (missing/unreadable clip) instead
    of a decoder error invented here."""
    try:
        with media.open("rb") as fh:
            head = fh.read(12)
    except OSError:
        return True
    return head[:4] == b"RIFF" and head[8:12] == b"WAVE"


def _as_nemo_readable(media: Path):
    """NeMo reads audio via libsndfile, which cannot open the mic's webm/opus container
    (live 2026-07-12: 'Format not recognised' made EVERY /talk mic utterance silently fall
    back to the since-removed fallback engine). Decode with the same PyAV decoder the
    duration probe already uses and
    hand NeMo a temp 16 kHz mono WAV instead. A real WAV passes through untouched.
    Returns (path_for_nemo, temp_path_to_unlink_or_None) — the temp is the caller's to remove,
    and a failure to WRITE it cleans up after itself rather than leaking a stray file into /tmp."""
    if _is_wav(media):
        return media, None
    import tempfile
    import wave

    import numpy as np

    samples = _decode_16k_mono(media)
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    try:
        with wave.open(tmp, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(pcm)
    except BaseException:
        tmp.close()
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        raise
    tmp.close()
    return Path(tmp.name), tmp.name


def transcribe(media: Path, opts) -> tuple:
    """Transcribe one complete clip with Nemotron in offline/buffered mode."""
    model_dir = _resolve_model_dir(opts)
    checkpoint = _resolve_checkpoint(model_dir)
    model = _nemo_model(checkpoint, opts)
    target_lang = _target_lang(opts)
    duration = _duration_s(Path(media))

    tmp_wav = None
    try:
        t0 = time.time()
        nemo_media, tmp_wav = _as_nemo_readable(Path(media))
        raw = _transcribe_raw(model, nemo_media, target_lang)
        text = _prediction_text(raw)
        elapsed = time.time() - t0
    except Exception as exc:
        raise NemotronUnavailable(f"nemotron: transcription failed ({exc})") from exc
    finally:
        if tmp_wav:
            try:
                os.unlink(tmp_wav)
            except OSError:
                pass

    info = Info("en" if target_lang.startswith("en") else target_lang, duration=duration)
    segments = [Seg(0.0, float(duration or 0.0), text, words=None)] if text else []
    rtf = (elapsed / duration) if duration else 0.0
    log(f"engine=nemotron: {len(segments)} segment(s) in {elapsed:.1f}s"
        + (f" on {duration:.1f}s audio (RTF={rtf:.2f})" if duration else ""))
    return segments, info
