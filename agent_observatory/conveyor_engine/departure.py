"""departure.py — ONE synchronous card departure, shared by ``--live`` and autofeed (T3).

Extracted from ``__main__._run_live`` (T2c) so the observatory's own autofeed supervisor
loop and the manual ``python -m conveyor_engine --once --live`` CLI run through the EXACT
SAME departure path — the only difference between a human-driven and a self-driven
departure is who called :func:`depart_and_run` and who held the :mod:`conveyor_engine.runlock`
around it. Neither caller re-implements workspace prepare / run-dir creation / pane
departure / loop-driving; they all live here, once.
"""
from __future__ import annotations

import logging
import subprocess
from typing import Callable, Optional

log = logging.getLogger(__name__)


def resolve_base_sha(repo_root: str, base_ref: str) -> str:
    """Best-effort SHA of the branch point (what SU diffs ``<base>...HEAD`` against)."""
    try:
        r = subprocess.run(["git", "-C", repo_root, "rev-parse", base_ref or "HEAD"],
                           capture_output=True, text=True, timeout=15, encoding="utf-8")
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return base_ref or "HEAD"


def claim_card(slug: str, lane: int, run_id: str) -> tuple:
    """THE DEPARTURE COMMITMENT — re-check everything that may forbid this departure and take
    ``lane``'s run lock naming the card, as ONE step under the board lock
    (``train_store.store_lock()`` — held across threads AND processes). Returns
    ``(card, "")`` on success, ``(None, reason)`` otherwise (nothing was claimed).

    Shared by BOTH drivers (the autofeed's :func:`autofeed.lane_tick` and ``--live``) because the
    things it serialises against live in other threads/processes too:

    * a card move / delete / lane-count change (they write under the same lock, and refuse a
      card a lock names) — so the card claimed is the card as it stands NOW: still 🚉 ON RAILS,
      on this lane, on a lane the board still runs, claimed by no other lane;
    * the DEPARTURE GATE (:func:`landing.landing_hold` for this lane) — re-checked here, not
      only before, so a landing or a QUEUED OBSERVATORY RESTART that appeared since stops it;
    * the queued restart's own commitment (:func:`restart_queue.service` decides "no lane is
      running → fire" under the same lock), so a restart can never fire between this check and
      the lock (R1), and no lane can claim once it is queued (R2)."""
    import train_store
    from . import landing, runlock
    with train_store.store_lock():
        fresh = train_store.read_card(slug)
        lanes = train_store.board_lanes()
        if fresh is None or fresh.get("status") != "on_rails":
            return None, "the card is no longer on rails"
        if lanes < lane or train_store.card_lane(fresh, lanes) != lane:
            return None, f"the card is no longer on lane {lane}"
        other = runlock.claimed_by(slug)
        if other is not None:
            return None, f"the card is departing on lane {other.get('lane', 1)}"
        hold = landing.landing_hold(lane=lane, lanes=lanes)
        if hold is not None:
            return None, landing.hold_line(hold)
        if not runlock.acquire(run_id, lane, card_slug=slug):
            return None, f"lane {lane}'s run lock is held by a live run"
        return fresh, ""


