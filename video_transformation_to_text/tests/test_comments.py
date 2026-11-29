"""Pure tests for vtt.sources._normalize_comments — no yt-dlp, no network."""
from vtt.sources import _normalize_comments


def test_textless_comments_are_dropped():
    raw = [
        {"text": "", "like_count": 5, "author": "a"},
        {"text": "   ", "like_count": 5, "author": "b"},
        {"like_count": 5, "author": "c"},              # no text key
        {"text": "keep me", "like_count": 5, "author": "d"},
    ]
    out = _normalize_comments(raw, 10, "top")
    assert [c["text"] for c in out] == ["keep me"]


def test_top_sort_orders_by_likes_desc():
    raw = [
        {"text": "low", "like_count": 1, "author": "a"},
        {"text": "high", "like_count": 100, "author": "b"},
        {"text": "mid", "like_count": 10, "author": "c"},
    ]
    out = _normalize_comments(raw, 10, "top")
    assert [c["text"] for c in out] == ["high", "mid", "low"]


def test_missing_like_count_sorts_last_but_stable():
    raw = [
        {"text": "no-likes-1", "author": "a"},            # missing like_count -> treated as -1
        {"text": "liked", "like_count": 5, "author": "b"},
        {"text": "no-likes-2", "author": "c"},            # also missing -> stays after no-likes-1
    ]
    out = _normalize_comments(raw, 10, "top")
    assert out[0]["text"] == "liked"
    # the two like-less comments keep their original relative order (stable sort)
    assert [c["text"] for c in out[1:]] == ["no-likes-1", "no-likes-2"]


def test_truncates_to_max_comments():
    raw = [{"text": f"c{i}", "like_count": i, "author": "a"} for i in range(10)]
    out = _normalize_comments(raw, 3, "top")
    assert len(out) == 3
    # top 3 by likes
    assert [c["text"] for c in out] == ["c9", "c8", "c7"]


def test_output_shape_is_exactly_author_likes_text():
    raw = [{"text": "hi", "like_count": 5, "author": "me",
            "id": "x", "timestamp": 123, "_extra": "junk"}]
    out = _normalize_comments(raw, 10, "top")
    assert out == [{"author": "me", "likes": 5, "text": "hi"}]
    assert set(out[0].keys()) == {"author", "likes", "text"}


def test_text_is_stripped():
    raw = [{"text": "  spaced  ", "like_count": 1, "author": "a"}]
    out = _normalize_comments(raw, 10, "top")
    assert out[0]["text"] == "spaced"


def test_non_top_sort_preserves_input_order():
    raw = [
        {"text": "first", "like_count": 1, "author": "a"},
        {"text": "second", "like_count": 100, "author": "b"},
    ]
    out = _normalize_comments(raw, 10, "new")
    assert [c["text"] for c in out] == ["first", "second"]


def test_none_raw_returns_empty():
    assert _normalize_comments(None, 10, "top") == []
    assert _normalize_comments([], 10, "top") == []
