"""pane_composer.py — WHERE a runtime's live input box is on a rendered pane screen.

The ONE place that answers two questions every prompt-delivery path has to ask before it
types or presses Enter:

  * :func:`window_lines` — **how much** of the pane to read. Bounded by construction: the
    answer is always a line count, never "the whole scrollback".
  * :func:`region` — **which rows** of that read are the live composer, as opposed to the
    transcript above it (a submitted prompt stays on screen forever, and mistaking that copy
    for a live composer is how a prompt gets typed twice or silently dropped).

Read-only and pure: no I/O, no ptyd, no global state. The caller captures; this module only
looks at text.

WHO ASKS WHAT, because the two questions have two different shapes of caller:

* :data:`FLOATING_COMPOSER_KINDS` — *which* runtimes centre their canvas — is the one fact
  EVERY reader needs, and every reader takes it from here. The SENSING half asks through
  ``holo_terminal._state_capture_lines`` (the status detector, and the send verifier in
  ``observatory/actions.py``, which resolves its read window through that same function); the
  DELIVERY half asks :func:`window_lines` directly (``crew/drive.py`` and
  ``conveyor_engine/panes.py``). One list, so a runtime that starts or stops centring its canvas
  has exactly one place to be corrected.
* HOW MANY rows differs by caller, honestly and on purpose. A sensing read wants the complete
  visible screen (``_state_capture_lines`` answers ``None``, which is bounded anyway: a pane is a
  fixed grid and ``capture`` never reaches scrollback). A delivery read is a bounded tail — 44
  rows for a bottom-anchored TUI — and :func:`window_lines` widens only the floating one, to the
  pane's own height. Neither may inherit the other's number: see :data:`TAIL_LINES`.

WHY THIS EXISTS — the geometry seam (live, 2026-08-15 R8 crew ``2026-08-15_0002``'s
predecessor, re-measured cold 2026-08-18 on an isolated ptyd)
------------------------------------------------------------------------------------------
Panes are spawned at ``config.PANE_SPAWN_ROWS`` rows (300 today). Every other CLI we drive
pins its input box to the BOTTOM of that grid, so a fixed 44-row tail always contains it.
**opencode does not.** Its TUI vertically CENTRES the composer in the viewport and paints the
cwd/version status on the very last row, so on a fresh 300-row pane the composer sits at rows
~149-155 and rows 156-297 are blank:

    149  ┃
    150  ┃  <the prompt we just typed>
    ...
    154  ┃  Build · <model> · thinking
    155  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀
    156  tab agents  ctrl+p commands
    299  ~/path/to/cwd:branch                       1.18.18

A 44-row tail is rows 256-299 — it cannot see the composer AT ALL. Measured on the production
spawn path: a body typed into that box is present on screen and absent from the 44-row tail
(``tests/fixtures/screens/opencode_composer_300rows_typed.txt``). Every downstream verdict is
then wrong in the dangerous direction: the readiness sentinel never echoes (``prepare_pane``
returns ready=False after its full timeout), "did my text land?" is a false NO (the body gets
re-typed), and "did Enter submit it?" is a false YES (nothing of ours is in the rows we read,
so we believe an unsubmitted prompt went out).

AND IN THIS CHECKOUT THE BLIND WINDOW IS NARROWER STILL — ``config.PANE_VIEW_LINES`` is 30, so
the verifier, the status detector and the peek read rows 270-299. The operator measured the
consequence directly on the live V2 pair (2026-08-18 ~10:40): a fresh opencode pane ACCEPTED a
send-box ``hi`` — a new session with ``user: hi`` + ``assistant: Hi!`` was born in opencode.db at
that exact second — while ``POST /api/pane/<addr>/send`` answered ``submitted:false,
session_echo:false``. Delivery was never broken here; the READERS were blind. Three symptoms,
one root: ``submitted:false`` on sends opencode answered, a robot stuck on "idle" through a
whole streamed reply, and 2-users-0-assistants stores. Every other CLI passes because it
bottom-anchors its composer and its busy footer.

THE BOUNDARY — per-runtime, deliberately narrow
-----------------------------------------------
:func:`window_lines` and :func:`region` are **byte-identical to the previous fixed-tail
behaviour for every runtime except opencode** (claude, codex, qwen, antigravity, hermes, grok,
kimi, wavefront, shells). That is not timidity: it is measured. Spawning each crew runtime at
300 rows and typing a body into it, only opencode's box falls outside the 44-row tail — every
other runtime's composer is inside it, so widening their window would change what a working
sensor reads for no defect. ``tests/test_pane_composer.py`` pins both halves of that claim
against real captured screens.
"""
from __future__ import annotations

