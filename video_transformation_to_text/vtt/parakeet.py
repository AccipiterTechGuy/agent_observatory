"""Parakeet ASR engine (the DEFAULT) — NVIDIA NeMo Parakeet TDT via sherpa-onnx.

This is the fast, multilingual, CPU/ONNX speech-to-text path. It runs the
`sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8` transducer through the *same*
sherpa-onnx package that powers `--diarize` (no PyTorch, no HuggingFace token).
Being a transducer with greedy decoding, it structurally cannot fall into the
repetition loops that plague attention-decoder ASR on quiet/long audio — that's
why it's the default (beam search is deliberately NOT used: it hallucinates on
NeMo TDT models, k2-fsa #3267).

v3 covers 25 European languages (asr.PARAKEET_V3_LANGS) and detects the
language INTERNALLY — it can neither force nor report it (`result.lang` is
empty). So `Info.language` here is honest metadata, never a model claim:
"auto" in auto mode, or the caller's REQUESTED code (asserted, not verified).
An out-of-set forced language never reaches this module — the router refuses
it before decode (asr.UnsupportedLanguageError).

It MIRRORS the diarize.py pattern: sherpa-onnx is SOFT-imported and the model
dir is lazily discovered, so a missing package or missing model turns into a
clear hint and a clean handoff — `ParakeetUnavailable` is raised with the real
reason, and the router/server surface it as an honest "engine unavailable"
error (HTTP 503 on the lab server) instead of a bare crash trace. There is no
fallback engine to absorb it (the Whisper fallback was removed 2026-07-16).

The model lives in `<project_root>/models/parakeet/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8/`
by default (override via `--parakeet-model-dir` or `$VTT_PARAKEET_DIR` — the
retained v2 dir is the documented instant rollback); it is NEVER downloaded at
runtime — `suitectl install --tier voice-in` provisions it (checksummed), see
requirements-parakeet.txt.

Segment/Word/Info objects duck-type the shared vtt segment shape (see
captions.Seg) so the existing writers consume them unchanged.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from .util import HERE, log

# default model directory — globbed for encoder/decoder/joiner + tokens.txt
_DEFAULT_MODEL_DIR = HERE / "models" / "parakeet" / "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"

# sherpa-onnx floor for the v3 model — LOAD-BEARING, not advisory: releases
# before 1.12.14 SILENTLY DROP WORDS on v3-int8 (k2-fsa #2605, runtime C++ fix
# in PR #2606), and PyPI has no wheels between 1.10.46 and 1.12.26. A too-old
# package must be a loud ParakeetUnavailable, never a quietly wrong transcript.
_SHERPA_FLOOR = (1, 12, 26)

# recognizer cache, keyed by (model_dir, cpu_threads) — load the ONNX once per batch
_CACHE: dict = {}

# NeMo BPE marks a WORD START with a leading-space sentinel. sherpa-onnx emits a
# regular ASCII space (U+0020) for this model; other NeMo builds use the
# SentencePiece U+2581 ('▁'). Treat BOTH as word boundaries. Re-probed at the
# locked 1.13.4 on v3 (2026-07-17, all four bundled de/en/es/fr wavs): still
# ASCII space — PR #3711 (leading-space handling) changed nothing here.
_WORD_START = (" ", "▁")

# end-of-sentence punctuation that closes a readable subtitle segment
_SENT_END = (".", "?", "!")

# segment-splitting heuristics (readable subtitles)
_MAX_GAP_S = 0.8      # a silence gap larger than this starts a new segment
_MAX_SPAN_S = 12.0    # a segment never spans longer than this


class ParakeetUnavailable(Exception):
    """Raised when Parakeet can't run (package missing, model dir/files absent).

    Carries the real reason so the router/server can report an honest
    "engine unavailable" error — there is no fallback engine to mask it."""


class Word:
    """Duck-types the shared vtt Word shape for the word-level writers."""
    __slots__ = ("start", "end", "word", "probability")

    def __init__(self, start: float, end: float, word: str, probability: float = 1.0) -> None:
        self.start = start
        self.end = end
        self.word = word
        self.probability = probability


class Seg:
    """The shared vtt Segment shape for our writers (mirrors captions.Seg)."""
    __slots__ = ("start", "end", "text", "words", "avg_logprob", "no_speech_prob")

    def __init__(self, start: float, end: float, text: str, words=None) -> None:
        self.start = start
        self.end = end
        self.text = text
        self.words = words
        self.avg_logprob = None        # Parakeet greedy gives no segment-level logprob
        self.no_speech_prob = None


class Info:
    """The shared vtt info shape for write_transcript().

    ``language`` is HONEST METADATA, never a model claim: "auto" when the model
    detected internally (v3 cannot report what it detected), else the caller's
    REQUESTED code — asserted, not verified or enforced. ``language_probability``
    stays None always: greedy TDT exposes no confidence and we fabricate none."""
    __slots__ = ("language", "language_probability", "duration", "model_label")

    def __init__(self, language: str, duration=None, model_label="parakeet-tdt-0.6b-v3") -> None:
        self.language = language
        self.language_probability = None
        self.duration = duration
        self.model_label = model_label


def _resolve_model_dir(opts) -> Path:
    """The Parakeet model directory: explicit opt > env > default."""
    override = getattr(opts, "parakeet_model_dir", None) or os.environ.get("VTT_PARAKEET_DIR")
    return Path(override) if override else _DEFAULT_MODEL_DIR


def _model_label(model_dir: Path) -> str:
    """Transcript-header label derived from the dir that ACTUALLY ran, so the
    documented VTT_PARAKEET_DIR rollback to v2 never ships a header claiming v3."""
    match = re.search(r"parakeet-tdt-[\d.]+b-v\d+", model_dir.name)
    return match.group(0) if match else f"parakeet ({model_dir.name})"


def _resolve_models(model_dir: Path) -> tuple:
    """Return (encoder, decoder, joiner, tokens) paths in `model_dir`.

    Globs for encoder*.onnx / decoder*.onnx / joiner*.onnx / tokens.txt (so the
    int8 and fp32 file names both match). Raises ParakeetUnavailable with a clear
    download hint when the dir or any file is missing — it NEVER downloads anything.
    """
    if not model_dir.is_dir():
        raise ParakeetUnavailable(
            f"parakeet: model dir not found: {model_dir} — download the model once "
            f"(see requirements-parakeet.txt) or pass --parakeet-model-dir")

    def pick(pattern: str):
        # prefer the int8 build (matches the default model), else any match
        matches = sorted(model_dir.glob(pattern))
        return next((p for p in matches if "int8" in p.name), matches[0] if matches else None)

    encoder = pick("encoder*.onnx")
    decoder = pick("decoder*.onnx")
    joiner = pick("joiner*.onnx")
    tokens = model_dir / "tokens.txt"
    missing = [n for n, p in (("encoder*.onnx", encoder), ("decoder*.onnx", decoder),
                              ("joiner*.onnx", joiner), ("tokens.txt", tokens if tokens.is_file() else None))
               if p is None]
    if missing:
        raise ParakeetUnavailable(
            f"parakeet: missing model file(s) {missing} in {model_dir} — re-download the "
            f"model (see requirements-parakeet.txt) or pass --parakeet-model-dir")
    return encoder, decoder, joiner, tokens


def warm(opts) -> None:
    """Pre-load the recognizer for `opts` into `_recognizer`'s cache without
    transcribing anything, so a later transcribe() for the same (model_dir,
    cpu_threads) is instant. Raises ParakeetUnavailable on failure — same
    shape as transcribe(), so a caller can surface the real reason."""
    model_dir = _resolve_model_dir(opts)
    cpu_threads = int(getattr(opts, "cpu_threads", 4) or 4)
    _recognizer(model_dir, cpu_threads)


def _recognizer(model_dir: Path, cpu_threads: int):
    """Build (or fetch from cache) a sherpa-onnx OfflineRecognizer for `model_dir`.

    Soft-imports sherpa_onnx; a missing package or any construction error becomes a
    ParakeetUnavailable so the caller gets the real reason instead of a crash trace.
    """
    key = (str(model_dir), cpu_threads)
    if key in _CACHE:
        return _CACHE[key]

    try:
        import sherpa_onnx
    except Exception:
        raise ParakeetUnavailable(
            "parakeet: sherpa-onnx not installed — run "
            "`pip install -r requirements-parakeet.txt` (same package as --diarize)")
    _check_sherpa_floor(getattr(sherpa_onnx, "__version__", None))

    encoder, decoder, joiner, tokens = _resolve_models(model_dir)
    log(f"loading parakeet model={model_dir.name} cpu_threads={cpu_threads}")
    try:
        rec = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(encoder), decoder=str(decoder), joiner=str(joiner),
            tokens=str(tokens), num_threads=cpu_threads, sample_rate=16000,
            feature_dim=80, decoding_method="greedy_search", model_type="nemo_transducer")
    except Exception as exc:
        raise ParakeetUnavailable(f"parakeet: could not build the recognizer ({exc})")
    _CACHE[key] = rec
    return rec


def _check_sherpa_floor(version) -> None:
    """Refuse a sherpa-onnx older than _SHERPA_FLOOR with the REAL reason.

    Below the floor the v3 model does not fail loudly — it silently drops
    words (k2-fsa #2605), which is the one failure mode an honest engine can
    never ship. An unparseable version string is let through (best effort):
    blocking on it would break legitimate dev builds for no evidence."""
    if not version:
        return
    parts: list = []
    for chunk in str(version).split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    if parts and tuple(parts[:3]) < _SHERPA_FLOOR:
        floor = ".".join(str(x) for x in _SHERPA_FLOOR)
        raise ParakeetUnavailable(
            f"parakeet: sherpa-onnx {version} is below the {floor} floor — older "
            f"releases SILENTLY DROP WORDS on the v3 model (k2-fsa #2605); run "
            f"`pip install -U 'sherpa-onnx>={floor},<2'`")


def _is_special(tok: str) -> bool:
    """True for the model's control tokens (e.g. `<|de|>`, `<|emo:undefined|>`).

    v3's tokens.txt carries 262 dormant special tokens; greedy decoding is not
    supposed to emit them, but "not supposed to" must not be able to leak
    `<|...|>` into a transcript — they are dropped at word-build time."""
    return tok.lstrip("".join(_WORD_START)).startswith("<|")


def _is_word_start(tok: str) -> bool:
    return tok.startswith(_WORD_START)


def _clean(tok: str) -> str:
    """Strip a leading word-start sentinel (space or U+2581) from a token."""
    if tok and tok[0] in _WORD_START:
        return tok[1:]
    return tok


def _build_words(tokens, timestamps, durations, duration: float) -> list:
    """Group per-token (text, start, dur) into Word objects on word-start boundaries.

    A new word begins at every token carrying the word-start sentinel; punctuation
    and intra-word sub-tokens attach to the current word. word.start = first
    sub-token's timestamp; word.end = the NEXT word's start (the last word's end is
    the final token's start+duration, clamped to `duration`). probability = 1.0
    (greedy decoding exposes no per-word probability — fine for our writers).
    """
    words: list = []
    cur_text = ""
    cur_start = None
    for i, tok in enumerate(tokens):
        if _is_special(tok):                               # never leak <|...|> control tokens
            continue
        ts = float(timestamps[i]) if i < len(timestamps) else (cur_start or 0.0)
        if _is_word_start(tok) or cur_start is None:
            if cur_text:                                   # flush the previous word
                words.append(Word(cur_start, ts, cur_text.strip()))
            cur_text = _clean(tok)
            cur_start = ts
        else:
            cur_text += tok                                # sub-token / punctuation
    if cur_text:                                           # flush the final word
        # last token's end = its start + its duration (best available), clamped
        last_ts = float(timestamps[-1]) if timestamps else (cur_start or 0.0)
        last_dur = float(durations[-1]) if durations else 0.0
        end = max(last_ts + last_dur, cur_start or 0.0)
        if duration:
            end = min(end, duration)
        words.append(Word(cur_start, max(end, cur_start), cur_text.strip()))
    return [w for w in words if w.word]                    # drop any empty shells


def _group_segments(words: list, duration: float) -> list:
    """Group Word objects into readable subtitle Segments.

    Start a new segment when the previous word ended a sentence (. ? !), the gap to
    the next word exceeds _MAX_GAP_S, or the current segment already spans > _MAX_SPAN_S.
    """
    segs: list = []
    cur: list = []
    for w in words:
        if cur:
            prev = cur[-1]
            span = w.end - cur[0].start
            gap = w.start - prev.end
            sentence_end = prev.word.rstrip().endswith(_SENT_END)
            if sentence_end or gap > _MAX_GAP_S or span > _MAX_SPAN_S:
                segs.append(_seg_from_words(cur))
                cur = []
        cur.append(w)
    if cur:
        segs.append(_seg_from_words(cur))
    return segs


def _seg_from_words(words: list) -> Seg:
    text = " ".join(w.word for w in words)
    text = " ".join(text.split())                          # collapse spaces, keep punctuation
    return Seg(words[0].start, words[-1].end, text, words=list(words))


_CHUNK_S = 90.0   # window length for long audio — Parakeet's ONNX encoder errors past a few minutes
_OVERLAP_S = 1.0  # extend each long-audio window by this much so a boundary-straddling word
                  # is fully contained in at least one window (time-overlap dup removed after merge)


def _dedup_overlap(words: list) -> list:
    """Drop window-overlap duplicate words from a merged long-audio word list.

    Windows overlap by ~_OVERLAP_S, so a word near a boundary can be recognized
    twice — once cut (in the window that ends mid-word) and once complete (in the
    next window that starts before it). Real sequential speech words never
    time-overlap, so we sort by .start and drop any word that time-overlaps the
    previously-kept one, keeping whichever has the LONGER stripped text (the
    more-complete recognition). Non-overlapping words pass through untouched.
    """
    kept: list = []
    for w in sorted(words, key=lambda x: x.start):
        if kept and w.start < kept[-1].end - 1e-3:         # time-overlaps the last kept word
            if len(w.word.strip()) > len(kept[-1].word.strip()):
                kept[-1] = w                               # the longer (more complete) copy wins
            # else: keep the existing one, drop this duplicate
            continue
        kept.append(w)
    return kept


def _group_vad_segments(bounds, max_span_samples) -> list:
    """Greedily group consecutive (start,end) speech bounds into recognition windows.

    Parakeet needs LONG context — short VAD segments fed directly produce <unk>/
    dropped words. So VAD is used only to pick safe CUT POINTS (the silences between
    speech runs); this packs consecutive speech runs into windows whose total span
    (last_end - group_start) stays <= `max_span_samples`. A new window is started
    whenever adding the next bound would exceed the cap. A single bound longer than
    the cap becomes its own window. Returns `[(start_sample, end_sample), …]`; empty
    input -> []. PURE — no sherpa, unit-testable in isolation.
    """
    windows: list = []
    grp_start = None
    grp_end = None
    for start, end in bounds:
        if grp_start is None:
            grp_start, grp_end = start, end
            continue
        if end - grp_start <= max_span_samples:
            grp_end = end                                  # extend the current window
        else:
            windows.append((grp_start, grp_end))           # close it, start a new one
            grp_start, grp_end = start, end
    if grp_start is not None:
        windows.append((grp_start, grp_end))
    return windows


def _resolve_vad(model_dir: Path):
    """Path to silero_vad.onnx (env > model-dir sibling > bundled default), or None."""
    candidates = []
    env = os.environ.get("VTT_VAD_MODEL")
    if env:
        candidates.append(Path(env))
    candidates.append(model_dir.parent / "silero_vad.onnx")
    candidates.append(HERE / "models" / "parakeet" / "silero_vad.onnx")
    for c in candidates:
        if c.is_file():
            return c
    return None


def _vad_windows(samples, vad_path, max_span_samples):
    """Run Silero VAD over `samples`, group speech runs into silence-aligned windows.

    Returns `[(start_sample, end_sample), …]` (windows are disjoint and END at a
    silence, so no overlap/dedup is needed downstream) or None on any failure / no
    speech detected — the caller then falls back to the fixed-window + overlap path.
    sherpa_onnx is soft-imported here so a missing package just falls back.
    """
    try:
        import sherpa_onnx

        cfg = sherpa_onnx.VadModelConfig()
        cfg.silero_vad.model = str(vad_path)
        cfg.silero_vad.threshold = 0.5
        cfg.silero_vad.min_silence_duration = 0.1
        cfg.silero_vad.min_speech_duration = 0.1
        cfg.silero_vad.max_speech_duration = _CHUNK_S      # cap one speech run to the encoder limit
        cfg.sample_rate = 16000
        ws = cfg.silero_vad.window_size                    # 512
        vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=120)
        i = 0
        while i < len(samples):
            vad.accept_waveform(samples[i:i + ws])
            i += ws
        vad.flush()
        bounds = []
        while not vad.empty():
            seg = vad.front
            vad.pop()
            bounds.append((seg.start, seg.start + len(seg.samples)))  # silence follows each run
        if not bounds:
            return None
        return _group_vad_segments(bounds, max_span_samples)
    except Exception:
        return None


# the model's <|...|> control tokens, scrubbed from any raw text surface
_SPECIAL_RE = re.compile(r"<\|.*?\|>")


def _scrub_specials(text: str) -> str:
    """Drop `<|...|>` control tokens from raw recognizer text (see _is_special)."""
    if "<|" not in text:
        return text
    return " ".join(_SPECIAL_RE.sub(" ", text).split())


def _recognize(rec, samples, offset_s: float):
    """Recognize one sample window; return (words [offset-adjusted to absolute time],
    full_text, have_timings). Called once for short clips, per-window for long ones."""
    st = rec.create_stream()
    st.accept_waveform(16000, samples)
    rec.decode_stream(st)
    res = st.result
    tokens = list(getattr(res, "tokens", None) or [])
    timestamps = list(getattr(res, "timestamps", None) or [])
    durations = list(getattr(res, "durations", None) or [])
    have_ts = bool(tokens and timestamps)
    words = _build_words(tokens, timestamps, durations, len(samples) / 16000.0) if have_ts else []
    for w in words:
        w.start += offset_s
        w.end += offset_s
    return words, _scrub_specials((getattr(res, "text", None) or "").strip()), have_ts


def transcribe(media: Path, opts) -> tuple:
    """Transcribe `media` with Parakeet. Returns (segments, info).

    Raises ParakeetUnavailable when the package or model is missing. Any other
    failure is also surfaced as ParakeetUnavailable so the run reports one clear
    "engine unavailable" reason rather than a crash trace.
    """
    # HONEST language metadata (VTT-3 contract), resolved BEFORE any model load
    # or decode: v3 detects internally but can neither force nor report a
    # language, so Info.language is "auto" in auto mode or the caller's
    # requested code — an assertion, NOT a detection ("en" hardcoded here would
    # be a lie for 24 of the 25 languages). Out-of-set codes were already
    # refused by the router; guard again so a direct caller can't turn a typo
    # into a silently mislabeled transcript.
    from .asr import PARAKEET_V3_LANGS, normalize_language, unsupported_language_error
    lang = normalize_language(getattr(opts, "language", None))
    if lang is not None and lang not in PARAKEET_V3_LANGS:
        raise unsupported_language_error(lang)

    cpu_threads = int(getattr(opts, "cpu_threads", 4) or 4)
    model_dir = _resolve_model_dir(opts)
    rec = _recognizer(model_dir, cpu_threads)              # may raise ParakeetUnavailable

    try:
        from vtt.audio_decode import decode_audio
    except Exception:
        raise ParakeetUnavailable("parakeet: PyAV audio decoder unavailable")

    try:
        samples = decode_audio(str(media), sampling_rate=16000)
    except Exception as exc:
        raise ParakeetUnavailable(f"parakeet: audio decode failed ({exc})")
    duration = len(samples) / 16000.0

    # Recognize long audio in fixed windows (the encoder errors past a few minutes)
    # and merge; each window's word timings are offset back to absolute time.
    try:
        t0 = time.time()
        if duration <= _CHUNK_S:
            words, full_text, have_ts = _recognize(rec, samples, 0.0)
            nchunks = 1
        else:
            # Prefer VAD-aligned windows: cut only at silences (never mid-word) while
            # still recognizing LONG (<= _CHUNK_S) contiguous windows — short segments
            # make Parakeet emit <unk>/dropped words. Windows are disjoint and end at a
            # silence, so NO overlap and NO _dedup_overlap is needed for this path.
            vad_path = _resolve_vad(model_dir)
            wins = _vad_windows(samples, vad_path, int(_CHUNK_S * 16000)) if vad_path else None
            if wins:
                words, texts, have_ts, nchunks = [], [], True, len(wins)
                for (a, b) in wins:
                    w, txt, ts = _recognize(rec, samples[a:b], a / 16000.0)
                    words.extend(w)
                    if txt:
                        texts.append(txt)
                    have_ts = have_ts and ts
                full_text = " ".join(texts)
                log(f"engine=parakeet (vad-aligned): {nchunks} window(s)")
            else:
                # Fallback: fixed-size windows extended by _OVERLAP_S so a boundary-
                # straddling word lands fully inside some window; _dedup_overlap then
                # drops the time-overlapping duplicate (never loses content).
                words, texts, have_ts, nchunks = [], [], True, 0
                step = int(_CHUNK_S * 16000)
                overlap = int(_OVERLAP_S * 16000)
                for off in range(0, len(samples), step):
                    w, txt, ts = _recognize(rec, samples[off:off + step + overlap], off / 16000.0)
                    words.extend(w)
                    if txt:
                        texts.append(txt)
                    have_ts = have_ts and ts
                    nchunks += 1
                words = _dedup_overlap(words)
                full_text = " ".join(texts)
        elapsed = time.time() - t0
    except Exception as exc:
        raise ParakeetUnavailable(f"parakeet: decode/recognition failed ({exc})")

    info = Info(lang or "auto", duration=duration, model_label=_model_label(model_dir))

    # No per-token timings -> degrade to a single whole-clip segment (transcript still works).
    if not words:
        segments = [Seg(0.0, duration, full_text, words=None)] if full_text else []
        log(f"engine=parakeet (no token timings): {len(segments)} segment(s)")
        return segments, info

    segments = _group_segments(words, duration)
    if not segments and full_text:                         # safety net
        segments = [Seg(0.0, duration, full_text, words=None)]

    rtf = (elapsed / duration) if duration else 0.0
    log(f"engine=parakeet: {len(segments)} segment(s), {len(words)} word(s) in "
        f"{elapsed:.1f}s on {duration:.1f}s audio ({nchunks} chunk(s), RTF={rtf:.2f})")
    return segments, info
