"""resume.py — the operator's two doors into a run that is waiting on them (HOLD / RESUME).

* :func:`rule_card` — ``trainctl rule <slug> "<text>"`` / ``POST /api/train/rule/<slug>``: append
  ONE ``OPERATOR RULING`` entry to the card's LAST run. A run HELD for the operator resumes on the
  driver's next poll (:meth:`conveyor_engine.loop.ConveyorLoop._hold_for_operator`); an ENDED
  blocked run keeps the ruling for a resume to continue from.
* :func:`switch_coder_card` — ``trainctl switch-coder <slug> "<reason>"`` /
  ``POST /api/train/switch-coder/<slug>``: the operator twin of ``bin/auditor switch-coder`` —
  append ONE ``CODER SWITCH`` entry (role ``operator``) to the card's live run, so its next coder
  step goes to the card's SECOND CODER (CO2). Refused without a CO2, on a second switch, and on a
  run that is over.
* :func:`claim_resume` + :func:`run_claimed` — ``trainctl resume <slug>`` /
  ``POST /api/train/resume/<slug>`` / ``python -m conveyor_engine --resume <slug>``: re-attach a
  driver to the card's LAST run when it ENDED blocked — same run id, worktree, branch and
  still-alive panes (a gone pane is re-spawned with its briefing) — and continue from the newest
  verdict / ruling in its log (:func:`plan_resume`). Never a new run or worktree, never another
  lane; anything not resumable is refused with the rule that refused it
  (:func:`check_resumable`).

Run 2026-10-18_0008 is why: its operator ruling landed in the log seven hours after the run had
ended, the still-alive SU pane read it and filed a NEEDS_FIX, and nothing routed it anywhere — no
loop was running. The card was landed by hand.

Pure engine-side logic: the routes in ``api/train.py`` only validate and delegate here (the
read-only startup self-check scans ``api/`` and refuses a route that writes).
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Optional

from observatory import normalize

from . import runs, sensing


class ResumeRefused(Exception):
    """A rule / resume request the run's state does not allow (the message says why)."""


def _last_run(slug: str) -> tuple:
    """``(card, run_id, run.json)`` of the card's LAST run, or raise :class:`ResumeRefused`."""
    import train_store
    card = train_store.read_card(slug)
    if card is None:
        raise ResumeRefused(f"no card {slug!r}")
    run_id = str(card.get("crew_id") or "").strip()
    if not run_id:
        raise ResumeRefused(f"{slug} has never departed — there is no run to rule on")
    data = runs.read_run(run_id)
    if data is None:
        raise ResumeRefused(f"{slug}'s last run {run_id} has no run.json "
                            f"({runs.run_json_path(run_id)})")
    return card, run_id, data


def rule_card(slug: str, text: str) -> dict:
    """Append the operator's ruling to ``slug``'s last run; say what happens next.

    Refused for a card that never ran, an empty ruling, or a run that already SHIPPED (nothing
    is left to rule on). Returns ``{run_id, status, entry, next}``."""
    if not (text or "").strip():
        raise ResumeRefused("an empty ruling — say what the operator decided")
    _card, run_id, data = _last_run(slug)
    status = str(data.get("status") or "")
    if status == "shipped":
        raise ResumeRefused(f"run {run_id} already SHIPPED — there is nothing left to rule on")
    entry = runs.append_operator_ruling(run_id, text if (text or "").lstrip().startswith(
        "OPERATOR RULING") else f"OPERATOR RULING ({slug}): {text}")
    if status == runs.HELD:
        to = str(runs.get_hold(run_id).get("to") or "CO")
        nxt = (f"run {run_id} is HELD — it resumes at the {runs.ROLE_TOKEN.get(to, to)} on the "
               f"engine's next poll, with this ruling verbatim")
    elif status == "blocked":
        nxt = (f"run {run_id} has ENDED blocked — `trainctl resume {slug}` continues it from "
               f"this ruling")
    else:
        nxt = f"run {run_id} is {status or 'unknown'} — the ruling is in its log for the roles to read"
    return {"run_id": run_id, "status": status, "entry": entry, "next": nxt}


