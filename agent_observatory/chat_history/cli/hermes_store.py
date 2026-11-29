"""hermes_store — hermes' store decision: position-anchored REPLACE-on-grow (codex's mechanics).

Authorization trail: this card's ingress simulator
(``scripts/simulate_ingress_both_sides.py``), which drives every runtime's real parser through
the real sweep. Hermes was the last of the card's eight CLIs still pinned to the DEFAULT
append-only module, and it failed the exactly-once check exactly the way codex did before its own
reversal: ONE streamed reply, polled while it grew, landed as a chain of growing prefix sections
instead of one turn. The card's requirement is unambiguous — "one logical assistant reply must be
stored once … must not append growing prefixes as separate assistant turns" — and it names hermes,
so this row is that requirement applied to the runtime the evidence convicted.

Hermes STREAMS, and it streams into a REDRAWN BOX: each reply lives inside
``╭─ ⚕ Hermes ─╮ … ╰─╯`` and the whole box is repainted as the text grows, with the footer
clock repainting between rows (see ``hermes_transcript``'s repaint-frame handling and the
``_capture_signature`` masking in ``runtime/loops.py``). Every sweep therefore presents the SAME
turn further along — the shape ``claude_store_grow`` was built for — and, once the box is taller
than the pane, the window SLIDES, which is the shape ``codex_store``'s tail-overlap merge was
built for. Hermes needs both, so it delegates to codex's module rather than copying either:
one append implementation, no second copy to drift (the rule ``kimi_store`` /
``claude_store_grow`` / ``codex_store`` already follow).

Delegation also inherits the shared stale-representation gate arming, which hermes wants for the
same reason codex does: its footer repaints re-present settled rows constantly, and the exact-hash
and fragment gates cannot see a re-wrapped re-presentation.

Only the DECISION lives here. File I/O, the atomic rewrite and the shared gates stay in the main
store, reached through ``CTX``; this module never opens a file.
"""
from __future__ import annotations

from . import codex_store

#: Armed by delegation — see the module docstring. Kept explicit rather than inherited by
#: accident, because ``chat_history.store`` reads this attribute off THIS module.
STALE_REPRESENTATION_GATE = True


def write_turn(CTX, chat_id, bucket, candidate, norm, digest, when, *, path=None, turn_pos=None):
    """codex's guarded replace-on-grow + scrolled-window merge, for hermes."""
    return codex_store.write_turn(CTX, chat_id, bucket, candidate, norm, digest, when,
                                  path=path, turn_pos=turn_pos)
