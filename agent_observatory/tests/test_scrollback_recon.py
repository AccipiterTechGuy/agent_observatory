"""Tests for observatory/scrollback_recon.py — the zero-LF scrollback reconstruction.

Covers the three byte-signature modes (frames / history / screen), the injectable
prefix rules (only frames mode may inject — the eight conventional CLIs must keep a
bit-identical attach stream), the relay gate, and the fingerprint cache. Synthetic
streams only; the live evidence for the card is produced separately.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from observatory import scrollback_recon as sr  # noqa: E402

BSU = b"\x1b[?2026h"
ESU = b"\x1b[?2026l"


def _frame(rows, cols=40, nrows=10):
    """One absolute-positioned repaint frame: CUP to (1,1) then fill rows."""
    out = bytearray()
    for i, row in enumerate(rows):
        out += b"\x1b[%d;1H%s" % (i + 1, row.encode())
        out += b"\x1b[K"          # erase to EOL, like a real repaint
    return bytes(out)


def _grok_like_stream(n_slides=14, rows_per_frame=8, cols=40, nrows=10):
    """A zero-LF stream of ?2026-wrapped frames whose content window slides down,
    grok-style: content rows CONTENT_000.. scroll through a fixed viewport, several
    frames per slide (like real streaming) with a ticking status row (the spinner).
    """
    stream = bytearray()
    total = rows_per_frame + n_slides
    tick = 0
    for slide in range(n_slides + 1):
        for _ in range(4):                       # frames per window state
            stream += BSU
            tick += 1
            window = ["CONTENT_%03d padded to a realistic row length" % n
                      for n in range(slide, slide + rows_per_frame)]
            stream += _frame(window + ["[status t=%04d]" % tick]
                             + [""] * (nrows - rows_per_frame - 1), cols, nrows)
            stream += ESU
    assert b"\n" not in bytes(stream) and b"\r" not in bytes(stream)
    assert len(stream) > 4096        # above the engine's minimum ring size
    return bytes(stream), total


def test_frames_mode_recovers_scrolled_off_rows():
    raw, total = _grok_like_stream()
    res = sr.reconstruct(raw, 40, 10)
    assert res.mode == "frames"
    assert res.ring_newlines == 0
    assert res.frames > 1
    text = res.text
    # every content row the viewport ever showed must be in the reconstruction,
    # including the ones that slid off the top
    for n in range(total):
        assert "CONTENT_%03d" % n in text, "lost CONTENT_%03d" % n


def test_frames_mode_row_appears_once():
    raw, _ = _grok_like_stream()
    res = sr.reconstruct(raw, 40, 10)
    hits = [r for r in res.rows if "CONTENT_003" in r]
    assert len(hits) == 1


def test_history_mode_for_conventional_scroller():
    raw = b"".join(b"row %04d with padding to pass the minimum ring size\r\n" % i
                   for i in range(200))
    res = sr.reconstruct(raw, 80, 24)
    assert res.mode == "history"
    assert "row 0000" in res.rows[0]
    assert any("row 0199" in r for r in res.rows)


def test_screen_mode_without_sync_markers():
    # SGR filler: bulk without cursor movement (printable filler would scroll it off)
    raw = b"\x1b[1;1Hhello\x1b[K\x1b[2;1Hworld\x1b[K" + b"\x1b[31m" * 900
    assert b"\n" not in raw
    res = sr.reconstruct(raw, 40, 10)
    assert res.mode == "screen"
    assert res.rows[0].startswith("hello")
    assert res.rows[1].startswith("world")


def test_tiny_ring_is_empty_mode():
    assert sr.reconstruct(b"", 80, 24).mode == "empty"
    assert sr.reconstruct(b"hi", 80, 24).mode == "empty"


def test_injectable_only_for_frames_mode():
    raw, _ = _grok_like_stream()
    block = sr.injectable(raw, 40, 10)
    assert block                       # frames mode injects
    assert b"CONTENT_000" in block
    # a conventional scroller must get NOTHING (its xterm scrollback already works;
    # injecting would change the eight healthy CLIs — the card's hard gate)
    lf = b"".join(b"row %04d with padding to pass the minimum ring size\r\n" % i
                  for i in range(200))
    assert sr.injectable(lf, 80, 24) == b""
    # a zero-LF stream without sync markers has no deep history to offer either
    assert sr.injectable(b"\x1b[1;1Hhi" + b"y" * 5000, 40, 10) == b""


def test_injectable_bounds():
    raw, _ = _grok_like_stream(n_slides=60, rows_per_frame=20, nrows=24)
    block = sr.injectable(raw, 40, 24)
    text = block[:block.index(b"\x1b[24;1H")] if b"\x1b[24;1H" in block else block
    assert len(text) <= sr.INJECT_MAX_BYTES + 16
    # content rows are capped; the scroll padding (scroll_rows+1 bare LFs) is extra
    assert block.count(b"\r\n") <= sr.INJECT_MAX_ROWS + 1 + 25


def test_relay_gate():
    assert sr.looks_absolute_positioned(b"x" * 5000)            # zero LF
    assert not sr.looks_absolute_positioned(b"a\n" * 3000)      # scrolling feed
    assert not sr.looks_absolute_positioned(b"tiny")            # below min bytes


def test_cache_returns_same_result():
    sr._cache.clear()
    raw, _ = _grok_like_stream()
    a = sr.reconstruct_cached(raw, 40, 10)
    b = sr.reconstruct_cached(raw, 40, 10)
    assert a is b


def test_never_raises_on_garbage():
    res = sr.reconstruct(bytes(range(256)) * 100, 80, 24)
    assert res.mode in ("frames", "history", "screen", "empty", "fallback")


# ---------------------------------------------------------------------------
# rework (auditor NEEDS_FIX #1/#2): geometry eras + bounded cost
# ---------------------------------------------------------------------------

def _era_frame(rows, tick, status_row):
    """One repaint frame: content rows from col 1, status at an absolute row."""
    out = bytearray(BSU)
    for i, row in enumerate(rows):
        out += b"\x1b[%d;1H%s\x1b[K" % (i + 1, row.encode())
    out += b"\x1b[%d;1H[status t=%05d]" % (status_row, tick)
    out += ESU
    return bytes(out)


def _mixed_era_stream():
    """300x300-era then 122x42-era (a tile fit-down), markers sliding in both."""
    stream = bytearray()
    tick = 0
    for slide in range(21):
        for _ in range(3):
            tick += 1
            win = ["AUDIT_GROK_%03d lorem ipsum dolor sit amet" % n
                   for n in range(slide, slide + 20)]
            stream += _era_frame(win, tick, 292)
    for slide in range(21, 68):
        for _ in range(3):
            tick += 1
            win = ["AUDIT_GROK_%03d lorem ipsum dolor sit amet" % n
                   for n in range(slide, slide + 20)]
            stream += _era_frame(win, tick, 37)
    return bytes(stream)


def test_mixed_geometry_ring_recovers_both_eras():
    import re
    raw = _mixed_era_stream()
    # the auditor's repro shape: reconstruct at the CURRENT (post-resize) geometry
    res = sr.reconstruct(raw, 122, 42)
    assert res.mode == "frames"
    nums = {int(m.group(1)) for m in re.finditer(r"AUDIT_GROK_(\d+)", res.text)}
    assert nums == set(range(87))
    # and at the spawn geometry, for the attach-time render
    res2 = sr.reconstruct(raw, 300, 300)
    nums2 = {int(m.group(1)) for m in re.finditer(r"AUDIT_GROK_(\d+)", res2.text)}
    assert nums2 == set(range(87))


def test_chunk_rows_detects_painted_height():
    chunk = b"\x1b[1;1H" + b"x" * 90 + b"\x1b[37;1H" + b"y" * 40
    assert sr._chunk_rows(chunk, 24) == 37


def test_fast_slides_are_not_marked_volatile():
    # 3 frames per slide = 33% in-place change rate: the old global threshold
    # (0.30) ate the transcript; the tick-based detector must not
    raw = _mixed_era_stream()
    frames = sr._frames_of(raw, 122, 42)
    vol = sr._volatile_rows(frames)
    content_idx = {i for f in frames for i, r in enumerate(f) if "AUDIT_GROK" in r}
    assert not (content_idx & vol)


def test_perf_smoke_bounded():
    import time
    raw = _mixed_era_stream() * 4         # ~1.7MB, near the 2MB ring cap
    t0 = time.time()
    res = sr.reconstruct(raw, 300, 300)
    assert time.time() - t0 < 20          # the pre-rework path took >60s
    assert res.mode == "frames"


def _opencode_like_stream(n_lines=120, width=100, nrows=30):
    """opencode's pattern: the whole reply block is RE-RENDERED on many frames
    (not slid like grok). Without compaction the stitch records the block ~10x
    and the injection bound cuts the reply's beginning (auditor rework #1)."""
    stream = bytearray()
    tick = 0
    lines = ["OPENCODE_AUDIT_%03d" % n for n in range(1, n_lines + 1)]
    shown: list[str] = []
    for ln in lines:
        shown.append(ln)
        for _ in range(3):                     # each line re-renders the block 3x
            tick += 1
            out = bytearray(BSU)
            window = shown[-(nrows - 6):]
            for i, row in enumerate(window):
                out += b"\x1b[%d;1H     %s\x1b[K" % (i + 4, row.encode())
            out += b"\x1b[%d;1H[thinking %d]" % (nrows - 2, tick)
            out += ESU
            stream += out
    return bytes(stream)