def switch_coder_card(slug: str, reason: str) -> dict:
    """The OPERATOR switches ``slug``'s live run to its SECOND CODER (CO2).

    Appends exactly ``Operator (operator): CODER SWITCH: <reason>`` (under the run's own
    ``.train.lock``, like a ruling); the engine reads it from the log at the run's next coder
    step — or when the run resumes — so it is durable. The same refusals as the auditor's
    ``bin/auditor switch-coder``: an empty reason, a run whose card sets no CO2, a run that
    already switched (once per run), and a run that is over (shipped / orphaned). Returns
    ``{run_id, status, entry, next}``."""
    if not (reason or "").strip():
        raise ResumeRefused("an empty reason — say why the run switches coder")
    card, run_id, data = _last_run(slug)
    status = str(data.get("status") or "")
    if status in ("shipped", "orphaned"):
        raise ResumeRefused(f"run {run_id} is {status} — there is no live run to switch coder on")
    roles = data.get("roles") if isinstance(data.get("roles"), dict) else {}
    co2 = roles.get("CO2") or (card.get("loadout") or {}).get("CO2")
    if not co2:
        raise ResumeRefused(f"{slug}: run {run_id} has no second coder — the card's loadout sets "
                            f"no CO2 (`trainctl loadout {slug} CO2=agent:model:effort` before "
                            f"it departs)")
    prior = sensing.scan_coder_switch(runs.log_path(run_id))
    if prior is not None or data.get("coder_switch"):
        by = (prior or {}).get("role") or "the engine"
        raise ResumeRefused(f"{slug}: run {run_id} already switched to coder 2 (by the {by}) — "
                            f"a run switches coder once")
    entry = runs.append_operator_entry(run_id, f"CODER SWITCH: {' '.join(reason.split())}")
    if status in ("running", "departing", runs.HELD):
        nxt = (f"run {run_id} is {status} — its next coder step goes to coder 2 "
               f"({co2.get('agent', '?') if isinstance(co2, dict) else co2}); coder 1 is "
               f"stopped then")
    else:
        nxt = (f"run {run_id} is {status or 'unknown'} — the switch is in its log; "
               f"`trainctl resume {slug}` continues it on coder 2")
    return {"run_id": run_id, "status": status, "entry": entry, "next": nxt}


# =========================================================================== RESUME an ended run
#: The gate verdict kinds that send work back to the coder (``loop.run``'s non-PASS branch).
_TO_CODER = frozenset({"NEEDS_FIX", "FAIL", "REJECT"})


@dataclass
class ResumePlan:
    """Where an ended run continues, and everything the driver needs to continue it there."""
    card: dict
    run_id: str
    run: dict
    lane: int
    role: str                       # CO | AU | SU — the seat whose turn comes first
    note: str = ""                  # carried VERBATIM into that turn's prompt
    floor: Optional[int] = None     # that turn counts the role's entries from this log index
    reason: str = ""                # one line: what it resumes from
    overruled: bool = False         # the run already spent its ONE overrule (from its log)


def _git_ok(*argv: str) -> bool:
    try:
        return subprocess.run(["git", *argv], capture_output=True, text=True,
                              timeout=15, encoding="utf-8").returncode == 0
    except Exception:  # noqa: BLE001 — no git / a hung git reads as "not there"
        return False


def _git_out(*argv: str) -> str:
    """``git`` stdout, stripped — ``""`` on any failure (read-only queries only)."""
    try:
        r = subprocess.run(["git", *argv], capture_output=True, text=True, timeout=15, encoding="utf-8")
    except Exception:  # noqa: BLE001
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def _real(path: str) -> str:
    return os.path.realpath(os.path.expanduser(path)) if path else ""


def _workspace_mismatch(workspace: str, branch: str, repo_root: str) -> str:
    """Why ``workspace`` is NOT this run's own worktree on ``branch`` (``""`` when it is).

    The resume drives agents INTO this directory while telling them it is ``branch`` — so it must
    be exactly that: the top of a checkout (not a folder inside some other repo), belonging to the
    run's repository (``repo_root``'s git common dir), with ``branch`` checked out. A detached HEAD,
    a switched branch or a replaced directory is refused; nothing is checked out or created."""
    top = _git_out("-C", workspace, "rev-parse", "--show-toplevel")
    if not top or _real(top) != _real(workspace):
        return f"{workspace} is not the top of a git worktree (git sees {top or 'none'})"
    common = _git_out("-C", workspace, "rev-parse", "--path-format=absolute", "--git-common-dir")
    repo_common = _git_out("-C", repo_root, "rev-parse", "--path-format=absolute",
                           "--git-common-dir")
    if not common or not repo_common or _real(common) != _real(repo_common):
        return (f"{workspace} belongs to another repository (git dir {common or 'none'}, the run's "
                f"repo {repo_root} uses {repo_common or 'none'})")
    head = _git_out("-C", workspace, "symbolic-ref", "--quiet", "--short", "HEAD")
    if not head:
        return f"{workspace} has a detached HEAD, not the run's branch {branch}"
    if head != branch:
        return f"{workspace} has {head} checked out, not the run's branch {branch}"
    return ""


