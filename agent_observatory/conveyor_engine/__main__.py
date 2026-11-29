"""``python -m conveyor_engine`` — run ONE departure off the board (DRY-RUN by default).

Usage::

    python -m conveyor_engine --once [--live] [--lane N] [--train-dir PATH]
    python -m conveyor_engine --resume SLUG [--train-dir PATH]

* **DRY-RUN (default)** — the SAFE preview. Runs the REAL picker over the real (or
  ``--train-dir``) store, then prints the full departure PLAN: the picked card + every LOUD
  skip reason, the workspace plan (git-init vs worktree off HEAD), each role's resolved SETUP
  SEQUENCE, the briefing heads, and a ``DryRunTransport`` departure transcript. It makes **zero
  store writes, spawns no panes, creates no worktrees** — nothing on disk changes.
* ``--live`` — the real thing: mint a run id, prepare the ``.train-worktrees/<run_id>`` worktree
  (git-init a plain folder in place), write the run dir + briefings, ``depart`` the card
  (🚉→🚂), spawn the three panes with their setup sequences + briefings, then drive the loop to
  SHIPPED / terminal ⛔.
* ``--train-dir PATH`` sets ``OBSERVATORY_TRAIN_DIR`` for the process — the door T2d uses to
  point a worktree-run engine at the REAL board store (and tests use for a tmp store).
* ``--lane N`` (🛤) — depart lane N of the rail yard (default 1): its picker, its departure gate,
  its run lock. On a one-lane board lane 1 is the whole board, exactly as before lanes.
* ``--resume SLUG`` — RESUME the card's ENDED blocked run (:mod:`conveyor_engine.resume`): same
  run id, worktree, branch and still-alive panes, from the newest verdict / ruling in its log,
  driven in this process. Refused (exit 3, the rule that refused it) when it is not resumable.

``--once`` is currently the only cadence (a continuous poller lands in T3); it is accepted (and
implied) so the invocation reads intentionally.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from typing import Optional


def _set_train_dir(path: Optional[str]) -> None:
    if path:
        os.environ["OBSERVATORY_TRAIN_DIR"] = os.path.abspath(os.path.expanduser(path))


def _resolve_base_sha(repo_root: str, base_ref: str) -> str:
    """Best-effort SHA of the branch point (what SU diffs ``<base>...HEAD`` against)."""
    try:
        r = subprocess.run(["git", "-C", repo_root, "rev-parse", base_ref or "HEAD"],
                           capture_output=True, text=True, timeout=15, encoding="utf-8")
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return base_ref or "HEAD"


def _none_reason(cards: list, lane: int = 1) -> str:
    """Name WHY the picker returned no card, mirroring picker.pick_next's own rule order."""
    import train_store
    lanes = train_store.board_lanes()
    mine = [c for c in cards if train_store.card_lane(c, lanes) == lane]
    where = "board-wide" if lanes == 1 else f"on lane {lane}"
    in_progress = [c for c in mine if c.get("status") == "in_progress"]
    if in_progress:
        slug = in_progress[0].get("slug", "")
        waiting = sum(1 for c in mine if c.get("status") == "on_rails")
        note = ("No other cards waiting on rails." if not waiting else
                f"{waiting} card(s) waiting their turn on rails.")
        return f"{slug} is IN PROGRESS (1 card running, one-at-a-time {where}). {note}"
    if not any(c.get("status") == "on_rails" for c in mine):
        return f"no cards are on rails (🚉) waiting to depart{'' if lanes == 1 else ' on lane ' + str(lane)}."
    return "every ON RAILS card is track-frozen behind a blocked/in-progress card, or failed a precondition (see LOUD SKIPS above)."


