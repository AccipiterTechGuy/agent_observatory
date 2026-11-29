"""pty_chunk.py — the ONE "flatten to one line + split for a PTY write" helper.

Typing a prompt into an interactive agent pane has two hard constraints, both learned
from incidents and both encoded here:

* **One line.** A multi-line write never submits on an Ink TUI (claude/codex/opencode) —
  the embedded newline is consumed by the editor, not by the prompt. Every payload is
  therefore collapsed to a single line before it is typed.
* **Bounded pieces.** A single oversized PTY write trips Ink's "Pasted Content" grouping,
  which changes how (and whether) the input submits. Chunking keeps each write under the
  caller's budget.

This module is the neutral home for that recipe, beside :mod:`observatory.log_readers`
(the same treatment B1 gave the crew/train log readers): ``crew.inject.chunk`` and
``conveyor_engine.panes._chunk`` were byte-identical copies that could drift apart while
both claimed to implement the same protocol.

**Budgets stay with the caller, not here.** :func:`chunk_line` has NO default budget — the
crew and the train each pin their own value (``crew.inject.chunk`` 400,
``conveyor_engine.panes._CHUNK_BUDGET`` 400) and those numbers are per-caller tuning, not a
shared constant to be unified away. Making the parameter required means a future caller must
state its budget rather than silently inherit someone else's.

Pure (string in, list of strings out): no I/O, no imports — safe inside the startup
self-check's scanned set.
"""
from __future__ import annotations


def chunk_line(text, budget: int) -> list:
    """Flatten ``text`` to ONE line and split it into ``<=budget``-char pieces.

    Returns ``[]`` for empty/whitespace-only input (callers treat that as "nothing to
    type"). ``budget`` is required — see the module docstring.
    """
    flat = " ".join(str(text).split())  # collapse any newline -> single line
    if not flat:
        return []
    return [flat[i:i + budget] for i in range(0, len(flat), budget)]
