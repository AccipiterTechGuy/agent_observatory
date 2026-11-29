"""Antigravity chat store: mirror-tui growing stream, assembled by overlap-merge.

Antigravity's parser delivers, each sweep, the LONGEST contiguous window the current
screen holds for the in-progress assistant turn (see ``observatory.antigravity_transcript``
— unioning repaint windows would interleave rows from different wrap/paint states).
Successive sweeps therefore present the SAME turn (same ``turn_pos``) as windows that may
start mid-text: the durable body is assembled here by OVERLAP-MERGE — the stored tail is
matched against the candidate's head (``_overlap``) and only the genuinely new tail is
joined on, written via the main store's in-place ``replace_last_section``.

Decision tree for a same-position candidate (``prev`` = stored body, ``norm`` = new window):

- overlap >= 40 chars        -> ``merged = prev + norm[k:]``; if that adds nothing it was a
                                pure repaint (``no-growth``), else replace with ``merged``.
- no overlap, norm shorter   -> a degraded re-parse (headers-only partial over a completed
                                reply, or an old narrower window): ``stale-reparse`` skip —
                                UNLESS the stored body still carries the PREVIOUS turn's text
                                (head/tail 40-char probe of ``recent[-2]`` inside ``prev``):
                                then the stored body is POLLUTED (a repaint painted the
                                previous turn's rows under this turn's prompt and an earlier
                                parse stored the window whole — live 2026-07-23: the tool
                                turn's summary stored as say-hi's reply) and the parser's
                                bleed-aware ranking strips exactly those rows, so the clean
                                candidate comes back shorter with no >=40 overlap. Pollution
                                replaces; degradation skips.
- no overlap, norm >= prev   -> a full re-parse that rewrapped earlier rows (no reliable
                                text relation — the kimi failure shape): replace with norm.

Caveat: ``prev`` is the dedup ring's ``norm[:4000]`` truncation. It self-heals whenever the
candidate window reaches back before the truncation point (the overlap anchor is the
truncation boundary); a turn so long that the screen ring drops its start can stall growth
past the 4000 mark until a longer window reappears. Accepted — same bounded-fidelity
trade-off as the kimi store's ring.

New positions (genuinely new turns) fall through to the claude append — with ONE antigravity
exception: the parser keys repaint windows by prompt TEXT, so a genuine same-text re-send
(`hi` sent twice) arrives at the new position as the MERGED window ``earlier replies…\nnew
reply`` (the parser cannot tell a re-send from a repaint of the same prompt row — see
``observatory.antigravity_transcript``). Stored whole, the earlier replies land in the file a
SECOND time (live 2026-07-25, validation nro 3 pane de318bb4578e: the second `hi`'s section
carried reply1's full text above reply2). So an ANCHORED new-position candidate first sheds
the head that is already the stored tail — a verbatim suffix-of-the-JOINED-recent-bodies
match, trusted when it spans >=40 chars (the growth path's bound) OR consumes the ENTIRE
previous body (>= 8 chars — short greetings merge exactly so, and the length arm alone was
live-proven to miss them) — and appends only the genuinely new tail. Unanchored
candidates (the on-view sync's shape, turn_pos=None) keep the shared whole append: growth vs
merged-window is ambiguous without a position, and the read-time fold handles the pair.
Only the DECISION lives here; file I/O and the shared gates stay in the main store (circular
import).

STALE-REPRESENTATION GATE (armed below, run 2026-07-25_0003's live evidence): a same-position
candidate answers only the NEWEST turn, so a scroll-back/char-paint re-parse of an EARLIER
turn (the story's head pieces flooding back during a later turn's repaint storm — live pane
3f89a0d40531, the 5,749-char cut-row story window appended as a NEW section beside the
settled story) lands at a fresh position, where this module's same-position guards cannot see
it. The shared gate convicts exactly that shape (Tier B shingle cover 0.68 >= 0.60 vs the
stored story) — the per-module arming it was built for (kimi_store armed it the same way in
run 2026-07-25_0002).
"""

from __future__ import annotations

import re

from . import claude_store

