"""Pure tests for vtt.util — slugify + timestamp formatters. No network/models."""
from vtt.util import slugify, fmt_ts, srt_ts, vtt_ts


# ----------------------------- slugify ------------------------------------- #

def test_slugify_path_traversal_is_neutralized():
    out = slugify("../../../etc/passwd")
    assert "/" not in out
    assert ".." not in out
    assert "\\" not in out
    # collapses to a single safe component (no separators survive)
    assert out == "etcpasswd"


def test_slugify_keeps_unicode():
    assert slugify("café日本") == "café日本"


def test_slugify_whitespace_becomes_underscore():
    assert slugify("hello world  foo") == "hello_world_foo"
    # underscores are themselves collapsed into a single underscore run
    assert slugify("a   b") == "a_b"


def test_slugify_truncates_to_80_chars():
    out = slugify("a" * 200)
    assert len(out) == 80
    assert out == "a" * 80


def test_slugify_empty_uses_fallback():
    assert slugify("") == "item"
    # punctuation-only also strips to empty -> fallback
    assert slugify("...") == "item"
    assert slugify("///") == "item"


def test_slugify_custom_fallback():
    assert slugify("", fallback="video") == "video"


# --------------------------- timestamp fmt --------------------------------- #

def test_fmt_ts_known_value_uses_dot():
    # 1h 1m 1.5s
    assert fmt_ts(3661.5) == "01:01:01.500"


def test_srt_ts_uses_comma_millis():
    assert srt_ts(3661.5) == "01:01:01,500"


def test_vtt_ts_uses_dot_millis():
    assert vtt_ts(3661.5) == "01:01:01.500"


def test_fmt_ts_zero():
    assert fmt_ts(0) == "00:00:00.000"


def test_ts_none_is_zero():
    assert fmt_ts(None) == "00:00:00.000"
    assert vtt_ts(None) == "00:00:00.000"
    assert srt_ts(None) == "00:00:00,000"


def test_srt_only_swaps_the_millis_separator():
    # the hour/min/sec colons remain colons; only the decimal point flips to a comma
    s = srt_ts(3661.5)
    assert s.count(":") == 2
    assert s.count(",") == 1
    assert "." not in s
