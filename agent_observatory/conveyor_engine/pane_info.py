"""Display-only train pane metadata for the Terminal grid.

This module deliberately does not participate in conveyor ownership or transitions.  It reads a
bounded slice of the existing run registry and turns it into the small pane-indexed map the Live
surface needs; :mod:`loop_engine.ownership` remains the sole registry-backed ownership answer.

A badge comes only from a role pane id registered in ``run.json["panes"]`` when the conveyor
spawned it.  A future mode that adopts an existing pane must register that id too; transcript,
recorder, colour, and screen signals are intentionally irrelevant here.

The bounded newest-run window means a pane can lose its badge if more than
:data:`CANDIDATE_RUNS` runs finish while it remains open.  Train panes normally autoclose in about
15 minutes and one run takes much longer, so five covers every pane realistically on screen.  A
burst of unusually fast runs is the known exception, and raising the one constant widens it.
"""
from __future__ import annotations

import time
from typing import Optional

from . import runlock, runs

# The chart order shown to operators.  This is intentionally separate from ``runs.ROLE_KEYS``:
# that tuple is the pane launch/departure order (SU, CO, AU), and changing it for a display badge
# would change conveyor behaviour.  The grid vocabulary follows the flow chart: CO -> AU -> SU.
ROLE_ORDER = ("CO", "AU", "SU")
ROLE_POSITION = {role: pos for pos, role in enumerate(ROLE_ORDER, 1)}
# The second coder (``CO2``, a run's coder SEAT after a coder switch) badges as "Train <lane> CO2"
# but sits on the CO step of the chart — it is the same pipeline step, a different pane.
SEAT_POSITION = {**ROLE_POSITION, "CO2": ROLE_POSITION["CO"]}
_SEAT_ORDER = ("CO", "CO2", "AU", "SU")

CACHE_TTL_S = 8.0
# Raising this costs one additional ~1KB run.json read per refresh (cached for eight seconds).
CANDIDATE_RUNS = 5

_cache: Optional[tuple[float, dict[str, dict]]] = None


def _candidate_run_ids() -> list[str]:
    """Every lane's active lock holder union the newest bounded run directories, oldest first."""
    all_ids = [str(run_id) for run_id in runs.list_run_ids()]
    selected = set(all_ids[-CANDIDATE_RUNS:])
    for live in runlock.live_locks().values():
        if live and live.get("run_id"):
            selected.add(str(live["run_id"]))
    # Run ids sort chronologically, matching list_run_ids' oldest-first contract.  Sorting the
    # union preserves the collision rule even when the lock holder has aged out of the window.
    return sorted(selected)


def _display_rank(data: dict) -> int:
    """Rank a defensive pane-id collision; every candidate status remains displayable.

    Ptyd session ids are unique, so two run registries should never name the same live pane.
    Should malformed or stale registries collide anyway, a running run wins over a non-running
    one; among equal states, the newer candidate wins through oldest-first processing.
    """
    status = str(data.get("status") or "")
    return 2 if status == "running" else 1


def pane_train_info(*, now: Optional[float] = None, force: bool = False) -> dict[str, dict]:
    """Return ``pane_id -> {run_id, card_slug, status, role, pos, total, lane}`` for display
    badges (``lane`` from run.json, 1 for a run before lanes — the badge reads "Train 2 CO").

    The answer is best-effort, eight-second cached, and bounded to the active registry plus newest
    five run registries (six reads maximum when the active run is older than the window).  Any
    registry/import/shape failure degrades to ``{}`` (or skips only the malformed candidate when
    another bounded candidate remains); nothing here may make ``/api/terminals`` fail.  Running
    runs win defensive pane collisions over non-running runs, and a newer candidate wins ties.
    """
    global _cache
    try:
        when = time.time() if now is None else float(now)
        if not force and _cache is not None and abs(when - _cache[0]) < CACHE_TTL_S:
            return _cache[1]

        out: dict[str, dict] = {}
        best: dict[str, int] = {}
        # list_run_ids is oldest-first.  Processing in that order means a newer run replaces an
        # older run at the same display rank without another sort or any historical JSON reads.
        for run_id in _candidate_run_ids():
            try:
                data = runs.read_run(run_id)
                if not isinstance(data, dict):
                    continue
                rank = _display_rank(data)
                panes = data.get("panes")
                if not isinstance(panes, dict):
                    continue
                present = [(role, str(panes.get(role) or "")) for role in _SEAT_ORDER
                           if role in runs.SEAT_KEYS]
                present = [(role, pane_id) for role, pane_id in present if pane_id]
                # Positions are fixed to the three-seat chart, so the denominator must describe
                # that same chart.  Counting only registered panes produced incoherent "3 of 2".
                total = len(ROLE_ORDER)
                for role, pane_id in present:
                    if best.get(pane_id, -1) > rank:
                        continue
                    best[pane_id] = rank
                    out[pane_id] = {
                        "run_id": str(data.get("run_id") or run_id),
                        "card_slug": str(data.get("card_slug") or ""),
                        "status": str(data.get("status") or ""),
                        "role": role,
                        "pos": SEAT_POSITION[role],
                        "total": total,
                        "lane": runs.run_lane(data),
                    }
            except Exception:  # noqa: BLE001 - one bad bounded candidate must not break the feed
                continue
        _cache = (when, out)
        return out
    except Exception:  # noqa: BLE001 - the terminals display must never fail on registry trouble
        return {}


def reset_cache() -> None:
    """Drop the display memo (tests and status-changing callers that need an immediate read)."""
    global _cache
    _cache = None