#: Arm the shared append-fork staleness gate for antigravity rows (see the module docstring):
#: a re-parse of an EARLIER turn surfacing at a NEW position dies before the fork; genuine
#: growth (text-compatible with the last body) and genuinely new turns pass through.
STALE_REPRESENTATION_GATE = True

#: Candidate-floor (alnum chars) for the UNANCHORED on-view lane's re-presentation guard:
#: the shallow-capture fragments are smaller than the sweep's (a 70-char cut of the 3b
#: reply, live pane ffb497186885), under the shared gate's 80 — 40 is the Tier-A floor the
#: shared store already trusts for verbatim-shape convictions.
_UNANCHORED_FLOOR = 40

#: Cover bar for the same guard — BELOW the shared gate's 0.60: the on-view lane's corrupt
#: family is cut-heavy (the worm/prompt mega-window measures 0.50 — live pane ffb497186885)
#: while genuine turns stay under 0.23 on the calibration corpus, and the lane's asymmetry
#: is sharp: a false skip costs one sweep interval (the anchored archive sweep is the
#: authoritative writer and re-stores the turn), a false append pollutes the durable file.
_UNANCHORED_COVER = 0.45

#: Minimum suffix/prefix overlap (chars) trusted as "same stream, continuing". Below this a
#: match is as likely accidental as real, and the fallback rules decide instead.
_OVERLAP_MIN = 40


def _overlap(s: str, c: str) -> int:
    """Largest k with ``s.endswith(c[:k])`` — how much of candidate ``c``'s head is already
    the tail of the stored body ``s``. Linear descent from the cap: the common cases (full
    continuation, or no relation at all) resolve in the first few probes."""
    k = min(len(s), len(c), 4000)
    while k and not s.endswith(c[:k]):
        k -= 1
    return k


def _strip_prompt_echo_head(chat_id: str, candidate: str, turn_pos: int) -> str:
    """Strip LEADING rows that are pieces of the owning user turn's own text (the
    wrapped-prompt continuation leak — see write_turn). The owner is the ``turn_pos``-th
    stored user turn (clamped to the newest: the queue can position a block past the stored
    count). A row convicts only when its de-spaced form (>= 8 chars — a short genuine row
    never matches) is a verbatim piece of the de-spaced prompt; the first non-matching row
    ends the strip. Anything less deterministic (a mid-block row, a semantic guess) stays."""
    if turn_pos < 1:
        return candidate
    from chat_history import store as _main_store      # lazy: circular at module level
    try:
        rec = _main_store.read_chat(chat_id)
    except Exception:
        return candidate
    users = [(t.get("text") or "").strip()
             for t in ((rec or {}).get("turns_detail") or []) if t.get("role") == "user"]
    users = [u for u in users if u]
    if not users:
        return candidate
    sq_prompt = re.sub(r"\s+", "", users[min(turn_pos, len(users)) - 1])
    if len(sq_prompt) < 8:
        return candidate
    rows = candidate.split("\n")
    i = 0
    while i < len(rows):
        sq_row = re.sub(r"\s+", "", rows[i])
        if 8 <= len(sq_row) and sq_row in sq_prompt:
            i += 1
            continue
        break
    return "\n".join(rows[i:]).strip("\n")


