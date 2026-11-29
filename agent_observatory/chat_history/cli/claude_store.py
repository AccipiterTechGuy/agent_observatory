"""claude_store — the DEFAULT per-CLI store module: append-only.

This is the store decision every CLI had before the per-CLI split, and it must stay
byte-for-byte that behaviour — the whole existing chat-history suite pins it. It serves
every source with no module of its own (codex/grok/qwen/hermes/opencode/None/… route here
via ``STORES.get(source, DEFAULT)``): CLIs whose parsers emit INCREMENTAL turns, where a
candidate that extends a stored reply is a NEW capture to append beside the partial — the
read-time ``conversation_markers`` fold collapses the adjacent prefix pair for display, and
the file keeping both is deliberate (see scripts/repro_growing_prefix.py for why a
store-wide replace is not safe for CLIs that don't full-reparse). Claude ITSELF left this
row for ``claude_store_grow`` when validation nro 1 (run 2026-07-24_0003) proved its stream
needs replace-on-grow; each remaining CLI flips only with its own card's evidence.

The module owns ONLY the decision. All file I/O and dedup bookkeeping goes through ``CTX``,
the shared-mechanism handle lent by the main store — there is exactly ONE append
implementation, here, and kimi_store's append fallback calls it too.
"""
from __future__ import annotations


def write_turn(CTX, chat_id, bucket, candidate, norm, digest, when, *, path=None, turn_pos=None):
    """Append the candidate as a new ``## <ts> - assistant`` section and record it in the
    dedup bucket. Called by the main store AFTER its shared gates have already dropped empty
    text, exact-hash duplicates, and fragments of stored replies.

    ``turn_pos`` (how many user turns precede this block, when the sweep walk knows it) is
    generic position bookkeeping — recorded so a position-anchoring module (kimi_store) has an
    up-to-date anchor; this module itself never reads it.
    """
    CTX.append_section(chat_id, f"{CTX.now_label(when)} - assistant", candidate)
    bucket["hashes"].add(digest)
    bucket["recent"].append(norm[:4000])
    if len(bucket["recent"]) > CTX.RECENT_CAP:       # the fragment check stays a bounded ring
        del bucket["recent"][:-CTX.RECENT_CAP]
    if turn_pos is not None:
        bucket["last_pos"] = turn_pos
    return {"ok": True, "chat_id": chat_id, "path": path, "appended": True, "mode": "append"}
