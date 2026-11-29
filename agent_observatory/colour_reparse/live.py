"""colour_reparse.live — render a LIVE pane's raw ring and re-parse its Conversation by COLOUR.

The single request-scoped path the live Conversation view runs for a colour-validated pane. It is
the pipeline the sibling card's ``scripts/classify_pane_colour.py`` runs from a terminal, wired for
the panel: raw ring → ``holo_terminal.capture_attrs`` (pyte render, attributes preserved) →
``colour_transcript.classify`` → the CLI's own ``parse(..., colours=)`` → the shared
``❯ user`` / ``● assistant`` marker stream the view already renders.

The contract, inherited verbatim from the colour modules:

  * **Never on the sweep.** Rendering a full ring through pyte is far heavier than the stripped
    capture the archive sweep takes every ~8s across every pane. This runs only on a view request,
    one render per screen state, gated by the endpoint's pane-signature cache — never on a timer and
    never in ``runtime/``.
  * **Fall back, never guess.** ``None`` is returned — and the caller drops to today's stored/shape
    path byte-for-byte — for a kind that is not colour-validated, a pane with no live ring (ptyd
    down, pyte missing, or a closed/archived pane), or a capture that carries no colour at all
    (``NO_COLOR``, a pipe, a dumb terminal). Colour REPLACES the shape result only when it is present;
    it never partially merges.
  * **Two CLIs only.** claude and opencode are the ones the sibling card validated on real captures.
    Every other kind returns ``None`` here and keeps its shape path until it is validated in turn.
"""
from __future__ import annotations

from typing import List, Optional

#: The CLIs whose colour classification the sibling card validated on real captures. Everything else
#: keeps the stored/shape path — a "per-CLI" capability is only done for the CLIs actually proven.
COLOUR_KINDS = ("claude", "opencode")


def _parser_for(kind: str):
    """The pane's own screen parser — the one that already takes ``colours=`` (sibling card)."""
    if kind == "opencode":
        from observatory import opencode_screen
        return opencode_screen.parse
    from observatory import claude_transcript
    return claude_transcript.parse


def reparse_conversation(addr: str, kind: str, *, include_tools: bool = False,
                         pane=None) -> Optional[List[str]]:
    """Marker-line Conversation for a LIVE claude/opencode pane, derived from the raw ring by COLOUR.

    Returns the ``❯ user`` / ``● assistant`` marker stream (a list, possibly empty when the visible
    screen holds no classifiable turn) when colour is present — this REPLACES the stored/shape result
    wholesale. Returns ``None`` — the caller's cue to fall back to the stored/shape path byte-for-byte
    — when the kind is not colour-validated, there is no live ring, or the capture carries no colour.

    ``pane`` is a test seam: a pre-rendered ``PaneRender`` skips the ptyd fetch. In production the ring
    is fetched through ``holo_terminal.capture_attrs``, which respects ``config.PTYD_BASE`` and returns
    ``None`` on every failure (ptyd down, session gone, pyte missing) rather than raising.
    """
    kind = (kind or "").lower()
    if kind not in COLOUR_KINDS:
        return None
    if pane is None:
        from observatory import holo_terminal
        pane = holo_terminal.capture_attrs(addr)   # raw ring -> PaneRender, or None
    if pane is None:
        return None
    from observatory import colour_transcript
    colours = colour_transcript.classify(
        pane, gutter_marker=kind in colour_transcript.GUTTER_MARKED)
    if colours is None:                            # capture carried no colour -> fall back
        return None
    lines = pane.text_lines()
    parse = _parser_for(kind)
    return parse(lines, include_tools=include_tools, colours=colours)
