"""Routing tests for vtt.asr — the HONEST-ERROR contract (no fallback engine).

NO real transcription: we monkeypatch the two engine entry points that asr.py
looks up lazily inside transcribe():
  - vtt.parakeet.transcribe  (asr.py: `from .parakeet import transcribe as _p`)
  - vtt.nemotron.transcribe  (asr.py: `from .nemotron import ... transcribe as _n`)
Because asr.py imports them lazily *inside* the call, patching the source modules
is what asr.py resolves at call time.

The contract under test (VTT-3, 2026-07-17 — Parakeet v3 multilingual):
  - parakeet is the default; nemotron is the only other engine.
  - task="translate" and unknown engines are ASRRequestError, not a re-route.
  - all 25 PARAKEET_V3_LANGS codes (+ aliases, region subtags, auto spellings)
    run on Parakeet; the old non-English->Nemotron reroute is GONE.
  - a forced language outside the 25-set is UnsupportedLanguageError raised by
    check_request BEFORE any decode — no fallback, no silent run.
  - an engine that can't run raises its own *Unavailable error — NO fallback.
"""
import types
from pathlib import Path

import pytest

from vtt import asr, nemotron, parakeet


def _patch_engines(monkeypatch, parakeet_fn=None, nemotron_fn=None):
    if parakeet_fn is None:
        parakeet_fn = lambda media, opts: ("PARAKEET", None)
    if nemotron_fn is None:
        nemotron_fn = lambda media, opts: ("NEMOTRON", None)
    monkeypatch.setattr("vtt.parakeet.transcribe", parakeet_fn)
    monkeypatch.setattr("vtt.nemotron.transcribe", nemotron_fn)


def _args(engine="parakeet", language=None, cpu_threads=4):
    return types.SimpleNamespace(engine=engine, language=language, cpu_threads=cpu_threads)


# ------------------------------ engine routing ----------------------------- #

@pytest.mark.parametrize("engine", ["parakeet", None, ""])
@pytest.mark.parametrize("language", [None, "", "en", "english", "EN-US"])
def test_routes_to_parakeet_for_default_engine_and_english(monkeypatch, engine, language):
    _patch_engines(monkeypatch)
    out = asr.transcribe(Path("x"), _args(engine=engine, language=language))
    assert out[0] == "PARAKEET"


def test_routes_to_nemotron_when_engine_nemotron(monkeypatch):
    _patch_engines(monkeypatch)
    out = asr.transcribe(Path("x"), _args(engine="nemotron"))
    assert out[0] == "NEMOTRON"


def test_nemotron_serves_its_own_non_english_request(monkeypatch):
    # Nemotron takes the target language itself (target_lang prompt) — an explicit
    # nemotron pick with a non-English language stays on nemotron.
    _patch_engines(monkeypatch)
    out = asr.transcribe(Path("x"), _args(engine="nemotron", language="es"))
    assert out[0] == "NEMOTRON"


# --------------------------- honest request errors ------------------------- #

def test_translate_is_an_honest_request_error(monkeypatch):
    _patch_engines(monkeypatch)
    with pytest.raises(asr.ASRRequestError, match="translation is no longer supported"):
        asr.transcribe(Path("x"), _args(engine="parakeet"), task="translate")


def test_engine_whisper_is_an_unknown_engine_listing_the_valid_ones(monkeypatch):
    _patch_engines(monkeypatch)
    with pytest.raises(asr.ASRRequestError, match="unknown engine.*parakeet, nemotron"):
        asr.transcribe(Path("x"), _args(engine="whisper"))


def test_any_unknown_engine_is_rejected(monkeypatch):
    _patch_engines(monkeypatch)
    with pytest.raises(asr.ASRRequestError, match="unknown engine"):
        asr.transcribe(Path("x"), _args(engine="vosk"))


# ----------------------- multilingual routing (VTT-3) ---------------------- #

