"""landing.py — the DEPARTURE GATE: no train leaves the rails while another one is LANDING.

THE BUG THIS EXISTS FOR (live, 2026-07-13). With autofeed ON and more than one sealed card
queued, every ship killed the next run BY CONSTRUCTION. The conveyor loop TERMINATES at ✅
SHIPPED and its driver releases the run lock right there — but the shipped run's SUPERVISOR is
still LANDING (merge → push → "DEPLOY-VERIFY: restart the ONE canonical live service"). The
next tick saw a free lock, departed the next card into the SAME observatory process, and then
the still-landing SU restarted that process — killing the new run's in-memory conveyor engine
before its first pane was even recorded. Run 0011 shipped 17:49:41 → 0012 departed 17:49 →
0011's SU restarted obs 17:51:18 → 0012 came back as ⛔ "orphaned by observatory restart".
Only hand-feeding cards one at a time had been hiding it.

THE GATE. A card may leave 🚉 ON RAILS only when NO other run is inside its LANDING WINDOW.
Applies to every departure surface — the autofeed tick AND a manual ``--live`` — because the
hazard is the observatory restart, not who typed the command.

THE LANDING WINDOW — **the panes are the window** (the operator's design: ONE timer, no new
knob). A shipped run is landing while its panes are still open; PANE AUTOCLOSE (Settings)
already owns the timer that closes them. So the window is open while ALL of:

1. the run's status is ``shipped`` OR still ACTIVE (``departing``/``running``) — a
   blocked/aborted run lands nothing. STATUS-BLIND BY DESIGN (live hole, 2026-07-19): a
   supervisor's deploy-restart lands BEFORE the conveyor stamps ``shipped`` — the SU merges,
   pushes and restarts the observatory while the run is still ``running``. The restart kills
   the run lock (dead pid) and the STARTUP ORPHAN SWEEP flips the card ⛔, which frees the
   picker's board-wide one-in-progress rule — and a gate that only reads ``shipped`` runs saw
   nothing landing. Run 0006's SU restarted at 09:39:18 → run 0007 departed 09:39:29 into the
   landing, 100s before 0006 was stamped. An ACTIVE run's open panes ARE a landing window,
   whatever the card or run status says.
2. for a ``shipped`` run: a parseable ``shipped_at`` stamp — an unstamped/legacy run.json is
   NEVER read as "landing" (fail-OPEN: an unreadable stamp must not freeze the board
   forever). An ACTIVE run has no stamp yet, by definition — see 4 for what bounds it.
3. a pane it recorded is still OPEN — i.e. recorded in ``panes``, NOT in ``panes_closed``, AND
   confirmed alive by ptyd itself (:func:`open_panes`, T4c below; NEVER the sweep's
   ``pending_close_roles``, whose retry budget is not evidence about a pane — see that
   function), and
4. for a ``shipped`` run: the PANE AUTOCLOSE ceiling has not passed
   (``now - shipped_at < autoclose_delay_minutes``) — the SAME timer the operator tunes in
   Settings § Pane autoclose, here as the FALLBACK CEILING so a landing that never finishes
   can never freeze the board forever. An ACTIVE run has NO ceiling — deliberately: it is the
   same open-ended hold the picker's one-in-progress rule already applies to a live run, and
   a ceiling anchored on run.json's mtime would have EXPIRED in the very incident this exists
   for (0006 ran 3h; its mtime predated the window). Its exits are all real evidence: the
   panes close (ptyd ground truth + self-heal), or the run reaches ``shipped`` (ceiling takes
   over) or ``blocked`` (no landing). A dead-engine run whose panes linger holds the rails
   until the operator acts on the ⛔ orphan card the sweep already raised LOUDLY — fail-SAFE,
   the bias this module is built on.

WHAT THE SUPERVISOR'S SIGN-OFF DOES — and does NOT do. ``bin/supervisor landed`` (the ``.landed``
marker) does NOT open this gate by itself: the rails open when the PANES ARE ACTUALLY CLOSED,
never merely because a marker exists (audit 2026-07-13_0014, auditor NEEDS_FIX #1 — a marker-only
release left SU/CO/AU open while the next card departed, which is precisely the state that
orphans a run). What the sign-off does is make the close HAPPEN EARLY: it tells
:func:`conveyor_engine.panes.sweep_shipped_panes` that the merge/push/deploy-restart it was
protecting is over, so the panes close on the next tick instead of at the ceiling — the gap
between trains becomes the ACTUAL landing time (~2-3 min), and THEN, because the panes are
recorded closed, this gate opens.

Consequence with ``crew_train.autoclose_panes`` **OFF** (the default): nothing ever closes a
pane, so the window can only end at the ceiling (4) — the next train waits out
``autoclose_delay_minutes``. That is the honest reading of "the gate shares that ONE timer": the
operator who keeps a shipped run's panes for inspection pays the ceiling between trains, and
tunes it with the one delay knob. It is fail-SAFE by construction — no train ever departs into a
landing — and Settings § Pane autoclose says so.

MOSTLY A READ: run.json + the Settings delay + (T4c) one ptyd existence check. The one write
:func:`open_panes` can make is its own self-heal — stamping ``panes_closed`` for a pane ptyd
proves is gone — never anything else (no store writes, no lock — the callers own those).

T4c — GROUND TRUTH FOR "IS THIS PANE REALLY OPEN". Recorded-but-not-``panes_closed`` used to be
the whole answer (see :func:`open_panes`'s lesson about the sweep's retry budget below), but that
record is written ONLY by the sweep's close call — so a pane that left ptyd any OTHER way (the
operator closed it by hand, the CLI crashed, the run's own engine died mid-run and never swept,
live runs 0007/0008 2026-07-14) stays "recorded open" forever, holding the rails for the full
ceiling over panes that no longer exist. ptyd is the ground truth for "does this session still
exist", and unlike the sweep's bookkeeping it is authoritative in the SAFE direction: asked and
answered, never inferred. So :func:`open_panes` now asks ptyd, ONCE per call (never once per
role — this runs on every autofeed/picker poll), whether each recorded-and-unclosed pane's
session still exists:

* GONE from ptyd  → the pane is closed. Self-heal ``panes_closed`` (:func:`runs.mark_pane_closed`)
  so the next call needs no probe, and stop holding on that role.
* PRESENT in ptyd → still open, exactly as before this change.
* the ptyd query itself FAILS (unreachable, bad response) → FAIL SAFE: every recorded-and-unclosed
  role counts as open, same as if ptyd had never been asked. An unreachable ptyd must never be the
  reason the rails open.

LANES (2026-10-02, the Crew Train lanes card). With 2–3 lanes a landing no longer holds the
WHOLE board by default — only what its restart could actually kill:

* **R2 — the observatory's own restart holds every lane.** While an observatory restart is
  QUEUED (:mod:`conveyor_engine.restart_queue`), or while a run whose card repo IS this
  observatory's repo is landing and the restart its landing will do has NOT happened yet (the
  observatory booted before the run shipped), no lane departs: that restart kills every lane's
  in-process engine.
* **R3 — every other landing holds only its OWN lane** — a run in another repo (its SU restarts
  some other service), or an observatory-repo run whose restart already happened (the process
  booted after its ``shipped_at``).

:func:`landing_hold` with ``lane=None`` keeps the board-wide reading (any landing holds); the
engine always asks with its lane. With the board at 1 lane every run rides lane 1, so a lane-1
question gets exactly the board-wide answer — today's behaviour.
"""
from __future__ import annotations

