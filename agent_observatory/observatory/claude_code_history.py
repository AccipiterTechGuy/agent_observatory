"""Extract Claude Code CODE CHANGES from the terminal screen render (independent — no JSONL).

Claude shows file-mutating tools as ``● Write/Edit/MultiEdit/Create/Update(<file>)`` followed by a
``⎿`` summary (``Wrote N lines to <file>`` / ``Updated <file> with N additions and M removals``) and
an indented, line-numbered preview/diff. We capture {tool, file_path, diff} from exactly that block.

THE HEADER'S TRAILING ANCHOR IS OPEN ON PURPOSE, and the reason is measured, not stylistic. Under
the direct (like-V1) spawn with the operator's auto-approve settings, claude repaints the tool
block continuously, and a fixed-cadence capture lands MID-REPAINT: the header row arrives fused
with meter/composer glue (``● Write(snake_zq.py) · 2s`` / ``● Write(snake_zq.py)te``), and a full
journey leg read code=0 on two consecutive runs while the tool axis's own tolerant shape
(``claude_tool_call_history._TOOL_PAREN_RE`` — ``)\\s*(.*)$`` since its inception) caught every
call. The strict ``)\\s*$`` was the miss. The guards are the six-name vocabulary plus parens —
exactly the proof the tool side accepts — and the NON-EMPTY gate below: a prose row on the
assistant bullet matches the header shape but collects no ⎿ result and no line-numbered preview,
so it emits nothing. Trailing glue is ignored, never parsed.

AND THE LEADING GAP IS OPEN FOR THE SAME MEASURED REASON — this is the half the trailing fix
missed, and it cost two more legs. Claude paints the bullet and the tool name at DIFFERENT COLUMNS
by cursor addressing, so once the escapes are stripped there is no space between them at all:
``●Write(snake_zq.py)``. Live, run 2026-08-10_0002 on 2026-08-11, the tool axis recorded exactly
those rows (``{"tool": "Write", "target": "snake_zq.py", "status": "Wrote2linestosnake_zq.py"}``)
off the same frames this module read 0 from — the tool side's ``^●\\s*`` against this module's
``^●\\s+``, one character apart. The gap is now ``\\s*`` on both sides, so the two axes accept the
same rows, which is the only defensible relationship between them.

Honest limit: claude prints only a PREVIEW (it collapses long bodies), so ``diff`` is preview-level,
never the full file — the complete content lives only in the JSONL we deliberately do not read. And
a glued frame's ``diff`` text is glued too (``Wrote2linestosnake_zq.py``): the record is honest
about WHAT changed and imperfect about how it reads, which is the right way round.
"""
from __future__ import annotations

import re
from typing import List

_CODE_TOOL_RE = re.compile(r"^●\s*(Write|Edit|MultiEdit|Create|Update|NotebookEdit)\((.+?)\)\s*(.*)$")
_RESULT_RE = re.compile(r"^\s*⎿\s*(\S.*)$")


def _is_preview(line: str) -> bool:
    # indented continuation of a change block: a line-numbered code/diff row, e.g. "     12  - x".
    return bool(re.match(r"^\s{3,}\S", line))


#: THE MUTATION RESULT, spelled with its spaces optional — the vocabulary claude uses in the ``⎿``
#: row of a file-mutating call, matched against the row with ALL whitespace removed so a repaint
#: frame's glued copy ("Wrote2linestosnake_zq.py", "Added1line,removed1line" — both verbatim from
#: run 2026-08-10_0002, 2026-08-11) is the same row as its spaced form.
#:
#: It exists for the LOOKAHEAD below and nothing else. Adjacency stays permissive (any ``⎿`` row
#: directly under a header is that call's result, as it always was); the moment the parser is
#: allowed to SKIP rows to find a result, "any ⎿ row" stops being safe — the live strip puts
#: claude's own ``⎿ Tip: Use /statusline …`` hint two rows under a Write header, and a parser
#: reaching past junk would file that hint as the diff of a real write.
_MUTATION_RESULT_RE = re.compile(
    r"^(?:wrote\d+lines?to\S+"
    r"|added\d+lines?,removed\d+lines?"
    r"|updated\S+with\d+additions?and\d+removals?"
    r"|applied\d+edits?to\S+"
    r"|created\S+"
    r"|deleted\S+)", re.IGNORECASE)

#: How far past a header the lookahead may reach for that header's result. Measured on live strips
#: (run 2026-08-10_0002): the real gap is 0-6 rows of spinner/tip/meter repaint. Bounded so a
#: header whose block never arrived cannot adopt a result printed much later.
_RESULT_LOOKAHEAD_ROWS = 8


