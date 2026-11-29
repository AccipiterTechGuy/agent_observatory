#!/usr/bin/env python3
"""scripts/branch_janitor.py — sweep MERGED ``crew/*`` / ``train/*`` branches + the worktree
backlog they leave behind.

THE RULE (the whole policy, one line): a branch may be deleted ONLY when its tip is an
ancestor of master (``git merge-base --is-ancestor``) — i.e. fully merged. Everything else —
unmerged, checked out in a worktree, the current branch, not a crew/train name — is left
strictly alone. "master" counts as this checkout has it OR as pushed to origin
(``refs/remotes/origin/<master>``): a supervisor that merges in a side worktree and pushes
leaves the local branch behind (run 2026-10-20_0003).

Scope: local branches matching ``crew/*`` / ``train/*`` ONLY. Never any other branch name,
never the current branch, never a branch checked out in ANY worktree (skipped + reported, not
deleted — a live pane may be sitting in it). DRY-RUN by default; pass ``--apply`` to actually
delete/remove anything. A summary (deleted / kept-unmerged / skipped-worktree, worktrees
removed / reported) is always printed, dry-run or not.

Worktree janitor (the 77G lesson, 2026-07-18: 44 accumulated ``.train-worktrees/`` dirs / 77G
until a manual sweep, because nothing ever tore them down). A ``.train-worktrees/<run_id>``
dir is safe to remove once its run SHIPPED (the checkout goes; an unmerged branch, if any,
survives the removal untouched — this tool only ever deletes a branch under THE RULE above,
never as a side effect of a worktree removal). A run that is blocked / still running / has no
readable run.json is REPORT-ONLY, never removed — it may hold unmerged work; that is an
operator decision, not this tool's. ``.crew-worktrees/`` is report-only in this tool entirely
(open panes may sit in them).

Standalone by design: stdlib only, no ``agent_observatory`` import — mirrors
``conveyor_engine/workspace.py``'s own precedent of duplicating the small git surface rather
than dragging a top-level tool through the observatory's full (FastAPI-sized) import chain.
The per-ship engine hook (:mod:`conveyor_engine.branch_janitor`) is a SEPARATE implementation
of the same rule for exactly that reason — keep them in sync if either changes.

Out of scope (by the card that added this tool): remote branch pruning (only master is
pushed), ``git gc``/repack policy (the ``.git`` size is NOTED in the report; run ``git gc``
yourself if you want it smaller), bundling unmerged branches (stays a manual, human practice).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Optional

DEFAULT_MASTER = "master"
BRANCH_PREFIXES = ("crew/", "train/")


# ------------------------------------------------------------------------------- git plumbing
def _git(args: list, cwd: Path, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          timeout=timeout)


def _local_branches(repo: Path) -> list:
    r = _git(["for-each-ref", "--format=%(refname:short)", "refs/heads/"], repo)
    if r.returncode != 0:
        return []
    return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]


def _current_branch(repo: Path) -> str:
    r = _git(["rev-parse", "--abbrev-ref", "HEAD"], repo)
    return r.stdout.strip() if r.returncode == 0 else ""


def _worktree_branches(repo: Path) -> dict:
    """``{branch_name: worktree_path}`` for every branch checked out in a linked worktree
    (parsed from ``git worktree list --porcelain`` — the ground truth THE RULE's "never a
    branch checked out anywhere" clause is enforced against)."""
    out: dict = {}
    r = _git(["worktree", "list", "--porcelain"], repo)
    if r.returncode != 0:
        return out
    path: Optional[str] = None
    for line in r.stdout.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):].strip()
        elif line.startswith("branch ") and path:
            ref = line[len("branch "):].strip()
            name = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
            out[name] = path
            path = None
    return out


def _is_merged(repo: Path, branch: str, master: str) -> bool:
    # master as checked out here, or as pushed to origin (no fetch: only the refs already here)
    return any(_git(["merge-base", "--is-ancestor", branch, target], repo).returncode == 0
               for target in (master, f"refs/remotes/origin/{master}"))


def _is_worktree_dirty(path: Path) -> bool:
    """Fail SAFE: unreadable/errored status reads as dirty (never removed on a guess)."""
    r = _git(["status", "--porcelain"], path)
    if r.returncode != 0:
        return True
    return bool(r.stdout.strip())


