"""Extract Grok (xAI Build CLI) CODE CHANGES from the terminal screen render (independent — no agent
storage). BEST-EFFORT by necessity.

Grok shows file writes in two live shapes (both seen on 2026-07-19 live probe)::

  1. Collapsed prose announcement with numbered preview ABOVE it (older / final form)::

         1  hi
         Created hi2_grok.txt with the word hi.

  2. In-progress write box (live 0.2.x) — ``◆ Creating <file>`` then numbered rows BELOW,
     each often prefixed by the box-drawing edge ``│``::

         │   ◆ Creating snake.py
         │       1  #!/usr/bin/env python3
         │       2  import pygame
         │     151      main()

We record ``{tool, file_path, diff}``: Created/Wrote/Saved/Added/Creating → a new write,
Updated/Edited/etc. → an edit. The verb is anchored at line start (after optional box edge /
◆) + a filename-looking token so ordinary prose ("Created a plan") never matches. Stdlib only,
no I/O.

THE SETTLE DISCIPLINE (train card 2026-07-30_0002 — the render-churn recording defect). Grok's
screen feed DROPS CHARACTERS under repaint pressure: live 2026-07-29 (pane b668d53dd869) the
same file rendered ``# Only prunes *proven* stale records: …`` at 19:07:15 and
``  Only prun s *proven* stale records: …`` at 19:16:06 — characters gone mid-word
(``prun s``, ``dir ctory``, ``del tes``), ``#`` markers vanished. Every degraded frame hashes
differently, and the code store is APPEND-ONLY with byte-identity dedup, so the run kept them
ALL: 18 blocks / 210 KB for TWO files — shrinking windows (30801 → … → 28233 chars, a sliding
viewport, not growth) plus 97/175/224-char tail fragments — while the GOOD capture drowned.

``grok_store.write_turn`` already solves exactly this for CONVERSATION (replace-on-grow, tail
overlap-merge, containment/superset). This module applies the same decision to CODE, per
(tool, file_path): each frame's extraction is measured against the BEST capture held for that
write —

  * a candidate that is a VARIANT of the held capture (contained in it, containing it, or
    line-fuzzy-equal to it — a character-dropped / shrunk-window render of the same write)
    never overwrites it unless it has strictly HIGHER structural integrity (more preview rows,
    more non-debris characters). Corrupted frames LOSE to clean ones.
  * a losing candidate is not emitted as itself; the held BEST record is re-affirmed instead,
    which the store's full-history dedup skips — so N frames of one write collapse to ONE block.
  * a candidate that is clearly a DIFFERENT write of the same path (no containment, low line
    overlap) is a new record and replaces the held best: a genuine rewrite is never suppressed.

THE SLOT'S LIFETIME IS THE TURN (the NEEDS_FIX the 2026-07-30 audit caught): the table above
has no notion of time, so a SECOND, genuinely separate write of the same path in a LATER turn —
one character different from the first — reads as a character-dropped variant of the held best
and is silently replaced by the older capture. The boundary that separates the two writes is
the SETTLED PROMPT: while a turn runs, grok's input line carries the typed prompt or the
status spinner; the bare ``❯`` only returns once the turn's writes are done. A frame carrying
a bare-prompt line (``_SETTLED_PROMPT_RE``, the same shape grok_transcript uses) therefore
RELEASES every slot held for this pane — after the frame's own extractions have settled, so a
final settled frame that still shows the write loses nothing. Honest residual: two distinct
near-identical writes of one path inside a SINGLE turn (no settled frame between) still share
a slot; grok narrating the same path twice in one turn is exactly the double-narration case
the per-frame richest-record rule already handles, so this is the write-revised-mid-turn edge,
accepted and documented rather than guessed at.

HONEST LIMITS (documented, not fixed — they are shared-feed / shared-store matters): a block
that scrolled off ENTIRELY between two sweeps is not recoverable here — grok is on the
screen-only feed; that is the known ring-feed residual and is out of scope for this module.

THE PANE KEY (operator adjudication 2026-07-30, option (a) — the shared contract changes).
Keying the best by (tool, file_path) alone conflated two LIVE panes writing the same path with
near-identical content in one process: pane B's write was a 'variant' of pane A's held best and
lost, so pane B's code history showed pane A's block (probe: pane_B_received_pane_a_capture was
True). This module now declares ``WANTS_PANE_KEY = True`` — the same one-line arming idiom as
``grok_store.STALE_REPRESENTATION_GATE`` — and the sweep hands it the pane's id (an in-memory
string read off the pane dict it already holds — no I/O, no registry). The held best is keyed
(pane_key, tool, file_path). Every other CLI's extractor is untouched: the flag is opt-in, and
only flagged modules receive the key.

The key is the pane id ALONE, by the package's own invariant: ptyd pane ids are
``secrets.token_hex(6)`` — never reused (closed_session_history.py:28, ids minted at
pty_terminal/ptyd/manager.py:81) — so the id already distinguishes every pane lifetime this
process can see. Deliberately NO re-read pane field (created_at et al.) enters the key: if
such a field ever came back absent or altered mid-session the key would silently change, the
held-best slot would be stranded, and NO test would fail — the same silent-degradation class
this settle exists to fix. Callers that pass no key (direct/test use) share the ``None`` slot,
exactly the pre-flag behavior.
"""
from __future__ import annotations

