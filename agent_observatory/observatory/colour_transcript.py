"""colour_transcript — classify a capture by what the TERMINAL drew, not by text shape.

Every per-CLI rule in the stream-validation series reconstructs, from ANSI-STRIPPED text, a
distinction the terminal already made explicitly. `_GUTTER_MARK_RE` counts the spaces after a line
number to decide "this is a diff row" — while the row it is guessing about is *painted on a diff
background*. `choice_menu_flags`, `_KEY_HINT_RE`, `_is_todo_panel` each reconstruct one CLI's chrome
from its punctuation, and each needs an anti-over-reach test because prose can wear the same shape.

This module reads the attributes instead. It also owns the render (``render`` / ``render_pane`` /
``PaneRender``): the pyte pass that turns a raw ring into attribute-carrying cell runs, so there is
ONE render implementation and every caller reaches it here.

THE ONE RULE THAT MATTERS: **classify on STRUCTURE, never on RGB values.** The RGB values a CLI
paints are one operator's theme; a rule keyed on ``373737`` breaks silently under a
light theme, on a 256-colour terminal, and after the next CLI restyle — and it breaks by
misclassifying quietly, which is worse than the shape rules it replaced. Everything below is a
RELATION that holds under any theme:

    prose      fg and bg both the pane's own default
    message    a background different from the pane default, PADDED EDGE TO EDGE across the row
    code       several DIFFERENT foregrounds within one row (that is what syntax highlighting IS)
    diff       both at once — several foregrounds on a non-default background
    chrome     one non-default foreground, or a background that stops with its text (a badge)

The padding relation is the one that took a live capture to find, and it is worth stating: claude
pads a user message's background to the full pane width (measured live — a 71-char message carries
49 further cells of background), while the status banner's background ends with its text. That is
what separates "a block someone typed" from "a badge the CLI drew", without naming a colour.

WHAT THIS MODULE MAY NOT DO:

  * **Never on the sweep.** Rendering a ring through pyte is far heavier than the stripped capture
    the archive sweep takes every ~8s across every pane. Colour classification is opt-in per call:
    ``claude_transcript.parse`` behaves EXACTLY as before when no colour is supplied, and nothing in
    ``runtime/`` or ``api/`` references this module. A test pins that.
  * **ptyd is not modified.** It already serves the raw stream; the render happens observatory-side.
  * **The shape rules stay.** Colour is absent under ``NO_COLOR``, in piped output, on a dumb
    terminal, and in every stripped capture already on disk. ``has_attributes`` detects that and the
    caller falls back to today's rules — silently classifying an uncoloured capture as all-prose
    would be a far bigger leak than the ones this replaces.
"""
from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import dataclass, field
from typing import List, Optional, Sequence

_PTYD = os.environ.get("PTYD_BASE", "http://127.0.0.1:8132")

#: CLIs that mark a user block by COLOURING a gutter glyph rather than by giving it a background
#: (see ``_mark_gutters``). Per-CLI structure, never per-theme values. The one home for this fact.
GUTTER_MARKED = frozenset({"opencode"})

# ── the render ───────────────────────────────────────────────────────────────
# One pyte render of a raw ring into attribute-carrying cell runs; ``classify`` reads these.

@dataclass
class CellRun:
    """A horizontal run of cells sharing one (fg, bg), plus the text it renders."""
    fg: str
    bg: str
    text: str

    @property
    def is_default(self) -> bool:
        return self.fg == "default" and self.bg == "default"


@dataclass
class PaneRender:
    """A pane rendered to a cell grid, with attributes preserved."""
    cols: int
    rows: int
    lines: list = field(default_factory=list)      # list[list[CellRun]]

    def text_lines(self) -> list:
        return ["".join(r.text for r in line).rstrip() for line in self.lines]

    def runs_for(self, needle: str) -> list:
        """The runs that actually RENDER ``needle`` — not every run on its line.

        Taking the whole line and using its modal colour is wrong for a short span inside prose:
        the line holding `shlex` is mostly prose and the prose colour would win the vote. A span
        must be read on the cells that draw it, so this returns only the runs overlapping the
        needle's span.
        """
        for line in self.lines:
            joined = "".join(r.text for r in line)
            start = joined.find(needle)
            if start < 0:
                continue
            end, pos, hit = start + len(needle), 0, []
            for r in line:
                r_end = pos + len(r.text)
                if pos < end and r_end > start and r.text.strip():
                    hit.append(r)
                pos = r_end
            return hit
        return []


