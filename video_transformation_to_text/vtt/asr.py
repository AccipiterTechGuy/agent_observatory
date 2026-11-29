"""ASR engine router - dispatches transcription to Parakeet or Nemotron.

cli.py imports `transcribe` from HERE (not directly from an engine module), so the
per-video pipeline calls `transcribe(media, args)` unchanged and this router picks
the engine:

- Parakeet (the DEFAULT): fast multilingual (25 European languages, v3) CPU/ONNX
  transducer that structurally cannot repetition-loop.
- Nemotron: optional GPU/NeMo engine (Linux + CUDA), selected with `--engine
  nemotron`; it takes the target language itself (target_lang prompt).

Language contract for the DEFAULT engine (VTT-3, Parakeet v2 -> v3):

- Parakeet v3 auto-detects its language INTERNALLY but can neither force nor
  report it (`result.lang` is empty; NVIDIA: only Canary can). So `--language`
  is an ASSERTION by the caller, never a model decision:
  * empty/`auto` -> auto mode; the transcript metadata says `auto` — NEVER a
    guessed code, never a fabricated confidence.
  * one of the 25 supported codes (see PARAKEET_V3_LANGS; aliases like
    `english`/`en-US`/`pt-BR` normalize) -> Parakeet runs; the metadata carries
    the REQUESTED code, documented everywhere as requested/asserted — NOT
    model-detected or enforced.
  * anything else (ja/zh/ar/...) -> UnsupportedLanguageError BEFORE any
    download or decode — Parakeet would mis-transcribe out-of-set audio
    SILENTLY, so the request is refused up front (HTTP 400 on the lab server).
    No fallback, no silent run.
- Audio in an unsupported language under AUTO mode is a documented limitation:
  it cannot be detected without a separate LID stage (a follow-up card).

There is NO fallback engine (the Whisper fallback was removed 2026-07-16, VTT-2;
the non-English->Nemotron reroute was removed 2026-07-17, VTT-3 — a forced
non-English language now runs on Parakeet when supported, and `--engine
nemotron` remains the explicit way to use Nemotron). A request this install
cannot serve gets an HONEST error instead of a hidden engine swap:

- ASRRequestError   — the request itself is impossible here (unknown engine,
                      translation, an unsupported language). The lab server
                      maps it to HTTP 400.
- ParakeetUnavailable / NemotronUnavailable — the selected engine cannot run
                      (package/model/CUDA missing). Propagated as-is; the lab
                      server maps them to HTTP 503 with the real reason.

Both engines return (segments, info) sharing the same Segment/Info shape
(see captions.Seg), so the writers consume either unchanged.
"""
from __future__ import annotations

from pathlib import Path

from .util import log

# The engines that exist on this service, in default-first order.
VALID_ENGINES = ("parakeet", "nemotron")

# The 25 languages Parakeet TDT 0.6b v3 supports — the SINGLE canonical
# constant (engine + router + server + tests all import THIS set).
PARAKEET_V3_LANGS = frozenset({
    "bg", "hr", "cs", "da", "nl", "en", "et", "fi", "fr", "de", "el", "hu",
    "it", "lv", "lt", "mt", "pl", "pt", "ro", "sk", "sl", "es", "sv", "ru",
    "uk",
})

# Spellings of "let the model detect" (v3 detects internally, reports nothing).
_AUTO = frozenset({"", "auto"})

# English-name aliases -> ISO 639-1 code, one per supported language. Region
# subtags (en-US, pt-BR, de_DE) normalize by base-code stripping instead.
_LANG_ALIASES = {
    "bulgarian": "bg", "croatian": "hr", "czech": "cs", "danish": "da",
    "dutch": "nl", "english": "en", "estonian": "et", "finnish": "fi",
    "french": "fr", "german": "de", "greek": "el", "hungarian": "hu",
    "italian": "it", "latvian": "lv", "lithuanian": "lt", "maltese": "mt",
    "polish": "pl", "portuguese": "pt", "romanian": "ro", "slovak": "sk",
    "slovenian": "sl", "spanish": "es", "swedish": "sv", "russian": "ru",
    "ukrainian": "uk",
}


class ASRRequestError(ValueError):
    """The REQUEST asks for something this install cannot do (unknown engine,
    translation, an unsupported language). Distinct from the engines' own
    *Unavailable errors: nothing is broken — the request has no honest server."""


class UnsupportedLanguageError(ASRRequestError):
    """A forced `language` outside Parakeet v3's 25-language set. Raised BEFORE
    any download or decode: out-of-set audio would be mis-transcribed SILENTLY,
    so the only honest answer is an up-front refusal (HTTP 400 on the server)."""


