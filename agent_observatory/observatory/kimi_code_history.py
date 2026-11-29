"""Extract Kimi Code CLI CODE CHANGES from the rendered terminal screen (independent — no JSONL/db).

Older kimi rendered a file write as a boxed, line-numbered diff::

    • Used WriteFile (snake.py)
      ╭─  +58 /home/user/…/snake.py  ──────────
      │  1 + import curses
      │  2 + import random
      │ …
      ╰────────────────────────────────────────

0.28.1 no longer draws that box (shapes doc §4): a Write/Edit renders as a NUMBERED GUTTER under
the ``Used`` header, closed by an elision row or the next block::

    ● Used Write (worm_game.py) · 73 lines
         1  #!/usr/bin/env python3
         2  \"\"\"Small terminal worm game. …\"\"\"
      ... (64 more lines, 74 total, ctrl+o to expand)
    ● Used Edit (tool_test_tmp.txt) · +1 -1
      +1 -1 tool_test_tmp.txt
         1 - line two: PLACEHOLDER
         1 + line two: EDITED

0.34.0 adds a TENSE VARIANT, measured 2026-08-11 on a live direct-spawn leg (kimi 0.34.0, run
2026-08-10_0002): the header keeps the RUNNING form ``● Using Write (snake_zq.py)`` with the
same numbered gutter under it and NEVER repaints to ``Used`` — the settle arrives as a separate
``● Created <path> with N lines`` summary the code extractor ignores (the tool extractor reads
its status). A whole leg produced zero ``Used`` rows in the ring and therefore code=0 while the
tool axis read 6/6. The gutter body is identical under both verbs, so the header regex matches
``Used|Using`` exactly the way kimi_tool_call_history.py's patterns always have; identical
content under both forms hashes to the same record, so a run that DOES repaint still dedups.

Both forms are captured as {tool, file_path, diff} — the numbered body becomes the ``+code`` /
``-code`` diff with the line number dropped (matching the codex/opencode extractors); a gutter
row with no explicit sign is an addition (a Write is all additions). Pure, no I/O; the writer
(code_history.store.sync_code_changes) does all dedup.
"""
from __future__ import annotations

import re
from typing import List

from . import kimi_transcript

# Box header (older kimi):
#   "╭─  +58 /home/user/…/snake.py  ──────"
#   "╭─  +62 -242 /home/user/…/snake.py  ──────"
# Kimi can render both added and deleted counts before the file path.
_KIMI_CODE_HEAD_RE = re.compile(r"^\s*╭─\s*(?:[+\-]\d+\s+)+(\S+)")
# Numbered diff body line: "│  1 + import curses"  /  "│ 12 -     old line".
_KIMI_DIFF_RE = re.compile(r"^\s*│\s*\d+\s+([+\-])\s?(.*?)(?:\s+│)?\s*$")
# The box closes on a ╰ border (or any non-│ line ends the block defensively).
_KIMI_BOX_END_RE = re.compile(r"^\s*╰")
_KIMI_BOX_LINE_RE = re.compile(r"^\s*│")

# The gutter form: the "● Used|Using Write|Edit (<path>) · <result>" header opens the block.
# "Using" is 0.34.0's running form, which can persist as the ONLY form (measured 2026-08-11 —
# see the module docstring); the gutter body under it is identical.
_KIMI_USED_RE = re.compile(
    r"^\s*[•●]\s+(?:Used|Using)\s+(Write|Edit|WriteFile)\s*\((.*)\)\s*(?:·\s*(.*\S))?\s*$",
    re.IGNORECASE)
# A gutter row: 4+ spaces of indent, the line number, 1-2 spaces, an optional +/- sign, the code
# ("     1  #!/usr/bin/env python3" / "     1 - line two: PLACEHOLDER"). The number may repeat on
# an Edit (the old and new line share a number). A BLANK source line renders as the bare number
# ("      3" — the strip padding is rstripped away), so everything past the number is optional.
_KIMI_GUTTER_RE = re.compile(r"^\s{4,}\d+(?:\s\s?([-+]?)\s?(.*))?$")
# Anything that ends the gutter block: the next bullet/user/agent row or box border.
_KIMI_GUTTER_END_RE = re.compile(r"^\s*[•●✦✨✗⏺⠀-⣿╭╰]")


def extract_code_changes(lines: List[str]) -> list:
    """Return [{tool, file_path, diff}] for each file-write body, in order (both kimi formats)."""
    out: list = []
    # Same mega-line pre-pass the chat/tool parsers run (shapes doc §0): \r-separated row redraws
    # become individual rows, then marker-glued segments split — else a ``Used Write`` header and
    # its gutter hiding inside a CR-concatenated mega-line are invisible to the rules below.
    rows = [chunk.rstrip() for raw in (lines or [])
            for chunk in str(raw).replace("\x08", "").split("\r")]
    rows = kimi_transcript.trim_to_last_repaint(rows)
    rows = kimi_transcript._segment(rows)
    i, n = 0, len(rows)
    while i < n:
        h = _KIMI_CODE_HEAD_RE.match(rows[i])
        if h:
            file_path = h.group(1).strip()
            diff: List[str] = []
            i += 1
            while i < n:
                line = rows[i]
                if _KIMI_BOX_END_RE.match(line):
                    i += 1
                    break
                d = _KIMI_DIFF_RE.match(line)
                if d:
                    diff.append(f"{d.group(1)}{d.group(2)}")   # "+code" / "-code" (number dropped)
                elif line.strip() and not _KIMI_BOX_LINE_RE.match(line):
                    break   # left the code box without a ╰ border
                i += 1
            if diff:
                out.append({"tool": "WriteFile", "file_path": file_path,
                            "diff": "\n".join(diff).strip()})
            continue

        u = _KIMI_USED_RE.match(rows[i])
        if not u:
            i += 1
            continue
        tool, file_path = u.group(1), u.group(2).strip()
        diff = []
        i += 1
        while i < n:
            line = rows[i]
            g = _KIMI_GUTTER_RE.match(line)
            if g:
                sign = g.group(1) or "+"          # a Write gutter row carries no sign — all adds
                diff.append(f"{sign}{g.group(2) or ''}")
                i += 1
                continue
            if not line.strip():
                i += 1
                continue                          # the strip render pads every painted row with blanks
            if diff or _KIMI_GUTTER_END_RE.match(line):
                break   # elision / next block ends the gutter (a pre-gutter summary row is skipped)
            i += 1
        while diff and not diff[-1][1:].strip():
            diff.pop()                            # trailing blank gutter rows are window padding
        if diff:
            out.append({"tool": tool, "file_path": file_path, "diff": "\n".join(diff).strip()})
    return out