# ------------------------------------------------------------------------------- branch sweep
def sweep_branches(repo: Path, *, master: str = DEFAULT_MASTER, apply: bool = False) -> dict:
    """Scope ``crew/*``/``train/*`` local branches, apply THE RULE, act (or not) accordingly.

    Returns a report dict — ``deleted``/``would_delete`` are mutually exclusive depending on
    ``apply``; every other branch this tool even glanced at is accounted for in exactly one of
    ``kept_unmerged`` / ``skipped_worktree`` / ``skipped_current``."""
    current = _current_branch(repo)
    attached = _worktree_branches(repo)
    eligible, kept_unmerged, skipped_worktree, skipped_current = [], [], [], []
    for name in sorted(_local_branches(repo)):
        if not name.startswith(BRANCH_PREFIXES):
            continue
        if name == current:
            skipped_current.append(name)
            continue
        if name in attached:
            skipped_worktree.append({"branch": name, "worktree": attached[name]})
            continue
        if not _is_merged(repo, name, master):
            kept_unmerged.append(name)
            continue
        eligible.append(name)

    deleted, would_delete = [], []
    if apply:
        for name in eligible:
            # `-D`, not `-d`: THE RULE above (merge-base --is-ancestor against MASTER,
            # computed just now) is our own safety check — `git branch -d`'s built-in one is
            # narrower (merged into HEAD/upstream) and can refuse a branch we already proved
            # merged into master whenever the current checkout isn't master itself (a real
            # false-negative caught in review: `feature` checked out, `train/merged` fully in
            # master, `-d` refused it and `-D` deletes it exactly as safely).
            r = _git(["branch", "-D", name], repo)
            if r.returncode == 0:
                deleted.append(name)
            else:                              # unexpected refusal — report, never crash the sweep
                kept_unmerged.append(f"{name} (delete failed: {r.stderr.strip()[:160]})")
    else:
        would_delete = eligible

    return {
        "current_branch": current,
        "deleted": deleted,
        "would_delete": would_delete,
        "kept_unmerged": kept_unmerged,
        "skipped_worktree": skipped_worktree,
        "skipped_current": skipped_current,
    }


# ----------------------------------------------------------------------------- worktree sweep
def _run_status(train_runs_dir: Path, run_id: str) -> Optional[str]:
    """The recorded ``status`` of a train run, or ``None`` when its run.json is unreadable."""
    p = train_runs_dir / run_id / "run.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return str(data.get("status") or "") or None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def sweep_train_worktrees(repo: Path, *, apply: bool = False) -> dict:
    """``.train-worktrees/<run_id>``: remove the backlog of SHIPPED runs (clean-only); report,
    never remove, anything blocked/still-running/unreadable — the operator's call."""
    train_wt_dir = repo / ".train-worktrees"
    train_runs_dir = repo / "train_runs"
    removed, would_remove, reported, dirty_skipped = [], [], [], []
    if train_wt_dir.is_dir():
        for entry in sorted(p for p in train_wt_dir.iterdir() if p.is_dir()):
            run_id = entry.name
            status = _run_status(train_runs_dir, run_id)
            if status != "shipped":
                reported.append({"run_id": run_id, "path": str(entry),
                                 "reason": status or "unreadable/missing run.json"})
                continue
            if _is_worktree_dirty(entry):
                dirty_skipped.append({"run_id": run_id, "path": str(entry),
                                      "reason": "uncommitted/untracked changes"})
                continue
            if apply:
                r = _git(["worktree", "remove", "--force", str(entry)], repo)
                if r.returncode == 0:
                    removed.append({"run_id": run_id, "path": str(entry)})
                else:
                    dirty_skipped.append({"run_id": run_id, "path": str(entry),
                                          "reason": f"remove failed: {r.stderr.strip()[:160]}"})
            else:
                would_remove.append({"run_id": run_id, "path": str(entry)})
        if apply:
            _git(["worktree", "prune"], repo)
    return {"removed": removed, "would_remove": would_remove,
            "reported": reported, "dirty_skipped": dirty_skipped}