def _is_mutation_result(text: str) -> bool:
    return bool(_MUTATION_RESULT_RE.match(re.sub(r"\s+", "", str(text or ""))))


# A capture that starts mid-tool-output has its ``● Update(<path>)`` header scrolled off the top, so
# the screen OPENS on the diff's line-numbered rows. That code used to leak into the chat kind; the
# transcript parser now refuses it (``claude_transcript.code_screen_flags`` — the SAME rule, imported
# so the two can't drift), which means code_history is the only place left that can keep it. Capture
# it here under a placeholder path: the file name is genuinely unknown (it scrolled off), and saying
# so is honest — dropping the code entirely would lose it.
_HEADERLESS_PATH = "(unknown file — header scrolled off)"


def _leading_headerless_diff(rows: List[str]) -> tuple:
    """(diff_text, next_index) for a code run that OPENS the capture, else ("", 0).

    Only the run at the very top counts (blank / ``⎿`` rows may precede it) — that is the
    scrolled-off-header case. A run further down always has its own ``●`` header above it.
    """
    from observatory.claude_transcript import code_screen_flags

    flags = code_screen_flags(rows)
    i, n = 0, len(rows)
    while i < n and (not rows[i].strip() or _RESULT_RE.match(rows[i])) and not flags[i]:
        i += 1
    if i >= n or not flags[i]:
        return "", 0
    start = i
    while i < n and flags[i]:
        i += 1
    return "\n".join(r.strip() for r in rows[start:i]).strip(), i


def extract_code_changes(lines: List[str]) -> list:
    """Return [{tool, file_path, diff}] for each file-mutating tool call, in order."""
    from observatory.claude_transcript import normalize_bullets   # claude's "⏺" → "●"
    rows = [str(l).rstrip() for l in normalize_bullets(lines)]
    out: list = []
    headerless, i = _leading_headerless_diff(rows)
    if headerless:
        out.append({"tool": "", "file_path": _HEADERLESS_PATH, "diff": headerless})
    n = len(rows)
    while i < n:
        m = _CODE_TOOL_RE.match(rows[i])
        if not m:
            i += 1
            continue
        tool, file_path = m.group(1), m.group(2).strip()
        diff: list = []
        j = i + 1
        # THE LOOKAHEAD, and why the block cannot simply require adjacency. A live sweep's frame
        # is a REPAINT, not a transcript: measured on real strips (run 2026-08-10_0002), a Write
        # header is followed by a spinner row, a token meter, a lone "●", claude's own "⎿ Tip: …"
        # hint — and THEN its "⎿ Wrote 2 lines to …". The tool axis has always tolerated this (its
        # pending row stays open across any number of rows), which is exactly why the two axes
        # disagreed on the same frames: one saw the call, the other required its result to be the
        # very next row. So skip forward for it — but only a bounded distance, only until the next
        # header, and only to a row that says a FILE MUTATION happened. Anything looser adopts the
        # tip row as a diff, which is a fabricated record — worse than the missing one.
        k, scanned = i + 1, 0
        while k < n and scanned <= _RESULT_LOOKAHEAD_ROWS and not _CODE_TOOL_RE.match(rows[k]):
            r = _RESULT_RE.match(rows[k])
            if r and (k == i + 1 or _is_mutation_result(r.group(1))):
                j = k                    # adjacent ⎿ (as before), or a mutation result nearby
                break
            if not r and _is_preview(rows[k]) and k == i + 1:
                j = k                    # the header's own preview, directly under it
                break
            k += 1
            scanned += 1
        while j < n:
            r = _RESULT_RE.match(rows[j])
            if r:
                diff.append(r.group(1).rstrip())
                j += 1
                continue
            if _is_preview(rows[j]):
                diff.append(rows[j].strip())
                j += 1
                continue
            break
        # THE NON-EMPTY GATE, and it is what makes the header's open trailing anchor safe: a
        # PROSE row on the assistant bullet (``● Write(a note) and then…``) matches the header
        # shape but collects no ⎿ result and no line-numbered preview, so it emits nothing. A
        # real header whose preview is below the capture's bottom edge drops here too — and the
        # next sweep's frame shows the same header WITH its block, which this same parse then
        # keeps (the store dedups the repeat).
        if diff:
            out.append({"tool": tool, "file_path": file_path, "diff": "\n".join(diff).strip()})
        i = j
    return out
