"""OutputWatcher — the engine's read seams.

TWO sources, with a deliberate split of duties (2026-07-18):

  * ``read_screen`` — the AUTHORITATIVE TRIGGER source: the pane's CURRENT VISIBLE SCREEN, rendered
    by ptyd's pyte emulator (``holo_terminal.capture`` with no scrollback ⇒ ``render=screen``). It is
    a real terminal grid, so every row is a row: a limit/error banner keeps its line boundaries and a
    line-scoped rule can match its structure.
  * ``read_tail`` — the recorder's rolling transcript (``recorder.store.tail_lines``), kept for the
    SAFETY scan's wider window and as a fallback when the live screen is momentarily unavailable.
    The engine NEVER opens ``pane_logs/open/<sid>.log`` itself.

Why the split. The recorder is fed by ``render=strip``, which deletes cursor-move sequences without
substituting a newline; an alt-screen TUI repaints with ``ESC[<row>;<col>H`` + text and no newlines,
so an entire screen arrives as ONE oversized line (``\\r`` progress repaints concatenated likewise).
Detection off that transcript is unreliable in exactly the moment it matters — the Claude
session-limit banner on pane 0ba06a0ce106 was inside such a collapsed line. ``recorder.store`` now
preserves line boundaries as well (CR overwrite + oversized-repaint splitting), but the live screen
is the authority: it is what the operator actually sees.

The growth signal (size/mtime) still comes from the recorder's public stat seam — it is a cheap
"did anything happen" gate, and it does not need to be well-formed to serve that purpose.
"""
from __future__ import annotations

import logging
from typing import Optional

log = logging.getLogger(__name__)

# How many recent lines to evaluate / scan (covers the safety window of >= 80 lines).
DEFAULT_TAIL_LINES = 200
# The live screen is a terminal grid; this bounds a pathological render, not normal use.
DEFAULT_SCREEN_LINES = 200


def read_screen(sid: str, n: int = DEFAULT_SCREEN_LINES) -> str:
    """The pane's CURRENT VISIBLE SCREEN as text (``""`` on any failure).

    This is what the trigger matcher sees. ``capture`` with ``scrollback=None`` asks ptyd for
    ``render=screen``, i.e. the pyte-emulated grid — NOT the ANSI-stripped byte history.

    The bound ``n`` counts rows that HOLD TEXT (:func:`safety.last_text_rows`): a tall pane's empty
    rows above its input box must not cut its last output — a usage-limit banner — off the read.
    """
    try:
        from observatory import holo_terminal  # lazy: the pure core must not import observatory
        from .safety import last_text_rows
        return last_text_rows(holo_terminal.capture(sid) or "", n)
    except Exception as exc:  # noqa: BLE001 — a read must never break a tick
        log.debug("loop_engine: screen read failed for %s (%s)", sid, exc)
        return ""


def read_tail(sid: str, n: int = DEFAULT_TAIL_LINES) -> str:
    """The recorder's clean rendered tail for a sid as one string (``""`` on any failure)."""
    try:
        from recorder import store  # lazy
        return "\n".join(store.tail_lines(sid, n))
    except Exception as exc:  # noqa: BLE001 — a read must never break a tick
        log.debug("loop_engine: tail read failed for %s (%s)", sid, exc)
        return ""


def read_evidence(sid: str, n: int = DEFAULT_TAIL_LINES) -> str:
    """The text the engine evaluates: the live screen when available, else the recorder tail.

    Falling back rather than failing closed keeps the engine working on a pane whose ptyd session has
    momentarily gone away — the recorder tail is now line-boundary-preserving too, so the fallback is
    degraded but no longer malformed.
    """
    screen = read_screen(sid)
    if screen.strip():
        return screen
    return read_tail(sid, n)


def stat(sid: str) -> dict:
    """``{"size", "mtime", "exists"}`` for the sid's log (zeroed/absent on failure)."""
    try:
        from recorder import store  # lazy
        return store.tail_info(sid)
    except Exception as exc:  # noqa: BLE001
        log.debug("loop_engine: stat failed for %s (%s)", sid, exc)
        return {"size": 0, "mtime": 0.0, "exists": False}
