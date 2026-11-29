"""Shared SCREEN de-wrap — rejoin pyte character-wraps.

A long logical reply line, rendered into a fixed-width pyte grid, is hard-wrapped into full-width
rows that split words MID-CHARACTER ("…the shape of her vo" / "ice."). The raw ring keeps the line
intact, but the scrolling/repainting history-kinds (hermes/antigravity/qwen/grok/kimi) are parsed
from the SCREEN render, so the split leaks into the Conversation and reads as cut mid-word (and the
differing wrap point even defeats turn-dedup, repeating the reply).

This is the generic MECHANISM, extracted from hermes_transcript so every history-kind can reuse it.
Each CLI passes its OWN ``is_barrier`` predicate — a row that is structural CHROME (border, gutter,
role marker, status, spinner, blank): it is never merged as a continuation and never counts as a
full prose row, so prose is never glued to that CLI's chrome. Use each parser's own ``_is_chrome``
(+ its user/tool marker) so the barrier is exactly as strong as the parser's own filtering.

Run this BEFORE the parser's chrome filtering, on RAW lines (leading/trailing spaces intact): the
full-width signal — a row whose visible length == the grid width, packed to the edge — needs them.
"""
from __future__ import annotations

from typing import Callable, List

WRAP_MIN_WIDTH = 100   # below this the pane is too narrow for a real terminal wrap — leave alone


def _continues(a: str, b: str, grid: int, prose_w: int, narrow: bool = False) -> bool:
    """True if prose row ``b`` is a wrap-continuation of the previous full prose row ``a``.

    Handles BOTH wrap styles a TUI can use:
      * CHARACTER-wrap (hermes): pyte packs a long logical line to the literal grid edge, so ``a`` is
        exactly ``grid`` wide and ``b`` carries the rest of the split word.
      * WORD-wrap (antigravity & friends): the CLI breaks at the last space BELOW the grid edge, so
        ``a`` is shorter than ``grid`` but ``b``'s first word would not have fit within ``prose_w``
        (the widest prose line, ≈ the CLI's own wrap column) — ``len(a)+1+len(word) > prose_w``.

    ``narrow`` (kimi's split-window panes, ~60–70 cols): the word-wrap heuristic misfires when every
    prose row sits within a few chars of the grid (a sentence ending near the edge fuses with the
    next line — live 2026-07-22). Only HARD evidence joins rows: ``a`` packed to the edge ending on
    a word character (a mid-word/mid-phrase split), or ``b`` opening with punctuation (a sentence
    that plainly continues: "…black-rock coast" + ", with one road in").
    """
    if narrow:
        if len(a) >= grid - 2 and not a.endswith(" ") and a[-1:].isalnum():
            return True
        return bool(b.lstrip()[:1] in ",.;:!?)]}")
    if len(a) >= grid and not a.endswith(" "):
        return True                                          # char-wrap: packed to the literal grid edge
    first = b.lstrip(" ").split(" ", 1)[0]
    return len(a) + 1 + len(first) > prose_w                 # word-wrap: b's first word didn't fit


def dewrap(lines: List[str], is_barrier: Callable[[str], bool], min_width: int = WRAP_MIN_WIDTH) -> List[str]:
    """Rejoin pyte SCREEN wraps. ``is_barrier(raw_line)`` is True for structural chrome.

    Two widths drive the decision: ``grid`` is the literal terminal width (the max row length, which a
    full-width border pins even when prose word-wraps short of the edge); ``prose_w`` is the widest
    prose line (≈ the CLI's own word-wrap column, below the grid edge). A row that ``_continues`` the
    previous full prose row is merged into it: NO space when the previous row was packed to a word char
    at the literal grid edge (mid-word char-wrap), otherwise a single space (word-wrap / sentence end).
    Structural chrome and blank lines reset the run, so prose is never glued to chrome.

    ``min_width`` lowers the grid floor for CLIs whose panes are legitimately narrow (kimi in a
    split window runs at ~60–70 cols, where the 100-col floor would leave every reply cut mid-word
    — observed live 2026-07-22). Callers with full-width terminals keep the default.
    """
    rows = [str(l).rstrip("\r\n") for l in lines]
    if len(rows) < 2:
        return rows
    grid = max(len(r) for r in rows)
    if grid < min_width:
        return rows
    prose_lens = [len(r) for r in rows if r.strip() and not is_barrier(r)]
    if not prose_lens:
        return rows
    prose_w = max(prose_lens)
    narrow = min_width < WRAP_MIN_WIDTH
    out: List[str] = []
    prev = None                # the previous PHYSICAL prose row (None right after a barrier/blank)
    for r in rows:
        if not r.strip() or is_barrier(r):
            out.append(r)
            prev = None
            continue
        if out and prev is not None and _continues(prev, r, grid, prose_w, narrow):
            cont = r.lstrip(" ")
            # A row packed to the literal grid edge did NOT necessarily split a WORD: when the
            # break fell on a space, pyte pushes that separator onto the continuation row, which
            # therefore carries one more leading space than the block it continues. `lstrip`
            # destroys that evidence, so the indents must be compared BEFORE it — otherwise the
            # two words are glued ("…her first apprentice" + " job in 1987" -> "apprenticejob").
            # Live qwen story probe, 5 fusions in one reply, every one at indent 4 -> 5.
            base = len(out[-1]) - len(out[-1].lstrip(" "))
            cont_indent = len(r) - len(cont)
            packed = len(prev) >= (grid - 2 if narrow else grid)
            if (packed and prev[-1:] not in " .!?,;:"
                    and cont_indent <= base):
                out[-1] = out[-1] + cont                 # mid-word char-wrap: no space
            else:
                out[-1] = out[-1].rstrip(" ") + " " + cont   # word-wrap / sentence boundary: one space
        else:
            out.append(r)
        prev = r
    return out
