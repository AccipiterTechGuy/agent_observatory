"""kimi_store — Kimi Code CLI's store decision: replace-on-grow for a full-reparse source.

Kimi's parser FULL-REPARSES the screen every sweep, so the last assistant block of each sweep
is the SAME turn still growing — appended naively it stacks a longer copy beside the partial on
every sweep (the "17× duplicated turn" bug; scripts/repro_growing_prefix.py). When ``turn_pos``
(the count of user turns preceding this block, computed by the sweep's ``sync_messages`` walk)
matches the position recorded for the file's last assistant section, the candidate IS that turn
further along: the section is REPLACED in place — same header, new body — via the main store's
``replace_last_section`` primitive.

The anchor is turn POSITION, never a prefix/containment test: mid-stream re-parses can rewrap
or fold EARLIER lines of the turn as completions arrive (observed live 2026-07-22 — the story
turn appended twice under a prefix rule), so no text relation is reliable. Anything else — a
new position (a genuinely new turn), no position known, or a file with no assistant section
left to rewrite — falls through to the default append path (claude_store.write_turn).

Only the DECISION lives here. File I/O, the atomic rewrite, and the exact-hash/fragment gates
stay in the main store and are reached through ``CTX``; this module never opens a file and
never imports chat_history.store (circular — the main store imports this one).
"""
from __future__ import annotations

from . import claude_store

# Arm the shared stale-representation gate (chat_history/store.py ``_stale_representation_tier``)
# for kimi — run 2026-07-25_0002 (validation nro 2) live evidence: during a tool-active turn's
# repaints the append fork re-presented EARLIER turns at the new turn position and stored them
# as new sections — the story (10,618c) re-appended with a ONE-char re-parse diff (hash gate
# blind) and the worm turn (820c) re-appended minus one stray "•" line, both beside their
# originals. Exact-hash and the fragment ring cannot see those; Tier B's shingle overlap (both
# >= 0.99 against the stored original) skips them. kimi's grow path is untouched: a growing
# candidate is text-compatible with the last stored body, so the gate's growth-shaped exemption
# passes it through to the position-anchored replace below, and the live protocol's other pins
# (hi x2, the short follow-up turn, every genuine new turn) sit below the tier floors or far
# under the 0.60 coverage bar.
STALE_REPRESENTATION_GATE = True


def write_turn(CTX, chat_id, bucket, candidate, norm, digest, when, *, path=None, turn_pos=None):
    """Replace the last assistant section when the candidate is that same turn still growing;
    append otherwise. Runs only after the main store's shared gates (exact-hash, fragment), so
    a pure repaint or a stale shorter partial never reaches this fork."""
    if turn_pos is not None and turn_pos >= 0 \
            and bucket.get("last_pos") == turn_pos \
            and CTX.replace_last_section(chat_id, candidate, norm, force=True):
        # Same turn further along — rewritten in place (one section per turn). Point the dedup
        # ring at the new body so future partials still fragment-skip, and KEEP the old digest
        # in the hash set: `recent` holds norm[:4000] TRUNCATED while hashes are of the full
        # text (sha1(recent[-1]) is not the stored digest for a >4000-char turn), so it cannot
        # be recomputed — and keeping it is the defence against a late/out-of-order sweep
        # re-presenting the OLD shorter version: it hash-skips at the gate instead of ever
        # reaching this fork. The hash set is size-capped, so stale digests are bounded.
        bucket["hashes"].add(digest)
        if bucket["recent"]:
            bucket["recent"][-1] = norm[:4000]
        else:
            bucket["recent"].append(norm[:4000])
        return {"ok": True, "chat_id": chat_id, "path": path, "appended": True,
                "replaced": True, "mode": "replace"}
    # Genuinely new turn (new position / no anchor / nothing on disk to replace): the DEFAULT
    # append path — one shared implementation, no second copy to drift.
    return claude_store.write_turn(CTX, chat_id, bucket, candidate, norm, digest, when,
                                   path=path, turn_pos=turn_pos)
