"""Extract Wavefront (Holo Army local-LLM soldier) CODE CHANGES from the terminal screen render (independent — no db).

Wavefront paints file-mutating tools as a tool line + (sometimes) a unified-diff block::

    ▸ write_file <path>  ✓           -> Write  (diff = "" ; wavefront never echoes the body)
    ▸ create_file <path>  ✓          -> Write  (diff = "" ; same — wavefront does not echo)
    ▸ edit_file  <path>   ✓          -> Edit   (followed by a standard unified diff)
    ▸ patch_file <path>   ✓          -> Edit   (followed by a standard unified diff)

Unified-diff shape (standard, only after ``edit_file`` / ``patch_file``)::

    --- a/<path>
    +++ b/<path>
    @@ -<oldstart>,<oldcount> +<newstart>,<newcount> @@
     <context line>           (leading space)
    -<removed line>           (leading -)
    +<added line>             (leading +)

We collect diff lines until the next tool line, the ``✓ done`` turn-end, the ``◆`` prompt, the
``ᛝ`` banner, or the ``Ready`` banner chrome. ``file_path`` comes from the tool arg (the
``+++ b/<path>`` line carries the same path on this CLI).

Read, Bash, finish and ``✓ done`` are NOT code changes.

Honest limit: Wavefront does not echo the body of a ``write_file`` on screen — a Write code_change
therefore has an **empty** ``diff``. ``diff`` for Edits is also preview-level (and only the visible
window; anything that scrolled off is lost) — never the full file. The complete content lives only
in the CLI's private storage we deliberately do not read.
"""
from __future__ import annotations

import re
from typing import List

from observatory.wavefront_tool_call_history import (
    _TOOL_LINE_RE,
    _STATUS_TAIL_RE,
)

# Raw tool name -> canonical tool name (file-mutating subset).
_MUTATING_RAW_TO_TOOL = {
    "write_file": "Write",
    "create_file": "Write",
    "edit_file": "Edit",
    "patch_file": "Edit",
}

_MUTATING_RAW = frozenset(_MUTATING_RAW_TO_TOOL.keys())

# Diff header: --- a/<path>
_DIFF_A_RE = re.compile(r"^---\s+a/\S+\s*$")
# Diff header: +++ b/<path>
_DIFF_B_RE = re.compile(r"^\+\+\+\s+b/\S+\s*$")
# Hunk header: @@ -A,B +C,D @@
_HUNK_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@")
# The 2026-10-27 restyle draws each diff row behind a gutter and the line number it lands on
# ("┊    2 -    return 'hi'", "┊ --- a/app.py"). Stripped first, the row is plain unified diff again.
# A blank context row is rstripped to "┊   13", so the line number may also end the row.
_GUTTER_RE = re.compile(r"^\s*┊ (?:\s*\d+(?: |$))?")


def _is_diff_body_line(line: str) -> bool:
    """Return True for unified-diff body lines (context/added/removed/hunk header).

    Empty lines and chrome are NOT diff body lines.
    """
    if not line:
        return False
    if line[0] in ("+", "-", " "):
        return True
    if line.startswith("@@"):
        return True
    return False


def _is_diff_header(line: str) -> bool:
    """Return True for the ``--- a/<path>`` diff header (also the matching ``+++``)."""
    return bool(_DIFF_A_RE.match(line)) or bool(_DIFF_B_RE.match(line))


def _is_block_end(line: str) -> bool:
    """Return True for lines that end a diff block (next tool / turn-end / thought or footer note /
    banner / prompt). Layout #2 (2026-10-30) indents ``✓ done`` / ``⊛`` two columns — and a
    leading space is also how a context row starts, so the markers are matched after lstrip()."""
    if _TOOL_LINE_RE.match(line):
        return True
    return line.lstrip().startswith(("✓ done", "⊛", "◆", "ᛝ", "Ready"))


def extract_code_changes(lines: List[str]) -> list:
    """Return [{tool, file_path, diff}] for each file-mutating tool call, in screen order.

    Write code_changes have ``diff=""`` because Wavefront never echoes a write_file's body on
    screen. Edit code_changes carry the visible unified-diff block (preview-level only).
    """
    raw_rows = [str(l).rstrip() for l in (lines or [])]
    # Which rows carried the ┊ gutter: under a guttered diff, every row of the diff does, so the
    # first un-guttered non-empty row is past the diff — Layout #2's two-column-indented prose
    # after a diff starts with a space exactly like a context row and would otherwise be swallowed.
    guttered = [bool(_GUTTER_RE.match(l)) for l in raw_rows]
    rows = [_GUTTER_RE.sub("", l, count=1) for l in raw_rows]
    out: list = []
    i, n = 0, len(rows)
    while i < n:
        m = _TOOL_LINE_RE.match(rows[i])
        if not m:
            i += 1
            continue
        raw_name = m.group(1)
        if raw_name not in _MUTATING_RAW:
            i += 1
            continue
        # file_path = tool arg, with trailing status glyph stripped.
        file_path = _STATUS_TAIL_RE.sub("", m.group(2)).rstrip()
        tool = _MUTATING_RAW_TO_TOOL[raw_name]

        # Look ahead for a unified-diff block. Allow at most ONE blank line between the
        # tool line and the ``--- a/<path>`` header (defensive; the current fixture has none).
        j = i + 1
        if j < n and not rows[j].strip():
            j += 1
        diff_lines: list = []
        if j < n and _DIFF_A_RE.match(rows[j]):
            block_guttered = guttered[j]
            diff_lines.append(rows[j])
            j += 1
            while j < n:
                ln = rows[j]
                if block_guttered:
                    # A guttered row is diff content whatever it says (a context row may read
                    # "Ready …" or "◆ …"); an un-guttered non-empty row ends the block.
                    if not guttered[j] and ln.strip():
                        break
                elif _is_block_end(ln):
                    break
                # Once inside the diff block, empty lines are source-blank context lines
                # (unified diffs render blank source rows as an empty line on screen).
                # Keep them — only the explicit stop markers end the block.
                if _is_diff_header(ln) or _is_diff_body_line(ln) or not ln.strip():
                    diff_lines.append(ln)
                    j += 1
                    continue
                # Anything else (banner / Ready / etc.) ends the block.
                break
        out.append({
            "tool": tool,
            "file_path": file_path,
            "diff": "\n".join(diff_lines).strip(),
        })
        i = j
    return out