# ------------------------------------------------------------------------ dry-run plan
def _print_dry_run(card, skipped, cards, lane: int = 1) -> int:
    # Imports are LOCAL so the module import (and the AST separation guard) stays cheap and the
    # env door (--train-dir) is set BEFORE train_store resolves any path.
    import train_store
    from . import briefings, landing, panes, repo_probe, runs
    from .loop import RunContext
    from . import settings as _settings

    role_order = runs.ROLE_KEYS                              # SU, CO, AU — the departure order

    print("=== conveyor_engine — DRY RUN (no store writes, no panes, no worktrees) ===")
    if skipped:
        print("\nLOUD SKIPS (eligible track, but not departure-ready):")
        for slug, reason in skipped:
            print(f"  ⚠ {slug}: {reason}")
    if card is None:
        print(f"\nNothing to depart: {_none_reason(cards, lane)}")
        return 0
    hold = landing.landing_hold(lane=lane)
    if hold is not None:
        # The gate would refuse this departure right now — say so in the PLAN, not only at --live.
        print(f"\nDEPARTURE GATE: 🛬 {landing.hold_line(hold)}")

    slug = card.get("slug", "")
    resolved = train_store._resolve_repo_path(card.get("repo_path") or "")
    kind = repo_probe.classify(resolved)
    would_be = runs.peek_next_run_id()                       # a preview: nothing is reserved
    branch = f"train/{would_be}"
    worktree = os.path.join(resolved, ".train-worktrees", would_be)
    merge_enabled = _settings.merge_on_pass_enabled()
    push_enabled = _settings.push_effective()

    print(f"\nPICKED: {slug} — {card.get('title', '')}")
    print(f"  track:     {card.get('track')}")
    print(f"  repo_path: {card.get('repo_path')}  →  {resolved}  ({kind})")
    print(f"  run id:    {would_be}   branch: {branch}   lane: {lane}")

    print("\nWORKSPACE PLAN:")
    if kind == repo_probe.GIT_ROOT:
        print(f"  existing git repo → add worktree {worktree} off HEAD on branch {branch}")
    elif kind == repo_probe.NON_GIT:
        print(f"  plain folder → git init IN PLACE (Holy rule, never the parent), then worktree "
              f"{worktree} on branch {branch}")
    else:
        print("  MISSING target — a real run would be refused by the picker preconditions")

    ctx = RunContext(run_id=would_be, run_dir=str(runs.run_dir(would_be)), workspace=worktree,
                     branch=branch, base="HEAD", repo_root=resolved, card_slug=slug, lane=lane)

    print("\nSETUP SEQUENCES (auto = omitted line):")
    loadout = card.get("loadout") or {}
    for role in role_order:
        print(f"  {panes.launch_sequence_line(role, loadout.get(role) or {})}")

    print(f"\nMERGE TOGGLE: {_settings.merge_summary_line(merge_enabled, push_enabled)}")

    print("\nBLOCKER ADJUDICATION (T4a): a BLOCKER: gets ONE SU adjudication turn — "
          "blocker-real → terminal ⛔ · blocker-overruled → ⛔→🚂 resume from the coder "
          "(max one overrule per run; timeout/unparseable = fail-safe terminal)")

    print("\nBRIEFING HEADS:")
    for role in role_order:
        head = briefings.render_for(role, card, ctx, merge_enabled=merge_enabled,
                                     push_enabled=push_enabled).splitlines()
        preview = [ln for ln in head if ln.strip()][:3]
        print(f"  [{role}] " + " ⏎ ".join(preview))

    print("\nDRY-RUN DEPARTURE TRANSCRIPT (DryRunTransport — zero ptyd calls):")
    transport = panes.DryRunTransport()
    panes.depart_panes(card, ctx, transport, briefing_for=briefings.briefing_pointer_fn(ctx))
    for line in transport.launch_sequence():
        print(f"  {line}")
    print("\n(dry run complete — the store, worktrees, and panes were untouched)")
    return 0