def check_resumable(slug: str) -> tuple:
    """``(card, run_id, run.json, lane)`` iff ``slug``'s LAST run may be resumed right now, else
    raise :class:`ResumeRefused` naming exactly which rule refused it:

    * the run ENDED blocked (run.json ``blocked``; the card ⛔) — a held run is ruled on, a
      running one is already driven, a shipped/orphaned one is over;
    * its worktree and its branch still exist (a resume never creates either);
    * its lane is free (no live lane lock — one driver per lane);
    * no observatory restart is pending or about to fire on that lane (it would kill the
      driver this starts)."""
    import train_store
    from . import landing, restart_queue, runlock
    card, run_id, data = _last_run(slug)
    status = str(data.get("status") or "")
    if status != "blocked":
        why = {runs.HELD: "it is HELD for the operator — rule on it with `trainctl rule`; it "
                          "resumes by itself",
               "running": "it is still running — its driver is alive",
               "departing": "it is still departing",
               "shipped": "it already SHIPPED",
               "orphaned": "it was orphaned by an observatory restart mid-turn (the human "
                           "decides; re-rail the card for a fresh run)"}.get(status, "")
        raise ResumeRefused(f"{slug}: run {run_id} is not resumable — run.json status is "
                            f"{status or 'unknown'!r}, only an ENDED blocked run resumes"
                            + (f" ({why})" if why else ""))
    if card.get("status") != "blocked":
        raise ResumeRefused(f"{slug}: the card is {card.get('status')!r}, not ⛔ blocked — it has "
                            f"left run {run_id} behind")
    if data.get("reaped_at"):
        raise ResumeRefused(f"{slug}: run {run_id}'s worktree and branch were reaped at "
                            f"{data['reaped_at']} — nothing to resume on")
    workspace = str(data.get("workspace") or "")
    if not workspace or not os.path.isdir(workspace) or not _git_ok(
            "-C", workspace, "rev-parse", "--is-inside-work-tree"):
        raise ResumeRefused(f"{slug}: run {run_id}'s worktree is gone ({workspace or 'none recorded'})"
                            f" — a resume never creates a new one; re-rail the card instead")
    branch = str(data.get("branch") or "")
    repo_root = str(data.get("repo_root") or "") or workspace
    if not branch or not _git_ok("-C", repo_root, "rev-parse", "--verify", "--quiet",
                                 f"refs/heads/{branch}"):
        raise ResumeRefused(f"{slug}: run {run_id}'s branch is gone ({branch or 'none recorded'} "
                            f"in {repo_root}) — a resume never creates a new one")
    why = _workspace_mismatch(workspace, branch, repo_root)
    if why:
        raise ResumeRefused(f"{slug}: run {run_id}'s worktree is not its own any more — {why}; a "
                            f"resume never checks anything out — restore it, or re-rail the card")
    lanes = train_store.board_lanes()
    lane = runs.run_lane(data)
    if lane > lanes:
        raise ResumeRefused(f"{slug}: run {run_id} rode lane {lane}, which the board no longer "
                            f"runs ({lanes} lane(s)) — `trainctl lanes {lane}` reopens it")
    card_lane = train_store.card_lane(card, lanes)
    if card_lane != lane:
        raise ResumeRefused(f"{slug}: the card is on lane {card_lane} now, but run {run_id} rode "
                            f"lane {lane} — a resume never drives another lane; move the card back "
                            f"to lane {lane} (or re-rail it for a fresh run)")
    busy = runlock.peek(lane)
    if busy is not None:
        raise ResumeRefused(f"{slug}: lane {lane} is busy — run {busy.get('run_id')} (pid "
                            f"{busy.get('pid')}) holds its lock; resume once the lane is free")
    other = next((c for c in train_store.list_cards() if c.get("status") == "in_progress"
                  and train_store.card_lane(c, lanes) == lane), None)
    if other is not None:
        raise ResumeRefused(f"{slug}: lane {lane} is busy — {other.get('slug')} is IN PROGRESS on it")
    pend = restart_queue.read_pending()
    if pend:
        raise ResumeRefused(f"{slug}: an observatory restart is pending (queued by run "
                            f"{pend.get('run_id')}) — it would kill the resumed driver; resume "
                            f"after it has run")
    hold = landing.landing_hold(lane=lane, lanes=lanes, exclude=run_id)
    if hold is not None:
        raise ResumeRefused(f"{slug}: lane {lane} is {landing.hold_line(hold)}")
    return card, run_id, data, lane