@pytest.mark.parametrize("language", sorted(asr.PARAKEET_V3_LANGS))
def test_every_supported_language_runs_on_parakeet(monkeypatch, language):
    # the routing matrix: all 25 codes stay on the default engine — the old
    # non-English->Nemotron reroute is gone (VTT-3)
    _patch_engines(monkeypatch)
    out = asr.transcribe(Path("x"), _args(engine="parakeet", language=language))
    assert out[0] == "PARAKEET"


@pytest.mark.parametrize("alias,code", [
    ("English", "en"), ("GERMAN", "de"), ("french", "fr"), ("spanish", "es"),
    ("en-US", "en"), ("en_GB", "en"), ("pt-BR", "pt"), ("de_DE", "de"),
    ("  uk  ", "uk"), ("Ukrainian", "uk"),
])
def test_language_aliases_normalize_and_run_on_parakeet(monkeypatch, alias, code):
    _patch_engines(monkeypatch)
    assert asr.normalize_language(alias) == code
    out = asr.transcribe(Path("x"), _args(engine="parakeet", language=alias))
    assert out[0] == "PARAKEET"


@pytest.mark.parametrize("value", [None, "", "auto", " AUTO "])
def test_auto_spellings_mean_auto_mode(value):
    assert asr.normalize_language(value) is None


@pytest.mark.parametrize("language", ["ja", "zh", "ar", "ko", "hi", "ja-JP", "Japanese"])
def test_out_of_set_language_is_refused_before_any_decode(monkeypatch, language):
    def must_not_run(media, opts):
        raise AssertionError("decode must never start for an unsupported language")

    _patch_engines(monkeypatch, parakeet_fn=must_not_run, nemotron_fn=must_not_run)
    with pytest.raises(asr.UnsupportedLanguageError, match="unsupported language"):
        asr.transcribe(Path("x"), _args(engine="parakeet", language=language))
    # and check_request alone (the server's pre-download gate) already refuses it
    with pytest.raises(asr.UnsupportedLanguageError):
        asr.check_request(_args(engine="parakeet", language=language))


def test_unsupported_language_error_lists_all_25_codes():
    with pytest.raises(asr.UnsupportedLanguageError) as excinfo:
        asr.check_request(_args(engine="parakeet", language="ja"))
    message = str(excinfo.value)
    for code in asr.PARAKEET_V3_LANGS:
        assert code in message.split("—", 1)[1]
    assert "assertion" in message                 # documents requested-not-verified
    assert isinstance(excinfo.value, asr.ASRRequestError)   # server maps it to 400


def test_nemotron_is_exempt_from_the_parakeet_language_gate(monkeypatch):
    # nemotron takes its own target language — even one parakeet doesn't have
    _patch_engines(monkeypatch)
    out = asr.transcribe(Path("x"), _args(engine="nemotron", language="ja"))
    assert out[0] == "NEMOTRON"


def test_the_25_language_set_is_exactly_the_card_set():
    assert asr.PARAKEET_V3_LANGS == frozenset(
        "bg hr cs da nl en et fi fr de el hu it lv lt mt pl pt ro sk sl es sv ru uk".split())


# ------------------------------ NO fallback -------------------------------- #

def test_parakeet_unavailable_propagates_instead_of_falling_back(monkeypatch):
    def boom(media, opts):
        raise parakeet.ParakeetUnavailable("no model")

    _patch_engines(monkeypatch, parakeet_fn=boom)
    with pytest.raises(parakeet.ParakeetUnavailable, match="no model"):
        asr.transcribe(Path("x"), _args(engine="parakeet"))


def test_nemotron_unavailable_propagates_instead_of_falling_back(monkeypatch):
    def boom(media, opts):
        raise nemotron.NemotronUnavailable("no nemo")

    _patch_engines(monkeypatch, nemotron_fn=boom)
    with pytest.raises(nemotron.NemotronUnavailable, match="no nemo"):
        asr.transcribe(Path("x"), _args(engine="nemotron"))