def depart_and_run(card: dict, run_id: Optional[str] = None,
                   on_event: Optional[callable] = None,
                   audit: Optional[Callable[[str], None]] = None,
                   lane: Optional[int] = None) -> tuple:
    """Prepare the workspace/run/panes for ``card`` and drive it to a terminal state.

    ``run_id`` is normally minted by the CALLER before this runs (so it can be recorded in
    the :mod:`conveyor_engine.runlock` lock file before any store write happens); a caller
    with no lock concerns (tests) may omit it and one is minted here.

    Returns ``(status, run_id)``:

    * ``status`` is the :class:`conveyor_engine.loop.ConveyorLoop` terminal string
      (``shipped``/``blocked``/``aborted``) on a real departure, or a ``"refused: <note>"``
      string when the PRE-FLIGHT refused or the workspace could not be prepared (the card
      stays ON RAILS — nothing was written to the board).
    * ``run_id`` is the id used, or ``None`` when the departure was refused before one was
      needed.

    ``on_event`` is forwarded to :class:`ConveyorLoop` as its event hook; when omitted this
    refreshes :mod:`conveyor_engine.status`'s ``train_status.json`` on every transition (the
    default a caller wants unless it has its own hook, e.g. a test's audit collector).
    ``audit`` receives the engine-log lines this function emits (the pre-flight outcome);
    it defaults to this module's logger, which is where the observatory's own log reads them.

    ``lane`` (🛤) is the lane the caller holds the run lock for; omitted, the card's own lane
    (``train_store.card_lane``) — lane 1 on a one-lane board. It is stamped on the card and on
    run.json, names the panes (``Train <lane> CO``) and picks the calibration slot.
    """
    import train_store
    from . import briefings, panel_error_antigravity as panel_error, panes, preflight, runs
    from . import settings_drift, status as _status, transitions, workspace
    from .loop import ConveyorLoop, LiveDriver, RunContext, rate_limit_popup_log_line
    from . import settings as _settings

    say = audit if audit is not None else (lambda text: log.info(text))
    slug = card.get("slug", "")
    lane = int(lane) if lane is not None else train_store.card_lane(card)

    # ✈ PRE-FLIGHT — FIRST, before the workspace, the run dir, the board, and above all before ANY
    # role pane is spawned. A codex-loadout card gets one scratch pane that absorbs a pending codex
    # update at a safe moment; a boot screen we cannot recognize refuses the departure right here,
    # where the card is still 🚉 ON RAILS and NOTHING has been written to the board. (Run
    # 2026-07-14_0004 died because a role pane, not a scratch pane, met that menu.)
    # ⚠ SETTINGS-DRIFT ALARM (2026-11-12): a READ-ONLY fingerprint of every loadout runtime's own
    # user settings, taken before anything is spawned. Each later stage (the pre-flight's scratch
    # panes, the CO's boot + setup) is compared against it; an unexplained change is said loudly.
    runtimes = [str((v or {}).get("agent") or "") for v in (card.get("loadout") or {}).values()]
    settings_seen = settings_drift.take(runtimes)
    flight = preflight.check_departure(card, audit=say)
    settings_now = settings_drift.take(runtimes)
    drift = settings_drift.drift_lines(settings_seen, settings_now, stage="the departure pre-flight",
                                       cwds=[_scratch_cwd()])
    settings_seen = settings_now
    for line in drift:
        say(line)
    if not flight.ok:
        # The refusal needs a surface the operator actually LOOKS at. A refused departure never
        # creates a run, so it has no run log to appear in — it goes in the one-slot departure-error
        # window /train renders (the same slot a model-picker miss uses). The next departure that
        # gets as far as spawning panes clears it (``panes.depart_panes`` → ``panel_error.clear``).
        panel_error.record(kind="preflight_failed", detail=" · ".join([flight.line(), *drift]),
                           role="", runtime=flight.runtime, model="", run_id="", lane=lane)
        if run_id:
            runs.release_run_id(run_id)              # the reserved (still empty) run dir goes back
        return (f"refused: {flight.line()}", None)   # loud abort; card stays ON RAILS

    resolved = train_store._resolve_repo_path(card.get("repo_path") or "")
    run_id = run_id or runs.new_run_id()
    plan = workspace.prepare(run_id, resolved)
    if not plan.is_worktree:
        runs.release_run_id(run_id)              # the reserved (still empty) run dir goes back
        return (f"refused: {plan.note}", None)   # loud abort; card stays ON RAILS

    def _default_on_event(_text: str) -> None:
        _status.write()

    hook = on_event or _default_on_event

    base = resolve_base_sha(plan.repo_root, plan.base_ref)
    runs.prepare_run(run_id, card_slug=slug, workspace=plan.path,
                     roles=card.get("loadout") or {}, status="departing",
                     branch=plan.branch, repo_root=plan.repo_root, lane=lane)
    # The run dir exists now, so the PASSING pre-flight's line can join the run's own log — the one
    # the operator reads on /train. (A REFUSAL never reaches here: there is no run to log it to, so
    # it goes to the engine log via ``say`` above, which is exactly where a refused departure lives.)
    runs.append_log(run_id, "conveyor", "system", flight.line())
    for line in drift:
        runs.append_log(run_id, "conveyor", "system", line)
    ctx = RunContext(run_id=run_id, run_dir=str(runs.run_dir(run_id)), workspace=plan.path,
                     branch=plan.branch, base=base, repo_root=plan.repo_root, card_slug=slug,
                     lane=lane)
    merge_enabled = _settings.merge_on_pass_enabled()
    push_enabled = _settings.push_effective()
    briefings.write_briefings(card, ctx, merge_enabled=merge_enabled, push_enabled=push_enabled)

    # THE CO's BOOT GATE runs BEFORE the board write (2026-11-12, the pop-up guard): spawn → boot
    # gate → setup lines → briefing, all while the card is still 🚉 ON RAILS. A pop-up the catalogue
    # does not let the train answer raises PopupRefused before anything is typed into it, and the
    # departure is REFUSED exactly like a pre-flight refusal: the card stays on the rails, the pane
    # is closed by its own id, the fresh worktree is removed, the screen is quoted on /train.
    panel_error.clear(lane)                  # a fresh departure on this lane — re-evaluate its slot
    transport = panes.LiveTransport()

    def _co_settings(handle, stage: str = "CO boot + setup") -> None:
        nonlocal settings_seen
        now = settings_drift.take(runtimes)
        for line in settings_drift.drift_lines(settings_seen, now, stage=stage,
                                               cwds=[handle.cwd]):
            drift.append(line)
            runs.append_log(run_id, "conveyor", "system", line)
            say(line)
        settings_seen = now

    def _log_co_boot_popups(handle) -> None:
        popper = getattr(transport, "pop_answered", None)
        if popper is None or handle is None:
            return
        ans = popper(handle.session_id)
        if not ans or not ans.get("answered"):
            return
        line = rate_limit_popup_log_line(
            "CO", card, ans["answered"], str(ans.get("screen") or ""),
            pre_screen=str(ans.get("pre_screen") or ""),
        )
        if line:
            runs.append_log(run_id, "conveyor", "system", line)
            hook(line)

    undelivered = None
    try:
        co = panes.spawn_and_brief_role("CO", card, ctx, transport,
                                        briefing_for=briefings.briefing_pointer_fn(ctx),
                                        after_setup=_co_settings)
    except panes.PopupRefused as exc:
        if not panes.is_not_delivered(exc):
            _log_co_boot_popups(exc.handle)
            # The settings are compared on THIS path too: a pop-up the CLI drew may already have
            # written something before the guard stopped the train (audit, rework #1).
            _co_settings(exc.handle, stage=f"CO boot (refused at {exc.stage})")
            return _refuse_on_popup(exc, run_id=run_id, plan=plan, lane=lane,
                                    transport=transport, say=say, drift=drift)
        # The CO's line was TYPED and pressed, and it is NOT DELIVERED (card 2026-11-28): this
        # is no refusal — the pane is alive and holds the train's own text. The run departs and
        # HOLDS on it at once (NOT DELIVERED); the operator rules, and the CO's setup goes on from
        # the step after the failed one (a setup step) or the pane counts as briefed (the brief).
        if exc.stage.startswith("setup"):    # the settings check after setup never ran
            _co_settings(exc.handle, stage=f"CO boot (not delivered at {exc.stage})")
        co, undelivered = exc.handle, exc
    _log_co_boot_popups(co)
    pane_handles = {"CO": co} if co is not None else {}
    runs.set_panes(run_id, {role: h.session_id for role, h in pane_handles.items()})
    try:
        transitions.depart(slug, run_id, lane=lane)          # 🚉 → 🚂 (stamps crew_id + lane)
    except transitions.ConveyorError as exc:
        # The card left the rails while its coder booted (the lane lock should make this
        # impossible). Never leave a briefed coder working for a card that is not departing.
        for h in pane_handles.values():
            try:
                transport.close(h)
            except Exception:  # noqa: BLE001
                log.warning("departure: closing the CO pane failed", exc_info=True)
        runs.append_log(run_id, "conveyor", "system", f"DEPARTURE ABANDONED — {exc}")
        runs.set_status(run_id, "aborted")
        return (f"refused: {exc}", run_id)
    if drift:
        # LOUD on the board too: the card's verdict line, and the /train error window.
        train_store.update_card(slug, verdict=train_store.clip_verdict(" · ".join(drift)))
        panel_error.record(kind="settings_drift", detail=" · ".join(drift), role="CO",
                           runtime="", model="", run_id=run_id, lane=lane)
    hook("departed")
    driver = LiveDriver(transport, pane_handles)
    # T4-STOP: the operator's ⏹ STOP writes ``.stop`` into this run dir; abort_check stats it
    # cheaply each poll so a STOP reaches the loop across the thread/process boundary. On abort
    # the loop terminal-blocks the card and returns, so the caller's finally releases the lock.
    try:
        status = ConveyorLoop(card=card, ctx=ctx, driver=driver, merge_enabled=merge_enabled,
                              transport=transport, pane_handles=pane_handles,
                              initial_hold=undelivered,
                              abort_check=lambda: runs.stop_requested(run_id),
                              abort_reason=lambda: runs.stop_reason(run_id),
                              on_event=hook).run()
    finally:
        # ⏹ Stop & CLEAR: the endpoint closed the panes recorded when it ran; one recorded after
        # (a judge still booting when the operator pressed it) is closed once the loop is out —
        # however it got out.
        if runs.clear_requested(run_id):
            panes.close_run_panes(run_id)
    hook("finished")
    return (status, run_id)


