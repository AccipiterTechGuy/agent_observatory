"""The pane a delivery check READS is the pane it is reasoning about (observatory.pane_composer).

Regression cover for the 2026-08-15 R8 OpenCode stall (crew ``2026-08-15_0001``, RS#2): the crew
bootstrap was visibly sitting in OpenCode's composer, the crew could not see it, briefed on, and
RS#2 never joined.

THE MECHANISM, measured cold on the production spawn path (isolated ptyd, ``spawn_agent_pane`` /
``spawn_crew_agent``, 2026-08-18):

  * panes are spawned at ``config.PANE_SPAWN_ROWS`` = 300 rows;
  * every runtime we drive EXCEPT opencode pins its input box to the bottom of that grid, so the
    historical fixed 44-row tail always contains it;
  * opencode CENTRES the box — on a fresh 300-row pane it renders at rows ~149-155 with 140 blank
    rows below it and only the cwd/version status on row 299.

So the 44-row tail (rows 256-299) holds no composer at all. The fixtures in
``tests/fixtures/screens/composer/`` are the REAL captures, not hand-drawn: a body typed into opencode's
box is on screen and absent from the tail, which is what turned every downstream verdict wrong in
the dangerous direction (readiness never confirmed, "landed" a false NO, "submitted" a false YES).

The tests come in two halves and both are load-bearing:

  1. opencode is now SEEN — at 300 rows, after a resize, and with a submitted copy of the same
     prompt sitting in the transcript above the box.
  2. every other runtime is BYTE-IDENTICAL to the old fixed-tail answer. That is asserted against
     each runtime's own live 300-row capture, so "we only changed opencode" is measured, not
     asserted.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from observatory import config, pane_composer

SCREENS = Path(__file__).resolve().parent / "fixtures" / "screens" / "composer"

#: The body typed into every captured composer (see the fixture header comment in each file).
PROBE_HEAD = "PROBEHEAD"
PROBE_TAIL = "PROBETAIL"

#: Runtimes whose composer is pinned to the bottom of the grid — the whole "unchanged" claim.
BOTTOM_ANCHORED = ("claude", "codex", "qwen", "hermes", "grok", "antigravity")


def _screen(name: str) -> str:
    return (SCREENS / name).read_text(encoding="utf-8")


def _old_fixed_tail_region(screen: str) -> str:
    """What the code did BEFORE this fix: narrow a fixed 44-row tail with the generic locator."""
    tail = "\n".join(str(screen).splitlines()[-pane_composer.TAIL_LINES:])
    return pane_composer.region(tail, "")


# --------------------------------------------------------------- (1) opencode is now SEEN

def test_opencode_300row_composer_is_invisible_to_the_old_fixed_tail():
    """THE DEFECT, pinned from the real capture: the body is on screen and NOT in the 44-row tail.

    This is the test that fails on the old code — it is the reason the crew could not see a
    bootstrap that a human looking at the pane could read plainly."""
    screen = _screen("opencode_composer_300rows_typed.txt")
    assert len(screen.splitlines()) >= 250, "fixture must be a real full-height 300-row pane"
    assert PROBE_TAIL in screen, "the typed body must be on the captured screen"
    assert PROBE_TAIL not in _old_fixed_tail_region(screen), (
        "the fixture no longer reproduces the defect — the body must be OUTSIDE the 44-row tail")


def test_opencode_300row_composer_is_located():
    """THE FIX: at 300 rows the composer is found, and it holds the whole typed body."""
    screen = _screen("opencode_composer_300rows_typed.txt")
    box = pane_composer.region(screen, "opencode")
    assert PROBE_HEAD in box and PROBE_TAIL in box, (
        "the located composer must contain the body from its first row to its last")
    assert len(box.splitlines()) <= pane_composer.OC_MAX_BOX_ROWS, "the region must stay bounded"


def test_opencode_empty_composer_is_located_not_the_splash_logo():
    """An EMPTY centred composer resolves to the box, not to the ASCII splash logo above it."""
    screen = _screen("opencode_composer_300rows_idle.txt")
    box = pane_composer.region(screen, "opencode")
    assert "Ask anything" in box, "the empty composer's placeholder row must be in the region"
    assert "█" not in box, "the splash logo is not the composer"


def test_opencode_submitted_prompt_in_transcript_is_not_a_live_composer():
    """A prompt already SUBMITTED still shows in the transcript. It must not read as composer.

    This is the other half of the disease: a transcript copy is the same characters as a live
    composer copy, so a sensor that reads raw rows reports "still sitting in the box" forever —
    which makes submission-verification give up and the NEXT prompt of the same text get answered
    with a bare Enter instead of being typed."""
    screen = _screen("opencode_composer_300rows_after_submit.txt")
    assert "You are RS#2" in screen, "fixture must still show the submitted prompt on screen"
    box = pane_composer.region(screen, "opencode")
    assert "You are RS#2" not in box, "a transcript copy was mistaken for a live composer"
    assert "╹" in box, "the located region must be the real composer box"


def test_opencode_composer_is_found_after_a_resize():
    """A pane the browser shrank still resolves: the locator is structural, not a row number."""
    screen = _screen("opencode_composer_300rows_typed.txt")
    lines = screen.splitlines()
    found = pane_composer.locate_opencode(lines)
    assert found is not None
    top, bottom = found
    # Simulate a resized/re-rendered pane: the same box, now near the bottom of a 40-row screen.
    resized = "\n".join(["  transcript row"] * 30 + lines[top:bottom + 1] + ["  footer"])
    box = pane_composer.region(resized, "opencode")
    assert PROBE_TAIL in box and "transcript row" not in box


def test_opencode_without_its_box_degrades_to_the_generic_answer():
    """An opencode build whose frame we do not recognise falls back, it does not point at junk."""
    plain = "\n".join(["boot line"] * 8 + ["> some text"])
    assert pane_composer.locate_opencode(plain.splitlines()) is None
    assert pane_composer.region(plain, "opencode") == pane_composer.region(plain, "")


def test_opencode_lone_rule_with_no_box_above_is_not_a_composer():
    """A bare rule row (the splash underline) is not an input box."""
    assert pane_composer.locate_opencode(["▄", "  hello", "  world"]) is None


# ------------------------------------------- (2) every OTHER runtime is byte-for-byte unchanged

@pytest.mark.parametrize("runtime", BOTTOM_ANCHORED)
def test_bottom_anchored_runtime_region_is_byte_identical(runtime):
    """The region for a non-opencode runtime is EXACTLY the old fixed-tail answer.

    Asserted against that runtime's own live capture at the same 300-row spawn geometry, so this
    is a measurement of "nothing else moved", not a hope."""
    screen = _screen(f"{runtime}_composer_typed_300rows.txt")
    assert pane_composer.region(screen, runtime) == _old_fixed_tail_region(screen)


@pytest.mark.parametrize("runtime", BOTTOM_ANCHORED)
def test_bottom_anchored_runtime_composer_holds_the_body(runtime):
    """...and that unchanged answer still contains the typed body — the capture proves the tail
    read was never broken for these runtimes, so widening it would be a change for no defect."""
    screen = _screen(f"{runtime}_composer_typed_300rows.txt")
    assert PROBE_TAIL in pane_composer.region(screen, runtime)


@pytest.mark.parametrize("runtime", BOTTOM_ANCHORED + ("", "bash", "kimi", "local"))
def test_bottom_anchored_window_is_the_historical_tail(runtime):
    """The READ WINDOW for every non-opencode runtime stays 44 rows regardless of pane height."""
    for rows in (None, 0, 34, 300, 100000):
        assert pane_composer.window_lines(runtime, rows) == pane_composer.TAIL_LINES


def test_opencode_window_follows_geometry_and_stays_bounded():
    """opencode reads its own grid height — bounded above and below, never scrollback."""
    assert pane_composer.window_lines("opencode", 300) == 300
    assert pane_composer.window_lines("opencode", 34) == pane_composer.TAIL_LINES
    assert pane_composer.window_lines("opencode", None) == pane_composer.DEFAULT_WINDOW_LINES
    assert pane_composer.window_lines("opencode", 0) == pane_composer.DEFAULT_WINDOW_LINES
    assert pane_composer.window_lines("opencode", "junk") == pane_composer.DEFAULT_WINDOW_LINES
    assert pane_composer.window_lines("opencode", 10 ** 6) == pane_composer.MAX_WINDOW_LINES
    assert pane_composer.window_lines("OpenCode", 300) == 300      # case-insensitive


def test_default_window_covers_the_real_spawn_geometry():
    """The fallback window must still reach a composer centred in a freshly spawned pane."""
    assert pane_composer.DEFAULT_WINDOW_LINES >= config.PANE_SPAWN_ROWS


def test_generic_divider_set_is_unchanged():
    """`is_divider` defines every non-opencode composer verdict — its alphabet may not drift."""
    assert pane_composer.FRAME_CHARS == frozenset("│┃║╎┆┊|╭╮╰╯┌┐└┘╔╗╚╝─━┄┈╌═")
    assert pane_composer.is_divider("╭────────╮")
    assert pane_composer.is_divider("────────")
    assert not pane_composer.is_divider("│ my prompt │")
    assert not pane_composer.is_divider("")