import re
from typing import Optional

#: The frame a TUI paints around/inside its composer. Spliced INTO a wrapped body, so it must
#: come out of both the needle and the screen before they are compared, and a row made only of
#: these is a box RULE rather than content. Historical set — unchanged, because
#: :func:`is_divider` (and therefore every non-opencode composer verdict) is defined by it.
FRAME_CHARS = frozenset("│┃║╎┆┊|╭╮╰╯┌┐└┘╔╗╚╝─━┄┈╌═")

#: Bottom rows that hold an Ink composer + its footer, when a screen has no frame at all.
COMPOSER_LINES = 10

#: The whole visible screen for a bottom-anchored TUI — a WRAPPED composer can be this tall.
#: This is the CREW DRIVER's historical read window (``crew/drive.py``) and stays the answer for
#: every runtime whose box is pinned to the bottom of the grid.
#:
#: IT IS A DEFAULT, NOT THE ONLY TAIL. This checkout has a second historical window —
#: ``config.PANE_VIEW_LINES`` (30), which the submit verifier, the status detector and the pane
#: peek read — and those callers pass their own through :func:`window_lines`'s ``tail``.
#: Collapsing the two would silently widen what a WORKING sensor reads for every runtime that
#: never had the defect, which the card forbids: non-opencode behaviour must be unchanged.
TAIL_LINES = 44

#: Hard ceiling on a geometry-derived window. A pane is a fixed grid, so its own height is
#: already bounded — this caps a nonsense/hostile ``rows`` value (and keeps the read cost
#: bounded if PANE_SPAWN_ROWS ever grows). Never "read the scrollback".
MAX_WINDOW_LINES = 400

#: The window to assume when the pane's real height cannot be read (ptyd down, a session that
#: just vanished). Matches ``config.PANE_SPAWN_ROWS``'s default, so a centred composer is still
#: inside the read rather than one row below it.
DEFAULT_WINDOW_LINES = 300

#: Runtimes whose composer is NOT pinned to the bottom of the grid, so the read window has to
#: follow the pane's real height. Everything absent from this set keeps the 44-row tail.
FLOATING_COMPOSER_KINDS = frozenset({"opencode"})

# --- opencode box glyphs -----------------------------------------------------------------
#: opencode draws its composer as a heavy LEFT bar with a half-block bottom rule; neither glyph
#: is a classic box-drawing character, which is why the generic divider scan is blind to it.
_OC_LEFT_BORDER = "┃"
#: Glyphs a bottom rule may be made of. ``█`` is deliberately EXCLUDED: the opencode splash logo
#: is drawn from full blocks and would otherwise read as a rule row.
_OC_RULE_CHARS = frozenset("╹╻┗┛└┘▀▄▔▁━─═")
#: A rule must contain at least one of these, so a lone corner glyph is not a "rule".
_OC_RULE_BODY = frozenset("▀▄▔▁━─═")
#: Upper bound on the composer box's height, walking up from its bottom rule. Bounded on
#: purpose: without a cap, a transcript block drawn with the same left bar and no blank row
#: between it and the box would be swallowed into the "composer" and a submitted prompt would
#: read as still-unsent.
OC_MAX_BOX_ROWS = 40