def fetch_raw(pane_id: str, base: str = _PTYD) -> dict:
    """ptyd's raw snapshot for ``pane_id`` — bytes plus the geometry needed to render them."""
    url = f"{base}/sessions/{pane_id}/snapshot"
    with urllib.request.urlopen(url, timeout=20) as fh:
        return json.load(fh)


def render(raw: str, cols: int, rows: int) -> PaneRender:
    """Render the raw stream into attribute-carrying cell runs."""
    import pyte

    screen = pyte.Screen(cols, rows)
    pyte.Stream(screen).feed(raw)
    out = PaneRender(cols=cols, rows=rows)
    for y in range(rows):
        buf, line, cur = screen.buffer[y], [], None
        for x in range(cols):
            cell = buf[x]
            key = (cell.fg, cell.bg)
            if cur is None or (cur.fg, cur.bg) != key:
                cur = CellRun(fg=cell.fg, bg=cell.bg, text="")
                line.append(cur)
            cur.text += cell.data
        out.lines.append(line)
    return out


def render_pane(pane_id: str, base: str = _PTYD) -> PaneRender:
    d = fetch_raw(pane_id, base)
    return render(d.get("bytes") or "", d.get("cols") or 120, d.get("rows") or 40)


# ── the kinds ────────────────────────────────────────────────────────────────
# Deliberately about DRAWING, not about roles: "a block with its own background" is what the
# terminal shows, and mapping that to "a user message" is claude's convention, not a colour fact.
BLANK = "blank"
PROSE = "prose"
MESSAGE = "message"      # a block with its own background, padded across the row
CODE = "code"            # several foregrounds in one row — syntax highlighting
DIFF = "diff"            # syntax highlighting ON a non-default background — an added/removed row
CHROME = "chrome"        # one accent foreground, or a badge whose background stops with its text

#: A row needs its background to reach this much of the pane width to count as PADDED. Not 1.0: a
#: bubble can end a cell or two short of the edge, and the final column is where a repaint tears.
_PAD_COVER = 0.85
#: Distinct non-default foregrounds that make a row "syntax-highlighted". Two is enough — a diff row
#: is often just a keyword colour plus a string colour — but one is not: a whole row in a single
#: accent colour is chrome (a separator, a spinner, a footer), not code.
_SYNTAX_FGS = 2
#: How much of a row's text must carry a non-default foreground before the row is code rather than
#: prose-with-inline-code. Prose mentioning `shlex` in one colour must stay prose.
_ACCENT_SHARE = 0.5
#: A foreground drawn ON a tint must cover MORE than this many characters to count as a "substantial"
#: block foreground. This is the precise form of the reasoning the message/diff threshold already
#: rests on: "a message bubble's only other foreground is the prompt GLYPH" is true because the glyph
#: is a single character. A row on a tint carrying two foregrounds that EACH ink more than a glyph —
#: a line-number colour AND a content colour — is a code/diff row, not a bubble. Live-measured on a
#: claude tool-result compact diff (` 147 +` in one accent, the source in another), which the raw
#: foreground COUNT could not separate from a padded message: both are two foregrounds on one tint.
_GLYPH_COVER = 1


@dataclass(frozen=True)
class LineColour:
    """What the terminal drew on one row, and what that means.

    ``confidence`` is the "three independent signals agreeing" rule from the card, reduced to a
    number a caller can threshold on: 1.0 when the attributes alone are conclusive, 0.6 when one
    signal carries the decision, 0.0 for a row with nothing on it.
    """
    kind: str
    confidence: float
    text: str
    bg_block: bool          # a background different from the pane's own
    padded: bool            # ... and it reaches across the row (a bubble, not a badge)
    fg_variety: int         # distinct non-default foregrounds on this row
    accent_share: float     # fraction of the row's text drawn in a non-default foreground
    block_fgs: int = 0      # distinct foregrounds drawn ON the non-default background
    block_bgs: int = 0      # distinct non-default backgrounds on the row
    #: True on every row of a pane the GUTTER-MARKER pass ran over (see ``_mark_gutters``). It is
    #: what lets a caller read the ABSENCE of a mark as evidence: on a gutter-marked CLI, a gutter
    #: row that was not marked is not the user's — which is the whole opencode leak class — but
    #: only if the pass actually ran. Without this flag "not marked" and "never looked" are the
    #: same value, and a parser acting on the second would silently drop real turns.
    gutter_checked: bool = False

    @property
    def is_code(self) -> bool:
        """Code or diff — the two kinds the parser must keep out of chat."""
        return self.kind in (CODE, DIFF)


