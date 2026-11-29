"""Pure tests for vtt.cli helpers — _derive_hashtags + _norm_chapters.

Importing vtt.cli is safe: its heavy deps (sherpa-onnx, NeMo, yt-dlp, …) are lazy /
soft imported. We never call functions that touch the network or load a model.
"""
from vtt.cli import _derive_hashtags, _norm_chapters


# --------------------------- _derive_hashtags ------------------------------ #

def test_hashtags_from_title_and_description():
    raw = {"title": "Cooking #Pasta", "description": "best #recipe ever"}
    assert _derive_hashtags(raw) == ["#Pasta", "#recipe"]


def test_hashtags_case_insensitive_dedup_keeps_first_seen():
    raw = {"title": "#Fun and #Cool", "description": "more #fun #news"}
    # #fun dups #Fun (case-insensitive) -> first-seen "#Fun" kept; #Cool, #news added
    assert _derive_hashtags(raw) == ["#Fun", "#Cool", "#news"]


def test_hashtags_capped_at_40():
    desc = " ".join(f"#tag{i}" for i in range(60))
    out = _derive_hashtags({"title": "", "description": desc})
    assert len(out) == 40
    assert out[0] == "#tag0"
    assert out[-1] == "#tag39"


def test_hashtags_none_when_no_hash():
    assert _derive_hashtags({"title": "no tags here", "description": "plain text"}) == []


def test_hashtags_tolerates_missing_fields():
    assert _derive_hashtags({}) == []
    assert _derive_hashtags({"title": None, "description": None}) == []
    assert _derive_hashtags({"description": "#solo"}) == ["#solo"]


# ---------------------------- _norm_chapters ------------------------------- #

def test_norm_chapters_maps_yt_dlp_shape():
    chapters = [
        {"start_time": 0.0, "end_time": 30.0, "title": "Intro"},
        {"start_time": 30.0, "end_time": 90.0, "title": "Main"},
    ]
    out = _norm_chapters(chapters)
    assert out == [
        {"start": 0.0, "end": 30.0, "title": "Intro"},
        {"start": 30.0, "end": 90.0, "title": "Main"},
    ]


def test_norm_chapters_skips_non_dict_entries():
    chapters = [
        {"start_time": 0, "end_time": 5, "title": "ok"},
        "garbage",
        None,
        42,
        {"start_time": 5, "end_time": 10, "title": "ok2"},
    ]
    out = _norm_chapters(chapters)
    assert [c["title"] for c in out] == ["ok", "ok2"]


def test_norm_chapters_missing_keys_become_none():
    out = _norm_chapters([{"title": "only-title"}])
    assert out == [{"start": None, "end": None, "title": "only-title"}]


def test_norm_chapters_empty_and_none():
    assert _norm_chapters([]) == []
    assert _norm_chapters(None) == []
