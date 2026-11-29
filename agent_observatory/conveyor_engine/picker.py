"""picker — choose the next card to depart off 🚉 ON RAILS (PURE LOGIC).

This is the conveyor's heart: given the WHOLE board it returns the single card that
should depart next, honouring the two rules that make the train safe —

  1. **One departure at a time, board-wide.** If ANY card is already 🚂 IN PROGRESS,
     nothing departs — ``(None, [])``. The proven one-crew-at-a-time rule.
  2. **🎫 Track-skip (the whole point).** Candidates are the ON RAILS cards in board
     order (``order`` ascending). A candidate is SKIPPED (silently — it is just waiting
     its turn) when its ``track`` (1..8) is shared by any card currently ⛔ BLOCKED or
     🚂 IN PROGRESS: a blocker on track 2 freezes ONLY track 2's queue; track 3 feeds
     forward normally. ``track: null`` cards are singletons — a blocked null-track card
     freezes nothing, and a null-track candidate is skipped by nothing but rule 1.

On top of that, every surviving candidate must clear the DEPARTURE PRECONDITIONS
(sealed · non-empty ``repo_path`` · that path exists as a directory on this machine).
A candidate that FAILS a precondition is skipped LOUDLY — appended to ``skipped`` as
``(slug, reason)`` — so a legacy card that was sealed before 📁 ``repo_path`` existed
can never depart silently; the operator sees exactly why it was passed over.

🛤 LANES: :func:`pick_next` with a ``lane`` answers for ONE lane of the rail yard — rule 1
becomes "nothing departs on lane L while a card is IN PROGRESS on lane L" (other lanes keep
moving), and only lane L's ON RAILS cards are candidates. The 🎫 track-freeze stays board-wide
(a colour rides one lane anyway, so this only ever matters for legacy placements). With the
board at one lane every card rides lane 1, so a lane-1 pick is exactly today's pick.

PURE LOGIC: reads the card dicts + one filesystem ``isdir`` check (via
``train_store._resolve_repo_path``). No pane/ptyd/spawn code, no store writes.
"""
from __future__ import annotations

import os

import train_store

#: The statuses that FREEZE a track for the picker (a card here holds its lane).
_FREEZING = ("blocked", "in_progress")


def _precondition_reason(card: dict) -> str | None:
    """Why this ON RAILS card can NOT depart yet, or ``None`` if it may.

    Loud-skip reasons (a card whose 🎫 track is free but whose config isn't ready):
    unsealed, empty ``repo_path``, or a ``repo_path`` that doesn't resolve to a real
    directory on this machine — the same 'no match, no go' gate the seal enforces,
    re-checked at departure because the folder may have moved since sealing.
    """
    if not card.get("sealed"):
        return "not sealed"
    rp = (card.get("repo_path") or "").strip()
    if not rp:
        return "no repo_path"
    resolved = train_store._resolve_repo_path(rp)
    if not os.path.isdir(resolved):
        return f"repo path not a directory on this machine: {rp}"
    return None


def pick_next(cards: list, lane=None, lanes=None) -> tuple:
    """Return ``(card_or_None, skipped)`` — the next card to depart + loud skips.

    ``cards`` is the WHOLE board (every card, any status — e.g.
    ``train_store.list_cards()``); the picker needs the IN PROGRESS / BLOCKED cards to
    apply the global one-at-a-time gate and the 🎫 track-freeze.

    ``skipped`` is a list of ``(slug, reason)`` for candidates passed over because they
    FAILED a departure precondition (loud). Track-frozen candidates are skipped
    SILENTLY (they are eligible, just not their turn) and never appear in ``skipped``.

    - Any card IN PROGRESS  -> ``(None, [])`` (one departure at a time, board-wide).
    - Else scan ON RAILS top-down (``order`` asc): skip track-frozen candidates
      silently; loud-skip precondition failures; return the FIRST survivor as
      ``(card, skipped)``. No survivor -> ``(None, skipped)``.

    ``lane`` (with the board's ``lanes`` count, read from the board when omitted) narrows both
    rules to that lane: only an IN PROGRESS card ON lane L holds it, and only lane L's ON RAILS
    cards are candidates (``train_store.card_lane`` — a card with no lane rides lane 1).
    """
    if lane is not None:
        n = lanes if isinstance(lanes, int) and lanes >= 1 else train_store.board_lanes()
        on_lane = lambda c: train_store.card_lane(c, n) == lane  # noqa: E731
    else:
        on_lane = lambda c: True  # noqa: E731
    if any(c.get("status") == "in_progress" and on_lane(c) for c in cards):
        return None, []

    # Tracks currently frozen by a BLOCKED / IN PROGRESS card (null tracks freeze nothing).
    frozen_tracks = {
        c.get("track")
        for c in cards
        if c.get("status") in _FREEZING and c.get("track") is not None
    }

    candidates = [c for c in cards if c.get("status") == "on_rails" and on_lane(c)]
    # Board order: order ascending, then created_at + slug so ties are deterministic.
    candidates.sort(key=lambda c: (c.get("order", 0.0), c.get("created_at", ""), c.get("slug", "")))

    skipped: list = []
    for card in candidates:
        track = card.get("track")
        if track is not None and track in frozen_tracks:
            continue  # 🎫 track frozen by a blocker/departure — wait your turn (silent)
        reason = _precondition_reason(card)
        if reason is not None:
            skipped.append((card.get("slug"), reason))  # loud: never depart silently
            continue
        return card, skipped
    return None, skipped