import os
import time
from typing import Optional

from observatory import ptyd_client

from . import runs, settings as _settings

#: The roles' log tokens, for a human-readable "panes still open: supervisor, coder" list.
_TOK = runs.ROLE_TOKEN


def _ceiling_s() -> float:
    """The landing window's ceiling in seconds — the ONE PANE AUTOCLOSE timer (Settings)."""
    return _settings.autoclose_delay_minutes() * 60.0


def _ptyd_live_ids() -> Optional[set]:
    """Session ids ptyd reports alive right now, or ``None`` iff the query itself failed.

    ONE call to :func:`observatory.ptyd_client.list_sessions_checked` — the surface the package
    already uses for session listing — no matter how many roles :func:`open_panes` is asked
    about, so a poll can never multiply into one ptyd hit per role. ``list_sessions`` (its
    plain sibling) folds "unreachable" and "genuinely zero sessions" into the same ``[]``; the
    ``_checked`` variant keeps them apart, which is the only way to fail SAFE here. The whole
    query — the call itself AND building the id set from its result — is wrapped in one catch:
    a raise from either must degrade to "query failed" (``None``), never escape into
    :func:`landing_hold`'s per-run loop, which would skip the whole run (fail-OPEN) instead of
    failing safe on just this check (audit 2026-07-14_0014, auditor NEEDS_FIX #1 — a malformed
    body's ``.json()`` raise used to do exactly that)."""
    try:
        sessions = ptyd_client.list_sessions_checked()
        if sessions is None:
            return None
        return {str(s.get("id") or "") for s in sessions if s.get("id")}
    except Exception:  # noqa: BLE001 — any failure here is "query failed", never a raise
        return None


