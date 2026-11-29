"""Extract Codex CLI CODE CHANGES from the terminal screen render (independent — no JSONL).

Codex shows file-mutating tools as a **bare** tool line (no ``●`` prefix) — ``  Write(snake.py)`` /
``  Edit(snake.py)`` / ``  MultiEdit(...)`` / ``  Create(...)`` / ``  Update(...)`` / ``
  NotebookEdit(...)`` — followed by a ``⎿`` summary (``Wrote N lines to <file>`` /
``Updated <file> with N additions and M removals``) and an indented, line-numbered preview/diff.
We capture {tool, file_path, diff} from exactly that block.

Honest limit: codex prints only a PREVIEW (it collapses long bodies), so ``diff`` is preview-level,
never the full file — the complete content lives only in the rollouts we deliberately do not read.
"""
from __future__ import annotations

import re
from typing import List

_CODE_TOOL_RE = re.compile(
    r"^\s+(Write|Edit|MultiEdit|Create|Update|NotebookEdit)\((.+?)\)\s*$"
)
_RESULT_RE = re.compile(r"^\s*[└⎿⌐]\s+(.*)$")

# ── codex 0.14x rendered grammar (verified live) ─────────────────────────────────────────────────
# A file write/edit/delete renders as a header ``• Added <file> (+N -M)`` / ``• Edited <file>
# (+N -M)`` / ``• Deleted <file> (+0 -M)`` followed by a line-numbered unified diff,
# ``    <n> +<code>`` / ``    <n> -<code>``::
#     • Added hello.py (+2 -0)
#         1 +for i in range(1, 4):
#         2 +    print(i)
# We record {tool, file_path, diff} with the line number dropped (``+code`` / ``-code`` kept).
#
# The MULTI-FILE form (validation nro 4, run 2026-07-25_0005 — the operator's proof-run dropped
# the SECOND file's change): the header names no file — ``• Edited 2 files (+0 -6)`` — and each
# ``  └ <path> (+a -b)`` sub-row opens that file's own numbered diff block::
#     • Edited 2 files (+0 -6)
#       └ a/game.py (+0 -3)
#         1 -secret = "sandbox"
#       └ b/game.py (+0 -3)
#         1 -secret = "kiwi"
# One entry PER FILE, each with its own diff.
_CX_WRITE_HEAD_RE = re.compile(r"^\s*[•●]\s*(Added|Edited|Deleted)\s+(\S+)\s+\(\+\d+\s+-\d+\)\s*$")
_CX_MULTI_HEAD_RE = re.compile(r"^\s*[•●]\s*(Added|Edited|Deleted)\s+\d+\s+files?\s+\(\+\d+\s+-\d+\)\s*$")
_CX_MULTI_FILE_RE = re.compile(r"^\s*[└⎿⌐]\s*(\S+)\s+\(\+\d+\s+-\d+\)\s*$")
_CX_DIFF_RE = re.compile(r"^\s*\d+\s+([+-])(.*)$")

_WRITE_TOOL = {"Added": "Write", "Edited": "Edit", "Deleted": "Delete"}


def _is_preview(line: str) -> bool:
    # indented continuation of a change block: a line-numbered code/diff row, e.g. "     12  - x".
    return bool(re.match(r"^\s{3,}\S", line))


def extract_code_changes(lines: List[str]) -> list:
    """Return [{tool, file_path, diff}] for each file-mutating tool call, in order.

    Handles both the legacy ``Write(snake.py)`` block and codex 0.14x's ``• Added/Edited <file>``
    header + line-numbered ``<n> +code`` diff. Preview-level by nature: codex collapses a tall write,
    so a header that has scrolled off the visible screen yields no anchor for that change (the full
    body lives only in the rollouts we deliberately never read)."""
    rows = [str(l).rstrip() for l in (lines or [])]
    out: list = []
    i, n = 0, len(rows)
    while i < n:
        # ── codex 0.14x multi-file: • Edited N files (+A -B) + per-file └ <path> blocks ──
        m = _CX_MULTI_HEAD_RE.match(rows[i])
        if m:
            tool = _WRITE_TOOL[m.group(1)]
            j = i + 1
            while j < n:
                f = _CX_MULTI_FILE_RE.match(rows[j])
                if f:
                    file_path = f.group(1).strip()
                    diff: list = []
                    j += 1
                    while j < n:
                        d = _CX_DIFF_RE.match(rows[j])
                        if not d:
                            break
                        diff.append(f"{d.group(1)}{d.group(2)}")
                        j += 1
                    out.append({"tool": tool, "file_path": file_path,
                                "diff": "\n".join(diff).strip()})
                    continue
                if not rows[j].strip():
                    j += 1            # blank spacer between file blocks
                    continue
                break                 # anything else ends the multi-file block
            i = j
            continue

        # ── codex 0.14x: • Added/Edited/Deleted <file> (+N -M) + numbered +/- diff ──
        m = _CX_WRITE_HEAD_RE.match(rows[i])
        if m:
            tool = _WRITE_TOOL[m.group(1)]
            file_path = m.group(2).strip()
            diff: list = []
            j = i + 1
            while j < n:
                d = _CX_DIFF_RE.match(rows[j])
                if not d:
                    break
                diff.append(f"{d.group(1)}{d.group(2)}")   # "+code" / "-code" (line number dropped)
                j += 1
            out.append({"tool": tool, "file_path": file_path, "diff": "\n".join(diff).strip()})
            i = j
            continue

        # ── legacy: Write(snake.py) + ⎿ summary + preview ──
        m = _CODE_TOOL_RE.match(rows[i])
        if not m:
            i += 1
            continue
        tool, file_path = m.group(1), m.group(2).strip()
        diff = []
        j = i + 1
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
        out.append({"tool": tool, "file_path": file_path, "diff": "\n".join(diff).strip()})
        i = j
    return out