import difflib
import re
from typing import List

#: Arms the pane-key hand-off in ``runtime.loops._sync_code_and_tools``: only an extractor
#: whose module declares this flag is called with ``pane_key=``. Same arming idiom as
#: ``grok_store.STALE_REPRESENTATION_GATE`` — declared here, read by the shared caller through
#: ``getattr(module, ...)``, never by an ``if kind ==`` fork.
WANTS_PANE_KEY = True

_FILE = r"([\w./-]+\.[A-Za-z0-9]{1,6})"
# Optional box edge + optional ◆ status glyph before the verb (live write box).
_LEAD = r"^(?:[│┃]\s*)?(?:[◆›]\s+)?"
_WRITE_RE = re.compile(
    _LEAD + r"(?:Created|Wrote|Saved|Added|Creating)\s+" + _FILE + r"\b"
)
_EDIT_RE = re.compile(
    _LEAD + r"(?:Updated|Edited|Modified|Changed)\s+" + _FILE + r"\b"
)
# Grok's write ANNOUNCEMENT does not keep one shape. The verb-first forms above ("Created x.py",
# "Wrote x.py") are only some of what it says; live 2026-07-26 the same request produced
# "Writing a polished pygame worm game to worm_r2.py.", "worm_r2.py is ready — a classic pygame
# game", "Small terminal worm game is ready: worm_small.py" and "Done. Small classic worm game is
# at worm_classic.py." — none of which the verb-first rules see. That matters most exactly where
# the rest of the evidence is thinnest: at the board geometry (122x43) grok's ``◆ Creating <file>``
# box and its numbered preview scroll past between two sweeps, so the announcement is the ONLY
# surviving trace of the write, and without these the write left NO record at all.
#
# Each form is anchored so ordinary prose cannot match: the sentence must OPEN with the
# announcement (or the filename itself), and a filename-looking token must sit in the slot the
# form puts it in.
_ANNOUNCE_RES = (
    # "Writing a polished pygame worm game to worm_r2.py."
    re.compile(r"^(?:Writing|Saving|Adding)\b[^.]{0,80}?\bto\s+" + _FILE + r"\b"),
    # "worm_r2.py is ready — a classic pygame game"
    re.compile(r"^" + _FILE + r"\s+is\s+(?:ready|written|created|saved|done)\b"),
    # "Small terminal worm game is ready: worm_small.py"
    re.compile(r"^[^:]{0,80}\bis\s+(?:ready|written|created|saved)\s*[:—-]\s*" + _FILE + r"\b"),
    # "Done. Small classic worm game is at worm_classic.py." / "Done — worm.py is a small game."
    re.compile(r"^Done[.\s—-]+[^.]{0,80}?\bis\s+(?:at|in)\s+" + _FILE + r"\b"),
    re.compile(r"^Done\s*[.—-]+\s*" + _FILE + r"\b"),
)


