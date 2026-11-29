"""Extract Hermes (MiniMax-M3) CODE CHANGES from the terminal screen render (independent — no db).

Hermes paints file-mutating tools as **raw unified diffs** in the pane. A code-change block looks
like::

    a/<path> → b/<path>            # the arrow is U+2192; strip the leading "a/" / "b/" to get the path
    @@ -<oldstart>,<oldcount> +<newstart>,<newcount> @@
     context line (leading space)
    -removed line
    +added line

The first hunk decides the tool name: ``@@ -0,0 +…`` -> **Write** (new file), anything else ->
**Edit**. Block ends at the next ``┊`` gutter line, the next ``a/… → b/…`` header, a box border
(``╭─ ⚕ Hermes ─…╮`` / ``╰─…╯``), the model line (``⚕ MiniMax-M3 │ …``), a ``●`` user line, a
horizontal rule, or a ``❯`` prompt.

The ``┊ ✍`` / ``┊ 🔧 preparing patch…`` / ``┊ 🔧 patch <path>  <t>`` / ``┊ review diff`` / ``┊ 💻
preparing terminal…`` lines are **redundant** activity markers — they are not emitted as code
changes (the diff block already is). Box prose inside ``╭─ ⚕ Hermes ─╮ … ╰─╯`` is never a code
change.

Honest limit: Hermes may truncate long diffs that don't fit on screen, so ``diff`` is preview-level,
never the full file — the complete content lives only in the CLI's private storage we deliberately
do not read.
"""
from __future__ import annotations

import re
import unicodedata
from typing import List

# Diff header: a/<a-path> → b/<b-path>   (the → is U+2192)
_DIFF_HEADER_RE = re.compile(r"^a/(.+?)\s+→\s+b/(\S+)\s*$")

# Hunk header: @@ -<oldstart>,<oldcount> +<newstart>,<newcount> @@
_HUNK_RE = re.compile(
    r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@"
)

# ── the strip feed's REPAINT FRAME ────────────────────────────────────────────
# The sweep extracts from the ANSI-stripped PTY history (runtime/loops.py hands hermes
# capture(scrollback=LIVE_PANE_SCROLLBACK)), where hermes redraws its footer after EVERY painted
# row. A diff therefore arrives with ~13 rows of chrome between each of its own lines::
#
#     a/worm.py → b/worm.py
#     '' / '  (⊙_⊙) reflecting…' / ' ' / ' ⚕ MiniMax-M3 │ … │ ⏱ 21s' / ──── / '⚕ ❯ msg=interrupt…'
#     @@ -1,119 +1,126 @@
#     …frame…
#      #!/usr/bin/env python3
#
# The first chrome row used to end the block, so every stored code change had an EMPTY diff and a
# new file's ``@@ -0,0`` hunk never reached the Write/Edit decision (live 2026-07-26: two sections,
# both bodiless, both labelled Edit). Inside a diff block the frame is TRANSPARENT; the block ends
# on a real terminator (the ┊ gutter, a box border, ● / ❯, the next diff header, the "omitted N
# diff line(s)" note — i.e. any content row that is not diff content).
# The spinner row is a kaomoji + a lower-case verb + an ellipsis ("  (⊙_⊙) reflecting…",
# "  ಠ_ಠ mulling…", "  ( •_•)>⌐■-■ analyzing…"). Matched by SHAPE, not by a verb list (live
# 2026-07-26 painted 17 different verbs): nothing but the kaomoji may precede the final word, so a
# diff line carrying real prose ("# still thinking...") keeps its ASCII lead-in and is never chrome.
_FRAME_SPINNER_RE = re.compile(r"^[^A-Za-z]*[a-z]{3,}\.\.\.$")
_FRAME_STATUS_RE = re.compile(r"^[☤⚕✻✶✽✳✱*•]\s")          # status footer + the ⚕ ❯ hint bar
_FRAME_RULE_RE = re.compile(r"^[─━╌╴\s]+$")               # the frame's horizontal rules
# elapsed-time counter, painted at col 0 — bare seconds while counting, a duration once it rolls over
# (indent 0-1 as hermes paints it; diff rows carry their own +/-/space marker, never a bare number)
_FRAME_COUNTER_RE = re.compile(r"^ {0,2}\d{1,4}(?:\.\d+)?\s*[smhd]?(?:\s+\d{1,3}\s*[smhd])?$")
_FRAME_HINT_RE = re.compile(r"msg=interrupt|/queue\b|/steer\b|/bg\b|Ctrl\+C\s+cancel")