def normalize_language(value) -> str | None:
    """Normalize a requested language to its ISO code, or None for auto mode.

    Handles case, whitespace, `_`/`-` separators, English-name aliases
    ("german" -> de) and region subtags (en-US -> en, pt-BR -> pt). An unknown
    value comes back as its normalized spelling (NOT None) so the caller can
    refuse it honestly — this function never decides support, only spelling.
    """
    raw = ("" if value is None else str(value)).strip().lower().replace("_", "-")
    if raw in _AUTO:
        return None
    if raw in _LANG_ALIASES:
        return _LANG_ALIASES[raw]
    base = raw.split("-", 1)[0]
    if base in PARAKEET_V3_LANGS:
        return base
    return raw


def unsupported_language_error(lang: str) -> UnsupportedLanguageError:
    return UnsupportedLanguageError(
        f"unsupported language: {lang!r} — parakeet v3 supports "
        f"{', '.join(sorted(PARAKEET_V3_LANGS))} (or 'auto'); note the code is "
        f"an assertion (v3 cannot force or verify a language). For other "
        f"languages use `--engine nemotron` when installed.")


def _unknown_engine(engine: str) -> ASRRequestError:
    return ASRRequestError(
        f"unknown engine: {engine!r} — valid engines: {', '.join(VALID_ENGINES)}")


def check_request(args, task: str = "transcribe") -> None:
    """Validate the engine/task/language up front (cheap — BEFORE any download
    or model load), raising ASRRequestError with the honest reason. The
    language gate lives HERE so an unsupported code dies before yt-dlp fetches
    a byte or a model loads: since VTT-3 it needs no engine probe — support is
    a fixed set, not an install property."""
    engine = (getattr(args, "engine", "parakeet") or "parakeet").lower()
    if task == "translate":
        raise ASRRequestError(
            "translation is no longer supported (the Whisper engine was removed "
            "2026-07-16; parakeet/nemotron transcribe only)")
    if task != "transcribe":
        raise ASRRequestError(f"unknown task: {task!r} (only 'transcribe' is supported)")
    if engine not in VALID_ENGINES:
        raise _unknown_engine(engine)
    if engine == "parakeet":
        # Nemotron takes the target language itself (target_lang prompt) and is
        # exempt; Parakeet's supported set is fixed, so refuse the rest NOW.
        lang = normalize_language(getattr(args, "language", None))
        if lang is not None and lang not in PARAKEET_V3_LANGS:
            raise unsupported_language_error(lang)


def transcribe(media: Path, args, task: str = "transcribe") -> tuple:
    """Route `media` to the chosen ASR engine. Returns (segments, info).

    Honest-error contract (no fallback engine, no silent swap):
    - task="translate" or an unknown engine -> ASRRequestError.
    - a forced language outside PARAKEET_V3_LANGS (default engine) ->
      UnsupportedLanguageError, raised by check_request BEFORE any decode.
    - a supported forced language -> Parakeet, whose transcript metadata
      carries the code as requested/asserted (v3 cannot force or verify it).
    - the selected engine can't run -> its own ParakeetUnavailable /
      NemotronUnavailable propagates with the real reason.
    """
    check_request(args, task)
    engine = (getattr(args, "engine", "parakeet") or "parakeet").lower()

    if engine == "nemotron":
        # Nemotron takes the target language itself (target_lang prompt), so a
        # non-English request rides along; NemotronUnavailable propagates honestly.
        from .nemotron import transcribe as _n
        return _n(media, args)

    lang = normalize_language(getattr(args, "language", None))
    if lang is not None:
        log(f"engine=parakeet (--language {lang}: requested/asserted — v3 "
            f"auto-detects internally and cannot force or verify a language)")
    from .parakeet import transcribe as _p
    return _p(media, args)      # ParakeetUnavailable propagates honestly


def warm(engine: str, args) -> None:
    """Pre-load the ASR model for `engine` into its process-local cache ahead
    of any real transcription (a Settings-page engine switch triggers this),
    so the FIRST real transcribe() for that engine never pays the cold-load
    cost — and can't fail on it. This does NOT mask failure: a caller warming
    a specific engine needs to know THAT engine genuinely can't load (missing
    model / deps / CUDA), so ParakeetUnavailable/NemotronUnavailable propagate,
    and an engine this service doesn't have raises ASRRequestError instead of
    silently warming the default in its place."""
    engine = (engine or "parakeet").lower()
    if engine not in VALID_ENGINES:
        raise _unknown_engine(engine)
    if engine == "nemotron":
        from .nemotron import warm as _warm
    else:
        from .parakeet import warm as _warm
    _warm(args)