def open_panes(data) -> list:
    """The roles of ``data``'s panes that are STILL OPEN: recorded panes MINUS ``panes_closed``,
    each then checked against ptyd's ground truth (T4c) and self-healed if ptyd says it's gone.

    Deliberately NOT :func:`conveyor_engine.panes.pending_close_roles` (audit 2026-07-13_0014,
    auditor NEEDS_FIX #2). That function answers a different question — "which panes should the
    sweep still TRY to close" — so it drops a role once the close has failed
    ``_MAX_CLOSE_ATTEMPTS`` times, i.e. exactly when the pane is known to be STILL OPEN and
    unclosable ("gave up… close the pane by hand"). Reusing it here turned three FAILED closes
    into "all panes closed" and opened the rails onto a live landing. Nothing here changes that:
    the sweep's retry bookkeeping still gets no vote — only ptyd's existence answer and the run's
    own ``panes_closed`` record do.

    ``panes_closed`` alone is only ever updated by the sweep's close call, so a pane that left
    ptyd any OTHER way (closed by hand, a crashed CLI, the run's engine dying mid-run without a
    sweep) stayed "recorded open" forever — the T4c bug this fixes. So a role recorded-and-not-
    yet-``panes_closed`` is no longer taken as open on faith: its session id is checked against
    ONE ptyd query (:func:`_ptyd_live_ids`) —

    * absent from ptyd  → really closed. Self-heal ``panes_closed`` (:func:`runs.mark_pane_closed`)
      and drop it from the result.
    * present in ptyd   → still open, unchanged from before.
    * the query FAILED  → FAIL SAFE: every recorded-and-unclosed role counts as open, exactly as
      if this check did not exist — an unreachable ptyd can never be the reason the rails open."""
    recorded = data.get("panes") if isinstance(data.get("panes"), dict) else {}
    closed = data.get("panes_closed") if isinstance(data.get("panes_closed"), dict) else {}
    candidates = [role for role in runs.SEAT_KEYS if recorded.get(role) and role not in closed]
    if not candidates:
        return []
    live_ids = _ptyd_live_ids()
    if live_ids is None:
        return candidates                    # ptyd unreachable — FAIL SAFE, hold on all of them
    run_id = str(data.get("run_id") or "")
    still_open = []
    for role in candidates:
        sid = str(recorded.get(role) or "")
        if sid in live_ids:
            still_open.append(role)
            continue
        if not run_id:
            still_open.append(role)          # nothing to self-heal against — stay safe, keep holding
            continue
        try:
            runs.mark_pane_closed(run_id, role)
        except Exception:  # noqa: BLE001 — a failed self-heal write must not open the rails on faith
            still_open.append(role)
    return still_open