def report_crew_worktrees(repo: Path) -> list:
    """``.crew-worktrees/``: REPORT-ONLY in this tool — open panes may sit in them."""
    crew_wt_dir = repo / ".crew-worktrees"
    if not crew_wt_dir.is_dir():
        return []
    return [str(p) for p in sorted(crew_wt_dir.iterdir()) if p.is_dir()]


def git_dir_size(repo: Path) -> str:
    """Best-effort human-readable ``.git`` size for the report (out of scope: acting on it)."""
    try:
        r = subprocess.run(["du", "-sh", str(repo / ".git")],
                           capture_output=True, text=True, timeout=30.0)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.split()[0]
    except Exception:  # noqa: BLE001
        pass
    return "unknown"


# ----------------------------------------------------------------------------------- reporting
def render_report(branches: dict, worktrees: dict, crew_wt: list, git_size: str,
                  *, apply: bool) -> str:
    lines = []
    mode = "APPLY (real deletes/removals)" if apply else "DRY-RUN (nothing touched)"
    lines.append(f"branch janitor — {mode}")
    lines.append(f".git size: {git_size}")
    lines.append("")
    lines.append("-- branches (crew/* + train/*) --")
    acted = branches["deleted"] if apply else branches["would_delete"]
    verb = "deleted" if apply else "would delete"
    for name in acted:
        lines.append(f"  {verb}: {name}")
    for name in branches["kept_unmerged"]:
        lines.append(f"  kept (unmerged): {name}")
    for item in branches["skipped_worktree"]:
        lines.append(f"  skipped (checked out in worktree {item['worktree']}): {item['branch']}")
    for name in branches["skipped_current"]:
        lines.append(f"  skipped (current branch): {name}")
    lines.append("")
    lines.append("-- train worktrees (.train-worktrees/) --")
    wt_acted = worktrees["removed"] if apply else worktrees["would_remove"]
    wt_verb = "removed" if apply else "would remove"
    for item in wt_acted:
        lines.append(f"  {wt_verb} (shipped {item['run_id']}): {item['path']}")
    for item in worktrees["dirty_skipped"]:
        lines.append(f"  skipped ({item['reason']}): {item['path']}")
    for item in worktrees["reported"]:
        lines.append(f"  report-only ({item['reason']}, run {item['run_id']}): {item['path']}")
    lines.append("")
    lines.append("-- crew worktrees (.crew-worktrees/) — report-only, never acted on --")
    for path in crew_wt:
        lines.append(f"  {path}")
    lines.append("")
    lines.append(
        f"summary: branches {verb}={len(acted)} kept-unmerged={len(branches['kept_unmerged'])} "
        f"skipped-worktree={len(branches['skipped_worktree'])} "
        f"skipped-current={len(branches['skipped_current'])} | "
        f"train worktrees {wt_verb}={len(wt_acted)} "
        f"skipped-dirty={len(worktrees['dirty_skipped'])} "
        f"reported={len(worktrees['reported'])} | crew worktrees reported={len(crew_wt)}")
    return "\n".join(lines)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent,
                        help="repo root to sweep (default: this script's own suite root)")
    parser.add_argument("--master", default=DEFAULT_MASTER,
                        help=f"the branch THE RULE checks ancestry against (default: {DEFAULT_MASTER!r})")
    parser.add_argument("--apply", action="store_true",
                        help="actually delete/remove; default is dry-run (report only)")
    parser.add_argument("--json", action="store_true", help="print the machine-readable report")
    args = parser.parse_args(argv)

    repo = args.repo.resolve()
    if not (repo / ".git").exists():
        print(f"ERROR: {repo} is not a git repository root (no .git)", file=sys.stderr)
        return 2

    branches = sweep_branches(repo, master=args.master, apply=args.apply)
    worktrees = sweep_train_worktrees(repo, apply=args.apply)
    crew_wt = report_crew_worktrees(repo)
    git_size = git_dir_size(repo)

    if args.json:
        print(json.dumps({"branches": branches, "train_worktrees": worktrees,
                          "crew_worktrees": crew_wt, "git_size": git_size,
                          "apply": args.apply}, indent=2, sort_keys=True))
    else:
        print(render_report(branches, worktrees, crew_wt, git_size, apply=args.apply))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