def window_lines(kind: str = "", rows: Optional[int] = None,
                 tail: Optional[int] = None) -> int:
    """How many trailing screen lines to read for a composer verdict on a `kind` pane.

    `rows` is the pane's CURRENT PTY height (ptyd's ``pane_height``); ``None`` when it cannot
    be read. Always a bounded count — the answer for a floating-composer runtime is the pane's
    own grid height (capped at :data:`MAX_WINDOW_LINES`), never unbounded scrollback, and never
    less than the caller's historical tail.

    `tail` is THE CALLER'S OWN historical window, and it is what makes this function safe to
    share. Two live windows exist in this checkout — the crew driver's 44 rows and
    ``config.PANE_VIEW_LINES``'s 30 — and a runtime whose box is pinned to the bottom of the grid
    must keep reading EXACTLY the rows it reads today, because it never had the defect. So a
    non-floating kind gets its caller's own number back, unchanged; only a floating one is
    widened to the pane's real height. Omitted -> :data:`TAIL_LINES`.
    """
    try:
        floor = int(tail)
    except (TypeError, ValueError):
        floor = TAIL_LINES
    if floor <= 0:
        floor = TAIL_LINES
    if str(kind or "").strip().lower() not in FLOATING_COMPOSER_KINDS:
        return floor
    try:
        height = int(rows)
    except (TypeError, ValueError):
        height = DEFAULT_WINDOW_LINES
    if height <= 0:
        height = DEFAULT_WINDOW_LINES
    return max(floor, min(height, MAX_WINDOW_LINES))


def is_divider(line: str) -> bool:
    """A pure border row — the box rule a TUI draws around its input, and nothing else.

    Only rows made ENTIRELY of frame characters count, so a composer row that happens to contain
    the frame (``│ my prompt │``) is content, not a boundary.
    """
    s = str(line).strip()
    return bool(s) and all(ch in FRAME_CHARS or ch.isspace() for ch in s)


def _is_oc_rule(line: str) -> bool:
    """True for opencode's composer bottom rule (``╹▀▀▀▀▀…``)."""
    s = str(line).strip()
    if not s:
        return False
    if not all(ch in _OC_RULE_CHARS for ch in s):
        return False
    return any(ch in _OC_RULE_BODY for ch in s)


def locate_opencode(lines) -> Optional[tuple]:
    """``(first_row, last_row)`` of opencode's live composer box, or None if it isn't there.

    The box is found from the BOTTOM up, which is what makes a transcript copy of an already
    submitted prompt un-mistakable for the live box: the last bottom rule on the screen belongs
    to the composer (opencode redraws message blocks without one), and the walk upward stops at
    the first row that does not carry the box's left bar. Bounded by :data:`OC_MAX_BOX_ROWS`.

    Returns None — "I could not find it, use the generic answer" — rather than guessing, so an
    opencode build that changes its frame degrades to the old behaviour instead of pointing the
    caller at rows that are not a composer.
    """
    rows = list(lines)
    bottom = None
    for i in range(len(rows) - 1, -1, -1):
        if _is_oc_rule(rows[i]):
            bottom = i
            break
    if bottom is None:
        return None
    top = bottom
    while top - 1 >= 0 and (bottom - top) < OC_MAX_BOX_ROWS:
        prev = rows[top - 1].strip()
        if not prev.startswith(_OC_LEFT_BORDER):
            break
        top -= 1
    if top == bottom:
        return None      # a rule with no box above it is not a composer
    return (top, bottom)


#: opencode paints a RIGHT-HAND sidebar (cwd, branch, context/cost) into the composer's own
#: rows, separated from the body by a wide run of spaces. Same discriminator
#: ``opencode_screen._strip_right_sidebar`` uses, kept here so a composer verdict and a
#: transcript parse peel the identical thing.
_OC_SIDEBAR_GAP = re.compile(r"(?<=\S)\s{8,}\S")


def _strip_oc_sidebar(line: str) -> str:
    """`line` without the right-hand sidebar opencode paints beside the composer."""
    m = _OC_SIDEBAR_GAP.search(str(line))
    return str(line)[: m.start() + 1] if m else str(line)


def gutter_text(line: str) -> str:
    """The text of an opencode GUTTER row (``  ┃  hi``), or ``""`` for anything else.

    opencode keeps a submitted user message in the same heavy left bar it draws the composer
    with, so once the composer box itself has been cut away a gutter row is a message the
    session took. The right-hand sidebar is peeled first; a bars-only row (the box padding)
    carries no text and answers ``""``.
    """
    text = _strip_oc_sidebar(str(line).rstrip()).strip()
    if not text.startswith(_OC_LEFT_BORDER):
        return ""
    return text.lstrip(_OC_LEFT_BORDER).strip()