def _is_frame_chrome(line: str) -> bool:
    """True if ``line`` is one of the strip feed's per-row repaint-frame rows (never diff data)."""
    if line.lstrip().startswith("┊"):
        return False          # the gutter is a real terminator, not chrome to skip over
        # LEADING only (AU rework #2): a diff row may legitimately CONTAIN ``┊`` — a TUI project
        # draws them — and a glued gutter row has already been re-anchored by ``unglue_gutter``.
    stripped = line.strip()
    if not stripped:
        return True
    # While a file tool runs, hermes repaints its activity marker — "  ✍️ /path/to/file" — into
    # EVERY frame, indented like a diff context line. Live 2026-07-26 that row opened the stored
    # body of both Write sections. Any row whose first glyph is a symbol (Unicode "So": the ✍️/🔧/
    # 💻/🐍 markers, the ⚕ footer, the box rules) is hermes' own chrome; a diff row always starts
    # with its +/-/space marker followed by FILE text.
    if unicodedata.category(stripped[0]) == "So":
        return True
    return bool(
        _FRAME_RULE_RE.match(stripped)
        or _FRAME_STATUS_RE.match(stripped)
        or _FRAME_HINT_RE.search(stripped)
        or _FRAME_SPINNER_RE.match(stripped)
        or _FRAME_COUNTER_RE.match(line)
    )


# ── the GLUED gutter row ──────────────────────────────────────────────────────
# Every hermes rule below is anchored on a leading ``┊``, and on a pane at BOARD geometry that
# holds: the repaint frame's rows arrive separated. At the observatory's SPAWN geometry
# (config.PANE_SPAWN_COLS/ROWS = 300x300 — what every pane runs at until a browser tile resizes
# it, and what it is put BACK to when the tile detaches, api/ws.py) they do not: hermes repaints
# the input hint bar and then paints the gutter row into the SAME rendered row, so the sweep sees
#
#     ⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel  ┊ 💻 $         echo probe  0.1s
#
# and the ``^\s*┊`` anchor misses it — live 2026-07-26 pane 0af56f46a533 displayed three settled
# shells and stored ZERO rows. Re-anchoring on the LAST ``┊`` of such a row recovers the call.
#
# THE WHOLE prefix must be ONE recognised chrome row, matched end to end (AU rework #2): a rule
# that merely fires on how a prefix STARTS throws away whatever follows, and hermes' own chrome
# glyphs appear inside real content too. ``⚕ decorative prose or diff context ┊ column`` is a
# legitimate diff context row — cutting it to ``┊ column`` turns it into a block TERMINATOR and
# the rest of the diff is lost. So each pattern below is a FULL-ROW shape, applied with
# ``fullmatch`` to the prefix once its surrounding rule/space padding is stripped. Anything that
# does not match one of them in its entirety leaves the row untouched.
_GLUE_PAD_RE = re.compile(r"^[\s─━╌╴]+|[\s─━╌╴]+$")
_CHROME_ROW_RES = (
    # the live input hint bar: "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel"
    re.compile(r"(?:[☤⚕✻✶✽✳✱*•]\s*)?[❯›]?\s*msg=interrupt"
               r"(?:\s*·\s*(?:/\w+|Ctrl\+\w+(?:\s+\w+)?|Esc\s+\w+))*"),
    # the kaomoji spinner: "( •_•)>⌐■-■ musing..." — no letters before the verb
    re.compile(r"[^A-Za-z┊]*[a-z]{3,}\.\.\."),
    # the elapsed counter hermes repaints at column 0: "8", "1m", "12.5s"
    re.compile(r"\d{1,4}(?:\.\d+)?\s*[smhd]?(?:\s+\d{1,3}\s*[smhd])?"),
)


# The MiniMax status footer, "⚕ MiniMax-M3 │ 21.1K/1M │ [░░░░] 2% │ 8m │ ⏱ 8s": the model, then
# ``│``-separated STATUS FIELDS. Every field is a short token (a count, a meter, a percentage, a
# duration) — so a field carrying an ordinary word is prose that merely opens like the footer, and
# the row is left whole.
_FOOTER_HEAD_RE = re.compile(r"[☤⚕✻✶✽✳✱*•]\s*MiniMax[-\w.]*\s*(?=│)")
_PROSE_WORD_RE = re.compile(r"[A-Za-z]{4,}")


def _is_status_footer(core: str) -> bool:
    m = _FOOTER_HEAD_RE.match(core)
    if not m:
        return False
    fields = core[m.end():]
    return fields.startswith("│") and not _PROSE_WORD_RE.search(fields)


def _is_whole_chrome_row(prefix: str) -> bool:
    """True only when ``prefix`` is, in its ENTIRETY, one of hermes' repaint-frame rows.

    Padding (spaces and the frame's horizontal rules) may surround it; a bare rule / blank prefix
    counts. Everything else — including a row that merely BEGINS like chrome and then carries real
    text — is not chrome, and its row must survive intact."""
    core = _GLUE_PAD_RE.sub("", prefix)
    if not core:
        return True                       # the prefix was pure rule / whitespace padding
    return _is_status_footer(core) or any(rx.fullmatch(core) for rx in _CHROME_ROW_RES)


