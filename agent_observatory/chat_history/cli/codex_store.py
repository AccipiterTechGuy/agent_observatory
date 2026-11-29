"""codex_store — codex's store decision: position-anchored REPLACE-on-grow + the
scrolled-window OVERLAP-MERGE.

Authorization trail: validation nro 4 (run 2026-07-25_0005) went red on codex's pinned
append-only store — the protocol's streamed story landed as TEN growing assistant sections
(449/2189/4335/6256/8180/9724 chars while the reply head was visible, then 9095/9099/9821/
9900 as the pane's window slid, 20:29:22→20:31:21, live pane c93fb1a82d63), and a stale
1027-char re-parse of the story's tail re-appended as a NEW section 2.5 minutes after the
turn completed (the append-lane scroll-back class). Codex STREAMS: each sweep's screen
parse presents the SAME in-progress turn further along — exactly the shape claude's
full-reparse produces, so the frozen append behaviour was the bug. This row is that card's
reversal FOR CODEX ONLY — one leaf module, one ``STORES`` row; every other not-yet-validated
CLI keeps the DEFAULT append-only module.

Two codex-only realities shaped the module (both live-proven on pane c1f31ccb8d95, whose
chat file held TWENTY-TWO sections for one story):

1. Codex's visible window is SMALL next to a long turn (the pane lives at 122x43 the moment
   a board subscriber attaches — every production pane), so mid-stream the ``●`` marker
   scrolls off and ``codex_transcript._scrolled_tail`` hands the store a SLIDING slice:
   each sweep's candidate overlaps the stored body's TAIL rather than extending its head.
   Claude's growth guard is head-anchored, so those candidates fell to the append fork and
   stacked. The OVERLAP-MERGE below chains them: a same-position candidate whose head
   repeats >= ``_MERGE_MIN_OVERLAP`` verbatim chars of the stored body's tail IS the same
   turn further along. Normally that chain remains exact through the stored tail and the
   section becomes its byte-exact UNION with the candidate's novel suffix.

2. The shared gates already compose with the merge: a candidate CONTAINED in the union
   (a backward scroll, a re-presented slice) dies at Tier A; one substantially overlapping
   it (a fast-stream window the merge has not reached) dies at Tier B; the merge only ever
   sees the forward-chain the tiers let through. After the turn completes, every later
   slice of the stored story is contained in it — the scroll-back storm skips wholesale.

Everything else — the growth-while-head-visible replace, the never-shrink torn-window
guard, the append fallback for a genuinely new turn (the 3b discipline: foreign text at a
collided position APPENDS, never merges, never force-replaces) — IS claude's, reached by
DELEGATION, not copy (the one-append-implementation rule: two copies drift).

The shared stale-representation gate is ARMED (the 3b class, live-proven on the same pane):
with append-only semantics behind it, every re-parsed story fragment landed beside the
original. The gate's growth-shaped exemption keeps the streaming turn growing to one
section while every re-presentation of any stored turn dies at the tier.

HONEST LIMIT (documented for the shared feed card): a mid-stream RESIZE re-wraps the turn,
so the post-resize window shares no positively convicted chain with the pre-resize body —
the merge cannot see it (the gates still kill its re-presentations of completed turns). The structural
answer is the kimi-class scrollback-ring feed in ``runtime/loops.py`` — shared code, parked
per the run-0003 SU ruling; this module closes everything the same-width slide leaks.
"""
from __future__ import annotations

import hashlib

from . import claude_store_grow, kimi_store

#: Arms the shared stale-representation gate in ``chat_history.store.append_assistant_message``
#: (the per-module arming the gate was built for — kimi_store/claude_store_grow precedent).
STALE_REPRESENTATION_GATE = True

#: The initial verbatim tail-overlap that convicts a same-position candidate as the same turn
#: further along. 200 exact chars is far past any accidental collision and far under a sweep's
#: scroll advance (live: ~1-2k chars between sweeps), so the chain holds across every slide.
_MERGE_MIN_OVERLAP = 200
_MERGE_TEAR_RESYNC = 32


def _tail_overlap(stored: str, cand: str) -> int:
    """The length of the verbatim chain where the candidate's HEAD repeats the stored body's
    TAIL — the scrolled-window relation — else 0. The chain must START at the candidate's
    first character and REACH the stored body's last (a mid-text repeat is not the slide).
    """
    if len(stored) < _MERGE_MIN_OVERLAP or len(cand) < _MERGE_MIN_OVERLAP:
        return 0
    anchor = cand[:_MERGE_MIN_OVERLAP]
    i = stored.rfind(anchor)
    if i < 0:
        return 0
    k = _MERGE_MIN_OVERLAP
    while i + k < len(stored) and k < len(cand) and stored[i + k] == cand[k]:
        k += 1
    return k if i + k == len(stored) else 0


