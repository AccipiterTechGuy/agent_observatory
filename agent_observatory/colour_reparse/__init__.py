"""colour_reparse — the LIVE Conversation view, re-derived by COLOUR from the raw ring.

The T6 stream-validation series taught a per-CLI parser to read a terminal's own attributes
(``observatory.colour_transcript``) instead of reconstructing, from ANSI-stripped text, distinctions
the terminal already drew explicitly. The sibling card proved that capability on real claude and
opencode captures. THIS package is the seam that makes the panel the operator actually looks at USE
it: given a LIVE pane, it renders the raw ring, classifies it by colour, and runs the pane's own
parser with the colours supplied — so the Conversation view is a fresh, correctly-classified read of
the current screen rather than the shape-parsed, phantom-ridden turns the archive sweep stored.

Why a sibling and not a function in ``observatory/`` or straight in ``api/``:

  * The never-on-the-sweep contract (``tests/test_colour_render.py`` and
    ``tests/test_colour_transcript.py``) forbids the string ``colour_transcript`` from appearing
    anywhere under ``api/`` or ``runtime/`` — its purpose is to stop anyone wiring the expensive
    full-ring render into the ~8s archive sweep. The live Conversation endpoint
    (``api/pane_live.py``) reaches the colour module ONLY through this sibling. So the sweep still
    cannot reach the render by accident, and the endpoint's request-scoped view can.
  * This is READ-ONLY. It renders bytes ptyd already holds and returns marker lines; it writes
    nothing. It lives outside ``observatory/`` only to keep the forbidden string out of the
    ``api/`` scan, not because it mutates anything.

Public surface (see :mod:`colour_reparse.live`)::

    reparse_conversation(addr, kind, *, include_tools=False, pane=None)  # marker lines, or None
    COLOUR_KINDS                                                          # the validated CLIs
"""
from __future__ import annotations

from .live import COLOUR_KINDS, reparse_conversation

__all__ = ["COLOUR_KINDS", "reparse_conversation"]
