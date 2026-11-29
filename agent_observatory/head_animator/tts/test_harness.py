"""Unit tests for the parts of the harness that must not drift — no GPU, no models.

    head_animator/tts/.venv/bin/python -m pytest tts/test_harness.py -q

(pytest comes from requirements-eval.txt — an explicit opt-in on top of the runtime venv.)

The 24 kHz-mono contract and the WER normalizer are the two places a silent regression would
poison everything downstream (Rhubarb, and every number in the eval), so they are pinned here.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest
import torch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "eval"))

from normalize import normalize  # noqa: E402
from server import TARGET_SR, _chunks, to_pipeline_wav  # noqa: E402


# ------------------------------------------------------------------ the WAV contract

def test_resamples_to_24k():
    wav = torch.zeros(1, 16000)  # 1s @ 16 kHz
    audio, seconds = to_pipeline_wav(wav, 16000)
    assert len(audio) == TARGET_SR
    assert seconds == pytest.approx(1.0)


def test_passes_24k_through_untouched():
    wav = torch.rand(1, TARGET_SR) * 0.5
    audio, seconds = to_pipeline_wav(wav, TARGET_SR)
    assert len(audio) == TARGET_SR
    assert seconds == pytest.approx(1.0)


def test_downmixes_to_mono():
    wav = torch.stack([torch.ones(TARGET_SR), torch.zeros(TARGET_SR)])  # (2, n)
    audio, _ = to_pipeline_wav(wav, TARGET_SR)
    assert audio.ndim == 1
    assert audio == pytest.approx(np.full(TARGET_SR, 0.5))


def test_never_ships_a_clipped_wav():
    wav = torch.full((1, 100), 3.0)  # way out of range
    audio, _ = to_pipeline_wav(wav, TARGET_SR)
    assert np.abs(audio).max() <= 1.0


# ---------------------------------------------------------------------- chunking

def test_chunks_split_on_sentence_boundaries_under_budget():
    text = "One two three. Four five six. Seven eight nine."
    for piece in _chunks(text, 20):
        assert len(piece) <= 20
        assert piece.endswith(".")


def test_chunks_pack_sentences_up_to_the_budget():
    assert _chunks("A b. C d. E f.", 100) == ["A b. C d. E f."]  # all of it fits: one chunk


def test_chunks_break_a_monster_sentence_without_cutting_a_word():
    text = "alpha bravo charlie delta echo foxtrot golf hotel india juliet"
    pieces = _chunks(text, 20)
    assert all(len(p) <= 20 for p in pieces)
    assert " ".join(pieces).split() == text.split()  # every word survives, in order


def test_chunks_never_returns_empty():
    assert _chunks("Hm.", 350) == ["Hm."]


# ------------------------------------------------------------------ WER normalizer

@pytest.mark.parametrize("ref,hyp", [
    ("I cannot reach the server on port eight thousand and thirty one.",
     "I can't reach the server on port 8031."),
    ("Your graphics card is running at seventy four degrees.",
     "Your graphics card is running at 74 degrees."),
    ("The disk is eighty three percent full.", "The disk is 83% full."),
    ("I am reading the file now, one section at a time.",
     "I'm reading the file now - one section at a time!"),
    ("That build finished twelve minutes ago.", "That build finished 12 minutes ago."),
])
def test_normalizer_makes_asr_formatting_and_our_text_agree(ref, hyp):
    """Whisper's "74"/"I'm" must not be scored as TTS errors."""
    assert normalize(ref) == normalize(hyp)


def test_normalizer_still_sees_a_real_error():
    assert normalize("All systems nominal.") != normalize("All systems normal.")


def test_normalizer_does_not_delete_words():
    assert len(normalize("one two three four five").split()) == 5
