"""Extract Qwen (qwen-code) CLI CODE CHANGES from the terminal screen render (independent — no agent
storage).

qwen-code renders a file-mutating tool as a status-glyph line::

    ✓  WriteFile Writing to snake_qwen.py
    ✓  Edit hi_qwen.txt
    ✓  Replace config.py

``WriteFile`` is a new-file write, ``Edit``/``Replace``/``MultiEdit`` an edit. We record
``{tool, file_path, diff}``. When qwen prints an inline numbered preview of the written content
directly under the tool line (``  49 HIGHSCORE_PATH = ...``) we capture it as the diff; when it
collapses the body (long file / scrolled) the diff is empty — same screen-scrape limit as antigravity
and claude, but the change and its path are always captured. Stdlib only, no I/O.

Only the SETTLED (``✓``/``✔``) frame is a record. qwen paints the row twice — running ``⊶`` first,
then settled — and it prints the numbered preview under the SETTLED one only, so recording both
gave code_history two entries for one write: an empty heading plus the real body (they digest as
``tool+path+diff``, and the diffs differ). Live: pane 9905c8d73f39, mini_worm.py, 23:59:32
(validation nro 5, run 2026-07-25_0006). The running frame is the same change without its content;
the settled frame always follows it in the scrollback strip this extractor is fed.
"""
from __future__ import annotations

import re
from typing import List

_GLYPH = "[✓✔]"            # ✓ ✔ — the SETTLED frame only (⊶ is the same change, body-less)
# <glyph>  <FileMutatingTool> <rest>.  WriteFile/Create -> new write; Edit/Replace/MultiEdit -> edit.
_CODE_RE = re.compile(r"^\s*" + _GLYPH + r"\s+(WriteFile|Create|Edit|Replace|MultiEdit)\s+(.+?)\s*$")
# qwen's inline preview row: right-aligned line number then the code (keeps the code's indentation).
_DIFF_RE = re.compile(r"^\s*\d+\s(.*)$")
# A BLANK line inside the written file renders as the gutter number and NOTHING else ("       4 "),
# and the ``rstrip()`` below removes the single space ``_DIFF_RE`` needs — so a bare number is what
# actually reaches the matcher. Live 2026-07-20 run 4: snake.py's preview was 85 rows on screen and
# this loop stopped at row 4, the file's first blank line, capturing 3 of them.
#
# Deliberately NOT folded into ``_DIFF_RE`` as an optional group: a row that is nothing but digits is
# indistinguishable from ordinary prose ("42"), so it is only ever accepted as a CONTINUATION of a
# preview run already in progress, never as the row that starts one. A file whose very first line is
# blank therefore still yields nothing — the safe direction, and the one this series keeps having to
# relearn: a rule that can start a run on a bare number will eventually eat something that is not code.
_BLANK_DIFF_RE = re.compile(r"^\s*\d+$")


def extract_code_changes(lines: List[str]) -> list:
    """Return [{tool, file_path, diff}] for each file-mutating ``<glyph> Tool file`` call, in order."""
    rows = [str(l).rstrip() for l in (lines or [])]
    out: list = []
    i, n = 0, len(rows)
    while i < n:
        m = _CODE_RE.match(rows[i])
        if not m:
            i += 1
            continue
        verb, rest = m.group(1), m.group(2).strip()
        if verb in ("WriteFile", "Create"):
            tool = "Write"
            file_path = rest[len("Writing to "):].strip() if rest.startswith("Writing to ") else rest
        else:
            tool, file_path = "Edit", rest
        diff: list = []
        j = i + 1
        while j < n:                       # capture an inline numbered preview if qwen printed one
            if not (_DIFF_RE.match(rows[j])
                    or (diff and _BLANK_DIFF_RE.match(rows[j]))):
                break
            diff.append(rows[j].strip())
            j += 1
        out.append({"tool": tool, "file_path": file_path, "diff": "\n".join(diff).strip()})
        i = j if j > i + 1 else i + 1
    return out
