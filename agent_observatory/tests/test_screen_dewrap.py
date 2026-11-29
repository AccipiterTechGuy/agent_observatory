"""Shared SCREEN de-wrap mechanism + the per-CLI barrier wiring.

The de-wrap rejoins pyte character-wraps (a long reply the grid split into full-width rows, breaking
a word mid-character). Each history-kind parser passes its OWN `_wrap_barrier` (its `_is_chrome` plus
its user/tool marker) so prose is never glued to that CLI's chrome. hermes' behaviour is covered in
test_hermes_transcript; here we lock the shared mechanism and the antigravity/qwen/grok/kimi wiring.
"""
from __future__ import annotations

from observatory import screen_dewrap
from observatory import antigravity_transcript as at
from observatory import qwen_transcript as qt
from observatory import grok_transcript as gt
from observatory import kimi_transcript as kt


def _barrier(line):  # a minimal barrier: blank / border / "> user"
    s = line.strip()
    return (not s) or s.startswith("─") or s.startswith(">")


def test_dewrap_rejoins_midword():
    a = "x" * 90 + " the symbolic li"          # full-width row (len 106) ending mid-word 'li'
    assert len(a) >= screen_dewrap.WRAP_MIN_WIDTH
    assert screen_dewrap.dewrap([a, "nk to the array."], _barrier) == [a + "nk to the array."]


def test_dewrap_space_after_sentence_punctuation():
    a = "y" * 99 + "."                          # full-width row (len 100) ending a clause
    assert screen_dewrap.dewrap([a, "Next clause."], _barrier) == ["y" * 99 + ". Next clause."]


def test_dewrap_grid_edge_break_on_a_SPACE_keeps_the_separator():
    """A grid-edge wrap is not proof a WORD was split.

    Verbatim from the live qwen story probe (pane 9ab396191563, 2026-07-20): the reply's paragraphs
    are indented 4, and a row packed to the literal 300-col edge is followed by a row indented 5 —
    that extra space IS the word separator pyte pushed off the edge. Joining with no space fused
    five word pairs in one reply ("apprenticejob", "lockin", "youtried", "sheknew", "roomof") and
    every acceptance check still passed, because they all compare whitespace-stripped text.
    """
    a = "    " + "w" * 275 + " her first apprentice"      # indent 4, exactly 300 wide, ends a word
    b = "     job in 1987, a Chubb detector in a basement."   # indent 5 = 4 + the eaten separator
    assert len(a) == 300
    out = screen_dewrap.dewrap([a, b], _barrier)
    assert out == [a + " " + "job in 1987, a Chubb detector in a basement."]
    assert "apprenticejob" not in out[0]


def test_dewrap_grid_edge_break_midword_still_joins_without_space():
    """The counterpart: same width, but the continuation is NOT extra-indented -> a real mid-word
    split, which must still rejoin with no space (hermes' original case)."""
    a = "    " + "w" * 280 + " the symbolic li"           # indent 4, 300 wide, split mid-word
    b = "    nk to the array."                            # indent 4 — same block indent, no separator
    assert len(a) == 300
    out = screen_dewrap.dewrap([a, b], _barrier)
    assert out == [a + "nk to the array."]
    assert "symbolic link to the array." in out[0]


def test_dewrap_never_glues_prose_to_border():
    row, border = "z" * 100, "─" * 100
    assert screen_dewrap.dewrap([row, border, "After."], _barrier) == [row, border, "After."]


def test_dewrap_noop_when_narrow():
    rows = ["short", "lines", "here"]           # width 5 < WRAP_MIN_WIDTH
    assert screen_dewrap.dewrap(rows, _barrier) == rows


def test_dewrap_word_wrap_reflow():
    # Word-wrap (antigravity): a full-width BORDER pins the grid edge (300); prose breaks at spaces
    # BELOW it, so a row is < grid but the next word wouldn't have fit -> rejoin WITH one space.
    border = "─" * 300                                   # sets the literal grid edge
    a = "the keeper " * 26 + "and"                       # 289 chars, ends at a word, below the edge
    b = "reported the storm to the distant harbor master."
    assert screen_dewrap.dewrap([border, a, b], _barrier) == [border, a + " " + b]


def test_dewrap_word_wrap_keeps_deliberate_short_line():
    border = "─" * 300
    out = screen_dewrap.dewrap([border, "The end.", "A new paragraph starts on its own line."], _barrier)
    assert out == [border, "The end.", "A new paragraph starts on its own line."]


# ── per-CLI barriers: chrome + role markers ARE barriers, prose is NOT ───────────────────────────

def test_antigravity_barrier():
    assert at._wrap_barrier("> tell me a story") is True            # user marker
    assert at._wrap_barrier("● ListDir(/x) (ctrl+o to expand)") is True  # tool / chrome
    assert at._wrap_barrier("─" * 40) is True                       # border
    assert at._wrap_barrier("  The agent traversed the imports") is False  # prose survives


def test_qwen_barrier():
    assert qt._wrap_barrier("❯ list the files") is True
    assert qt._wrap_barrier("─" * 40) is True
    assert qt._wrap_barrier("  it found a symbolic link in the tree") is False


def test_grok_barrier():
    assert gt._wrap_barrier("❯ build a snake game") is True
    assert gt._wrap_barrier("─" * 40) is True
    assert gt._wrap_barrier("Created snake.py with a classic pygame loop.") is False  # prose survives


def test_kimi_barrier():
    assert kt._wrap_barrier("• Used Read(/x)") is True              # tool line
    assert kt._wrap_barrier("─" * 40) is True
    assert kt._wrap_barrier("the host system began to grow suspicious of the memory") is False


def test_antigravity_parse_dewraps_wrapped_reply():
    # End-to-end: an antigravity reply whose prose wrapped mid-word reads as one word after parse.
    # The "? for shortcuts" idle footer marks the turn COMPLETE (antigravity only emits a completed
    # reply), so the de-wrapped prose actually reaches the output.
    reply1 = ("  The agent initialized its environment and began checking the diffs, but as it "
              "traversed the imports it found a symbolic li")
    cap = ["> tell a story", reply1, "nk pointing outside the sandbox.", "──────", "? for shortcuts"]
    assert len(reply1) >= screen_dewrap.WRAP_MIN_WIDTH
    out = at.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "symbolic link pointing outside the sandbox." in blob
    assert not any(l.endswith("li") for l in out)