def oc_body_lines(box) -> list:
    """The rows of an opencode composer box that carry what the OPERATOR typed.

    `box` is the box :func:`locate_opencode`/:func:`region` found — everything from the row that
    opens it down to its bottom rule. What comes back is that box with its OWN CHROME removed,
    because a verdict of the form "is my exact message still in this box?" compares whole logical
    rows and any chrome left behind makes the answer no.

    Chrome is identified by STRUCTURE, never by a provider's words. That distinction is not
    theoretical here: this repository already shipped a composer rule keyed on
    ``Build · MiniMax`` / ``minimax.io``, and the same box under another provider walked straight
    past it with the whole suite green (see ``opencode_screen._composer_rows``). So:

      * the bottom RULE (``╹▀▀▀…``) closes the box and is never content;
      * the right-hand SIDEBAR (cwd/branch/context) is painted into the body's own rows and is
        peeled off each of them;
      * the box's STATUS row — the model/agent line opencode draws at the bottom of every
        composer — is the LAST gutter row, and opencode separates it from whatever the operator
        typed with a BLANK gutter row. Only a last row that IS so separated is dropped: a body
        that runs right down to the bottom of the box keeps every row it has.

    Returns gutter-stripped, blank-free lines — [] when the box holds nothing but chrome, which
    is what an EMPTY composer looks like and is exactly the answer a "did it leave?" check wants.
    """
    rows = [str(ln) for ln in (box.splitlines() if isinstance(box, str) else list(box))]
    while rows and (_is_oc_rule(rows[-1]) or not rows[-1].strip()):
        rows.pop()
    # Gutter-stripped text per row; a row that is nothing but the bar reads as blank.
    body = []
    for raw in rows:
        text = _strip_oc_sidebar(raw.rstrip()).strip()
        if text.startswith(_OC_LEFT_BORDER):
            text = text[len(_OC_LEFT_BORDER):].strip()
        body.append(text)
    # The STATUS row: last non-blank row, separated from the body above it by a blank one.
    if len(body) >= 2 and body[-1] and not body[-2]:
        body.pop()
    return [ln for ln in body if ln]


def region(screen: str, kind: str = "") -> str:
    """The screen narrowed to the COMPOSER — the input box, and nothing above it.

    Load-bearing, and the cure for a silent prompt DROP. Every delivery check asks "is my text
    in the composer?" by hunting for a fragment of it on screen — but a TUI keeps every message
    it has ALREADY submitted in the transcript, directly above the composer, and a transcript
    copy is the same characters as a live composer copy. Reading raw screen rows therefore
    reports "the prompt is still sitting in the box" forever after the first delivery, which
    makes submission-verification give up and makes the NEXT prompt of the same text get
    answered with a bare Enter instead of being typed. The prompt is never delivered and the
    crew hangs.

    opencode is located by its own box (see :func:`locate_opencode`) because its bottom rule is
    not a classic box-drawing row and its box is not pinned to the bottom of the grid. Every
    other runtime takes the historical generic answer, unchanged:

    An input box is DELIMITED, whatever the TUI: claude/Ink draws a full box (``╭─╮ … ╰─╯``),
    antigravity rules a line above and below it (``───`` / ``>`` / ``───``). Either way the
    composer is the region from the SECOND-TO-LAST border row down — the one that OPENS the box,
    the last one being the row that closes it. That keeps every wrapped row of a long body (its
    head row sits well above the bottom) and drops the transcript above.

    A pane with no border at all falls back to the bottom rows: no worse than before.
    """
    lines = str(screen).splitlines()
    if str(kind or "").strip().lower() in FLOATING_COMPOSER_KINDS:
        found = locate_opencode(lines)
        if found is not None:
            top, bottom = found
            return "\n".join(lines[top:bottom + 1])
    edges = [i for i, ln in enumerate(lines) if is_divider(ln)]
    if len(edges) >= 2:
        return "\n".join(lines[edges[-2]:])
    if edges:
        return "\n".join(lines[edges[-1]:])
    return "\n".join(lines[-COMPOSER_LINES:])