#: The engine's own line when it ACCEPTS an overrule (:meth:`loop.ConveyorLoop._adjudicate_blocker`).
_OVERRULE_ACCEPTED = "SU overruled the blocker"


def overrule_spent(run_id: str) -> bool:
    """True iff this run's ONE overrule is already spent (MAX ONE per RUN — a resume continues
    the same run, so it inherits it; a HOLD never spends it).

    Read from the run's own log, the durable record: the engine's acceptance line, OR any
    supervisor ``ADJUDICATION: OVERRULED`` entry at all. The second half is deliberately
    conservative — a stray OVERRULED the engine never acted on (a duplicate, one filed after a
    terminal block) still counts, because erring this way can only cost a run an overrule, never
    hand it a second one."""
    for e in sensing.entries_after(runs.log_path(run_id), -1):
        if e["role"] == "system" and e["text"].startswith(_OVERRULE_ACCEPTED):
            return True
        if e["role"] == "supervisor" and sensing.parse_adjudication(e["text"]) == "OVERRULED":
            return True
    return False


def plan_resume(card: dict, run_id: str, data: dict, lane: int) -> ResumePlan:
    """Where the run continues: from the NEWEST actionable entry in its log.

    * a gate ``NEEDS_FIX``/``FAIL`` (the SU's, or an AU's that never got its rework) → a CO turn
      carrying that verdict verbatim;
    * an ``OPERATOR RULING`` the run never consumed → the role its HOLD named (default CO), with
      the ruling verbatim — exactly decision 3's resume;
    * nothing actionable (the run ended on a blocker, a timeout, a PASS that never shipped…) →
      an SU turn: "re-check and file your verdict".

    "Newest" is by log position over gate verdicts, operator rulings, blockers and SU
    adjudications, so a verdict the run already moved past (a later blocker ended it) is not
    replayed. A ruling at or before the HOLD record's ``ruling_index`` was already delivered."""
    plan = _plan(card, run_id, data, lane)
    plan.overruled = overrule_spent(run_id)
    return plan


