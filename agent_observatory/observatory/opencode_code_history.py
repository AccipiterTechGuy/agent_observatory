"""Extract opencode CODE CHANGES from the terminal screen render (independent — no JSONL/db).

opencode shows file-mutating tools as a header line followed by an indented, line-numbered
preview / diff:

  * Write -> ``# Wrote <file>``         -> numbered lines ``<N> <code>``
  * Edit  -> ``← Edit <file>``          -> numbered lines ``<N>   <code>`` (context),
                                            ``<N> - <code>`` (removed), ``<N> + <code>`` (added)

We capture ``{tool, file_path, diff}`` from exactly that block. Read / Bash / globbing / etc. are
not code changes.

Honest limit: opencode prints only a PREVIEW (it truncates long bodies and collapses diffs that
do not fit on screen), so ``diff`` is preview-level, never the full file — the complete content
lives only in the SQLite history we deliberately do not read.
"""
from __future__ import annotations

import re
from typing import List

from observatory import opencode_screen

_GUTTER_RE = re.compile(r"^\s*┃\s*")
#: The bar ALONE — the spacing after it is CONTENT COLUMN information the sidebar
#: rule needs (see ``_strip_gutter``), so it must not be eaten before that rule runs.
_GUTTER_BAR_RE = re.compile(r"^\s*┃")

_TOOL_VERBS = ("Wrote", "Created", "Edit", "Read", "Updated", "MultiEdit", "NotebookEdit", "Write")
# File-mutating subset (Read is intentionally excluded)
_MUTATING_VERBS = ("Wrote", "Created", "Edit", "Updated", "MultiEdit", "NotebookEdit", "Write")

_HEADER_RE = re.compile(
    r"^#\s+(" + "|".join(_TOOL_VERBS) + r")\s+(.+?)\s*$"
)
#: The ARROW render of the same headers — ``← Edit <file>``, ``← Write <file>``, ``→ Read
#: <file>``. Pinned to ``← Edit`` alone until validation nro 6 (run 2026-07-26_0001), where
#: opencode wrote the protocol's worm game as ``← Write itsy_worm.py``: no rule matched, so the
#: 65-line body was not recorded as a code change at all (it was correctly kept out of chat, and
#: then went nowhere). The arrow is an icon; the VERB is the identity — and ``Read`` still drops
#: out below, because ``_MUTATING_VERBS`` is what selects a code change.
_ARROW_HEADER_RE = re.compile(
    r"^[←→]\s+(" + "|".join(_TOOL_VERBS) + r")\s+(.+?)\s*$"
)
_BASH_HEADER_RE = re.compile(r"^\$\s+(.+)$")

_VERB_TO_TOOL = {
    "Wrote": "Write",
    "Created": "Create",
    "Updated": "Update",
}


_CODE_LINE_RE = re.compile(r"^\d+(?:\s|$)")


#: A code/diff row opens with its LINE NUMBER; everything after it — including the code's own
#: indentation — is the file's content.
_NUM_PREFIX_RE = re.compile(r"^(\d+)(\s.*)$")


def _strip_sidebar(text: str) -> str:
    """Drop the right-hand STATUS SIDEBAR opencode paints on the same row (`Context` /
    `12,805 tokens` / `LSPs are disabled`) — one implementation for the lane, the chat parser's.
    Without it the sidebar merged into a header's file path and into diff rows.

    On a NUMBERED row the rule is applied to the text AFTER the line number, never to the whole
    row: the sidebar rule cuts at the first ≥8-space interior gap, and a code line's own
    indentation IS such a gap when measured from the line number — which silently truncated every
    indented line of a captured file to just its number (caught comparing this run's stored
    `quick_worm.py` body against the file the pane really wrote: rows 15-18 were empty)."""
    lead = text[:len(text) - len(text.lstrip())]
    m = _NUM_PREFIX_RE.match(text.lstrip())
    if m:
        return (lead + m.group(1) + opencode_screen._strip_right_sidebar(m.group(2))).rstrip()
    return opencode_screen._strip_right_sidebar(text).rstrip()


def _strip_gutter(line: str):
    # The bar is stripped WITHOUT its trailing spacing: that spacing is the column information the
    # sidebar rule needs (see ``opencode_tool_call_history._strip_gutter`` for the live defect).
    if "┃" not in line:
        return None
    m = _GUTTER_BAR_RE.match(line)
    if not m:
        return None
    return _strip_sidebar(line[m.end():]).strip()


def _content(line: str):
    """The line's content in EITHER of opencode's two renders of a write block.

    See ``opencode_tool_call_history._content``: the gutter is opencode's usual wrapper but not a
    guarantee — on a narrower pane it paints the whole block, header and numbered body, without
    one, and requiring the gutter lost the entire write from this store.
    """
    stripped = _strip_gutter(line)
    return stripped if stripped is not None else line.strip()


def extract_code_changes(lines: List[str]) -> list:
    """Return [{tool, file_path, diff}] for each file-mutating tool call, in order."""
    rows = [str(l).rstrip() for l in (lines or [])]
    out: list = []
    i, n = 0, len(rows)
    while i < n:
        content = _content(rows[i])
        tool, file_path = None, None
        hm = _HEADER_RE.match(content)
        if hm:
            verb = hm.group(1)
            if verb in _MUTATING_VERBS:
                tool = _VERB_TO_TOOL.get(verb, verb)
                file_path = hm.group(2).strip()
        else:
            em = _ARROW_HEADER_RE.match(content)
            if em and em.group(1) in _MUTATING_VERBS:
                tool = _VERB_TO_TOOL.get(em.group(1), em.group(1))
                file_path = em.group(2).strip()
        if not tool:
            i += 1
            continue
        diff: list = []
        j = i + 1
        while j < n:
            guttered = _strip_gutter(rows[j])
            cont = _content(rows[j])
            if (
                _HEADER_RE.match(cont)
                or _ARROW_HEADER_RE.match(cont)
                or _BASH_HEADER_RE.match(cont)
            ):
                break  # next tool header ends the block
            if guttered is None:
                # No gutter. In the guttered render that means chrome and ends the block. In the
                # GUTTERLESS render (see _content) the body itself has no gutter, so the block can
                # only be delimited by its own shape: blank rows and numbered code rows continue
                # it, and the first line of anything else — the model's narration, a status chip —
                # ends it. That keeps prose out of `diff` without needing the gutter to say so.
                bare = cont.strip()
                if bare and not _CODE_LINE_RE.match(bare):
                    break
            diff.append(cont.rstrip())
            j += 1
        out.append({"tool": tool, "file_path": file_path, "diff": "\n".join(diff).strip()})
        i = j
    return out