def _sq(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _drop_earlier_turn_rows(text: str, corpus: list) -> str:
    """Drop rows that are verbatim de-spaced pieces (>= 8 chars) of the corpus — repaint
    bleed from older turns (live 2026-07-25 pane b9b6dd15ef12: the same-position
    overlap-merge grew a mixed seed into a 315-row monster re-presenting the hi replies and
    the whole story in char-cuts; 312 of 315 rows were pieces of earlier turns). The CURRENT
    body is never in the corpus: growth legitimately re-presents it. A leading ``> `` is
    peeled before matching — a re-painted OLD PROMPT ROW is bleed too."""
    hay = _sq("\n".join(corpus))
    if not hay:
        return text
    rows = []
    for r in text.split("\n"):
        probe = _sq(re.sub(r"^\s*>\s*", "", r.strip()))
        if 8 <= len(probe) and probe in hay:
            continue
        rows.append(r)
    return "\n".join(rows).strip("\n")


def _earlier_piece_ratio(text: str, bodies: list) -> float:
    """Fraction of the candidate's >= 8-char rows that are verbatim pieces of the stored
    bodies — 1.0 for a pure re-presentation, ~0 for genuine prose (a quote row or two never
    reaches the 0.6 bar)."""
    hay = _sq("\n".join(bodies))
    rows = [r for r in (x.strip() for x in text.split("\n")) if len(_sq(r)) >= 8]
    if not rows or not hay:
        return 0.0
    return sum(1 for r in rows if _sq(r) in hay) / len(rows)


def _bleed_corpus(chat_id: str, bucket: dict, turn_pos: int, *, same_position: bool) -> list:
    """The earlier-turn corpus for the bleed filter/ratio: stored assistant bodies (all but
    the current body on the same-position path) plus the stored USER prompts preceding the
    owning turn (a reply never re-paints an OLD prompt row; quoting the CURRENT one is
    legitimate, so the owner is excluded)."""
    corpus = list(bucket["recent"][:-1] if same_position else bucket["recent"])
    if turn_pos and turn_pos >= 1:
        from chat_history import store as _main_store      # lazy: circular at module level
        try:
            rec = _main_store.read_chat(chat_id)
        except Exception:
            rec = None
        users = [(t.get("text") or "").strip()
                 for t in ((rec or {}).get("turns_detail") or []) if t.get("role") == "user"]
        corpus.extend(u for u in users[:turn_pos - 1] if u)
    return corpus


def _opens_with_last_body(norm: str, last_body: str) -> bool:
    """The pollution/heal shape: the candidate OPENS with the previous turn's own text —
    its head, or a >= 8-char MID row (live 2026-07-23's /effort probe: the leak carries the
    previous turn's mid rows, never its head). An append-then-heal candidate, never a
    mid-conversation replay (whose first row belongs to an EARLIER body, not the last)."""
    if not last_body:
        return False
    if norm.startswith(last_body[:40]):
        return True
    first = norm.split("\n", 1)[0].strip()
    return 8 <= len(_sq(first)) and _sq(first) in _sq(last_body)


def write_turn(CTX, chat_id, bucket, candidate, norm, digest, when, *, path=None, turn_pos=None):
    if (turn_pos is None or turn_pos < 0) and bucket["recent"] and norm \
            and _represents_stored(bucket, norm, _UNANCHORED_FLOOR, _UNANCHORED_COVER):
        # UNANCHORED path (the on-view session_log sync, sync_assistant_messages): the live
        # parse runs over the SHALLOW capture, where long-settled turns survive only as
        # char-paint fragment windows — and the write-sync stored them as NEW sections (live
        # 2026-07-25 pane ffb497186885: a tools=1 view appended a 70-char cut of the settled
        # 3b reply and a worm-reply/prompt-echo mega-window six minutes after the archive
        # sweep had settled the chat clean). No position anchors the trim/replay guards
        # here, so a candidate that substantially re-presents the JOINED stored ring dies
        # as the duplicate it is; the 40-char floor matches the on-view fragments' size.
        return {
            "ok": True, "chat_id": chat_id, "path": path,
            "appended": False, "skipped": "stale-representation", "tier": "B",
        }
    if turn_pos is not None and turn_pos >= 0:
        # PROMPT-ECHO head strip (live 2026-07-25, validation nro 3 pane bc0a5bfb96df): a
        # prompt long enough to WRAP paints its tail on continuation rows, and antigravity's
        # repaint machinery leaks those rows into the turn's reply window — the tool-sweep
        # summary's first stored row was the prompt's own tail, and a mid-paint fragment of
        # it ("inside the sandbox —keep every callshort, this is a te") became a PHANTOM
        # assistant section one second after the send. The parser cannot tell a continuation
        # row from a reply head (a genuine reply CAN open directly under the prompt — the
        # 2026-07-23 prompt-shaped-row pin), but the store KNOWS the prompt (SINGLE-SOURCE):
        # leading rows that are pieces of the owning user turn's own text are never reply.
        candidate = _strip_prompt_echo_head(chat_id, candidate, turn_pos)
        norm = candidate.strip()
        if not norm:
            return {
                "ok": True, "chat_id": chat_id, "path": path,
                "appended": False, "skipped": "no-growth",
            }
    if (
        turn_pos is not None
        and turn_pos >= 0
        and bucket.get("last_pos") == turn_pos
    ):
        prev = bucket["recent"][-1] if bucket["recent"] else ""
        if prev and len(bucket["recent"]) >= 2:
            # Bleed filter BEFORE the merge (live 2026-07-25 pane b9b6dd15ef12): the
            # overlap-merge grew a mixed seed into a 315-row monster re-presenting the hi
            # replies and the whole story in char-cuts — every storm increment anchored on
            # the new rows and dragged older turns' pieces in. A row that is a verbatim
            # piece of an EARLIER body or of an OLD user prompt is repaint bleed, never
            # this turn's growth; the current body (recent[-1]) and the owning prompt are
            # the merge's own material and exempt.
            norm = _drop_earlier_turn_rows(
                norm, _bleed_corpus(chat_id, bucket, turn_pos, same_position=True))
            if not norm.strip():
                return {
                    "ok": True, "chat_id": chat_id, "path": path,
                    "appended": False, "skipped": "no-growth",
                }
        merged = norm
        if prev:
            k = _overlap(prev, norm)
            if k >= _OVERLAP_MIN:
                merged = prev + norm[k:]
        if prev and merged == prev:
            # Pure repaint of what is already stored — nothing to write.
            return {
                "ok": True, "chat_id": chat_id, "path": path,
                "appended": False, "skipped": "no-growth",
            }
        if prev and len(merged) < len(prev):
            # A shorter candidate is normally a degraded re-parse (a headers-only partial over
            # a completed reply) and is dropped. ONE exception heals a real leak: the stored
            # body is POLLUTED when it still carries the PREVIOUS turn's own text (the repaint
            # painted those rows under this turn's prompt and an earlier parse stored the
            # window whole — live 2026-07-23: the tool turn's summary stored as say-hi's
            # reply). The parser's bleed-aware ranking strips exactly those rows, so its
            # candidate comes back SHORTER with no >=40 overlap — by length alone it looks
            # stale. Probe the previous turn's head/tail inside the stored body: pollution
            # replaces with the clean candidate, degradation skips as before.
            prev_turn = bucket["recent"][-2] if len(bucket["recent"]) >= 2 else ""
            polluted = bool(prev_turn) and len(prev_turn) >= 40 and (
                prev_turn[:40] in prev or prev_turn[-40:] in prev)
            if not polluted and prev_turn:
                # The head/tail probe misses pollution that carries only the previous turn's
                # MID or SHORT rows (a repaint pasted them under this turn's prompt — live
                # 2026-07-23: the /effort turn's 17-char confirmation row and the tools-overview
                # tail rows inside the worm turn's stored body; all under 40 chars). Two or more
                # verbatim rows (>=8 chars) of the previous turn inside the stored body is a
                # shape no genuine short reply produces.
                prev_rows = {r for r in prev_turn.splitlines() if len(r) >= 8}
                if sum(1 for r in prev.splitlines() if len(r) >= 8 and r in prev_rows) >= 2:
                    polluted = True
            if not polluted:
                return {
                    "ok": True, "chat_id": chat_id, "path": path,
                    "appended": False, "skipped": "stale-reparse",
                }
        if CTX.replace_last_section(chat_id, merged, merged, force=True):
            bucket["hashes"].add(digest)
            if bucket["recent"]:
                bucket["recent"][-1] = merged[:4000]
            else:
                bucket["recent"].append(merged[:4000])
            return {
                "ok": True, "chat_id": chat_id, "path": path,
                "appended": True, "replaced": True, "mode": "replace",
            }
    if turn_pos is not None and turn_pos >= 0 and bucket["recent"]:
        # ANCHORED new-position append (the archive sweep's shape): a same-text re-send
        # arrives as the merged repaint window — earlier bodies + the new tail. Trim the
        # head that is already the stored tail so no earlier reply is stored twice. Two
        # arms, both verbatim suffix-of-stored-tail matches (never a coincidence-prone
        # substring test): the >=40-char trust bound the growth path uses, OR the overlap
        # consuming the ENTIRE previous body (>= 8 chars — a greeting like "Hi! How can I
        # help you today?" (29c) is under 40, and live 2026-07-25 pane bc25ad9eb123 proved
        # the length arm alone misses exactly the card's hi x2 pin; "OK"-sized bodies stay
        # protected). The digest on record stays the FULL window's, so the screen's
        # identical re-present hash-skips.
        k = _overlap("\n".join(bucket["recent"]), norm)
        if k >= _OVERLAP_MIN or (k and k >= len(bucket["recent"][-1]) >= 8):
            trimmed = norm[k:].strip()
            if not trimmed:
                return {
                    "ok": True, "chat_id": chat_id, "path": path,
                    "appended": False, "skipped": "no-growth",
                }
            candidate = norm = trimmed
        elif not _opens_with_last_body(norm, bucket["recent"][-1]) and (
                _represents_stored(bucket, norm)
                or _earlier_piece_ratio(
                    norm, _bleed_corpus(chat_id, bucket, turn_pos, same_position=False)) >= 0.6):
            # No tail-continuation and not a growth of the last body, yet the candidate's
            # text substantially RE-PRESENTS earlier stored bodies: a same-text merged
            # window replaying mid-conversation (live 2026-07-25 pane 47946c185529 — the
            # "hi" window "r1cut+r2" surfacing two turns later as a NEW section beside the
            # settled greetings). The shared gate checks each stored body INDIVIDUALLY, so
            # a multi-body window dilutes under its bar (0.43/0.59 there); measured against
            # the JOINED recent ring it is 0.85 — skip it. A candidate that OPENS with the
            # last body's own text (the _opens_with_last_body exemption: head or a >=8-char
            # MID row) is the pollution/heal flow's shape, not a replay, and keeps its
            # existing path.
            return {
                "ok": True, "chat_id": chat_id, "path": path,
                "appended": False, "skipped": "stale-representation", "tier": "B",
            }
        elif not _opens_with_last_body(norm, bucket["recent"][-1]):
            # A candidate that opens with EARLIER-turn (never last-body) material and stays
            # under the replay bar: shed its bleed rows (pieces of ANY stored body or OLD
            # user prompt) so a mixed seed carries only its genuinely new text into the
            # file (live 2026-07-25 pane b9b6dd15ef12 — the monster's seed). Last-body
            # openers are exempt: their rows are the heal flow's evidence, not bleed.
            dropped = _drop_earlier_turn_rows(
                norm, _bleed_corpus(chat_id, bucket, turn_pos, same_position=False))
            if dropped != norm:
                candidate = norm = dropped
                if not norm.strip():
                    return {
                        "ok": True, "chat_id": chat_id, "path": path,
                        "appended": False, "skipped": "no-growth",
                    }
    return claude_store.write_turn(
        CTX, chat_id, bucket, candidate, norm, digest, when, path=path, turn_pos=turn_pos
    )


def _represents_stored(bucket: dict, norm: str, floor: int | None = None,
                       cover: float | None = None) -> bool:
    """True when the candidate's text substantially re-presents the JOINED stored bodies —
    the shared gate's Tier-B shingle measure applied to the recent ring as ONE corpus (the
    multi-body-window hole the per-body check cannot see). Same helpers, same constants —
    imported lazily: store.py imports THIS module at load (the line-899 precedent). ``floor``
    /``cover`` override the shared 80-char floor / 0.60 bar for lanes whose live fragments
    are smaller and more cut (the on-view shallow-capture lane — see write_turn)."""
    from chat_history import store as _main_store      # lazy: circular at module level
    folded = _main_store._alnum_fold(norm)
    if len(folded) < (floor or _main_store._STALE_TIER_B_MIN):
        return False
    hay = _main_store._alnum_fold("\n".join(bucket["recent"]))
    shingles = _main_store._shingles(folded)
    bar = cover or _main_store._STALE_SHINGLE_COVER
    return bool(shingles) and len(shingles & _main_store._shingles(hay)) / len(shingles) \
        >= bar