def test_opencode_block_rerender_does_not_inflate():
    import re
    raw = _opencode_like_stream()
    res = sr.reconstruct(raw, 100, 30)
    assert res.mode == "frames"
    nums = {int(m.group(1)) for m in re.finditer(r"OPENCODE_AUDIT_(\d+)", res.text)}
    assert nums == set(range(1, 121))
    marker_rows = [r for r in res.rows if "OPENCODE_AUDIT_" in r]
    assert len(marker_rows) <= 125            # one row per line, not ~10x
    assert len(res.rows) <= 400               # was 5411 on the live ring
    # and the injection bound must not cut the beginning anymore
    block = sr.injectable(raw, 100, 30)
    assert b"OPENCODE_AUDIT_001" in block and b"OPENCODE_AUDIT_120" in block


def test_identical_separators_within_one_frame_survive():
    """A table with two IDENTICAL separator rows in one logical frame must keep
    both — collapsing them breaks the border between rows, the card's explicit
    defect (auditor rework #2 finding)."""
    sep = "  +------------------------------+"
    frame_rows = [
        sep,
        "  | first row                    |",
        sep,
        "  | second row                   |",
        sep,
        "  | third row                    |",
        sep,
    ]
    stream = bytearray()
    for _ in range(6):                          # enough bulk to pass the ring floor
        stream += BSU
        for i, row in enumerate(frame_rows):
            stream += b"\x1b[%d;1H%s\x1b[K" % (i + 1, row.encode())
        stream += ESU
    raw = bytes(stream)
    res = sr.reconstruct(raw, 40, 10)
    assert res.mode == "frames"
    got = [r for r in res.rows if r.strip() == sep.strip()]
    assert len(got) == 4                      # all four separators preserved
    # order intact: first / sep / second / sep / third
    text = res.text
    assert text.index("first row") < text.index("second row") < text.index("third row")


