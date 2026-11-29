"""status.py — the machine door into the train: ``conveyor_engine/train_status.json``.

A supervisor AI session (or any script) can cheaply POLL — or file-Monitor — this ONE JSON
file instead of shelling out to ``crewctl``/``trainctl`` on a timer. Schema (CREW_TRAIN_PLAN.md
"Poll/wake STATUS FILE")::

    {
      "last_updated": "<iso>",
      "active_card": "<slug>" | null,
      "cards": [
        {"slug", "title", "status", "crew_id", "departed_at", "finished_at", "verdict_tail",
         "held"}
        ...
      ]
    }

HOLD: ``held`` (the lane's) / ``held_cards`` (every lane's) say a lane's run is waiting for an
``OPERATOR RULING`` — its card is ⛔ but its run is alive, so that card is the lane's
``active_card``.

Rewritten on EVERY transition (:mod:`conveyor_engine.autofeed` wires :func:`write` in as the
``ConveyorLoop``'s ``on_event`` hook, so a block/ship/adjudication mirror refreshes it
immediately) AND once per autofeed tick regardless (a cheap heartbeat: ``last_updated`` alone
proves the dispatcher is alive even when nothing changed this tick).

🛤 LANES: one file per lane. Lane 1 keeps ``train_status.json``; lanes 2–3 write
``train_status.lane2.json`` / ``train_status.lane3.json`` beside it (beside the env-door path
too, so a test that isolates the one file isolates them all). Each lane's document carries that
lane's running card in ``active_card`` (old readers keep working) plus ``lane``, ``lanes`` and
``active_cards`` — ``{"1": slug|null, "2": …, "3": …}`` for every lane of the board — and each
card row its ``lane``. A lane file above the board's lane count is removed, so it never lies.

PURE READ + atomic writes: reads the board through ``train_store``'s public API and each
departed card's ``run.json`` (via :mod:`conveyor_engine.runs`) — no store mutation, no panes.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Optional

import train_store

from . import runs
from common import atomic as _atomic   # os.replace, retried while a reader holds the file (Windows)

#: The file lives IN the package dir (not train_runs/) — a fixed, well-known path a
#: supervisor session can poll without knowing which store/run-dir env is in play.
_DEFAULT_STATUS_FILE = Path(__file__).resolve().parent / "train_status.json"
#: Env door (tests / an isolated worktree-run engine): point the writer elsewhere so a
#: test run never touches the real package-dir file.
_ENV_OVERRIDE = "OBSERVATORY_TRAIN_STATUS_FILE"


#: Every lane a status file can exist for.
_LANES = (1, 2, 3)


def status_path(lane: int = 1) -> Path:
    override = os.environ.get(_ENV_OVERRIDE)
    base = Path(override) if override else _DEFAULT_STATUS_FILE
    if lane == 1:
        return base
    return base.with_name(f"{base.stem}.lane{int(lane)}{base.suffix}")


def _verdict_tail(card: dict, limit: int = 240) -> str:
    v = (card.get("verdict") or "").strip()
    return v[-limit:] if v else ""


def _departed_at(card: dict) -> str:
    """The departure timestamp for a card that has run — its run.json's ``created_at``."""
    crew_id = (card.get("crew_id") or "").strip()
    if not crew_id:
        return ""
    run = runs.read_run(crew_id)
    return (run or {}).get("created_at", "") if run else ""


def card_held(card: dict) -> bool:
    """True iff ``card`` is ⛔ because its run is HELD for the operator (not ended): the card is
    ``blocked`` and its run.json reads ``held``. Such a lane is NOT idle — its driver is alive,
    polling for an ``OPERATOR RULING``, and holds the lane lock."""
    if card.get("status") != "blocked":
        return False
    crew_id = (card.get("crew_id") or "").strip()
    return bool(crew_id) and runs.is_held(crew_id)


def build(lane: int = 1) -> dict:
    """Lane ``lane``'s status document, freshly computed from the live board (no caching).

    HOLD: a lane whose card is ⛔ WAITING FOR OPERATOR still has a live run on it, so that card
    is the lane's ``active_card`` (old readers read "busy", which is the truth) and the lane's
    ``held`` flag says why it is not moving — ``held_cards`` carries the flag for every lane."""
    cards = train_store.list_cards()
    lanes = train_store.board_lanes()
    active_cards = {str(n): None for n in range(1, lanes + 1)}
    held_cards = {str(n): False for n in range(1, lanes + 1)}
    held_slugs = set()
    for c in cards:
        if c.get("status") == "in_progress":
            key = str(train_store.card_lane(c, lanes))
            if active_cards.get(key) is None:
                active_cards[key] = c.get("slug")
    for c in cards:
        if card_held(c):
            held_slugs.add(c.get("slug"))
            key = str(train_store.card_lane(c, lanes))
            if active_cards.get(key) is None:
                active_cards[key] = c.get("slug")
                held_cards[key] = True
    out_cards = []
    for c in cards:
        status = c.get("status")
        out_cards.append({
            "slug": c.get("slug", ""),
            "title": c.get("title", ""),
            "status": status,
            "lane": train_store.card_lane(c, lanes),
            "crew_id": c.get("crew_id") or "",
            "departed_at": _departed_at(c),
            "finished_at": c.get("updated_at", "") if status in ("shipped", "blocked") else "",
            "verdict_tail": _verdict_tail(c),
            "held": c.get("slug") in held_slugs,
        })
    return {"last_updated": runs._now_iso(), "lane": lane, "lanes": lanes,
            "active_card": active_cards.get(str(lane)), "active_cards": active_cards,
            "held": bool(held_cards.get(str(lane))), "held_cards": held_cards,
            "cards": out_cards}


#: Two lane threads can write in the same instant; one writer at a time keeps each file whole.
_WRITE_LOCK = threading.Lock()


def _write_one(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    _atomic.replace(tmp, p)


def write() -> dict:
    """Atomically (re)write every lane's status file from the live board; returns lane 1's
    document. Never raises out — a write hiccup is a poor reason to break the caller's
    tick/transition."""
    try:
        with _WRITE_LOCK:
            lanes = train_store.board_lanes()
            first: dict = {}
            for lane in _LANES:
                p = status_path(lane)
                if lane > lanes:
                    if lane != 1 and p.exists():
                        p.unlink()
                    continue
                data = build(lane)
                _write_one(p, data)
                if lane == 1:
                    first = data
            return first
    except Exception:  # noqa: BLE001 — the status file is a convenience, never load-bearing
        return {}


def read(lane: int = 1) -> dict:
    """The last-written status document of ``lane``, or ``{}`` if absent/corrupt."""
    try:
        return json.loads(status_path(lane).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
