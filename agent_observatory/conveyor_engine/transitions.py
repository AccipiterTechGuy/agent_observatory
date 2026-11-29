"""transitions — the engine-owned card moves THROUGH the train store (PURE LOGIC).

The ENGINE owns a card's status from departure to arrival; humans/AI move cards only
up to 🚉 ON RAILS (the UI + trainctl refuse these engine-owned transitions). Each move
here goes through ``train_store``'s public API (``move_card`` + ``update_card``) — no
schema change: the ``crew_id`` / ``verdict`` / ``merge_hash`` slots already exist on
every card. Each transition GUARDS its FROM state strictly: a call from the wrong
status raises :class:`ConveyorError` and writes NOTHING, so a mis-sequenced engine step
can never silently corrupt the board.

The fixed pipeline these four cover (CREW_TRAIN_PLAN.md "THE CONVEYOR ENGINE"):

    🚉 on_rails --depart--> 🚂 in_progress
                              │  ⇄  block / auto_return  (NEEDS_FIX rework loop)
                              ▼
    🚂 in_progress --ship--> ✅ shipped   (branch-ready, or merged when T5's toggle is ON)
"""
from __future__ import annotations

import train_store


class ConveyorError(Exception):
    """An engine transition asked for from the wrong FROM state (nothing was written)."""


def _guard(slug: str, *, expected: str, action: str) -> dict:
    """Return the card iff it exists and is in ``expected``; else raise ConveyorError.

    Strict FROM-state guard: a missing card or a status mismatch is a programming/
    sequencing error, surfaced loudly and BEFORE any store write happens.
    """
    card = train_store.read_card(slug)
    if card is None:
        raise ConveyorError(f"{action}: no card {slug!r}")
    if card.get("status") != expected:
        raise ConveyorError(
            f"{action}: card {slug!r} is {card.get('status')!r}, expected {expected!r}")
    return card


def depart(slug: str, run_id: str, lane=None) -> dict:
    """🚉 on_rails -> 🚂 in_progress, stamping the departing crew's ``crew_id`` (and, 🛤, the
    ``lane`` it departs on — the lane its colour now rides until the card leaves the rails).

    Called by the picker's chosen card. Sets ``crew_id`` = ``run_id`` (the train run
    id) then moves the card into IN PROGRESS. ``crew_id`` is not a fitting field, so
    stamping it does not disturb the seal. The previous run's ``verdict`` is cleared —
    a re-departed card otherwise keeps showing the OLD failure text while the new crew
    is aboard and working (live confusion, 2026-07-12: an in-progress card read
    "failed to spawn coder pane" from the run before).
    """
    _guard(slug, expected="on_rails", action="depart")
    if lane is not None:
        train_store.update_card(slug, crew_id=str(run_id), verdict="", lane=int(lane))
    else:
        train_store.update_card(slug, crew_id=str(run_id), verdict="")
    return train_store.move_card(slug, status="in_progress", by="engine")


def block(slug: str, verdict_text: str) -> dict:
    """🚂 in_progress -> ⛔ blocked, mirroring the gate's verdict onto the card."""
    _guard(slug, expected="in_progress", action="block")
    train_store.update_card(slug, verdict=train_store.clip_verdict(verdict_text))
    return train_store.move_card(slug, status="blocked", by="engine")


def auto_return(slug: str) -> dict:
    """⛔ blocked -> 🚂 in_progress — the NEEDS_FIX ⇄ CO rework loop's return leg.

    The prior verdict text is left on the card (the store carries it); the run keeps
    going. Only a TERMINAL blocker leaves a card STAYING ⛔ (that path never calls this).
    """
    _guard(slug, expected="blocked", action="auto_return")
    return train_store.move_card(slug, status="in_progress", by="engine")


def ship(slug: str, verdict_text: str, merge_hash: str = "") -> dict:
    """🚂 in_progress -> ✅ shipped, recording the final verdict + optional merge hash.

    ``merge_hash`` stays empty for a branch-ready ship (the v1 default until T5 wires the
    'supervisor merges to master' toggle); it carries the landed commit when SU merges.
    """
    _guard(slug, expected="in_progress", action="ship")
    train_store.update_card(slug, verdict=train_store.clip_verdict(verdict_text),
                            merge_hash=merge_hash)
    return train_store.move_card(slug, status="shipped", by="engine")