@dataclass(frozen=True)
class Baseline:
    """The pane's own default (fg, bg) — the thing every other row is measured AGAINST.

    Preferring the literal ``default``/``default`` pair over the modal pair is not a detail. The
    mode is right for a transcript where prose dominates, and wrong for exactly the screens that
    matter: measured live on a working claude pane, the mode was ``999999`` (the dim tool-result
    gutter) because that screen was mostly tool output — which would have made real prose read as
    an accent colour and every classification downstream of it wrong. Unstyled cells ARE the
    default, by definition, whenever the pane has any.
    """
    fg: str = "default"
    bg: str = "default"


def baseline(pane: PaneRender) -> Baseline:
    """The pane's default attributes — literal defaults if present, else the modal pair."""
    plain = 0
    counts: dict = {}
    for line in pane.lines:
        for r in line:
            t = r.text.strip()
            if not t:
                continue
            if r.fg == "default" and r.bg == "default":
                plain += len(t)
            counts[(r.fg, r.bg)] = counts.get((r.fg, r.bg), 0) + len(t)
    if not counts:
        return Baseline()
    if plain:
        return Baseline()
    (fg, bg) = max(counts.items(), key=lambda kv: kv[1])[0]
    return Baseline(fg=fg, bg=bg)


def has_attributes(pane: PaneRender) -> bool:
    """Does this capture carry ANY colour at all?

    The fallback gate. A capture taken under ``NO_COLOR``, from a pipe, from a dumb terminal, or
    from the stripped text already on disk renders to one uniform attribute — and classifying that
    would put every row into a single kind. The caller must fall back to the shape rules instead;
    ``classify`` refuses on its own too, but a caller should not have to read the kinds to find out.
    """
    seen = set()
    for line in pane.lines:
        for r in line:
            if r.text.strip():
                seen.add((r.fg, r.bg))
                if len(seen) > 1:
                    return True
    return False


def _row_metrics(line: Sequence[CellRun], base: Baseline, cols: int):
    text = "".join(r.text for r in line)
    body = text.rstrip()
    if not body.strip():
        # A blank row still reports its background: the padded blank rows INSIDE a message block
        # carry the block's background, and dropping that would tear a multi-row message in two.
        bg_cells = sum(len(r.text) for r in line if r.bg != base.bg)
        return body, bg_cells > 0, bg_cells / max(cols, 1) >= _PAD_COVER, 0, 0.0, 0, 0, 0
    ink = [(r, len(r.text.strip())) for r in line if r.text.strip()]
    total = sum(n for _r, n in ink) or 1
    bg_block = any(r.bg != base.bg for r, _n in ink)
    bg_cells = sum(len(r.text) for r in line if r.bg != base.bg)
    padded = bg_cells / max(cols, 1) >= _PAD_COVER
    accent_fgs = {r.fg for r, _n in ink if r.fg != base.fg}
    accent_share = sum(n for r, n in ink if r.fg != base.fg) / total
    # Measured ON the tinted background only. A status banner is `separator + one word reversed`:
    # two foregrounds on the ROW, but one inside the badge. A diff row carries the file's syntax
    # colours on its background, so the variety is INSIDE the block. Measuring the row instead of
    # the block read the live pane's `──── Windows research ────` banner as a diff row.
    block_fgs = {r.fg for r, _n in ink if r.bg != base.bg}
    #: Distinct tints on one row. A diff row often carries TWO — the row's added/removed tint plus a
    #: second one marking the changed SPAN inside it (measured live: `3d0100` with `5c0200` on the
    #: altered words). A message bubble is one tint, always.
    block_bgs = {r.bg for r, _n in ink if r.bg != base.bg}
    # NON-DEFAULT block foregrounds that ink MORE than a single glyph (see ``_GLYPH_COVER``). The
    # pane's own default foreground is excluded on purpose: a CLI that paints its whole screen
    # (opencode's baseline is `eeeeee`/`141414`, not default) draws a reply's ordinary words in that
    # default fg and highlights only a filename in an accent — one substantial NON-default colour, a
    # reply, not a diff. A compact diff row instead carries a multi-char line number in one accent AND
    # the source in another — TWO substantial non-default colours — so it no longer hides as a padded
    # bubble behind a raw foreground count a real message shares.
    block_fg_cover: dict = {}
    for r, _n in ink:
        if r.bg != base.bg and r.fg != base.fg:
            block_fg_cover[r.fg] = block_fg_cover.get(r.fg, 0) + len(r.text.strip())
    block_fgs_big = sum(1 for _fg, n in block_fg_cover.items() if n > _GLYPH_COVER)
    return (body, bg_block, padded, len(accent_fgs), accent_share, len(block_fgs), len(block_bgs),
            block_fgs_big)


