"""qwen_store — qwen's store decision: REPLACE-on-grow + the scrolled-window OVERLAP-MERGE,
plus the stale-representation gate.

Authorization trail: validation nro 5 (run 2026-07-25_0006). Two live findings, two rows of
this module's job.

**The GROWTH lane (AU rework #3).** qwen's parser used to hand over a turn only once the idle
footer proved it complete — and for a long reply that is far too late: by then the streamed
repaints have pushed 2 MB through ptyd's per-session ring and rolled past the reply's own ``◆``
marker, so the sweep has nothing left to attribute the prose to and the turn is NEVER STORED
(live: three consecutive fresh panes, ~20 k-char stories, strips holding 22-32 k repaint rows
and zero role markers). The parser now offers the turn WHILE IT GROWS, and the decision here is
the one claude (validation nro 1) and codex (nro 4) each flipped to for exactly this shape:
position-anchored replace-on-grow, plus codex's verbatim tail OVERLAP-MERGE for the sweeps
whose window has slid past the body's head. Both are reached by DELEGATION to
``codex_store`` — the one-implementation rule; this module adds no copy of either.

**The GATE.** qwen's durable feed is the ANSI-stripped PTY ring, re-rendered at the pane's
CURRENT width, so any re-wrap of already-stored rows re-enters the sweep as text the
exact-hash and fragment gates cannot see (same characters, different newlines):

  * a pane RESIZE (every pane a board subscriber attaches to goes to 122x43 within a minute)
    re-renders the whole ring — live: the 5,624-char story of 00:15:07 came back at 00:17:48,
    AFTER the short 3b turn, as a second section with identical char count and different line
    breaks (the card's step-3b failure shape for an append-only lane);
  * a decapitated colour code can flip the shared de-wrap off for one sweep — fixed in
    ``observatory.qwen_transcript``, but the class is width-driven and this gate is what
    makes the store's answer independent of how any single sweep wrapped.

The shared gate (``chat_history.store._stale_representation_tier``) convicts exactly that:
Tier A's equality arm compares the candidate to EVERY stored assistant body under whitespace
folding, and its growth-shaped exemption runs first, so the turn currently growing is still
the fork's business. Arming is per source, by this flag — kimi (run 2026-07-25_0002),
antigravity (nro 3), claude (nro 1) and codex (nro 4) each armed it the same way.

Only the DECISION lives here; all file I/O and the shared gates stay in the main store.
"""
from __future__ import annotations

from . import codex_store, kimi_store

#: Arms the shared stale-representation gate in ``chat_history.store.append_assistant_message``
#: for qwen (the re-wrapped re-append above). Same one-line arming as kimi/antigravity/codex.
STALE_REPRESENTATION_GATE = True


def _ws(text: str) -> str:
    return " ".join(text.split())


def write_turn(CTX, chat_id, bucket, candidate, norm, digest, when, *, path=None, turn_pos=None):
    """Replace-on-grow + the scrolled-window overlap-merge, by delegation (no copy lives here).

    One qwen-only guard runs first: a candidate that EXTENDS the file's last assistant body is
    that turn still growing, whatever position the sweep computed for it. The shared walk infers
    the position from the file's queue of unanswered user turns, and with streaming turns a
    re-parse that drifts by a few characters can take the anchor slot — which sent a growth pair
    to the append fork and left TWO adjacent assistant sections for one invocation (live pane
    ebcbaa5db9d6, 04:19:45 + 04:19:55, where the second body literally opens with the first).
    Text is the stronger evidence here: a genuinely new turn does not begin with the whole of the
    previous reply. Whitespace-folded so a re-wrap still counts as growth."""
    if turn_pos is None or turn_pos < 0 or bucket.get("last_pos") != turn_pos:
        stored = CTX.last_assistant_body(chat_id)
        if stored and norm != stored:
            folded, stored_folded = _ws(norm), _ws(stored)
            if len(stored_folded) >= 40 and folded.startswith(stored_folded):
                return kimi_store.write_turn(CTX, chat_id, bucket, candidate, norm, digest, when,
                                             path=path, turn_pos=bucket.get("last_pos"))
    return codex_store.write_turn(CTX, chat_id, bucket, candidate, norm, digest, when,
                                  path=path, turn_pos=turn_pos)