def _scratch_cwd() -> str:
    """The pre-flight's scratch cwd (a trust answer there records it — the train's own write)."""
    try:
        from .calibration import scratch_path
        return scratch_path()
    except Exception:  # noqa: BLE001
        return ""


def _refuse_on_popup(exc, *, run_id: str, plan, lane: int, transport, say,
                     drift: Optional[list] = None) -> tuple:
    """The CO's boot gate met a pop-up the train may not answer: refuse the departure, LOUDLY.

    Nothing was typed into the pop-up (PopupRefused is raised before that). The card was never
    moved — it stays 🚉 ON RAILS, like a pre-flight refusal. Cleanup, all targeted: the CO pane is
    closed by its own id, the fresh (clean) worktree and its branch are removed, the run is marked
    ``aborted`` with the reason in its log (so no gate waits on it), and the line — with the screen
    — goes to the engine log and the /train departure-error window."""
    from common.redact import redact
    from . import panel_error_antigravity as panel_error, runs, workspace
    # SAFETY (audit rework #4): the line quotes the pane's screen and goes to the run log and the
    # departure-error panel — both persisted; credential-shaped values out first
    line = redact(exc.line())
    try:
        runs.set_panes(run_id, {"CO": exc.handle.session_id})
        res = transport.close(exc.handle) or {}
        if res.get("ok") or "no such session" in str(res.get("error") or "").lower():
            runs.mark_pane_closed(run_id, "CO")
    except Exception:  # noqa: BLE001 — a failed close is reported, never fatal to the refusal
        log.warning("departure refusal: closing the CO pane failed", exc_info=True)
    runs.append_log(run_id, "conveyor", "system", f"DEPARTURE REFUSED — {line}")
    runs.set_status(run_id, "aborted")
    try:
        workspace.teardown(plan, keep_branch=False)
    except Exception:  # noqa: BLE001
        log.warning("departure refusal: worktree teardown failed", exc_info=True)
    panel_error.record(kind="popup_refused", detail=" · ".join([line, *(drift or [])]),
                       role="CO", runtime=exc.handle.runtime, model="", run_id=run_id, lane=lane)
    say(f"departure refused — {line}")
    return (f"refused: {line}", run_id)
