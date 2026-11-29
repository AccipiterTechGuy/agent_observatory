"""Pure tests for vtt.ocr._is_duplicate — the near-identical-overlay collapse.

We ONLY touch the pure string-similarity helper. No frame sampling, no PyAV,
no RapidOCR is imported or exercised here.
"""
from vtt.ocr import _DEDUP_RATIO, _is_duplicate


def test_dedup_ratio_constant_is_point_nine():
    # the boundary tests below assume the 0.9 threshold
    assert _DEDUP_RATIO == 0.9


def test_none_last_is_never_duplicate():
    assert _is_duplicate("anything", None) is False


def test_identical_is_duplicate():
    assert _is_duplicate("BUY NOW", "BUY NOW") is True


def test_ratio_at_boundary_is_duplicate():
    # SequenceMatcher ratio of these two is exactly 0.9 -> >= threshold -> True
    assert _is_duplicate("aaaaaaaaaa", "aaaaaaaaab") is True


def test_ratio_just_below_boundary_is_not_duplicate():
    # SequenceMatcher ratio is 0.8 -> below threshold -> False
    assert _is_duplicate("aaaaa", "aaaab") is False


def test_whitespace_only_difference_is_near_dupe():
    # leading/trailing trimmed by strip(); inner double-space still scores >= 0.9
    assert _is_duplicate("hello world", "hello  world") is True
    # pure leading/trailing whitespace difference is an exact match after strip()
    assert _is_duplicate("  same text  ", "same text") is True
