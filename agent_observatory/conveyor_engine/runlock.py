"""runlock.py — ONE live departure PER LANE across ALL drivers (T3: the loop_engine lesson).

Before T3 the only driver was a human running ``python -m conveyor_engine --once --live``;
now the observatory's OWN autofeed task can depart a card too. Without a lock a human could
run ``--live`` at the exact moment autofeed picks the same (or another) card and two drivers
would spawn panes for the SAME departure — the loop_engine double-drive lesson. This module
is the fix: a single atomic lock file per LANE — ``{pid, run_id, started, lane}`` — that
whichever driver departs a card on that lane must hold for the FULL run:

* lane 1 — ``train_runs/.active.json`` (today's name, unchanged)
* lane 2 — ``train_runs/.active.lane2.json``
* lane 3 — ``train_runs/.active.lane3.json``

Staleness is the ONLY reclaim path (no manual "force" flag): if the pid that holds the lock
is no longer alive, the lock is treated as free — the process that held it crashed or was
killed without releasing, and a dead process can never legitimately still be departing a
card. This also self-heals across an observatory restart: the STARTUP ORPHAN SWEEP
(:mod:`conveyor_engine.autofeed`) runs precisely because a restart drops any real lock the
old process held, so any card left ``in_progress`` with no valid lock is orphaned, not
merely paused.

``peek()`` with no lane answers "is ANY departure live" (lane 1 first) — the question every
non-engine reader asks (colour calibration, loop_engine ownership, the unstick button). The
engine itself always names its lane.

PURE + FILESYSTEM-ONLY: no store writes, no panes — just small JSON files under the same
``train_runs/`` root :mod:`conveyor_engine.runs` already uses (env-overridable there, so
tests get isolated lock files for free).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

from observatory.platform import pid_alive as _platform_pid_alive

from . import runs

#: Every lane a lock can exist for (the engine's hard ceiling; the board's count may be lower).
LANES = (1, 2, 3)


def _lane(lane) -> int:
    try:
        n = int(lane)
    except (TypeError, ValueError):
        return 1
    return n if n in LANES else 1


def lock_path(lane: int = 1) -> Path:
    """The lane's lock file, sibling to the per-run directories under ``train_runs/``."""
    n = _lane(lane)
    name = ".active.json" if n == 1 else f".active.lane{n}.json"
    return runs._runs_root() / name


def _pid_alive(pid: int) -> bool:
    """Liveness of the lock holder, via the platform seam (train card W4).

    Was ``os.kill(pid, 0)`` — a POSIX signal call used as a probe. The seam answers with
    psutil, which gives the same three outcomes (alive / dead / exists-but-another-user)
    on every OS. Same semantics, no signal.
    """
    return _platform_pid_alive(pid)


def _peek_lane(lane: int) -> Optional[dict]:
    p = lock_path(lane)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or "pid" not in data or "run_id" not in data:
        return None
    if not _pid_alive(data.get("pid")):
        return None
    data.setdefault("lane", _lane(lane))
    return data


def peek(lane: Optional[int] = None) -> Optional[dict]:
    """The live lock ``{pid, run_id, started, lane}`` of ``lane``, or ``None`` if absent/corrupt/stale.

    ``lane=None`` = ANY lane: the first live lock, lane 1 first. A STALE lock (dead pid) is
    reported as ``None`` — free — so callers never need a separate "is it stale" branch;
    :func:`acquire` reclaims it transparently.
    """
    if lane is not None:
        return _peek_lane(_lane(lane))
    for n in LANES:
        data = _peek_lane(n)
        if data is not None:
            return data
    return None


def live_locks() -> dict:
    """``{lane: lock}`` for every lane with a LIVE lock (empty when nothing is departing)."""
    out = {}
    for n in LANES:
        data = _peek_lane(n)
        if data is not None:
            out[n] = data
    return out


def claimed_by(card_slug: str) -> Optional[dict]:
    """The LIVE lock departing ``card_slug`` (any lane), or ``None`` — the card is not claimed."""
    if not card_slug:
        return None
    for data in live_locks().values():
        if str(data.get("card_slug") or "") == str(card_slug):
            return data
    return None


def lane_of(run_id: str) -> Optional[int]:
    """The lane whose LIVE lock holds ``run_id``, or ``None``."""
    for n, data in live_locks().items():
        if str(data.get("run_id")) == str(run_id):
            return n
    return None


def _write(p: Path, run_id: str, lane: int = 1, card_slug: str = "") -> bool:
    """Exclusive create — True on success, False iff the file already exists."""
    payload = json.dumps({"pid": os.getpid(), "run_id": str(run_id),
                          "started": time.time(), "lane": _lane(lane),
                          "card_slug": str(card_slug or "")}).encode("utf-8")
    try:
        fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    return True