def _recent_run_ids(now: float, ceiling_s: float) -> list:
    """Run ids that CAN be landing: run.json touched inside the ceiling, PLUS the newest runs.

    A cheap ``stat`` prefilter (no JSON parse) over a runs root that accumulates one dir per
    departure forever: a SHIPPED landing run's run.json was necessarily written at ✅ SHIPPED,
    i.e. within ``ceiling_s`` of now, so anything older cannot hold the rails. Fail-safe on a
    stat error: the run is KEPT (it gets parsed and judged properly by :func:`landing_hold`).

    The NEWEST TWO run ids are included UNCONDITIONALLY (2026-07-19): an ACTIVE run's landing
    window is status-blind and un-stamped, and its run.json mtime can be HOURS old (0006 ran
    3h between departure and ship — nothing writes run.json mid-run), so the mtime window
    alone would prefilter away exactly the run the gate exists to see. One departure at a
    time means the active run is necessarily the newest dir; two, not one, purely as
    belt-and-braces against the very overlap this gate prevents.

    LANES: with up to three trains running side by side an active run is no longer necessarily
    among the newest dirs (lane 1 can run for hours while lanes 2–3 ship several), so every run
    a LIVE lane lock holds is kept too, and the unconditional window grows to the newest four.
    """
    all_ids = runs.list_run_ids()
    newest = set(sorted(all_ids)[-4:])
    try:
        from . import runlock
        newest |= {str(lk.get("run_id")) for lk in runlock.live_locks().values()}
    except Exception:  # noqa: BLE001 — a lock read hiccup only narrows the belt-and-braces set
        pass
    out = []
    for run_id in all_ids:
        if run_id in newest:
            out.append(run_id)
            continue
        try:
            mtime = runs.run_json_path(run_id).stat().st_mtime
        except (OSError, ValueError):
            continue                        # no run.json at all → nothing to judge
        if (now - mtime) <= ceiling_s:
            out.append(run_id)
    return out


def _norm_path(p: str) -> str:
    try:
        return os.path.realpath(os.path.expanduser(str(p or "")))
    except (OSError, ValueError):
        return str(p or "")


def is_observatory_repo(repo_root: str) -> bool:
    """True iff ``repo_root`` is the repo this observatory runs from (its main checkout) — the
    one whose landing restarts THIS process."""
    if not repo_root:
        return False
    return _norm_path(repo_root) == _norm_path(str(runs._main_suite_root()))


def _restart_done(data: dict) -> bool:
    """Has the observatory restarted since this SHIPPED run's landing began? (R2/R3)

    True iff the observatory booted after ``shipped_at``. An unreadable stamp counts as NOT done
    (fail-safe: hold)."""
    from . import restart_queue
    ts = runs.parse_iso(data.get("shipped_at") or "")
    if ts is None:
        return False
    return restart_queue.observatory_boot_ts() > ts


def _clamp_lane(n: int, lanes: Optional[int]) -> int:
    top = lanes if isinstance(lanes, int) and lanes >= 1 else 3
    return n if 1 <= n <= top else 1


def _board_lanes() -> int:
    try:
        import train_store
        return train_store.board_lanes()
    except Exception:  # noqa: BLE001 — a board read hiccup reads as one lane (today's board)
        return 1


