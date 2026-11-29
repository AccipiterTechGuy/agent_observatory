"""Extract Antigravity (Gemini) CLI CODE CHANGES from the terminal screen render (independent — no
agent storage).

Antigravity renders a file-mutating tool on a ``●`` line in the claude-style form::

    ● Create(/home/user/agent_observatory_v1/sandbox/snake.py)
    ● Edit(/home/user/agent_observatory_v1/sandbox/snake.py)

``Create`` is a new-file write, ``Edit``/``Replace``/``MultiEdit`` an edit. We record
``{tool, file_path, diff}``.

Honest limit: antigravity COLLAPSES the body of a write (the file content is behind a
``(ctrl+o to expand)`` hint, not printed inline), so ``diff`` is empty — the change and its path are
captured, but not the line-by-line body. The store records such a change as a COMPACT heading-only
section (no empty fence). Same screen-scrape limit as claude's collapsed files.

The status bar repaints OVER rows and ptyd's strip joins the redraws into one mega-row
("esc to cancelGemini 3.1 Pro · high● Edit(/path)") — the same glued-trio peel the tool-call
extractor runs is applied before matching, or those rows are invisible here. Stdlib only, no I/O.
"""
from __future__ import annotations

import re
from typing import List

from . import antigravity_transcript

_SUFFIX_RE = re.compile(r"\s*\((?:ctrl\+o[^)]*|\d+\s+lines?)\)\s*$", re.IGNORECASE)
# A file-mutating ● tool (SETTLED only — a hollow ○ row is still running and may be cancelled;
# the change exists once the row fills). Create/Write → new file; Edit/Replace/MultiEdit → edit.
_CODE_TOOL_RE = re.compile(r"^●\s+(Create|Write|Edit|Replace|MultiEdit)\((.*)\)\s*$")
# An inline numbered diff row, IF antigravity ever prints one (it collapses by default): "  12 + x".
_DIFF_RE = re.compile(r"^\s*\d+\s+[+-]\s?(.*)$")


def extract_code_changes(lines: List[str]) -> list:
    """Return [{tool, file_path, diff}] for each file-mutating ``● Tool(file)`` call, in order."""
    def _peel(line: str) -> str:
        prev = None
        while prev != line:
            prev = line
            line = antigravity_transcript._GLUED_STATUS_RE.sub("", line).strip()
        return _SUFFIX_RE.sub("", line)

    rows = [_peel(str(l).rstrip()) for l in (lines or [])]
    out: list = []
    i, n = 0, len(rows)
    while i < n:
        m = _CODE_TOOL_RE.match(rows[i])
        if not m:
            i += 1
            continue
        verb, file_path = m.group(1), m.group(2).strip()
        tool = "Write" if verb in ("Create", "Write") else "Edit"
        diff: list = []
        j = i + 1
        while j < n:                       # capture an inline diff only if antigravity printed one
            d = _DIFF_RE.match(rows[j])
            if not d:
                break
            diff.append(rows[j].strip())
            j += 1
        out.append({"tool": tool, "file_path": file_path, "diff": "\n".join(diff).strip()})
        i = j if j > i + 1 else i + 1
    return out