def _classify_row(body, bg_block, padded, fg_variety, accent_share, block_fgs,
                  block_bgs, block_fgs_big) -> LineColour:
    """One row, from its attributes alone. No text shape is consulted — not the line number, not
    the ``+``/``-`` mark, not the gutter glyph. That is the point: those are what colour replaces."""
    mk = lambda kind, conf: LineColour(kind=kind, confidence=conf, text=body, bg_block=bg_block,
                                       padded=padded, fg_variety=fg_variety,
                                       accent_share=accent_share, block_fgs=block_fgs,
                                       block_bgs=block_bgs)
    if not body.strip():
        return mk(BLANK, 0.0)
    if bg_block:
        # Both a diff row and a user bubble are text on a tint that runs the width of the row, so
        # coverage alone cannot separate them — measured live, claude pads BOTH to ~0.9 of the pane.
        # What separates them is what is drawn ON the tint. A diff row is SOURCE: several syntax
        # colours, and often a second tint marking the changed span within the row. A bubble is one
        # message in one colour — its only other foreground is the prompt glyph that opens it, which
        # is why the raw threshold is three and not two.
        #
        # But a claude tool-result COMPACT diff draws just a line number in one accent and the source
        # in one more (` 147 +` then the code) — two foregrounds, exactly a bubble's count, so the raw
        # count alone read it as a padded MESSAGE and the parser then archived it as a typed user turn
        # (caught live). ``block_fgs_big`` restores the intent: it counts only foregrounds inking MORE
        # than a glyph, so the diff's line-number + source pair (two SUBSTANTIAL colours) is a diff,
        # while the bubble's text + 1-char glyph (one substantial colour) stays a message.
        if block_fgs > _SYNTAX_FGS or block_bgs >= _SYNTAX_FGS or block_fgs_big >= _SYNTAX_FGS:
            return mk(DIFF, 1.0)
        if padded:
            # A block someone typed: one tint, one text colour, padded across the row.
            return mk(MESSAGE, 1.0)
        # A background that stops with its text — a status banner, a mode badge, a selected row.
        return mk(CHROME, 0.8)
    if fg_variety >= _SYNTAX_FGS and accent_share >= _ACCENT_SHARE:
        return mk(CODE, 1.0)
    if fg_variety and accent_share >= _ACCENT_SHARE:
        # A whole row in ONE accent colour: a separator, a spinner, a footer hint — chrome. One
        # signal carries this, so it is offered at lower confidence and a caller may prefer its
        # own rule.
        return mk(CHROME, 0.6)
    # Default fg on the default bg — prose. A short accent span inside it (an inline `code` word,
    # a bolded name) leaves it prose, which is the behaviour the accent-share threshold buys.
    return mk(PROSE, 1.0 if not fg_variety else 0.8)


def _marker_run(line: Sequence[CellRun]) -> Optional[CellRun]:
    """The row's leading GUTTER glyph, if it has one — a single-character run before the text."""
    ink = [r for r in line if r.text.strip()]
    if len(ink) < 2:
        return None
    first = ink[0]
    return first if len(first.text.strip()) == 1 else None


