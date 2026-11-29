"""Which panes are OWNED by a live crew/train/Space Hub run — the registry ownership guard.

``enrollment.owner_of`` (pure) answers "is this pane owned?" from two signals. The structural one
(cwd under ``.crew-worktrees/`` / ``.train-worktrees/``) needs no I/O and lives in the pure core. The
AUTHORITATIVE one — "is this pane a registered role pane of a live run?" — needs to read the crew
manifest, train registry, and Space Hub status files, so it lives here, in the I/O shell, and the
shell stamps its answer onto ``PaneSnapshot.owned_by``.

Both signals are needed. The card names both, and cwd alone genuinely misses panes: a crew role pane
running in a sandbox/arena/local workspace is registered but is NOT under a worktree root, so a
cwd-only guard would auto-enrol and nudge it — the exact thing the 2026-07-17 operator ruling forbids
("only ERROR panes, never agents stopped with purpose").

LIVE runs only. A finished crew's pane is nobody's to drive any more, so it becomes an ordinary pane
and the engine may look after it again. That is why this does not reuse
``crew.service.pane_crew_info`` — that map deliberately includes DONE crews so the Live page can
still badge their panes with a crew position. Ownership is a different question from display.

Everything degrades to "nothing is owned" on any error, and the result is TTL-cached because both
callers run on a hot path (every engine tick and every /api/terminals build).
"""
from __future__ import annotations

import logging
import time
from typing import Optional

log = logging.getLogger(__name__)

# Crew statuses that mean "this crew is still driving its panes". "done"/"aborted" are excluded:
# those panes are released. Mirrors the vocabulary in crew.service.list_states().
LIVE_CREW_STATUSES = frozenset({"running", "blocked", "forming"})
# Train run statuses that mean the conveyor still owns the run's role panes.
LIVE_TRAIN_STATUSES = frozenset({"running"})

# How long an ownership answer is reused. Short enough that a finishing run releases its panes
# promptly (the engine ticks every ~12s), long enough that the poller's per-second /api/terminals
# build does not re-read the registries each time.
CACHE_TTL_S = 8.0

_cache: Optional[tuple[float, dict[str, str]]] = None


def _crew_owned() -> dict[str, str]:
    """pane_id -> "crew" for every role pane of a crew that is still live.

    Reads ONLY the small on-disk live-crew index (crew.manifest.read_live_index) — never every
    crew.md on disk. The index is maintained by manifest.write_crew_md itself, the single choke
    point every crew status transition passes through (create/forming/running/blocked/done/
    aborted, every engine), so it tracks liveness without this module doing any extra work.

    If the index is MISSING or unreadable (a crash before it was ever written, corruption, a
    pre-index deploy), this falls back to the full `list_states()` scan — the safe direction,
    because trusting an absent index as "nothing is live" is exactly the failure mode the
    never-miss-a-live-crew rule forbids. A STALE index entry (an id listed whose crew.md has
    since gone done/aborted) is harmless: read_crew_md returns its real status and the
    LIVE_CREW_STATUSES filter below drops it, same as it always has.
    """
    out: dict[str, str] = {}
    try:
        from crew import manifest  # lazy: the engine must not import crew at module load
    except Exception as exc:  # noqa: BLE001 — a registry hiccup must never break a tick
        log.debug("loop_engine: crew ownership unavailable (%s)", exc)
        return out
    try:
        live_ids = manifest.read_live_index()
    except Exception as exc:  # noqa: BLE001
        log.debug("loop_engine: live crew index unreadable (%s)", exc)
        live_ids = None
    if live_ids is None:
        return _crew_owned_full_scan()
    for cid in live_ids:
        try:
            state = manifest.read_crew_md(cid)
            if state is None or state.status not in LIVE_CREW_STATUSES:
                continue
            for member in state.members.values():
                pane_id = str(getattr(member, "pane_id", "") or "")
                if pane_id:
                    out[pane_id] = "crew"
        except Exception:  # noqa: BLE001 — one malformed state never hides the others
            continue
    return out


