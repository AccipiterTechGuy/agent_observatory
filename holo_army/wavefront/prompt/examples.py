"""Few-shot worked examples (HA-0.6).

One worked tool call + one worked SEARCH/REPLACE edit. A single concrete example is a large win on
weak local models — it pins the grammar far better than a prose spec alone (editblock-style prompting).
These are *format* demonstrations only: trivial, self-contained, and provenance-clean (no "Claude"/
"Aider" strings, no real-repo content).

`examples_block(native)` renders the example for the route the served model takes:
  * CEILING (native tool-calls) — show the worked call as the tool's JSON arguments;
  * FLOOR  (fenced text)        — show the same call as a ``` ```tool ``` block.

Both end with the same worked `edit_file` SEARCH/REPLACE so the grammar of the reliability core is
demonstrated whichever route is live.
"""
from __future__ import annotations

# A worked read_file call, shown both ways.
_FLOOR_CALL = """\
```tool
read_file
path: src/util.py
```"""

_CEILING_CALL = (
    "call the `read_file` tool with arguments "
    '`{"path": "src/util.py"}` (your runtime renders this as a native tool call)'
)

# A worked edit_file with a real SEARCH/REPLACE pair (same shape for both routes).
_EDIT_EXAMPLE = """\
Then, to change one line you copied verbatim from that file, call `edit_file`:

  path:    src/util.py
  search:  def total(items):
  replace: def total(items, *, tax=0):

The `search` text is copied exactly from the file (same characters and indentation) and matches
exactly one place; `replace` is the new text. Keep each edit small and targeted."""


def examples_block(native: bool) -> str:
    """The few-shot example for the active route. Short on purpose (tokens here aren't free)."""
    lead = "EXAMPLE — to inspect a file before editing it, "
    if native:
        call = lead + _CEILING_CALL + "."
    else:
        call = lead + "emit exactly:\n\n" + _FLOOR_CALL
    return call + "\n\n" + _EDIT_EXAMPLE