def _mark_gutters(rows: List[LineColour], pane: PaneRender, base: Baseline) -> List[LineColour]:
    """opencode's user messages, which have no background at all.

    opencode draws every chat row inside a ``┃`` gutter and — this is the whole reason its user
    messages leak into tool output today — the TEXT of a user message and of a tool result are
    identical in shape. The colour is not: measured live on a probe pane, the user block's ``┃`` is
    drawn in an accent colour while every other row's ``┃`` is drawn in one of the pane's own
    BACKGROUND colours, i.e. deliberately invisible. "This glyph is painted to be seen" versus
    "this glyph is painted to disappear" is a relation, not a value, and it survives a re-theme.

    Opt-in (``gutter_marker=True``) because it is per-CLI STRUCTURE, not a universal rule: claude
    puts a coloured glyph in front of *assistant* rows too (``●``), so applying this to claude would
    turn its replies into user turns. Per-CLI structure is allowed; per-THEME values are not.

    Never overrides a row colour already decided — only CHROME/PROSE rows are candidates.
    """
    bg_colours = {r.bg for line in pane.lines for r in line}
    marks = [_marker_run(line) for line in pane.lines]
    glyphs: dict = {}
    for m in marks:
        if m is not None:
            glyphs[m.text.strip()] = glyphs.get(m.text.strip(), 0) + 1
    if not glyphs:
        return rows
    # THE gutter glyph — the one the CLI draws down the whole conversation. Restricting to it is
    # what stops the pass from marking every accented glyph on the screen: the composer's corner
    # (`╹`) and a tool row's arrow (`→`) are accented too, and without this both came back as typed
    # messages. The relation being read is "the SAME gutter, drawn in a different colour".
    gutter = max(glyphs.items(), key=lambda kv: kv[1])[0]
    out = [_retag(r, r.kind, r.confidence, gutter_checked=True) for r in rows]
    for i, (row, mark) in enumerate(zip(out, marks)):
        if row.kind not in (CHROME, PROSE) or mark is None:
            continue
        if mark.text.strip() != gutter or mark.fg == base.fg or mark.fg in bg_colours:
            continue
        out[i] = _retag(row, MESSAGE, 0.7)
    return out


def classify(pane: PaneRender, *, base: Optional[Baseline] = None,
             gutter_marker: bool = False) -> Optional[List[LineColour]]:
    """Per-row kinds for a rendered pane — or ``None`` when the capture has no colour to read.

    ``None`` rather than an all-prose list on purpose: it forces the caller to make the fallback
    decision explicitly instead of receiving a confident-looking answer derived from nothing.

    ``gutter_marker`` enables the per-CLI signal described in ``_mark_gutters`` (opencode).
    """
    if not has_attributes(pane):
        return None
    base = base or baseline(pane)
    rows = [_classify_row(*_row_metrics(line, base, pane.cols)) for line in pane.lines]
    rows = _link_blocks(rows, pane, base)
    if gutter_marker:
        rows = _mark_gutters(rows, pane, base)
    return rows


def _retag(row: LineColour, kind: str, confidence: float, *,
           gutter_checked: Optional[bool] = None) -> LineColour:
    return LineColour(kind=kind, confidence=confidence, text=row.text, bg_block=row.bg_block,
                      padded=row.padded, fg_variety=row.fg_variety,
                      accent_share=row.accent_share, block_fgs=row.block_fgs,
                      block_bgs=row.block_bgs,
                      gutter_checked=row.gutter_checked if gutter_checked is None
                      else gutter_checked)


_CODEISH = (CODE, DIFF)