def _crew_owned_full_scan() -> dict[str, str]:
    """The O(all-crews) fallback: every registered crew.md, parsed. Only reached when the live
    index cannot be trusted — see `_crew_owned`'s docstring for why that must never mean "empty".
    """
    out: dict[str, str] = {}
    try:
        from crew import get_registry  # lazy: the engine must not import crew at module load
        states = get_registry().list_states()
    except Exception as exc:  # noqa: BLE001 — a registry hiccup must never break a tick
        log.debug("loop_engine: crew ownership unavailable (%s)", exc)
        return out
    for state in states or []:
        try:
            if str(state.get("status") or "") not in LIVE_CREW_STATUSES:
                continue
            for role in (state.get("roles") or {}).values():
                pane_id = str((role or {}).get("pane_id") or "")
                if pane_id:
                    out[pane_id] = "crew"
        except Exception:  # noqa: BLE001 — one malformed state never hides the others
            continue
    return out


def _train_owned() -> dict[str, str]:
    """pane_id -> "train" for every role pane of a train run that is still running."""
    out: dict[str, str] = {}
    try:
        from conveyor_engine import runlock, runs  # lazy
        # One departure PER LANE: the ACTIVE runs are the lane lock holders, so their run.json
        # files are all we need to read. The old code read run.json for EVERY historical run
        # (156+ files) on every call — and /api/terminals polls this ~every 2.5s with the cache
        # TTL shorter than the poll, so it re-scanned the whole run history constantly (the ~0.4s
        # idle-CPU cost, 2026-07-21). With no live lock, fall back to the NEWEST few dirs for a
        # live-but-lockless (orphaned) run; never all history.
        live = [str(lk["run_id"]) for lk in runlock.live_locks().values()
                if lk and lk.get("run_id")]
        run_ids = live if live else sorted(runs.list_run_ids())[-3:]
    except Exception as exc:  # noqa: BLE001
        log.debug("loop_engine: train ownership unavailable (%s)", exc)
        return out
    for run_id in run_ids or []:
        try:
            data = runs.read_run(run_id) or {}
            if str(data.get("status") or "") not in LIVE_TRAIN_STATUSES:
                continue
            for pane_id in (data.get("panes") or {}).values():
                pane_id = str(pane_id or "")
                if pane_id:
                    out[pane_id] = "train"
        except Exception:  # noqa: BLE001
            continue
    return out


def _space_owned() -> dict[str, str]:
    """pane_id -> "space" for every node pane of every live Space Hub loadout."""
    out: dict[str, str] = {}
    try:
        from runtime.space_hub import space_hub_live_pane_ids  # lazy; file seam, never add-on code
        pane_ids = space_hub_live_pane_ids()
    except Exception as exc:  # noqa: BLE001 - a registry hiccup must never break a tick
        log.debug("loop_engine: Space Hub ownership unavailable (%s)", exc)
        return out
    for pane_id in pane_ids or []:
        try:
            pane_id = str(pane_id or "")
            if pane_id:
                out[pane_id] = "space"
        except Exception:  # noqa: BLE001 - one malformed id never hides the others
            continue
    return out


def owned_pane_ids(*, now: Optional[float] = None, force: bool = False) -> dict[str, str]:
    """``{pane_id: "crew"|"train"|"space"}`` for every registered pane of a LIVE run.

    Best-effort and TTL-cached; returns ``{}`` rather than raising if a registry cannot be read —
    the guard then falls back to the structural cwd signal alone, which is the safe direction for
    availability (a pane stays nudgeable) and is still correct for every worktree-based run.
    """
    global _cache
    now = time.time() if now is None else now
    if not force and _cache is not None and (now - _cache[0]) < CACHE_TTL_S:
        return _cache[1]
    owned: dict[str, str] = {}
    owned.update(_space_owned())
    owned.update(_train_owned())
    owned.update(_crew_owned())     # preserve crew/train tie priority; every owner excludes anyway
    _cache = (now, owned)
    return owned


def reset_cache() -> None:
    """Drop the memo (tests, and anything that changes a run's status and wants an immediate read)."""
    global _cache
    _cache = None
