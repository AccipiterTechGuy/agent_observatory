"""Pure tests for vtt.diarize — _overlap + assign_speakers.

assign_speakers is documented as PURE/network-free: it takes plain segment objects
(anything with .start/.end/.text) and a list of (start, end, speaker_int) tuples.
No sherpa-onnx, no models, no audio.
"""
from types import SimpleNamespace

from vtt.diarize import _overlap, assign_speakers


def seg(start, end, text="x"):
    return SimpleNamespace(start=start, end=end, text=text)


# ------------------------------ _overlap ----------------------------------- #

def test_overlap_disjoint_is_zero():
    assert _overlap(0.0, 1.0, 2.0, 3.0) == 0.0
    # touching-at-a-point is still zero
    assert _overlap(0.0, 1.0, 1.0, 2.0) == 0.0


def test_overlap_partial():
    assert _overlap(0.0, 2.0, 1.0, 3.0) == 1.0


def test_overlap_full_contained():
    # a fully inside b -> overlap is a's whole length
    assert _overlap(1.0, 2.0, 0.0, 5.0) == 1.0
    # b fully inside a -> overlap is b's whole length
    assert _overlap(0.0, 5.0, 2.0, 3.0) == 1.0


# --------------------------- assign_speakers ------------------------------- #

def test_segment_fully_in_one_speaker_turn():
    out = assign_speakers([seg(0.0, 1.0)], [(0.0, 5.0, 3)])
    assert out[0]["speaker"] == "SPEAKER_03"
    assert out[0]["start"] == 0.0
    assert out[0]["end"] == 1.0


def test_segment_overlapping_two_speakers_max_overlap_wins():
    # seg [0,2]; spk1 covers [0,1.5] (1.5s), spk2 covers [1.5,2] (0.5s) -> spk1 wins
    turns = [(0.0, 1.5, 1), (1.5, 2.0, 2)]
    out = assign_speakers([seg(0.0, 2.0)], turns)
    assert out[0]["speaker"] == "SPEAKER_01"


def test_segment_no_overlap_is_unknown_speaker():
    out = assign_speakers([seg(100.0, 101.0)], [(0.0, 1.0, 1)])
    assert out[0]["speaker"] == "SPEAKER_??"


def test_label_is_two_digit_zero_padded():
    out = assign_speakers([seg(0.0, 1.0)], [(0.0, 1.0, 7)])
    assert out[0]["speaker"] == "SPEAKER_07"


def test_text_is_stripped_in_output():
    out = assign_speakers([seg(0.0, 1.0, "  hi  ")], [(0.0, 1.0, 0)])
    assert out[0]["text"] == "hi"


def test_multiple_segments_each_labeled():
    segs = [seg(0.0, 1.0, "a"), seg(10.0, 11.0, "b")]
    turns = [(0.0, 1.0, 0), (10.0, 11.0, 1)]
    out = assign_speakers(segs, turns)
    assert [d["speaker"] for d in out] == ["SPEAKER_00", "SPEAKER_01"]
    assert [d["text"] for d in out] == ["a", "b"]