def _exact_forward_overlap(stored: str, cand: str):
    """Adapt the established exact overlap length to the writer's range contract."""
    k = _tail_overlap(stored, cand)
    return (len(stored) - k, k) if k else None


def _forward_overlap(stored: str, cand: str):
    """OpenCode's ``(stored_start, candidate_consumed)`` forward slide, else ``None``.

    The ordinary case delegates to Codex's byte-exact predicate. A live OpenCode repaint also
    produced the same chain with ONE glyph missing at the boundary between captures: 6,944 exact
    bytes, a dropped ``*``, then 38 exact bytes through the stored tail before the candidate
    continued to the settled ending. Accept that one-tear form only when an insertion/deletion
    resynchronizes for at least 32 exact bytes and the chain reaches the stored end. OpenCode is
    the only caller that supplies this relaxed predicate; Codex and Qwen retain the exact default.
    """
    exact = _exact_forward_overlap(stored, cand)
    if exact:
        return exact
    if len(stored) < _MERGE_MIN_OVERLAP or len(cand) < _MERGE_MIN_OVERLAP:
        return None
    anchor = cand[:_MERGE_MIN_OVERLAP]
    start = stored.rfind(anchor)
    if start < 0:
        return None
    si, ci = start + _MERGE_MIN_OVERLAP, _MERGE_MIN_OVERLAP
    repaired = False
    while si < len(stored) and ci < len(cand):
        if stored[si] == cand[ci]:
            si += 1
            ci += 1
            continue
        if repaired:
            return None
        # One glyph exists only in the stored capture (candidate dropped it), or only in the
        # settled candidate (the earlier capture dropped it). The long exact lookahead is the
        # conviction; without it this is merely a mismatch and remains gated.
        if stored[si + 1:si + 1 + _MERGE_TEAR_RESYNC] \
                == cand[ci:ci + _MERGE_TEAR_RESYNC] \
                and len(cand[ci:ci + _MERGE_TEAR_RESYNC]) == _MERGE_TEAR_RESYNC:
            si += 1
            repaired = True
            continue
        if stored[si:si + _MERGE_TEAR_RESYNC] \
                == cand[ci + 1:ci + 1 + _MERGE_TEAR_RESYNC] \
                and len(stored[si:si + _MERGE_TEAR_RESYNC]) == _MERGE_TEAR_RESYNC:
            ci += 1
            repaired = True
            continue
        return None
    return (start, ci) if si == len(stored) else None


def _opencode_stale_representation_exempt(CTX, chat_id, bucket, norm, turn_pos) -> bool:
    """OpenCode-only proof that this candidate is the slide its writer will merge.

    The shared stale-representation Tier B gate runs before the store fork.  A long final screen
    window can be *mostly* the already-stored tail and still carry a novel ending, so Tier B sees
    the overlap and rejects it before the merge below can reconstruct the complete turn.  The
    exemption is deliberately identical to the merge's conviction: same turn position, at least
    200 initial verbatim characters joining the candidate head to the stored tail, at most the
    one-glyph/32-char-resync tear above, and a non-empty novel suffix. A backward/stationary
    repaint therefore remains gated. This helper deliberately does not use the capability name
    the main store discovers: only ``opencode_store`` exports that name, keeping Codex unchanged.
    """
    if turn_pos is None or turn_pos < 0 or bucket.get("last_pos") != turn_pos:
        return False
    stored = CTX.last_assistant_body(chat_id)
    if not stored:
        return False
    overlap = _forward_overlap(stored, norm)
    return bool(overlap and overlap[1] < len(norm))


def write_turn(CTX, chat_id, bucket, candidate, norm, digest, when, *, path=None, turn_pos=None,
               _overlap_fn=None):
    """Codex's exact scrolled-window merge; OpenCode may supply its proven repaint predicate."""
    overlap_fn = _overlap_fn or _exact_forward_overlap
    if turn_pos is not None and turn_pos >= 0 and bucket.get("last_pos") == turn_pos:
        stored = CTX.last_assistant_body(chat_id)
        if stored:
            overlap = overlap_fn(stored, norm)
            if overlap and overlap[1] < len(norm):
                # The window slid: the candidate chains onto the stored tail with a novel
                # tail of its own — the same turn further along. Exact default chains produce
                # the established union; OpenCode's explicit predicate makes its settled screen
                # authoritative over the one-glyph repaint tear it proved live.
                stored_start, _candidate_consumed = overlap
                merged = stored[:stored_start] + norm
                m_norm = merged.strip()
                m_digest = hashlib.sha1(m_norm.encode("utf-8", "replace")).hexdigest()
                bucket["hashes"].add(digest)   # a repaint of the un-merged window hash-skips
                return kimi_store.write_turn(CTX, chat_id, bucket, merged, m_norm, m_digest,
                                             when, path=path, turn_pos=turn_pos)
    return claude_store_grow.write_turn(CTX, chat_id, bucket, candidate, norm, digest, when,
                                        path=path, turn_pos=turn_pos)
