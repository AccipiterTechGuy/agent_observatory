"""Pure tests for vtt.captions parsers — _parse_json3 / _parse_vtt / _dedup.

No network: we feed raw strings/objects directly, never call fetch_captions().
"""
import json

from vtt.captions import Seg, _dedup, _parse_json3, _parse_vtt


# --------------------------- _parse_json3 ---------------------------------- #

def test_parse_json3_segs_become_cues_with_seconds():
    data = json.dumps({"events": [
        {"tStartMs": 1000, "dDurationMs": 2000,
         "segs": [{"utf8": "hello"}, {"utf8": " world"}]},
    ]})
    out = _parse_json3(data)
    assert len(out) == 1
    cue = out[0]
    assert cue.text == "hello world"
    assert cue.start == 1.0          # 1000 ms -> 1.0 s
    assert cue.end == 3.0            # start + 2000 ms


def test_parse_json3_drops_blank_and_segless_events():
    data = json.dumps({"events": [
        {"tStartMs": 0, "segs": [{"utf8": "\n"}]},   # newline-only -> dropped
        {"tStartMs": 1000, "segs": [{"utf8": "   "}]},  # whitespace-only -> dropped
        {"tStartMs": 2000},                            # no segs key -> dropped
        {"tStartMs": 3000, "segs": []},                # empty segs -> dropped
        {"tStartMs": 4000, "dDurationMs": 500, "segs": [{"utf8": "keep"}]},
    ]})
    out = _parse_json3(data)
    assert [c.text for c in out] == ["keep"]


def test_parse_json3_missing_duration_makes_zero_length_cue():
    data = json.dumps({"events": [
        {"tStartMs": 5000, "segs": [{"utf8": "x"}]},
    ]})
    out = _parse_json3(data)
    assert out[0].start == 5.0
    assert out[0].end == 5.0


def test_parse_json3_invalid_json_returns_empty():
    assert _parse_json3("not json {{{") == []


# ---------------------------- _parse_vtt ----------------------------------- #

def test_parse_vtt_numbered_cue_id_not_folded_into_text():
    data = (
        "WEBVTT\n\n"
        "1\n"
        "00:00:01.000 --> 00:00:02.000\n"
        "first cue\n"
    )
    out = _parse_vtt(data)
    assert len(out) == 1
    assert out[0].text == "first cue"          # NOT "1 first cue"
    assert out[0].start == 1.0
    assert out[0].end == 2.0


def test_parse_vtt_named_cue_id_excluded():
    data = (
        "WEBVTT\n\n"
        "intro-cue\n"
        "00:00:03.000 --> 00:00:04.000\n"
        "spoken text\n"
    )
    out = _parse_vtt(data)
    assert out[0].text == "spoken text"        # the named id line is dropped


def test_parse_vtt_strips_inline_tags():
    data = (
        "WEBVTT\n\n"
        "00:00:00.000 --> 00:00:01.000\n"
        "<00:00:00.000><c>hello</c> <c>world</c>\n"
    )
    out = _parse_vtt(data)
    assert out[0].text == "hello world"


def test_parse_vtt_joins_multiline_cue():
    data = (
        "WEBVTT\n\n"
        "00:00:00.000 --> 00:00:02.000\n"
        "line one\n"
        "line two\n"
    )
    out = _parse_vtt(data)
    assert out[0].text == "line one line two"


def test_parse_vtt_tolerates_cue_settings():
    data = (
        "WEBVTT\n\n"
        "00:00:00.000 --> 00:00:01.000 align:start position:0%\n"
        "with settings\n"
    )
    out = _parse_vtt(data)
    assert len(out) == 1
    assert out[0].text == "with settings"
    assert out[0].start == 0.0
    assert out[0].end == 1.0


def test_parse_vtt_accepts_comma_or_dot_millis():
    data = (
        "WEBVTT\n\n"
        "00:00:01,250 --> 00:00:02,500\n"
        "comma millis\n"
    )
    out = _parse_vtt(data)
    assert out[0].start == 1.25
    assert out[0].end == 2.5


def test_parse_vtt_block_without_arrow_ignored():
    data = (
        "WEBVTT\n"
        "Kind: captions\n\n"
        "00:00:00.000 --> 00:00:01.000\n"
        "real\n"
    )
    out = _parse_vtt(data)
    assert [c.text for c in out] == ["real"]


# ------------------------------ _dedup ------------------------------------- #

def test_dedup_exact_repeat_merges_and_extends_end():
    segs = [Seg(0.0, 1.0, "hello"), Seg(1.0, 2.0, "hello")]
    out = _dedup(segs)
    assert len(out) == 1
    assert out[0].text == "hello"
    assert out[0].end == 2.0          # end extended to the later cue


def test_dedup_rolling_overlap_collapses_to_longer():
    segs = [Seg(0.0, 1.0, "hello"), Seg(1.0, 2.0, "hello"),
            Seg(2.0, 3.0, "hello world")]
    out = _dedup(segs)
    assert len(out) == 1
    # the rolling continuation replaces with the longer cue
    assert out[0].text == "hello world"
    assert out[0].start == 2.0
    assert out[0].end == 3.0


def test_dedup_keeps_distinct():
    segs = [Seg(0.0, 1.0, "alpha"), Seg(1.0, 2.0, "beta")]
    out = _dedup(segs)
    assert [s.text for s in out] == ["alpha", "beta"]


def test_dedup_empty_input():
    assert _dedup([]) == []