def landing_hold(now: Optional[float] = None, *, exclude: str = "",
                 lane: Optional[int] = None, lanes: Optional[int] = None) -> Optional[dict]:
    """The run whose LANDING WINDOW is holding the rails shut, or ``None`` when clear.

    ``exclude`` skips one run id (a caller re-checking its own run). Returns the NEWEST holding
    run as ``{run_id, card_slug, shipped_at, waiting_on, seconds_left, lane, scope}`` —
    ``waiting_on`` is the role-token list of panes still open, ``seconds_left`` the ceiling's
    remaining seconds for a shipped run, or ``None`` for an ACTIVE (``departing``/``running``)
    one, whose window has no ceiling (module header, 4). ``lane`` is the run's lane; ``scope``
    is ``"lane"`` (it holds only that lane, R3) or ``"all"`` (R2).

    ``lane`` (LANES): ask for ONE lane — a queued observatory restart holds it (``{kind:
    "restart", …}``), as does a landing on that lane or an observatory-repo landing whose restart
    has not happened (R2); any other landing holds only its own lane (R3). A run's lane is read
    against the board's lane count (``lanes``, read from the board when omitted): a lane above it
    reads as lane 1. ``lane=None`` keeps the board-wide answer (any landing holds).

    Never raises: any unreadable run is skipped (fail-OPEN — a corrupt run.json must not be able
    to freeze the whole board; the run lock and the picker's one-in-progress rule are still in
    force underneath this gate).
    """
    when = time.time() if now is None else now
    if lane is not None:
        try:
            from . import restart_queue
            pend = restart_queue.read_pending()
        except Exception:  # noqa: BLE001
            pend = None
        if pend:
            return {"kind": "restart", "run_id": str(pend.get("run_id") or ""),
                    "card_slug": str((runs.read_run(str(pend.get("run_id") or "")) or {}).get("card_slug") or "")
                    if pend.get("run_id") else "",
                    "shipped_at": "", "waiting_on": [], "seconds_left": None,
                    "lane": None, "scope": "all"}
        if lanes is None:
            lanes = _board_lanes()
    ceiling = _ceiling_s()
    if ceiling <= 0:
        return None                                  # autoclose delay 0 ⇒ no landing window at all
    for run_id in sorted(_recent_run_ids(when, ceiling), reverse=True):   # newest first
        if run_id == exclude:
            continue
        try:
            data = runs.read_run(run_id) or {}
            status = str(data.get("status") or "")
            # STATUS-BLIND (2026-07-19): shipped runs land, and so do ACTIVE ones — a run whose
            # SU is mid-landing (merge/push/deploy-restart) is still `running`; the restart it
            # fires wipes the run lock and orphan-flips the card, so THIS gate is the only
            # thing left standing between its landing and the next departure (module header).
            if status == "shipped":
                shipped_ts = runs.parse_iso(data.get("shipped_at") or "")
                if shipped_ts is None:
                    continue                         # unstamped/legacy run — never read as landing
                seconds_left = (shipped_ts + ceiling) - when
                if seconds_left <= 0:
                    continue                         # ceiling passed — a stuck landing never blocks
            elif status in ("departing", "running"):
                seconds_left = None                  # ACTIVE: panes are the WHOLE window — no
                                                     # stamp yet, no ceiling (module header, 4)
            else:
                continue                             # blocked/aborted — an ended run lands nothing
            run_lane = runs.run_lane(data)
            scope = "lane"
            if (status == "shipped" and is_observatory_repo(str(data.get("repo_root") or ""))
                    and not _restart_done(data)):
                scope = "all"                        # R2: its coming restart kills every lane.
                                                     # (An ACTIVE run's own lane is busy anyway;
                                                     # its SU's restart waits on landing-check.)
            if lane is not None and scope == "lane" and _clamp_lane(run_lane, lanes) != lane:
                continue                             # R3: another lane's landing — not ours
            still_open = open_panes(data)
            if not still_open:
                continue                             # every recorded pane is RECORDED CLOSED — the
                                                     # window is over. The ONLY early exit, and the
                                                     # only thing that reaches it is a real close
                                                     # (which a `.landed` sign-off makes happen
                                                     # early, via the sweep — see :func:`open_panes`).
            return {
                "run_id": run_id,
                "card_slug": str(data.get("card_slug") or ""),
                "shipped_at": str(data.get("shipped_at") or ""),
                "waiting_on": [_TOK.get(r, r) for r in still_open],
                "seconds_left": None if seconds_left is None else int(seconds_left),
                "lane": run_lane,
                "scope": scope,
            }
        except Exception:  # noqa: BLE001 — one unreadable run must never hold the whole board
            continue
    return None


def hold_line(hold: dict) -> str:
    """The LOUD one-liner every surface says when the gate holds (log · CLI · board · run log).

    Same spirit as the picker's loud-skip: name the run, name WHY, and name what ends it — a
    departure that silently does not happen is exactly the failure this whole gate is about.
    """
    if not hold:
        return ""
    if hold.get("kind") == "restart":
        return (f"holding: an observatory restart is QUEUED by run {hold.get('run_id', '?')} — "
                f"no train departs until it is done (it runs once no lane is departing or running)")
    open_panes = ", ".join(hold.get("waiting_on") or []) or "none recorded"
    left = hold.get("seconds_left")
    if left is None:                                 # an ACTIVE run's window — no ceiling to quote
        return (f"holding: run {hold.get('run_id', '?')} is still ACTIVE mid-landing "
                f"(panes still open: {open_panes}) — the next train departs once it ships and "
                f"its panes close")
    mins = max(0, int(left or 0) + 59) // 60
    return (f"holding: run {hold.get('run_id', '?')} is landing "
            f"(panes still open: {open_panes}) — the next train departs the moment its panes "
            f"close, or in ≤{mins} min at the PANE AUTOCLOSE ceiling")
