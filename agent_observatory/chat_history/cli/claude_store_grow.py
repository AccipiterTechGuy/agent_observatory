"""claude_store_grow — claude's store decision: position-anchored REPLACE-on-grow.

Authorization trail: validation nro 1 (run 2026-07-24_0003) went red on claude's pinned
append-only store — a streaming story landed as 9–11 duplicate sections (partials of
251/2407/4176/6104/7936/5367/10296 chars appended side by side, 16:08:37→16:09:47). Claude
STREAMS: each sweep's parse presents the SAME in-progress turn further along, exactly the
shape kimi's full-reparse produces, so the frozen append behaviour was the bug. The FIX card
(train run 2026-07-24_0005) reverses that pin FOR CLAUDE ONLY — one leaf module, one
``STORES`` row; every other not-yet-validated CLI keeps the DEFAULT append-only module.

The replace decision IS kimi's, reached by DELEGATION, not copy (the one-append-implementation
rule: two copies drift). Same ``turn_pos == bucket['last_pos']`` anchor, same
never-replace-from-stale gates running in the main store ahead of the fork, same
append-fallback for a genuinely new turn — all of it lives in ``kimi_store.write_turn``.
What lives HERE is the claude-only GUARD that a candidate must pass before the delegation
may fire — measured against the REAL stored body (``CTX.last_assistant_body``), never the
dedup ring's ``norm[:4000]`` truncation. Two tiers:

1. NEVER-SHRINK (run-2026-07-24_0003's 5367-char torn frame): claude's visible window can
   present a MIDDLE slice of a long reply — neither a prefix nor a substring of the stored
   body, so the main store's fragment gate cannot catch it, and a bare replace would SHRINK
   the stored turn to the tear. A SHORTER candidate at the same position is a stale/torn
   re-parse: skip ``stale-reparse``.

2. TEXT-COMPATIBILITY (live-proven 2026-07-24, AU rework #1 on train 2026-07-24_0005): a
   scroll-back/resize-repaint re-presents an OLDER turn's rows — RE-WRAPPED, so the
   exact-hash and fragment gates both miss — as the last block of a sweep, where the
   position model anchors it onto the NEWEST turn. The candidate shares no text relation
   with the stored body (the genuine newer turn), but being LONGER it passed tier 1, and
   kimi's force-replace overwrote the genuine turn with the stale re-presentation (a real
   33-char turn lost, the story duplicated). So: a same-position candidate that neither
   extends, is contained in, nor is a re-wrap of the stored body is NOT that turn —
     * if its whitespace-normalized text is already held (an earlier ring entry holds it,
       re-wrap aside): a stale re-presentation of an OLDER turn → skip ``stale-reparse``;
     * otherwise genuinely new text at a collided position (the position model's documented
       lossy case): fall through to the shared APPEND — never a force-replace.

Run-2026-07-24_0007 refinements (the evidence replay of train 2026-07-25_0001 proved both,
claude-lane only — every other CLI's store is byte-untouched):

  * Tier 1 fires only on a SLICE of the stored body. Claude emits several prose blocks per
    answer, so a genuinely NEW turn can be SHORTER than the one at the anchor (the sweep
    anchors it there whenever no user turn sits between them — the queue's documented lossy
    case). Skipping it by length alone silently loses genuine turns (the replay's #19
    class: a 61-char "Continuing." after a 125-char intro). Only candidates that ARE the
    stored turn mis-sampled — contained in it, sharing its head, or substantially
    overlapping it — may skip; anything else takes the shared append fork.
  * Tier 2 learns the torn-first-landing shape: a streaming turn whose FIRST landing was
    captured mid-row keeps no strict prefix relation with its completion, so the pair
    landed as TWO sections (the replay's anchor-poisoned summary, 4,118c -> 6,285c). A
    long common prefix (>= 200 chars covering >= 60% of the stored body) is still text-
    compatible — that turn further along — and REPLACES.
"""
from __future__ import annotations

import os
import re

from . import claude_store, kimi_store

#: Arms the shared stale-representation gate in ``chat_history.store.append_assistant_message``
#: (run 2026-07-24_0007's append-fork hole; the gate lives in the main store so the exact-hash /
#: fragment gate ORDER stays the single correctness — claude is the only module that sets this).
STALE_REPRESENTATION_GATE = True

#: Below this many normalized chars, "already held elsewhere" is as likely accidental as
#: real (the antigravity overlap discipline) — the candidate falls through to the append
#: fork instead of being trusted as a stale re-presentation.
_STALE_MIN = 40

_ALNUM_RUN_RE = re.compile(r"[^a-z0-9]+")