def _plan(card: dict, run_id: str, data: dict, lane: int) -> ResumePlan:
    log = runs.log_path(run_id)
    hold = data.get("hold") if isinstance(data.get("hold"), dict) else {}
    consumed = int(hold.get("ruling_index", -1)) if str(hold.get("ruling_index", "")).lstrip(
        "-").isdigit() else -1
    # SECOND CODER: once the engine has acted on a CODER SWITCH (run.json ``coder_switch``), coder
    # 1 is retired — exactly as the live loop mutes it (``ConveyorLoop._muted_roles``), none of its
    # entries after the switch may steer where the run resumes (a late BLOCKER must not turn a
    # pending NEEDS_FIX into "nothing actionable"). Coder 2's own entries count as usual.
    switch = data.get("coder_switch") if isinstance(data.get("coder_switch"), dict) else {}
    try:
        muted_after = int(switch["index"]) if switch else None
    except (KeyError, TypeError, ValueError):
        muted_after = -1                      # a malformed record still retires coder 1 wholesale
    events = []
    for e in sensing.entries_after(log, -1):
        text = e["text"]
        if (muted_after is not None and e["role"] == runs.ROLE_TOKEN["CO"]
                and e["index"] > muted_after):
            continue                          # a retired coder 1 routes nothing
        if e["role"] in ("auditor", "supervisor"):
            kind = normalize._verdict_kind(text)  # noqa: SLF001 — the one verdict parser
            if kind is not None and kind != "QUESTION":
                events.append(("verdict", kind, e))
                continue
        if sensing.is_operator_ruling(text) and e["role"] == "operator":
            events.append(("ruling", "", e))
        elif sensing.is_blocker_entry(text):
            events.append(("blocker", "", e))
        elif e["role"] == "supervisor" and sensing.parse_adjudication(text):
            events.append(("adjudication", sensing.parse_adjudication(text), e))
    newest = events[-1] if events else None
    rulings = [ev for ev in events if ev[0] == "ruling" and ev[2]["index"] > consumed]
    if newest is not None and newest[0] == "verdict" and newest[1] in _TO_CODER:
        e = newest[2]
        who = e["role"]
        extra = (" · An OPERATOR RULING is in the log too — read it with `status`."
                 if rulings else "")
        return ResumePlan(card=card, run_id=run_id, run=data, lane=lane, role="CO",
                          note=(f"RESUMED by the operator — the {who}'s verdict routes back to "
                                f"you: {e['text']}{extra}"),
                          floor=e["index"], reason=f"the {who}'s {newest[1]}")
    if newest is not None and newest[0] == "ruling" and rulings:
        to = str(hold.get("to") or "CO")
        # an ENGINE ERROR holds whichever role the train failed to drive -- the auditor too
        # (run 2026-11-18_0048: an AU hold resumed at the coder, which redid its turn first)
        to = to if to in ("CO", "AU", "SU") else "CO"
        text = " · ".join(ev[2]["text"] for ev in rulings)
        q = str(hold.get("question") or "")
        # an ENGINE ERROR's "question" is the guard's screen dump -- never pasted into a turn
        on = (" on the ENGINE ERROR (a train bug, now handled)" if hold.get("source") == "popup"
              else " on the NOT DELIVERED hold (the train's message had stayed in your input box)"
              if hold.get("source") == "not_delivered"
              else (f" on the HOLD ({q})" if q else ""))
        return ResumePlan(card=card, run_id=run_id, run=data, lane=lane, role=to,
                          note=(f"RESUMED by the operator — the OPERATOR ruled{on}; follow this "
                                f"ruling verbatim: {text}"),
                          floor=rulings[-1][2]["index"], reason="an OPERATOR RULING")
    return ResumePlan(card=card, run_id=run_id, run=data, lane=lane, role="SU",
                      note=("RESUMED by the operator — the run had ENDED blocked with nothing "
                            "actionable after it. Re-check the branch against the whole goal "
                            "and file your verdict."),
                      floor=None, reason="nothing actionable — an SU re-check")


def claim_resume(slug: str) -> ResumePlan:
    """THE RESUME COMMITMENT: re-check resumability and take the run's lane lock as ONE step
    under the board lock (``train_store.store_lock()`` — held across threads AND processes,
    exactly like :func:`departure.claim_card`), so no departure, other resume, card move or
    queued restart can slip in between. Raises :class:`ResumeRefused`; on success the caller
    OWNS the lane lock (``runlock.release(plan.run_id, plan.lane)`` in its ``finally``)."""
    import train_store
    from . import runlock
    with train_store.store_lock():
        card, run_id, data, lane = check_resumable(slug)
        if not runlock.acquire(run_id, lane, card_slug=slug):
            raise ResumeRefused(f"{slug}: lane {lane}'s run lock is held by a live run")
    return plan_resume(card, run_id, data, lane)


def attach_panes(plan: ResumePlan, *, live_ids=None) -> dict:
    """``{role: PaneHandle}`` for the run's recorded panes that are STILL ALIVE (and not recorded
    closed). ``live_ids`` is the set of live pane ids (default: the ptyd listing). A pane that is
    gone is simply absent — the loop's lazy-spawn path re-spawns it with its briefing.

    After a CODER SWITCH (run.json ``coder_switch``) coder 1's pane is never re-attached: it was
    stopped at the switch and is skipped for the rest of the run — the coder seat is CO2's."""
    from . import panes
    recorded = plan.run.get("panes") if isinstance(plan.run.get("panes"), dict) else {}
    closed = plan.run.get("panes_closed") if isinstance(plan.run.get("panes_closed"), dict) else {}
    if live_ids is None:
        from observatory import holo_terminal
        try:
            live_ids = {p.get("pane_id") for p in holo_terminal.list_panes()}
        except Exception:  # noqa: BLE001 — no listing: treat every pane as gone (re-spawned)
            live_ids = set()
    loadout = plan.card.get("loadout") or {}
    out = {}
    switched = bool(plan.run.get("coder_switch"))
    for role, sid in recorded.items():
        if role in closed or not sid or sid not in live_ids:
            continue
        if switched and role == "CO":
            continue                         # coder 1 was switched out — never routed again
        out[role] = panes.PaneHandle(role=role, runtime=str((loadout.get(role) or {}).get("agent")
                                                            or ""),
                                     session_id=str(sid), cwd=str(plan.run.get("workspace") or ""))
    return out