def _announced_file(s: str):
    """The file named by one of grok's write-announcement sentences, else None."""
    for rx in _ANNOUNCE_RES:
        m = rx.match(s)
        if m:
            return m.group(1)
    return None

# Numbered content preview: optional box edge, line number, ≥2 spaces, code.
_DIFF_RE = re.compile(r"^(?:[│┃]\s*)?(\d+)\s{2,}(\S.*)$")
# A numbered EMPTY line of the file: the gutter number with nothing after it. Real source has
# blank lines everywhere, and the preview walk used to STOP at the first one — so every grok
# write was captured as only the rows above its first blank (live 2026-07-26: worm_classic.py
# stored as 2 rows of the 100+ the pane displayed, cut exactly at line 3). Ambiguous on its own
# (grok also paints a bare gutter counter down the right edge), so it only counts while it
# CONTINUES the preview's numbering — see ``extract_code_changes``.
_EMPTY_NUM_RE = re.compile(r"^(?:[│┃]\s*)?(\d+)\s*$")


def _norm(raw: str) -> str:
    """Strip trailing junk; keep leading box edge for _DIFF_RE / _WRITE_RE to see."""
    return str(raw).rstrip()


# --- the render-churn settle (see the module docstring) ------------------------
#: Spinner/braille/scrollbar glyphs and leaked CSI artifacts a repaint leaks INTO the preview;
#: their presence marks a frame painted mid-churn.
_DEBRIS_RE = re.compile(r"[⠀-⣿█░▒▓]|\x1b\[[\d;?]*[A-Za-z]")
#: Two rows are the same rendered line when they match this closely (a character-dropped copy
#: of an ~70-char row sits at 0.95+; a genuinely different row of the same file does not).
_ROW_SAME = 0.8
#: A candidate is a variant of the held capture when this fraction of its rows (or vice versa)
#: are rows of the other. Deliberately strict: a real rewrite of the same path changes lines.
_COVER_SAME = 0.8
#: Bound on the held-best table (distinct (pane, file) slots per process); oldest entry
#: evicted beyond it.
_BEST_CAP = 256

#: (pane_key, tool, file_path) -> the BEST capture of that write seen so far (a change dict).
_BEST: dict = {}


def _reset_captures() -> None:
    """Drop every held best capture. Test isolation; production never needs it."""
    _BEST.clear()


#: A bare / empty input prompt — box edges and spaces around the ``❯`` and nothing else
#: ("❯", "│ ❯ │"). The same shape grok_transcript._EMPTY_PROMPT_RE recognises, plus the box
#: edges the live input row renders inside. While a turn RUNS, grok's input line carries the
#: typed prompt ("❯ write snake") or the status spinner — the bare prompt only returns once
#: the turn's writes are done, so this is the turn boundary that ends a held-best slot's life.
_SETTLED_PROMPT_RE = re.compile(r"^[│┃\s]*[❯＞‡][❯＞‡│┃\s]*$")


def _release_pane(pane_key) -> None:
    """Drop every slot held for one pane — called when its turn settles (see the docstring)."""
    for key in [k for k in _BEST if k[0] == pane_key]:
        del _BEST[key]


def _integrity(diff: str) -> tuple:
    """Structural integrity of one capture: more complete preview rows first, then more real
    (non-space, non-debris) characters — a character-dropped frame loses both, a spinner-
    smeared one is penalised for every debris glyph it carries."""
    rows = diff.splitlines()
    debris = len(_DEBRIS_RE.findall(diff))
    clean_chars = sum(1 for ch in diff if not ch.isspace()) - 25 * debris
    return (len(rows), clean_chars)


