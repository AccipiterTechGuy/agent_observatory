"""Pure tests for vtt.writers — JSON/text sidecar writers, fully local.

All writers take plain objects (duck-typed segments / dicts) and a tmp path; nothing
here touches the network, an ASR engine, or any model. Segment objects are
SimpleNamespace mirroring either a caption Seg (no words / no avg_logprob) or a real
STT segment with word timings.
"""
import json
import math
from types import SimpleNamespace

from vtt import writers


def cap_seg(start=0.0, end=1.0, text=" hi "):
    """Caption-derived segment: no word timings, no logprob (degrade path)."""
    return SimpleNamespace(start=start, end=end, text=text,
                           words=None, avg_logprob=None, no_speech_prob=None)


def word():
    return SimpleNamespace(start=0.0, end=0.5, word="hi", probability=0.812345)


def word_seg():
    """Real STT segment with one word + a logprob."""
    return SimpleNamespace(start=0.0, end=1.0, text="hi", words=[word()],
                           avg_logprob=-0.1, no_speech_prob=0.01)


def info_obj():
    return SimpleNamespace(language="en", language_probability=0.99, duration=12.3)


# ----------------------- write_segments_json ------------------------------- #

def test_segments_json_degrades_on_captionlike_segs(tmp_path):
    p = tmp_path / "segments.json"
    writers.write_segments_json(p, segments=[cap_seg()], info=info_obj(), model="m")
    d = json.loads(p.read_text(encoding="utf-8"))
    seg = d["segments"][0]
    assert seg["words"] == []                 # no words -> empty list, not error
    assert seg["confidence"] is None          # no avg_logprob -> null
    assert seg["text"] == "hi"                # stripped
    assert d["language"] == "en"
    assert d["model"] == "m"


def test_segments_json_confidence_from_logprob(tmp_path):
    p = tmp_path / "segments.json"
    writers.write_segments_json(p, segments=[word_seg()], info=info_obj(), model="m")
    seg = json.loads(p.read_text(encoding="utf-8"))["segments"][0]
    conf = seg["confidence"]
    assert conf == round(math.exp(-0.1), 4)
    assert 0.0 < conf <= 1.0
    assert seg["words"] == [
        {"start": 0.0, "end": 0.5, "word": "hi", "probability": 0.8123}
    ]
    assert seg["no_speech_prob"] == 0.01


# ------------------------- write_vtt_words --------------------------------- #

def test_vtt_words_noop_when_no_words(tmp_path):
    p = tmp_path / "subtitles.words.vtt"
    writers.write_vtt_words(p, [cap_seg()])
    assert not p.exists()                      # nothing written


def test_vtt_words_writes_per_word_cues(tmp_path):
    p = tmp_path / "subtitles.words.vtt"
    writers.write_vtt_words(p, [word_seg()])
    assert p.exists()
    txt = p.read_text(encoding="utf-8")
    assert txt.startswith("WEBVTT")
    assert "00:00:00.000 --> 00:00:00.500" in txt
    assert "hi" in txt


# ------------------------ write_onscreen_text ------------------------------ #

def test_onscreen_text_noop_when_empty(tmp_path):
    p = tmp_path / "onscreen_text.txt"
    writers.write_onscreen_text(p, [])
    assert not p.exists()


def test_onscreen_text_happy_path(tmp_path):
    p = tmp_path / "onscreen_text.txt"
    writers.write_onscreen_text(p, [{"time": 1.5, "text": "BUY\nNOW"}])
    txt = p.read_text(encoding="utf-8")
    assert "ON-SCREEN TEXT (OCR)" in txt
    assert "blocks      : 1" in txt
    # multi-line OCR text is flattened onto one timestamped line
    assert "[00:00:01.500] BUY NOW" in txt


# ------------------------ write_speakers_json ------------------------------ #

def test_speakers_json_noop_when_empty(tmp_path):
    p = tmp_path / "speakers.json"
    writers.write_speakers_json(p, turns=[], labeled=[], num_speakers=0)
    assert not p.exists()


def test_speakers_json_happy_path(tmp_path):
    p = tmp_path / "speakers.json"
    labeled = [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00", "text": "hi"}]
    writers.write_speakers_json(p, turns=[(0.0, 1.0, 0)], labeled=labeled, num_speakers=1)
    d = json.loads(p.read_text(encoding="utf-8"))
    assert d["num_speakers"] == 1
    assert d["turns"] == [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"}]
    assert d["segments"] == labeled


# ---------------------- write_speaker_transcript --------------------------- #

def test_speaker_transcript_noop_when_empty(tmp_path):
    p = tmp_path / "transcript.speakers.txt"
    writers.write_speaker_transcript(p, [])
    assert not p.exists()


def test_speaker_transcript_happy_path(tmp_path):
    p = tmp_path / "transcript.speakers.txt"
    labeled = [
        {"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00", "text": "hello"},
        {"start": 1.0, "end": 2.0, "speaker": "SPEAKER_??", "text": "world"},
    ]
    writers.write_speaker_transcript(p, labeled)
    txt = p.read_text(encoding="utf-8")
    assert "SPEAKER-LABELED TRANSCRIPT" in txt
    # unknown speakers are not counted toward the speaker total -> only SPEAKER_00
    assert "speakers    : 1" in txt
    assert "[00:00:00.000 -> 00:00:01.000] SPEAKER_00: hello" in txt
    assert "SPEAKER_??: world" in txt


# ------------------------------ write_info --------------------------------- #

def test_write_info_renders_all_sections(tmp_path):
    p = tmp_path / "info.md"
    meta = {
        "title": "My Vid",
        "hashtags": ["#a", "#b"],
        "description": "a great clip",
        "chapters": [{"start": 0.0, "title": "Intro"}],
        "comments": [{"author": "x", "likes": 3, "text": "nice"}],
    }
    writers.write_info(p, meta)
    txt = p.read_text(encoding="utf-8")
    assert txt.startswith("# My Vid")
    assert "**Hashtags:** #a #b" in txt
    assert "## Description" in txt
    assert "a great clip" in txt
    assert "## Chapters" in txt
    assert "`00:00:00.000` Intro" in txt
    assert "## Top comments (1)" in txt
    assert "**x** (+3): nice" in txt


def test_write_info_minimal_meta(tmp_path):
    p = tmp_path / "info.md"
    writers.write_info(p, {"id": "abc123"})
    txt = p.read_text(encoding="utf-8")
    # falls back to id for the heading; no optional sections emitted
    assert txt.startswith("# abc123")
    assert "## Chapters" not in txt
    assert "Hashtags" not in txt
    assert "## Top comments" not in txt