def context_for(plan: ResumePlan):
    """The run's :class:`loop.RunContext`, rebuilt from run.json (the run never moved)."""
    from .loop import RunContext
    data = plan.run
    return RunContext(run_id=plan.run_id, run_dir=str(runs.run_dir(plan.run_id)),
                      workspace=str(data.get("workspace") or ""),
                      branch=str(data.get("branch") or ""), base="",
                      repo_root=str(data.get("repo_root") or ""), card_slug=plan.card.get("slug", ""),
                      lane=plan.lane)


def drive(plan: ResumePlan, *, driver, transport=None, pane_handles=None, sensor=None,
          clock=None, sleep=None, on_event=None, merge_enabled: Optional[bool] = None) -> str:
    """Re-attach a driver to the claimed run and walk it to a terminal state.

    ⛔ → 🚂, run.json ``running``, one log line saying what it resumes from, then
    :meth:`loop.ConveyorLoop.resume` at ``plan.role``. Same run id, worktree, branch and panes;
    never a new run. Returns the loop's terminal status. The caller holds (and releases) the
    lane lock :func:`claim_resume` took."""
    import time as _time
    from . import settings as _settings, transitions
    from .loop import ConveyorLoop
    slug = plan.card.get("slug", "")
    ctx = context_for(plan)
    # the SEAT the resumed step runs in: after a coder switch the coder step is coder 2's
    seat = "CO2" if plan.role == "CO" and plan.run.get("coder_switch") else plan.role
    if runs.clear_stop_markers(plan.run_id):
        runs.append_log(plan.run_id, "conveyor", "system",
                        "the earlier ⏹ STOP's markers are cleared — the operator resumed the run")
    transitions.auto_return(slug)                            # ⛔ → 🚂
    _set_verdict(slug, f"RESUMED by the operator at the {runs.ROLE_TOKEN[seat]} — from "
                       f"{plan.reason}")
    runs.append_log(plan.run_id, "conveyor", "system",
                    f"RESUMED by the operator — run {plan.run_id} continues on its own worktree "
                    f"{ctx.workspace} (branch {ctx.branch}) at the {runs.ROLE_TOKEN[seat]}, "
                    f"from {plan.reason}; panes re-attached: "
                    f"{', '.join(sorted(pane_handles or {})) or 'none (re-spawned as needed)'}")
    if on_event:
        on_event("resumed")
    eng = ConveyorLoop(card=plan.card, ctx=ctx, driver=driver, sensor=sensor,
                       clock=clock or _time.time, sleep=sleep or _time.sleep,
                       merge_enabled=(_settings.merge_on_pass_enabled() if merge_enabled is None
                                      else merge_enabled),
                       abort_check=lambda: runs.stop_requested(plan.run_id),
                       abort_reason=lambda: runs.stop_reason(plan.run_id),
                       on_event=on_event, transport=transport, pane_handles=pane_handles)
    return eng.resume(plan.role, plan.note, plan.floor, overruled=plan.overruled)


def _set_verdict(slug: str, text: str) -> None:
    import train_store
    train_store.update_card(slug, verdict=train_store.clip_verdict(text))


def run_claimed(plan: ResumePlan, *, audit=None) -> str:
    """The LIVE resume of a claimed plan: real transport, re-attached panes, the status-file hook
    — then release the lane lock however it ends. What ``POST /api/train/resume`` runs off-thread
    and ``python -m conveyor_engine --resume`` runs in the foreground."""
    from . import panes, runlock, status as _status
    from .loop import LiveDriver
    say = audit or (lambda _t: None)
    try:
        transport = panes.LiveTransport()
        handles = attach_panes(plan)
        driver = LiveDriver(transport, handles)
        say(f"resume: {plan.card.get('slug')} run {plan.run_id} on lane {plan.lane} at the "
            f"{runs.ROLE_TOKEN[plan.role]} ({plan.reason})")
        status = drive(plan, driver=driver, transport=transport, pane_handles=dict(handles),
                       on_event=lambda _t: _status.write())
        if runs.clear_requested(plan.run_id):
            panes.close_run_panes(plan.run_id)
        say(f"resume: run {plan.run_id} finished: {status}")
        return status
    finally:
        runlock.release(plan.run_id, plan.lane)
        _status.write()