def _row_sim(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    sm = difflib.SequenceMatcher(None, a, b)
    if sm.real_quick_ratio() < _ROW_SAME or sm.quick_ratio() < _ROW_SAME:
        return 0.0
    return sm.ratio()


def _coverage(needles: list, haystack: list) -> float:
    """The fraction of ``needles`` rows that appear (exactly or character-dropped) in haystack."""
    if not needles:
        return 0.0
    hits = 0
    for n in needles:
        if any(_row_sim(n, h) >= _ROW_SAME for h in haystack):
            hits += 1
    return hits / len(needles)


def _same_write(a: str, b: str) -> bool:
    """True when ``a`` and ``b`` are two renders of ONE write: identical, one contained in the
    other (the shrunk window / tail fragment), or row-fuzzy-equal either way (the character-
    dropped repaint). Anything else is a genuinely different write of the same path."""
    if a == b or a in b or b in a:
        return True
    al, bl = a.splitlines(), b.splitlines()
    return (_coverage(al, bl) >= _COVER_SAME or _coverage(bl, al) >= _COVER_SAME)


def _settle(changes: list, pane_key) -> list:
    """Collapse each frame's extractions against the held best per (pane, tool, file): emit
    only a first sighting, a strictly better capture of the same write, or a genuinely
    different write; otherwise re-affirm the held best (the store's dedup makes that a
    no-op). The pane key keeps two live panes writing the same path apart."""
    settled: list = []
    for c in changes:
        key = (pane_key, c["tool"], c["file_path"])
        prev = _BEST.get(key)
        if prev is None:
            while len(_BEST) >= _BEST_CAP:
                _BEST.pop(next(iter(_BEST)))
            _BEST[key] = c
            settled.append(c)
        elif not _same_write(c["diff"], prev["diff"]):
            _BEST[key] = c                    # a genuine rewrite — never suppressed
            settled.append(c)
        elif c["diff"] != prev["diff"] and _integrity(c["diff"]) > _integrity(prev["diff"]):
            _BEST[key] = c                    # a cleaner / more complete render of the write
            settled.append(c)
        else:
            settled.append(prev)              # the churned frame LOSES; re-affirm the best
    return settled


def _numbered_row(raw: str):
    """``(number, content)`` for a preview row — content is ``""`` for a numbered blank line."""
    s = raw.strip()
    m = _DIFF_RE.match(s)
    if m:
        return int(m.group(1)), m.group(2)
    m = _EMPTY_NUM_RE.match(s)
    if m:
        return int(m.group(1)), ""
    return None


def _is_diff_row(raw: str) -> bool:
    return _DIFF_RE.match(raw.strip()) is not None


def _is_skip_in_box(raw: str) -> bool:
    """Blank / border-only rows inside the write box — skip without ending the diff run."""
    s = raw.strip()
    if not s:
        return True
    # A lone box edge or a rule of box-drawing glyphs (the `───` under the preview).
    if re.fullmatch(r"[│┃╭╮╰╯┌┐└┘├┤┬┴┼─━═\s]+", s):
        return True
    return False


def extract_code_changes(lines: List[str], pane_key=None) -> list:
    """Return [{tool, file_path, diff}] for each file-mutation Grok announces, in order.

    ``pane_key`` is the pane identity the sweep hands over because this module declares
    ``WANTS_PANE_KEY`` (see the module docstring): it scopes the render-churn settle to the
    pane the capture came from. It is an in-memory identity token only — never read from or
    written to anything; ``None`` (direct/test callers) simply shares one slot."""
    rows = [_norm(l) for l in (lines or [])]
    out: list = []
    for i, raw in enumerate(rows):
        s = raw.strip()
        is_write = _WRITE_RE.match(s)
        m = is_write or _EDIT_RE.match(s)
        announced = None if m else _announced_file(s)
        if not m and not announced:
            continue
        tool = "Write" if (is_write or announced) else "Edit"
        # "Creating" (in-progress box) puts the numbered preview BELOW the header;
        # "Created"/"Wrote"/… put it ABOVE the announcement.
        # An announcement (like every non-"Creating" form) carries its preview ABOVE it.
        creating = bool(m) and bool(re.search(r"\bCreating\b", s))
        diff: list = []
        cut = False        # the preview ran off the end of this capture — it is still painting
        if creating:
            j = i + 1
            last_num = None
            while j < len(rows):
                if _is_skip_in_box(rows[j]):
                    j += 1
                    continue
                got = _numbered_row(rows[j])
                if got is None:
                    break
                num, content = got
                # A preview is CONTIGUOUS numbering. That is what tells the file's own blank line
                # apart from grok's right-edge gutter counter — and what stops a second preview
                # that happens to sit directly below (an earlier attempt still on screen) from
                # being glued onto this one (live 2026-07-26: "1  import curses" landed above
                # "1  #!/usr/bin/env python3" in one stored diff, pane 7098e4df6dc4).
                if last_num is None and not content:
                    break                       # a bare number cannot OPEN a preview
                if last_num is not None and num != last_num + 1:
                    break
                diff.append(rows[j].strip())
                last_num = num
                j += 1
            cut = j >= len(rows)          # the box reached the bottom edge of the capture
        else:
            j = i - 1
            while j >= 0 and _is_diff_row(rows[j]):
                diff.append(rows[j].strip())
                j -= 1
            diff.reverse()
        # ONLY A WHOLE PREVIEW IS STORED — the capture-to-capture stability rule (validation
        # nro 7, rework #2). The store hashes tool+file+**diff**, so every differently-cropped
        # window of the same write is a different record and they ALL append: live 2026-07-26 one
        # 146-line worm_game.py left FOUR sections of 51 / 40 / 24 / 0 rows on a 122x43 pane
        # (chat_20260726_114501_9d34449d.md), none of them the file. A window is only worth
        # storing when it is the file FROM ITS FIRST LINE and the box has visibly ENDED inside
        # this capture; anything else is a crop of the same paint, and such a crop is SKIPPED
        # ENTIRELY so it cannot become a second section — the sweep that catches the whole box
        # (or, once the box has scrolled away, the announcement alone) is the one that lands.
        # A capture with NO preview at all is the same problem wearing the other hat: its record
        # would carry an EMPTY body, hash differently from the one that carries the file, and
        # append beside it the moment the box scrolls away. So the code store takes a change ONLY
        # when this capture holds the whole preview. A write whose code was never displayed long
        # enough to capture is still recorded — as a Write row in the TOOL-CALL store, which is
        # where the fact of the invocation belongs; code history holds code, or nothing.
        if not diff or cut or _numbered_row(diff[0])[0] != 1:
            continue
        out.append({
            "tool": tool,
            "file_path": m.group(1) if m else announced,
            "diff": "\n".join(diff).strip(),
        })
    # One write, one entry: grok often narrates the same file twice in a turn ("Creating x.py"
    # with the preview, then "x.py is ready"), and the store hashes tool+file+diff, so both would
    # land. Keep the RICHEST record per (tool, file) — the one that actually carries the preview.
    best: dict = {}
    for c in out:
        key = (c["tool"], c["file_path"])
        if key not in best or len(c["diff"]) > len(best[key]["diff"]):
            best[key] = c
    settled = _settle([c for c in out if best[(c["tool"], c["file_path"])] is c], pane_key)
    # Turn boundary LAST (see the module docstring): this frame's own extractions settle
    # against the held bests first — a settled frame that still shows the write loses
    # nothing — and only then do the pane's slots end with the turn.
    if any(_SETTLED_PROMPT_RE.match(r.strip()) for r in rows):
        _release_pane(pane_key)
    return settled