# --------------------------------------------------------------------------- live run
def _run_live(card, skipped, cards, lane: int = 1) -> int:
    from . import landing, runlock, runs
    from .departure import depart_and_run
    from .loop import SHIPPED

    if skipped:
        for slug, reason in skipped:
            print(f"⚠ loud-skip {slug}: {reason}", file=sys.stderr)
    if card is None:
        print(f"nothing to depart: {_none_reason(cards, lane)}", file=sys.stderr)
        return 0

    slug = card.get("slug", "")
    # THE DEPARTURE GATE — a manual departure is departed into the SAME observatory an autofeed
    # one is, so the landing hazard is identical: the shipped run's SU is about to deploy-restart
    # obs and would kill this run's engine. Refuse loudly; the card stays ON RAILS (and autofeed,
    # if armed, departs it by itself the moment the window clears).
    hold = landing.landing_hold(lane=lane)
    if hold is not None:
        print(f"REFUSING to depart {slug}: {landing.hold_line(hold)}", file=sys.stderr)
        return 3
    # T3: ONE live departure PER LANE across ALL drivers — refuse loudly rather than double-drive
    # against the observatory's own autofeed task (or another `--live` invocation).
    active = runlock.peek(lane)
    if active is not None:
        print(f"REFUSING to depart {slug}: a live run is already active on lane {lane} "
              f"(run {active.get('run_id')}, pid {active.get('pid')})", file=sys.stderr)
        return 3
    run_id = runs.new_run_id()
    # The SAME commitment the autofeed makes (:func:`departure.claim_card`): card, lane, the
    # departure gate (landings + a queued restart) re-checked and the lane lock taken as ONE step
    # under the inter-process board lock — this process cannot interleave with the observatory.
    from .departure import claim_card
    fresh, why = claim_card(slug, lane, run_id)
    if fresh is None:
        runs.release_run_id(run_id)
        print(f"REFUSING to depart {slug}: {why}", file=sys.stderr)
        return 3
    card = fresh
    try:
        print(f"departing {slug} as train run {run_id} on lane {lane}; driving the loop…")
        # The audit sink prints to the operator's terminal — a manual departure's pre-flight line
        # (update absorbed / departure refused, naming the screen) belongs on the screen they are
        # watching, not only in the observatory's log file.
        status, minted = depart_and_run(card, run_id, audit=lambda text: print(text), lane=lane)
        if minted is None:
            # A refusal BEFORE the run existed: the pre-flight, or the workspace prepare. `status`
            # is the "refused: …" string and already says which — do not put words in its mouth.
            print(f"REFUSING to depart {slug}: {status}", file=sys.stderr)
            return 2                                          # loud abort; card stays ON RAILS
        print(f"run {run_id} finished: {status}")
        return 0 if status == SHIPPED else 1
    finally:
        runlock.release(run_id, lane)


def _run_resume(slug: str) -> int:
    """``--resume SLUG``: claim (checks + the lane lock) and drive the resumed run to its end."""
    from . import resume
    from .loop import SHIPPED
    try:
        plan = resume.claim_resume(slug)
    except resume.ResumeRefused as exc:
        print(f"REFUSING to resume: {exc}", file=sys.stderr)
        return 3
    print(f"resuming {slug}: run {plan.run_id} on lane {plan.lane} at the "
          f"{plan.role} — from {plan.reason}; driving the loop…")
    status = resume.run_claimed(plan, audit=lambda text: print(text))
    print(f"run {plan.run_id} finished: {status}")
    return 0 if status == SHIPPED else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m conveyor_engine",
                                 description="Run one Crew Train departure off the board.")
    ap.add_argument("--once", action="store_true",
                    help="run a single departure (the only cadence in T2c; implied)")
    ap.add_argument("--live", action="store_true",
                    help="really depart (spawn panes + drive the loop); default is a dry run")
    ap.add_argument("--train-dir", default=None,
                    help="set OBSERVATORY_TRAIN_DIR for this process (point at a specific store)")
    ap.add_argument("--lane", type=int, default=1, choices=(1, 2, 3),
                    help="the rail-yard lane to depart (default 1; must be open on the board)")
    ap.add_argument("--resume", default=None, metavar="SLUG",
                    help="RESUME the card's ENDED blocked run on its own worktree/branch and "
                         "drive it here, in the foreground (what `trainctl resume` does inside "
                         "the observatory)")
    args = ap.parse_args(argv)

    _set_train_dir(args.train_dir)
    if args.resume:
        return _run_resume(args.resume)
    import train_store
    from . import picker

    lanes = train_store.board_lanes()
    if args.lane > lanes:
        print(f"lane {args.lane} is not open — the board runs {lanes} lane(s) "
              f"(trainctl lanes {args.lane} opens it)", file=sys.stderr)
        return 2
    cards = train_store.list_cards()
    card, skipped = picker.pick_next(cards, lane=args.lane, lanes=lanes)
    if args.live:
        return _run_live(card, skipped, cards, args.lane)
    return _print_dry_run(card, skipped, cards, args.lane)


if __name__ == "__main__":
    from common.stdio import utf8_stdio
    utf8_stdio()
    raise SystemExit(main())