def _ws(text: str) -> str:
    """Whitespace-normalized text for rewrap-tolerant comparison: a re-wrapped re-parse
    folds newlines into spaces, so raw containment misses what normalization catches."""
    return " ".join(text.split())


def _alnum(text: str) -> str:
    return " ".join(_ALNUM_RUN_RE.sub(" ", text.lower()).split())


def _shingles(text: str, n: int = 8) -> set:
    return {text[i:i + n] for i in range(max(0, len(text) - n + 1))}


def _common_prefix_len(a: str, b: str) -> int:
    return len(os.path.commonprefix([a, b]))


def _text_compatible(stored: str, norm: str) -> bool:
    """True when the candidate plausibly IS the stored turn: it extends the stored body,
    is contained in it, or is a re-wrapped form of either relation — or shares a long
    common prefix covering most of the stored body (a torn first landing: the stored
    partial was captured mid-row, so no strict prefix relation survives, but a >=200-char
    prefix covering >= 60% of the stored body can only be that turn further along).
    False when the texts share no prefix relation at all — a DIFFERENT turn wearing this
    one's position."""
    if (norm.startswith(stored) or stored.startswith(norm)
            or _ws(norm).startswith(_ws(stored)) or _ws(stored).startswith(_ws(norm))):
        return True
    common = _common_prefix_len(_ws(stored), _ws(norm))
    return common >= 200 and common >= 0.6 * len(_ws(stored))


def _slice_of_stored(stored: str, norm: str) -> bool:
    """True when a SHORTER same-position candidate is plausibly the stored turn MIS-SAMPLED
    (a torn slice / re-wrap of it), not a genuinely new turn: contained in it
    (whitespace-tolerant), sharing its >=40-char head (run-0003's head-glued torn window),
    or overlapping it by >= 50% of the candidate's char-8-gram shingles (a mangled slice).
    False for genuinely new text — claude emits several prose blocks per answer and a later
    one can be shorter than the turn at the anchor (run-0007's replay class #19)."""
    if norm in stored:
        return True
    ws_norm, ws_stored = _ws(norm), _ws(stored)
    if ws_norm in ws_stored:
        return True
    if len(ws_norm) < _STALE_MIN:
        return False                        # too short to convict — append, never drop
    if ws_stored.startswith(ws_norm[:_STALE_MIN]):
        return True                         # the head glue: stored head + torn/future tail
    cand = _shingles(_alnum(norm))
    return bool(cand) and len(cand & _shingles(_alnum(stored))) / len(cand) >= 0.5


def write_turn(CTX, chat_id, bucket, candidate, norm, digest, when, *, path=None, turn_pos=None):
    """kimi's replace-on-grow for claude, behind the claude-only two-tier guard."""
    if turn_pos is not None and turn_pos >= 0 and bucket.get("last_pos") == turn_pos:
        stored = CTX.last_assistant_body(chat_id)
        if stored:
            if len(norm) < len(stored) and _slice_of_stored(stored, norm):
                # Tier 1: a SHORTER same-position candidate that IS a slice of the stored
                # body — a torn mid-reply window or a degraded re-parse. Never let it
                # shrink (or sit beside) the stored turn.
                return {"ok": True, "chat_id": chat_id, "path": path,
                        "appended": False, "skipped": "stale-reparse"}
            if len(norm) < len(stored):
                # Tier 1's other half (run-0007): genuinely NEW text that is merely shorter
                # than the turn at the anchor — the position model's documented lossy
                # collision — APPENDS as its own turn. Never dropped, never a replace.
                return claude_store.write_turn(CTX, chat_id, bucket, candidate, norm,
                                               digest, when, path=path, turn_pos=turn_pos)
            if not _text_compatible(stored, norm):
                # Tier 2: not this turn at all. A re-presentation of an OLDER, already-stored
                # turn (scroll-back / resize repaint, re-wrapped past the gates) is dropped;
                # genuinely new text at a collided position goes to the shared append —
                # either way the stored body is NEVER force-replaced by foreign text.
                ws_norm = _ws(norm)
                if len(ws_norm) >= _STALE_MIN and any(
                        ws_norm in _ws(prev) for prev in bucket["recent"] if prev):
                    return {"ok": True, "chat_id": chat_id, "path": path,
                            "appended": False, "skipped": "stale-reparse"}
                return claude_store.write_turn(CTX, chat_id, bucket, candidate, norm,
                                               digest, when, path=path, turn_pos=turn_pos)
    return kimi_store.write_turn(CTX, chat_id, bucket, candidate, norm, digest, when,
                                 path=path, turn_pos=turn_pos)