def acquire(run_id: str, lane: int = 1, card_slug: str = "") -> bool:
    """Take ``lane``'s lock for ``run_id``. ``True`` on success, ``False`` if a LIVE run holds it.

    ``card_slug`` names the card the run departs: from this moment until the lock is released
    that card is CLAIMED — :func:`claimed_by` finds it, and the move/delete routes refuse it — so
    a card still 🚉 ON RAILS during its pre-flight can never be moved onto another lane and
    departed there a second time.

    A stale lock (dead pid) is reclaimed transparently: removed, then re-acquired. Not
    perfectly race-free against a concurrent acquire in another PROCESS at the exact same
    instant (a brief TOCTOU window around the reclaim) — acceptable here because the
    picker's one-in-progress-card-per-lane rule is the real safety net; this lock only closes
    the narrow window between "picker chose a card" and "the card's status flips".
    """
    p = lock_path(lane)
    p.parent.mkdir(parents=True, exist_ok=True)
    if _write(p, run_id, lane, card_slug):
        return True
    if _peek_lane(_lane(lane)) is not None:
        return False   # a live run genuinely holds it
    # stale — reclaim: remove, then one retry
    try:
        p.unlink()
    except FileNotFoundError:
        pass
    return _write(p, run_id, lane, card_slug)


def _read_raw(p: Path) -> Optional[dict]:
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def release(run_id: str, lane: Optional[int] = None) -> None:
    """Release the lock IFF it is still OURS (this pid + this run_id) — never someone else's.

    ``lane=None`` looks on every lane (a run id holds at most one). Safe to call
    unconditionally in a ``finally`` — a lock already gone, or held by a different pid/run_id
    (e.g. reclaimed as stale by another driver), is left alone.
    """
    for n in ((_lane(lane),) if lane is not None else LANES):
        p = lock_path(n)
        data = _read_raw(p)
        if data is None:
            continue
        if data.get("pid") == os.getpid() and str(data.get("run_id")) == str(run_id):
            try:
                p.unlink()
            except FileNotFoundError:
                pass


def clear_if_stale(lane: Optional[int] = None) -> bool:
    """Remove a lock FILE iff no LIVE process holds it — ``True`` iff a stale file was removed.

    ``lane=None`` clears every lane's stale file. :func:`peek` already REPORTS a dead-pid lock
    as free (so :func:`acquire` reclaims it on the next departure), but the file lingers on
    disk, and both inspection tooling and the operator's mental model read "a lock file exists"
    as "a run is departing". The ⟳ Restart-obs / unstick path clears a lock whose holder is gone
    so a stalled board shows no phantom departure. A LIVE holder is left strictly untouched —
    the safety this shares with :func:`peek`/:func:`acquire`."""
    removed = False
    for n in ((_lane(lane),) if lane is not None else LANES):
        p = lock_path(n)
        if not p.exists():
            continue
        if _peek_lane(n) is not None:
            continue                 # a live run genuinely holds it — never touch it
        try:
            p.unlink()
            removed = True
        except FileNotFoundError:
            pass
    return removed


def force_release(run_id: str) -> bool:
    """Release ``run_id``'s lock REGARDLESS of which pid holds it. True iff it was removed.

    The ⏹ STOP path, and ONLY that path. :func:`release` deliberately checks the pid so a
    ``finally`` can never drop a lock some other driver now owns — but that check is exactly
    what strands a stopped run: the holder is a LIVE pid (the observatory itself, or a
    ``--live`` process) whose loop thread is wedged mid-turn and will never reach its own
    ``finally``. Staleness cannot reclaim it either, because staleness means a DEAD pid. The
    lock then outlives the run forever and every future departure is refused — auto-feed
    re-armed and nothing moves, with no visible reason (live, 2026-07-20).

    Still scoped BY RUN ID (on whichever lane holds it): a lock belonging to a DIFFERENT run is
    left strictly alone, so a stop can only ever drop the lock of the run it just halted —
    never a bystander's, and never another lane's. The halted run's own ``release`` in its
    ``finally`` is a harmless no-op afterwards (the file is gone, and a re-acquired lock
    carries a different run_id so it is not matched)."""
    for n in LANES:
        p = lock_path(n)
        data = _read_raw(p)
        if data is None or str(data.get("run_id")) != str(run_id):
            continue
        try:
            p.unlink()
        except FileNotFoundError:
            return False
        return True
    return False
