"""opencode_store — opencode's store decision: REPLACE-on-grow + the scrolled-window
OVERLAP-MERGE, plus the stale-representation gate.

Authorization trail: validation nro 6 (run 2026-07-26_0001), live pane ``a2ce882a708c`` on the
worktree instance. opencode was still on the DEFAULT append-only module and the protocol went
red twice, in the two shapes this row exists for:

* **GROWTH (step 3).** ``tell a long story`` landed as TWO adjacent assistant sections for ONE
  invocation — a 584-char partial at 05:39:02 and the complete 2,344-char turn at 05:39:10,
  the second literally opening with the whole of the first. opencode STREAMS its reply into the
  indented prose zone, so each sweep's screen parse presents the SAME turn further along —
  exactly the shape claude (nro 1), codex (nro 4) and qwen (nro 5) each flipped this decision
  for. Position-anchored replace-on-grow collapses the pair back to one section.
* **SCROLL-BACK / RE-PARSE (step 3b + step 4).** With the story in scroll-back, the pane RESIZE
  to 122x43 (the geometry every board subscriber forces) re-wrapped the visible rows and the
  sweep re-presented a 1,292-char MIDDLE slice of the completed story as a new section at
  05:42:18 — after the short 3b turn — and a second 590-char slice at 05:44:09, after the
  worm-game prompt. Append-only had no answer for either: both are re-wrapped fragments the
  exact-hash and fragment gates cannot see. The shared stale-representation gate convicts them
  (Tier A's word-anchored fragment arm / Tier B's shingle overlap) while its growth-shaped
  exemption keeps the turn currently streaming with the fork.

Both behaviours are reached by DELEGATION to ``codex_store`` (which itself delegates the
guarded replace to ``claude_store_grow`` and the append fallback to ``claude_store``) — the
one-implementation rule: no copy of the replace, the merge or the append lives here. opencode
needs codex's verbatim tail OVERLAP-MERGE for the same reason codex does: at 122x43 a long
reply's head scrolls out of the visible screen mid-stream, so the later sweeps' candidates
overlap the stored body's TAIL instead of extending its head.

HONEST LIMIT (documented, not fixed here — it is shared-feed code): opencode's sweep reads the
VISIBLE SCREEN only, while the kinds listed in ``docs/architecture/CAPTURE_PATH_AND_TEARING.md``
(the document that owns the capture path) get the STRIP render of the WHOLE ring. There is no
"ring window vs full ring" split between them — that reading is retired: the magnitude passed is
inert, ``capture`` reads it only as ``is not None``, so every one of those kinds gets the whole
ring. antigravity's SECOND capture is the visible screen, not the fuller one. ptyd cannot grid
opencode's TUI — its ring is a single unbroken blob
of cursor-addressed bytes with no row structure (verified live this run: a 176 KB scrollback
capture contains ZERO newlines) — so the ring window is not an option for this CLI, and a block
that scrolls off entirely between two 8 s sweeps is not recoverable by any store decision. That
is the shared ring-feed residual the per-CLI cards keep parking, in its opencode form.
"""
from __future__ import annotations

from . import codex_store

#: Arms the shared stale-representation gate in ``chat_history.store.append_assistant_message``
#: for opencode (the re-wrapped re-append above). Same one-line arming as kimi/antigravity/
#: claude/codex/qwen.
STALE_REPRESENTATION_GATE = True

# The shared gate runs before this module delegates to codex's overlap merge. Only THIS module
# exports the optional pre-gate capability, so Codex/Qwen retain their prior Tier-B behavior.
# The proof remains one implementation in codex_store; no overlap algorithm is copied here.
stale_representation_exempt = codex_store._opencode_stale_representation_exempt

#: KNOWN RESIDUAL of that arming, reported not fixed (the gates are SHARED code and this is a
#: per-CLI card): both containment rules convict on "the candidate's text appears inside a
#: stored turn", and Tier A's arm starts at 3 alnum chars — so a one-word reply is lost whenever
#: an earlier turn happens to quote it. Live, opencode answered the 3b prompt with ``Yes.`` while
#: the 6,237-char story above it contained ``"Yes."`` as dialogue at offset 3,133, and the
#: genuine new turn was dropped (``skipped: fragment`` — the fragment ring convicts it first, so
#: the loss predates this module's arming and every armed source shares it). Pinned as a strict
#: xfail in ``tests/test_chat_store_per_cli.py``; the fix belongs to a shared-gate card.


def write_turn(CTX, chat_id, bucket, candidate, norm, digest, when, *, path=None, turn_pos=None):
    """Replace/grow plus OpenCode's repaint-tolerant overlap merge, by delegation."""
    return codex_store.write_turn(CTX, chat_id, bucket, candidate, norm, digest, when,
                                  path=path, turn_pos=turn_pos,
                                  _overlap_fn=codex_store._forward_overlap)