# --------------------------------- warm() ---------------------------------- #
# warm() must NEVER mask failure — a caller pre-warming a specific engine (the
# HoloChat Settings swap) needs to know THAT engine genuinely can't load, and an
# engine the service doesn't have must be an error, not a silent parakeet warm.

def test_warm_dispatches_to_nemotron(monkeypatch):
    calls = []
    monkeypatch.setattr("vtt.nemotron.warm", lambda opts: calls.append("nemotron"))
    asr.warm("nemotron", _args(engine="nemotron"))
    assert calls == ["nemotron"]


def test_warm_dispatches_to_parakeet_for_the_default(monkeypatch):
    calls = []
    monkeypatch.setattr("vtt.parakeet.warm", lambda opts: calls.append("parakeet"))
    asr.warm("parakeet", _args(engine="parakeet"))
    asr.warm("", _args(engine=""))
    assert calls == ["parakeet", "parakeet"]


def test_warm_rejects_whisper_as_unknown_engine(monkeypatch):
    monkeypatch.setattr("vtt.nemotron.warm", lambda opts: (_ for _ in ()).throw(AssertionError("must not warm nemotron")))
    monkeypatch.setattr("vtt.parakeet.warm", lambda opts: (_ for _ in ()).throw(AssertionError("must not warm parakeet")))
    with pytest.raises(asr.ASRRequestError, match="unknown engine.*parakeet, nemotron"):
        asr.warm("whisper", _args(engine="whisper"))


def test_warm_propagates_nemotron_failure(monkeypatch):
    def boom(opts):
        raise nemotron.NemotronUnavailable("no nemo")

    monkeypatch.setattr("vtt.nemotron.warm", boom)
    with pytest.raises(nemotron.NemotronUnavailable):
        asr.warm("nemotron", _args(engine="nemotron"))


def test_warm_propagates_parakeet_failure(monkeypatch):
    def boom(opts):
        raise parakeet.ParakeetUnavailable("no model")

    monkeypatch.setattr("vtt.parakeet.warm", boom)
    with pytest.raises(parakeet.ParakeetUnavailable):
        asr.warm("parakeet", _args(engine="parakeet"))


# ---- empty-hypothesis normalisation ----------------------------------------


class _Hyp:
    """Minimal stand-in for a NeMo Hypothesis (carries .text, plus noise fields)."""

    def __init__(self, text):
        self.text = text
        self.score = 0.0

    def __repr__(self):  # what leaked into the chat before the fix
        return f"Hypothesis(score={self.score}, text={self.text!r}, y_sequence=tensor([]))"


def test_empty_hypothesis_yields_empty_text_not_its_repr():
    """A hypothesis that transcribed to NOTHING is a real result, not an unknown object.

    `if value:` treated text='' as "attribute absent" and fell through to str(pred), so a silent
    /talk utterance rendered the whole Hypothesis repr in the chat as if the user had said it
    (live 2026-07-19, nemotron-3.5-asr-streaming). Empty in, empty out.
    """
    from vtt.nemotron import _prediction_text

    assert _prediction_text(_Hyp("")) == ""
    assert _prediction_text([_Hyp("")]) == ""       # NeMo returns a list
    assert "Hypothesis(" not in _prediction_text(_Hyp(""))


def test_real_hypothesis_and_foreign_object_are_unaffected():
    """The fix must not cost us real transcripts, nor the fallback for genuinely unknown types."""
    from vtt.nemotron import _prediction_text

    assert _prediction_text(_Hyp("push to main also")) == "push to main also"
    assert _prediction_text([_Hyp("hello there")]) == "hello there"

    class _Foreign:
        def __repr__(self):
            return "SomeOtherThing(x=1)"

    assert _prediction_text(_Foreign()) == "SomeOtherThing(x=1)"
