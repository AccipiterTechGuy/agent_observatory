"""autofeed.py — T3: the engine departs 🚉 ON RAILS BY ITSELF (toggle-armed, default OFF).

Before this module every departure needed a human running ``python -m conveyor_engine
--once --live``. :func:`autofeed_loop` is started from ``app.py``'s lifespan beside the
``loop_engine`` supervisor task (the SAME async pattern: sleep, tick off-thread, never die
on a tick error) and closes that gap: it notices 🚉 ON RAILS cards and departs them one at a
time, same-track chains flowing in order automatically while a frozen lane waits and other
lanes keep moving — the picker's existing 🎫 track-skip rule, now run continuously instead
of once per manual invocation.

This tick is ALSO the home of the DELAYED shipped-pane close (:func:`_autoclose_sweep`), for
the one reason that decided its ownership: the conveyor loop dies at ship, so nothing inside it
can wait ``crew_train.autoclose_delay_minutes`` before closing anything — and closing at ship
would race the supervisor's own ``git merge``/``git push``. This loop outlives every run, reads
settings per tick, and is gated by its OWN toggle (so it works with autofeed OFF too).

Every tick, in fail-safe order:

  0. **the delayed pane close** — close the panes of runs that shipped ≥ the delay ago
     (``crew_train.autoclose_panes``, default OFF ⇒ silent no-op). Independent of everything
     below it.
  1. **toggle OFF** (``crew_train.autofeed``, default OFF) → do nothing this tick.
  2. **a run lock is held** (this driver's own prior departure, OR a human's
     ``--live``) → do nothing; never race a live departure (:mod:`conveyor_engine.runlock`).
  3. else ask the picker for the next card.
  4. **THE DEPARTURE GATE** (:mod:`conveyor_engine.landing`) — another run is still inside its
     LANDING WINDOW (shipped, panes not yet closed) → the card stays 🚉 ON RAILS and the hold is
     announced LOUDLY, once. The lock is free at that moment (the loop releases it AT the ship)
     but the shipped run's SU is still merging/pushing and about to DEPLOY-RESTART the
     observatory — a card departed now would have its in-memory engine killed mid-run (live:
     run 0011 shipped → 0012 departed → 0011's SU restarted obs → 0012 orphaned ⛔). The gate
     re-checks every tick and departs BY ITSELF the moment the window clears.
  5. a card that clears the gate → mint a run id, acquire the lock, THEN drive the departure
     via :func:`conveyor_engine.departure.depart_and_run` — run SYNCHRONOUSLY inside
     ``asyncio.to_thread`` because :class:`ConveyorLoop` is sync by design (a single
     departure's three-role turn loop, not concurrent hub work).

Loud-skip reasons from the picker get exactly ONE audit line per DISTINCT skip-set (a card
passed over for a real, fixable reason — never sealed / no repo_path / repo path gone) —
never spammed every 5s tick; only when the set of skips actually changes.

The FIRST tick also runs the STARTUP ORPHAN SWEEP: any card ``in_progress`` while NO valid
run lock exists for its lane was orphaned by a restart or kill (the observatory died mid-run,
dropping its lock) — :func:`_orphan_sweep` blocks it loudly with a "human decides" verdict. It
NEVER auto-redeparts an orphan: fresh panes over unknown workspace/branch state is the human's
call, not the engine's.

🛤 LANES (2026-10-02). The board runs 1–3 lanes (``train/board.json`` ``lanes``), ONE train per
lane, through this ONE engine — each step above that is about a departure takes a lane number:

* :func:`housekeeping_tick` — the board-wide part (orphan sweep, delayed pane close, branch
  janitor, the QUEUED OBSERVATORY RESTART of :mod:`conveyor_engine.restart_queue`, the status
  heartbeat). Never blocked by a running train.
* :func:`lane_tick` — steps 1–5 for ONE lane: its own lock (``runlock`` per lane), the picker
  for that lane, the departure gate for that lane (R2/R3 in :mod:`conveyor_engine.landing`),
  then the departure itself, synchronously, in the calling thread.
* :func:`autofeed_loop` runs the housekeeping every interval and keeps ONE task per open lane,
  so a lane whose train is running (its task busy for hours) never stalls the others, and two
  lanes can depart in the same tick (two run ids — :func:`runs.new_run_id` reserves its dir).
* :func:`tick_once` — housekeeping + every open lane in turn, synchronously (tests, and the
  one-lane reading of the old single tick).

With the board at one lane, lane 1 is today's single tick: same lock file, same picker answer,
same gate.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, FrozenSet, Optional, Tuple

log = logging.getLogger(__name__)

DEFAULT_INTERVAL_S = 5.0

_NoopAudit: Callable[[str], None] = lambda text: None  # noqa: E731


@dataclass
class AutofeedState:
    """Per-process tick state — owned by the caller so tests get an isolated instance
    instead of sharing module globals across runs.

    ``sensor``/``transport`` are the DELAYED pane close's long-lived pair, built on first use
    and then REUSED every tick. The sensor must persist: "settled idle" means IDLE held for N
    seconds, so a sensor rebuilt each tick would have no history and would judge every pane
    busy forever — the close would never fire."""
    swept: bool = False
    last_skip_keys: FrozenSet[Tuple[str, str]] = field(default_factory=frozenset)
    sensor: Optional[object] = None
    transport: Optional[object] = None
    #: The run id whose LANDING WINDOW is currently holding the rails (the departure gate). Kept
    #: so the LOUD holding line is logged ONCE per hold, not every 5s tick — and so the "window
    #: clear" line fires exactly when it re-opens. (Lane 1; lanes 2–3 keep theirs in
    #: ``lane_holding``, as they keep their loud-skip sets in ``lane_skip_keys``.)
    holding_run: str = ""
    lane_holding: Dict[int, str] = field(default_factory=dict)
    lane_skip_keys: Dict[int, FrozenSet[Tuple[str, str]]] = field(default_factory=dict)


#: (The departure commitment and the queued restart's commitment are serialised by the BOARD
#: lock — ``train_store.store_lock()``, held across threads AND processes — inside
#: :func:`departure.claim_card` and :func:`restart_queue.service`.)


def _orphan_sweep(audit: Callable[[str], None]) -> None:
    """Block any ``in_progress`` card left behind by a restart/kill with no valid lock.

    Per lane: a card whose lane holds a LIVE lock (or whose run id a live lock names) is a
    genuinely active run — not orphaned — and is skipped. Never auto-redeparts; the card is
    left ⛔ for a human to inspect and decide."""
    import train_store
    from . import runlock, transitions

    live = runlock.live_locks()
    live_runs = {str(lk.get("run_id")) for lk in live.values()}
    for card in train_store.list_cards():
        if card.get("status") != "in_progress":
            continue
        lane = card.get("lane") if isinstance(card.get("lane"), int) else 1
        if lane in live or str(card.get("crew_id") or "") in live_runs:
            continue
        slug = card.get("slug", "")
        run_id = card.get("crew_id") or "(no run id recorded)"
        try:
            transitions.block(
                slug, f"orphaned by observatory restart (run {run_id}) — human decides")
            # …and END its run, as ⟳ unstick does: a run.json left `running` with its panes up is
            # read by the landing gate as a ceiling-less hold, so its lane would never depart
            # again (2026-10-02 run _0008, a `--live` driver that died after its SU's PASS).
            if card.get("crew_id"):
                from . import runs as _runs
                _runs.mark_orphaned(str(card["crew_id"]))
            audit(f"autofeed: orphan-swept {slug} (run {run_id}) — no active lock at startup")
        except Exception:  # noqa: BLE001 — one bad card must not stop the sweep
            log.exception("autofeed: orphan sweep failed for %s", slug)
    # A run HELD for the operator lives only as long as its driver: the loop polling for the
    # OPERATOR RULING died with the old process. End it ``blocked`` — exactly a terminal block,
    # and RESUMABLE (``trainctl resume``), which picks the ruling up whenever it is written.
    from . import runs as _runs
    for card in train_store.list_cards():
        run_id = str(card.get("crew_id") or "")
        if card.get("status") != "blocked" or not run_id or run_id in live_runs:
            continue
        slug = card.get("slug", "")
        try:
            if not _runs.end_dead_hold(run_id):
                continue
            question = str(_runs.get_hold(run_id).get("question") or "")
            train_store.update_card(slug, verdict=train_store.clip_verdict(
                f"WAITING FOR OPERATOR — the driver died while the run was held (observatory "
                f"restart); the run ended blocked. Rule with `trainctl rule {slug}`, then "
                f"`trainctl resume {slug}` continues it: {question}"))
            _runs.append_log(run_id, "conveyor", "system",
                             "the driver died while the run was HELD for the operator — run ended "
                             "blocked; `trainctl resume` continues it on this worktree")
            audit(f"autofeed: held run {run_id} ({slug}) lost its driver — ended blocked (resumable)")
        except Exception:  # noqa: BLE001 — one bad card must not stop the sweep
            log.exception("autofeed: dead-hold sweep failed for %s", slug)


def _autoclose_sweep(state: AutofeedState, audit: Callable[[str], None]) -> dict:
    """The DELAYED shipped-pane close, run every tick (the ONLY thing that closes panes now).

    Lives HERE, not in the conveyor loop, because the loop terminates the instant a run ships
    and so cannot wait out ``crew_train.autoclose_delay_minutes`` — while this tick outlives
    every run. Independent of ``crew_train.autofeed``: a run departed by hand
    (``--live``) must still get its panes closed, so this runs BEFORE the autofeed toggle
    check and is gated only by ``crew_train.autoclose_panes`` (default OFF ⇒ a silent no-op).

    The transport + sensor are built once and kept on ``state``
    (see :class:`AutofeedState`)."""
    from . import panes as _panes, sensing as _sensing, settings as _settings

    if not _settings.autoclose_panes_enabled():
        return {}
    if state.transport is None:
        state.transport = _panes.LiveTransport()
    if state.sensor is None:
        state.sensor = _sensing.ConveyorSensor()
    return _panes.sweep_shipped_panes(state.transport, state.sensor, audit=audit)


def _audit_skips(state: AutofeedState, skipped, audit: Callable[[str], None],
                 lane: int = 1) -> None:
    keys = frozenset((slug, reason) for slug, reason in (skipped or []))
    prev = state.last_skip_keys if lane == 1 else state.lane_skip_keys.get(lane, frozenset())
    if keys != prev:
        for slug, reason in sorted(keys):
            audit(f"autofeed: loud-skip {slug}: {reason}")
        if lane == 1:
            state.last_skip_keys = keys
        else:
            state.lane_skip_keys[lane] = keys


def _held_by_landing(state: AutofeedState, slug: str, audit: Callable[[str], None],
                     lane: int = 1, lanes: Optional[int] = None) -> bool:
    """THE DEPARTURE GATE — True iff a LANDING WINDOW holds ``slug`` on the rails of ``lane``.

    The shipped run's SU is still merging/pushing and, per its LANDING briefing, about to
    DEPLOY-RESTART the observatory — which would kill the engine of anything departed now
    (:mod:`conveyor_engine.landing`). So the card WAITS, loudly, and departs by itself the moment
    the window clears — i.e. the moment that run's PANES ARE CLOSED, which the autoclose sweep at
    the top of this same tick may well have just done (the SU's landing sign-off tells it to close
    them early). No operator, no re-seal. With lanes, a landing holds only its own lane unless it
    is an observatory restart that has not happened yet (R2/R3), and a QUEUED restart holds all.

    The hold line is logged ONCE per holding run, not once per 5s tick, exactly like the picker's
    loud-skip dedup; re-opening logs one line too, so the run log shows the gate opening and
    closing rather than a wall of repeats."""
    from . import landing

    held = state.holding_run if lane == 1 else state.lane_holding.get(lane, "")
    where = "" if lane == 1 else f"lane {lane}: "

    def _set(v: str) -> None:
        if lane == 1:
            state.holding_run = v
        else:
            state.lane_holding[lane] = v

    hold = landing.landing_hold(lane=lane, lanes=lanes)
    if hold is None:
        if held:
            audit(f"autofeed: {where}landing window clear — run {held}'s panes are closed; "
                  f"the rails are open")
            _set("")
        return False
    run_id = str(hold.get("run_id") or "") or "restart"
    if run_id != held:
        _set(run_id)
        audit(f"autofeed: {where}{landing.hold_line(hold)} · {slug} stays 🚉 ON RAILS")
    return True


def housekeeping_tick(state: AutofeedState, *, audit: Optional[Callable[[str], None]] = None) -> None:
    """The board-wide part of a tick — everything that is not a departure. Never raises out.

    The orphan sweep (first tick only), the DELAYED pane close, the branch janitor, and the
    QUEUED observatory restart (performed once no lane is departing or running — R1). Lives
    apart from the lanes so a running train (whose lane thread is busy for hours) never stops
    any of it."""
    audit = audit or _NoopAudit
    if not state.swept:
        try:
            _orphan_sweep(audit)
        except Exception:  # noqa: BLE001
            log.exception("autofeed: orphan sweep failed (continuing)")
        state.swept = True

    # The DELAYED pane close of ALREADY-shipped runs — gated by its OWN toggle
    # (crew_train.autoclose_panes), so it runs even while autofeed is OFF: a card the
    # human departed by hand still gets its panes closed. Never fatal to the tick.
    try:
        _autoclose_sweep(state, audit)
    except Exception:  # noqa: BLE001 — a close hiccup must not stop the dispatcher
        log.exception("autofeed: shipped-pane autoclose sweep failed (continuing)")

    # THE BRANCH JANITOR's per-ship hook (item 4: "no cron beyond the per-merge hook" —
    # this tick IS that hook). Ungated by crew_train.autoclose_panes (a worktree
    # accumulates regardless of whether the operator wants panes auto-closed); gated only
    # by the SAME landing-window timing the pane close uses, inside :func:`sweep_reap`
    # itself. Never fatal to the tick.
    try:
        from . import branch_janitor
        branch_janitor.sweep_reap(audit=audit)
    except Exception:  # noqa: BLE001 — a reap hiccup must not stop the dispatcher
        log.exception("autofeed: branch janitor reap sweep failed (continuing)")

    # THE QUEUED OBSERVATORY RESTART (R1): a supervisor whose landing-check said HOLD queued
    # it; it runs here once no lane is departing/running. Under the gate, so no lane can take
    # its lock between this check and the restart. Independent of the autofeed toggle.
    try:
        from . import restart_queue
        restart_queue.service(audit)             # commits under the inter-process board lock
    except Exception:  # noqa: BLE001
        log.exception("autofeed: queued-restart service failed (continuing)")


def lane_tick(state: AutofeedState, lane: int = 1, *,
              audit: Optional[Callable[[str], None]] = None) -> Optional[str]:
    """Steps 1–5 for ONE lane. Returns the departed run id, or ``None`` (toggle off, lane
    closed, lane lock held, nothing to pick, held by a landing / a queued restart, or lost an
    acquire race). The departure runs synchronously in the calling thread."""
    audit = audit or _NoopAudit
    from . import settings as _settings
    if not _settings.autofeed_enabled():
        return None

    import train_store
    lanes = train_store.board_lanes()
    if lane > lanes:
        return None                                       # the board does not run this lane

    from . import runlock
    if runlock.peek(lane) is not None:
        return None                                       # a live departure is already running

    from . import picker
    card, skipped = picker.pick_next(train_store.list_cards(), lane=lane, lanes=lanes)
    _audit_skips(state, skipped, audit, lane)
    if card is None:
        return None

    from . import runs as _runs
    slug = card.get("slug", "")
    # THE DEPARTURE GATE: never depart INTO a landing whose restart would kill this run. Asked
    # here first (AFTER the picker, so the LOUD hold line can name the waiting card), then again
    # inside the claim below, where it counts.
    if _held_by_landing(state, slug, audit, lane, lanes):
        return None
    run_id = _runs.new_run_id()
    # CLAIM THE CARD (:func:`departure.claim_card`): the card re-read, the departure gate
    # re-asked and the lane lock naming the card taken as ONE step under the inter-process board
    # lock — no move/delete/lane change, no other lane or --live driver, and no queued restart
    # can slip in between, and once the lock exists the card cannot be moved or claimed again.
    from .departure import claim_card
    fresh, why = claim_card(slug, lane, run_id)
    if fresh is None:
        _runs.release_run_id(run_id)
        return None                                       # card moved / gate shut / lost a race
    card = fresh

    from .departure import depart_and_run
    try:
        where = "" if lanes == 1 else f" on lane {lane}"
        audit(f"autofeed: departing {slug} as run {run_id}{where}")
        # `audit` is threaded in so the PRE-FLIGHT's outcome line (the one that says a codex
        # update was absorbed, or names the boot screen that refused the departure) lands in
        # the same engine log as every other autofeed line.
        status, minted = depart_and_run(card, run_id, audit=audit, lane=lane)
        if minted is None:
            _runs.release_run_id(run_id)                  # refused before the run existed
        audit(f"autofeed: run {run_id} finished: {status}")
    finally:
        runlock.release(run_id, lane)
    return run_id


def tick_once(state: AutofeedState, *, audit: Optional[Callable[[str], None]] = None) -> Optional[str]:
    """One synchronous tick: the housekeeping, then every open lane in turn. Returns the first
    departed run id, or ``None`` (toggle off, lock held, nothing to pick, or lost an acquire
    race). Fully synchronous and dependency-free beyond ``state`` + ``audit`` — the async
    :func:`autofeed_loop` runs the same two halves with one task per lane instead.

    ``train_status.json`` is rewritten EXACTLY ONCE per call, in a ``finally`` wrapping the
    WHOLE tick — the cheap heartbeat :mod:`conveyor_engine.status` promises applies on every
    exit path (toggle OFF, lock held, no eligible card, a lost acquire race), not just a
    real departure; ``last_updated`` is the only signal a polling supervisor has that the
    dispatcher is alive at all in the (default) idle/OFF state."""
    from . import status as _status
    audit = audit or _NoopAudit
    try:
        housekeeping_tick(state, audit=audit)

        from . import settings as _settings
        if not _settings.autofeed_enabled():
            return None

        import train_store
        departed: Optional[str] = None
        for lane in range(1, train_store.board_lanes() + 1):
            rid = lane_tick(state, lane, audit=audit)
            departed = departed or rid
        return departed
    finally:
        _status.write()


def _open_lanes() -> list:
    """The lanes a departure task should run for this interval ([] while autofeed is OFF)."""
    from . import settings as _settings
    if not _settings.autofeed_enabled():
        return []
    import train_store
    return list(range(1, train_store.board_lanes() + 1))


async def _lane_runner(state: AutofeedState, lane: int, audit: Callable[[str], None]) -> None:
    try:
        await asyncio.to_thread(lane_tick, state, lane, audit=audit)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — one bad lane tick must not kill its lane
        log.exception("conveyor autofeed: lane %s tick failed (continuing)", lane)


def clear_departure_alerts_at_boot() -> int:
    """Empty every lane's "Departure needs calibration" slot when the observatory starts, and say
    how many were open. Each slot belongs to a departure of the process that just died; a lane
    that never departs again kept its alert across every restart (the operator, 2026-11-19: an
    18-hour-old lane-3 drift alert, from before its fix, re-appeared after each restart). A
    problem that is still real comes straight back: the next departure on that lane writes it
    again. Never raises."""
    from . import panel_error_antigravity as panel_error
    try:
        open_slots = [n for n in panel_error._LANES if panel_error.path(n).exists()]
        panel_error.clear()
    except Exception:  # noqa: BLE001 — boot housekeeping never blocks the autofeed
        log.exception("conveyor autofeed: clearing departure alerts at boot failed (continuing)")
        return 0
    if open_slots:
        log.info("conveyor autofeed: cleared departure alerts left by the last run on lane(s) %s",
                 ", ".join(map(str, open_slots)))
    return len(open_slots)


async def autofeed_loop(*, interval: float = DEFAULT_INTERVAL_S,
                        audit: Optional[Callable[[str], None]] = None) -> None:
    """Async tick loop for ``app._lifespan``. Never dies on a tick error (logs + continues),
    exactly the ``loop_engine.runner.supervisor_loop`` pattern this is wired in beside.

    Every ``interval``: the housekeeping (off-thread), the status heartbeat, then ONE task per
    open lane — a lane whose previous task is still running (its train is out) is left alone,
    so a stuck or long lane never stalls the others."""
    from . import restart_queue, status as _status
    audit = audit or (lambda text: log.info(text))
    state = AutofeedState()
    lane_tasks: Dict[int, asyncio.Task] = {}
    try:
        await asyncio.to_thread(restart_queue.stamp_boot)
    except Exception:  # noqa: BLE001
        log.exception("conveyor autofeed: boot stamp failed (continuing)")
    await asyncio.to_thread(clear_departure_alerts_at_boot)
    log.info("conveyor autofeed: started (interval=%.0fs)", interval)
    try:
        while True:
            try:
                await asyncio.sleep(interval)
                await asyncio.to_thread(housekeeping_tick, state, audit=audit)
                await asyncio.to_thread(_status.write)
                for lane in await asyncio.to_thread(_open_lanes):
                    task = lane_tasks.get(lane)
                    if task is None or task.done():
                        lane_tasks[lane] = asyncio.create_task(_lane_runner(state, lane, audit))
            except asyncio.CancelledError:
                log.info("conveyor autofeed: stopped")
                raise
            except Exception:  # noqa: BLE001 — one bad tick must not kill the loop
                log.exception("conveyor autofeed: tick failed (continuing)")
    finally:
        for task in lane_tasks.values():
            task.cancel()