def unglue_gutter(line: str) -> str:
    """Return ``line`` re-anchored on its gutter marker when a repaint glued chrome in front of it.

    Only fires when the row HAS a ``┊`` that is not already leading AND everything before it is
    ONE whole chrome row (see ``_is_whole_chrome_row``). Anything else is returned unchanged —
    a ``┊`` inside real prose or a diff context row keeps its whole line."""
    idx = line.rfind("┊")
    if idx <= 0 or not line[:idx].strip():
        return line
    if _is_whole_chrome_row(line[:idx]):
        return line[idx:]
    return line


# The rows that genuinely END a diff block. Everything else that is neither diff content nor a
# repaint frame is a HALF-PAINTED row (the strip replays raw bytes, and a row can still be
# overwritten): treating one as a terminator stores a PREFIX of the diff, and the finished block
# then lands beside it as a second section — live 2026-07-26 worm.py landed at 479 chars and again
# at 2,339. So a block is complete only when one of these closes it.
_BLOCK_END_RE = re.compile(
    r"^\s*┊"                                   # the tool gutter
    r"|^[╭╰│┃]"                                # a box border
    r"|^[●❯›]"                                 # a user row / the input prompt
    r"|^a/\S+\s+→\s+b/\S+\s*$"                 # the next diff header
    r"|omitted\s+\d+\s+diff\s+line"            # hermes' own diff-truncation note
)


def _is_diff_line(line: str) -> bool:
    """Return True if ``line`` is part of a diff block (hunk header or +/-/space body line)."""
    if not line:
        return False
    # A gutter row (bash + chrome activity markers) ends the block — but only when the row IS one:
    # a diff line may carry a ``┊`` as CONTENT (AU rework #2), and a glued gutter row has already
    # been re-anchored by ``unglue_gutter``.
    if line.lstrip().startswith("┊"):
        return False
    # Box borders / model / user / prompt / horizontal rule end the block
    if line[0] in ("╭", "╰", "│", "☤", "⚕", "●", "❯", "─"):
        return False
    # Hunk header or +/-/space body
    if line.startswith("@@") or line[0] in ("+", "-", " "):
        return True
    return False


def extract_code_changes(lines: List[str]) -> list:
    """Return [{tool, file_path, diff}] for each file-mutating tool call, in screen order."""
    rows = [unglue_gutter(str(l).rstrip()) for l in (lines or [])]
    out: list = []
    i, n = 0, len(rows)
    while i < n:
        m_diff = _DIFF_HEADER_RE.match(rows[i])
        if not m_diff:
            i += 1
            continue
        # b-side path with its leading "b/" stripped
        file_path = m_diff.group(2)
        diff_lines: list = []
        tool = "Edit"
        j = i + 1
        first_hunk_seen = False
        complete = False
        while j < n:
            ln = rows[j]
            # Order matters: the STRUCTURAL terminators first (they out-rank the frame rules — a box
            # border is box-drawing, which the symbol rule would otherwise read as chrome), then the
            # repaint frame, then diff content. The ⚕ status footer is NOT a terminator here: on the
            # strip feed it is painted between two rows of the same diff.
            if _BLOCK_END_RE.search(ln):
                complete = True
                break
            if _is_frame_chrome(ln):
                j += 1          # a repaint frame between two diff rows — transparent
                continue
            if not _is_diff_line(ln):
                break           # a half-painted row — not a terminator, so the block is unfinished
            if not first_hunk_seen and ln.startswith("@@"):
                mh = _HUNK_RE.match(ln)
                if mh:
                    oldstart = mh.group(1)
                    oldcount = mh.group(2)  # may be None
                    tool = "Write" if (oldstart == "0" and oldcount == "0") else "Edit"
                    first_hunk_seen = True
            diff_lines.append(ln)
            j += 1
        if not complete:
            # The block never reached a terminator (the settled ``┊ 🔧 patch <path>`` line, the next
            # box, the "omitted N diff line(s)" note, …) — hermes is still PAINTING it, one row per
            # repaint frame. The sweep runs every ~8s, so storing it now would store a prefix and
            # then the finished diff as a second section: live 2026-07-26 /tmp/worm_smoke.py landed
            # twice, 919 chars then the same diff at 4,026. Wait one sweep instead; nothing is lost,
            # the strip keeps the whole block. (A block that never completes is never stored — the
            # invocation is still recorded, as a Write/Edit row in the TOOL-CALL store.)
            i = j + 1
            continue
        out.append({
            "tool": tool,
            "file_path": file_path,
            "diff": "\n".join(diff_lines).strip(),
        })
        i = j
    return out