def _link_blocks(rows: List[LineColour], pane: PaneRender, base: Baseline) -> List[LineColour]:
    """Second pass: a row is read in the company of its neighbours.

    Three things are only visible ACROSS rows, and each is a leak class the shape rules fight today
    one regex at a time:

    * a message block's blank rows carry the block's background but no text, so alone they are
      BLANK — and a blank row in the middle of a block ends the turn for the caller, tearing one
      typed message into two.
    * a code block's structural rows carry no code of their own — a blank source line renders as a
      bare dim line number, an elided region as `...`. Alone they are chrome; BETWEEN two code rows
      they are the same block (this is what `_GUTTER_CONT_RE` reconstructs from text today), and
      leaving them out is exactly how one row of a code screen still reached chat.
    * a lone highlighted row is not code. The spinner (`✶ Cultivating… · 24.7k tokens`) and the
      footer (`⏵⏵ bypass permissions on (shift+tab to cycle)`) each carry two accent colours and so
      pass the syntax test on their own — measured live, both. Code comes in BLOCKS; chrome does
      not, and that is the relation that separates them without naming a colour.
    """
    out = list(rows)

    def neighbours(i, skip=(BLANK,)):
        prev = next((out[j] for j in range(i - 1, -1, -1) if out[j].kind not in skip), None)
        nxt = next((out[j] for j in range(i + 1, len(out)) if out[j].kind not in skip), None)
        return prev, nxt

    # (1) fill the gaps INSIDE a block — a RUN at a time, not a row at a time. Row-at-a-time is
    # sequence-dependent and stops at the first gap of two: the live pane's two bare line-number
    # rows (`163`, `164`) between a diff row and a `def` row left the `def` row stranded outside
    # the block and then demoted by pass (2).
    i = 0
    while i < len(out):
        row = out[i]
        if row.kind == BLANK and row.bg_block:
            prev, nxt = neighbours(i)
            if prev and nxt and prev.kind == nxt.kind == MESSAGE:
                out[i] = _retag(row, MESSAGE, 0.8)
            i += 1
            continue
        if row.kind == MESSAGE:
            j = i
            while j < len(out) and out[j].kind == MESSAGE:
                j += 1
            # A RUN of message-classified rows wedged INSIDE a code/diff block is that block, not a
            # typed turn. Two live cases: a changed row whose content happens to be one colour between
            # two diff rows (the original single-row case), and claude's compact diff drawing an EMPTY
            # added/removed line as a bare line-number row (` 163 +`) — it carries the diff tint but
            # only the line-number accent, so alone it reads MESSAGE and leaked as a user turn. A real
            # user bubble is never bounded by code/diff on BOTH sides (prose, blank rows and the
            # composer separate it), so requiring _CODEISH on both ends is what keeps a message a
            # message. Same "code comes in blocks" relation the CHROME/BLANK run below already uses.
            # Bounds skip BLANK (via ``neighbours``) so a blank gap between a changed row and its diff
            # rows still links — the exact semantics of the single-row rule this generalises.
            prev, _ = neighbours(i)
            _, nxt = neighbours(j - 1)
            if prev and nxt and prev.kind in _CODEISH and nxt.kind in _CODEISH:
                for k in range(i, j):
                    out[k] = _retag(out[k], DIFF, 0.8)
            i = j
            continue
        if row.kind in (CHROME, BLANK) and not row.bg_block:
            j = i
            while j < len(out) and out[j].kind in (CHROME, BLANK) and not out[j].bg_block:
                j += 1
            before = out[i - 1].kind if i else None
            after = out[j].kind if j < len(out) else None
            if before in _CODEISH and after in _CODEISH:
                for k in range(i, j):
                    out[k] = _retag(out[k], CODE, 0.7)
            i = j
            continue
        i += 1

    # (2) demote a code row with no code block around it — see the docstring's third case
    for i, row in enumerate(out):
        if row.kind != CODE:
            continue
        prev = out[i - 1].kind if i else None
        nxt = out[i + 1].kind if i + 1 < len(out) else None
        if prev not in _CODEISH and nxt not in _CODEISH:
            out[i] = _retag(row, CHROME, 0.6)
    return out


def kinds(pane: PaneRender, *, gutter_marker: bool = False) -> Optional[List[str]]:
    """``classify`` reduced to bare kind strings — the form the parsers take."""
    rows = classify(pane, gutter_marker=gutter_marker)
    return None if rows is None else [r.kind for r in rows]


def text_and_kinds(pane: PaneRender):
    """``(lines, kinds)`` for a pane, aligned index-for-index.

    The pairing is the whole integration surface: a parser that already takes ``lines`` takes the
    same list plus a per-line kind, so colour is ADDITIVE to it rather than a second parser.
    ``kinds`` is ``None`` when the capture has no colour, which is the caller's cue to fall back.
    """
    return pane.text_lines(), kinds(pane)
