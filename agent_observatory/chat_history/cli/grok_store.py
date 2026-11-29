"""grok_store — grok's store decision: REPLACE-on-grow + the scrolled-window OVERLAP-MERGE,
plus the stale-representation gate.

Authorization trail: the card's §4d.1, on the operator's live evidence from 2026-07-24
(``pane_logs/chat_history/chat_20260724_205412_429d4c13.md``): ONE streaming grok reply stored
as FOUR partial sections — 20:54:12 / 20:54:20 / 20:54:29 / 20:54:37, each a longer fragment of
the same "MCP integrations · Connected MCP servers right now: …" answer. Grok sat on the
append-only DEFAULT module, so every sweep that saw the reply further along appended a new copy;
the operator's symptom ("we don't see the FULL conversation on grok — turns look missing") was
those repeated partials with no single complete turn among them. That is the same streaming
class claude (nro 1), codex (nro 4), qwen (nro 5) and opencode (nro 6) each flipped this
decision for.

Grok reaches BOTH shapes by DELEGATION to ``codex_store`` (which delegates the guarded replace
to ``claude_store_grow`` and the append fallback to ``claude_store``) — the one-implementation
rule: no copy of the replace, the merge or the append lives here. Grok needs codex's verbatim
tail OVERLAP-MERGE for the same structural reason codex does: its sweep is fed the VISIBLE
SCREEN only (``runtime/loops.py``), so once a reply outgrows the viewport each later capture is
a window that has SLID — the candidate overlaps the stored body's tail instead of extending its
head, and a head-anchored growth guard alone would drop it to the append fork.

The stale-representation gate is ARMED (same one-line arming as kimi/antigravity/claude/codex/
qwen/opencode). Its job here is the step-3b scroll-back class: with a long turn in scroll-back, a
later sweep re-presents a slice of it beside the original. The gate's growth-shaped exemption
keeps the turn currently streaming with the fork, and the 3b discipline is preserved end to end —
a same-position candidate that is NOT text-compatible with the stored body APPENDS as a new turn
rather than force-replacing a genuine newer one.

HONEST LIMIT (documented, not fixed here — it is shared-feed code): grok is on the screen-only
feed. Its scrollback ring is not an option either — verified live this run, a 343 KB scrollback
capture of pane 45119faee24c contains ZERO newlines, exactly opencode's blob shape — so a block
that scrolls off entirely between two sweeps is not recoverable by any store decision. That is
the shared ring-feed residual the per-CLI cards keep parking, in its grok form.
"""
from __future__ import annotations

from . import codex_store, kimi_store

#: Arms the shared stale-representation gate in ``chat_history.store.append_assistant_message``.
STALE_REPRESENTATION_GATE = True


def write_turn(CTX, chat_id, bucket, candidate, norm, digest, when, *, path=None, turn_pos=None):
    """Replace-on-grow + the scrolled-window overlap-merge, by delegation (no copy lives here),
    plus grok's own SUPERSET case.

    The superset case is what a repaint-heavy TUI adds on top of the streaming shapes: a sweep
    can land on a frame where grok has painted only the END of the reply (its footer already
    there, so the turn reads as complete), and the NEXT sweep — the frame settled — carries the
    whole thing. The stored body is then the candidate's TAIL, not its head, so neither the
    head-anchored growth guard nor the tail-overlap merge recognises them as one turn and the
    complete reply lands BESIDE the fragment. Live 2026-07-26: an 885-char tail of the story
    stored at 12:06:06 and its complete 15,934-char body at 12:06:16 (pane 715ffbd5f4de).

    Containment settles it with no judgement call: if everything already stored appears verbatim
    inside the candidate, the candidate is that same turn with more of it — replacing loses
    nothing that was there. Anything else falls through to the delegation below unchanged.
    """
    if turn_pos is not None and turn_pos >= 0 and bucket.get("last_pos") == turn_pos:
        stored = CTX.last_assistant_body(chat_id)
        if stored and stored != norm and stored in norm:
            return kimi_store.write_turn(CTX, chat_id, bucket, candidate, norm, digest, when,
                                         path=path, turn_pos=turn_pos)
    return codex_store.write_turn(CTX, chat_id, bucket, candidate, norm, digest, when,
                                  path=path, turn_pos=turn_pos)