def test_cr_driven_feed_is_not_injected():
    """claude's busy-pane tails are zero-LF but CR-driven (measured live:
    tail LF=0, CR=10,331). The gate must NOT fire and reconstruct must not
    stitch — its tile scrollback already shows clean recent lines today."""
    stream = bytearray()
    for i in range(60):
        stream += b"\x1b[1;1Hstatus line %03d\r" % i      # CR-driven repaint
        stream += b"content row %03d\r" % i
    raw = bytes(stream)
    assert b"\n" not in raw
    assert not sr.looks_absolute_positioned(raw)
    res = sr.reconstruct(raw, 80, 24)
    assert res.mode != "frames"
    assert sr.injectable(raw, 80, 24) == b""


def test_conventional_full_ring_never_reaches_reconstruction():
    """The relay's cheap gate sees only the capped tail; a codex pane mid
    absolute-repaint has a zero-LF/zero-CR tail but a conventional full ring.
    injectable() must reject on the FULL-ring signature without ever calling
    reconstruct (the pyte parse is the seconds-scale cost — auditor rework #4).
    """
    head = b"".join(b"conventional line %03d\r\n" % i for i in range(300))
    tail = b"\x1b[1;1Habsolute repaint without line feeds\x1b[K" * 3000
    raw = head + tail
    assert len(raw) > 131072
    assert raw[-131072:].count(b"\n") == 0 and raw[-131072:].count(b"\r") == 0
    called = []
    real = sr.reconstruct_cached
    sr.reconstruct_cached = lambda *a, **k: called.append(1) or real(*a, **k)
    try:
        block = sr.injectable(raw, 80, 24)
    finally:
        sr.reconstruct_cached = real
    assert block == b""
    assert not called, "reconstruct must not run for a conventional full ring"
