"""workspace.py — the train's per-departure git worktree (COPY-adapt of crew/workspace.py).

Every card that departs gets an ISOLATED tree + branch so concurrent departures never
collide and the supervisor can merge natively. The train uses its OWN prefixes, never the
crew's: the worktree is ``<repo>/.train-worktrees/<run_id>`` on branch ``train/<run_id>``
(off the target's HEAD). This is a COPY of the proven crew worktree recipe, adapted — the
⚖ SEPARATION CONTRACT forbids importing ``crew``; we duplicate the small git surface here so
a ``crew/`` refactor can never move the train's tree.

Three departure shapes (classified by the sibling :mod:`repo_probe`, pure/read-only):

* ``git_root`` — the target IS a git toplevel: add the worktree straight off its HEAD.
* ``non_git`` — a plain folder (even one NESTED inside a parent repo): ``git init`` **THIS
  folder** + a first commit, THEN add the worktree — NEVER the parent (the Holy launch rule;
  a plain subdir of a repo is git-inited in place and the parent stays untouched).
* ``missing`` — not a directory: degrade to a no-op plan with a note (the picker's departure
  preconditions already refuse a missing repo_path, so the engine never reaches here for one).

Runs ``git`` via subprocess — legal here (``conveyor_engine/`` is a sibling of
``observatory/``, not in the read-only self-check set, same as ``crew/``). ``prepare`` /
``teardown`` never raise out: they degrade to a plain plan / no-op with a ``note``.
"""
from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import repo_probe

#: The train's OWN worktree subdir — NEVER ``.crew-worktrees/`` (SEPARATION CONTRACT).
TRAIN_WORKTREE_SUBDIR = ".train-worktrees"
#: The train's OWN branch prefix.
TRAIN_BRANCH_PREFIX = "train"
#: Identity for the git-init first commit — tests run under a tmp HOME with no ~/.gitconfig,
#: so ``git commit`` must carry an inline identity or it aborts with "tell me who you are".
_INIT_AUTHOR = ("conveyor-train", "train@conveyor.local")


@dataclass
class WorkspacePlan:
    path: str            # the worktree path (where the crew's agents work)
    branch: str          # train/<run_id>
    is_worktree: bool
    repo_root: str       # the git toplevel the worktree hangs off
    base_ref: str
    note: str = ""


def _git(args: list, cwd: Optional[str] = None, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, encoding="utf-8")


def _repo_root(path: str) -> Optional[str]:
    try:
        r = _git(["rev-parse", "--show-toplevel"], cwd=path)
        if r.returncode == 0:
            # git prints C:/x/y on Windows; normpath gives the OS form every caller compares with
            return os.path.normpath(r.stdout.strip())
    except Exception:
        pass
    return None


def _branch_exists(repo_root: str, branch: str) -> bool:
    try:
        r = _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo_root)
        return r.returncode == 0
    except Exception:
        return False


def is_dirty(plan: Optional[WorkspacePlan]) -> bool:
    """True when the worktree has uncommitted (or untracked) changes.

    Non-worktree / missing plans are treated as clean (teardown is a no-op for those — they
    can't accidentally destroy work)."""
    if plan is None or not plan.is_worktree or not plan.repo_root:
        return False
    try:
        if not Path(plan.path).is_dir():
            return False
        r = _git(["status", "--porcelain"], cwd=plan.path)
        return bool(r.stdout.strip())
    except Exception:
        return False


def _ensure_gitignore(repo_root: str, entry: str) -> None:
    """Append ``entry`` to the target repo's ``.gitignore`` once (copied crew pattern).

    Keeps the train's own worktrees out of the departure repo's status just as
    ``.crew-worktrees/`` is kept out of the suite repo's."""
    gi = Path(repo_root) / ".gitignore"
    try:
        existing = gi.read_text(encoding="utf-8") if gi.exists() else ""
        if entry not in existing.split("\n"):
            with open(gi, "a", encoding="utf-8") as fh:
                if existing and not existing.endswith("\n"):
                    fh.write("\n")
                fh.write(f"{entry}\n")
    except OSError:
        pass


def _git_init_in_place(folder: str) -> Optional[str]:
    """``git init`` THIS folder (+ a first commit) so a worktree can hang off its HEAD.

    The Holy launch rule: a brand-new / plain folder becomes its OWN repo — never the
    parent. Captures whatever the folder already holds in the initial commit (``git add
    -A``; ``--allow-empty`` covers a truly empty folder) so the worktree checkout reflects
    the departure target's contents. Returns the new toplevel path, or ``None`` on failure.
    """
    try:
        r = _git(["init"], cwd=folder)
        if r.returncode != 0:
            return None
        _git(["add", "-A"], cwd=folder)
        c = _git(["-c", f"user.name={_INIT_AUTHOR[0]}", "-c", f"user.email={_INIT_AUTHOR[1]}",
                  "commit", "--allow-empty", "-m", "train: initial commit"], cwd=folder)
        if c.returncode != 0:
            return None
        return _repo_root(folder)
    except Exception:
        return None


def prepare(run_id: str, resolved_repo_path: str, *, base_ref: str = "HEAD") -> WorkspacePlan:
    """Create the departing card's worktree at ``.train-worktrees/<run_id>`` (branch ``train/<run_id>``).

    ``resolved_repo_path`` is the ALREADY-EXPANDED absolute target (see
    ``train_store._resolve_repo_path``) — this module resolves nothing; the card is the
    single source of truth. A ``non_git`` target is git-inited in place first; a ``missing``
    one degrades to a no-op plan (the picker precondition means the engine never hits this).
    Never raises: on any git failure it returns a non-worktree plan carrying a ``note``.
    """
    kind = repo_probe.classify(resolved_repo_path)
    if kind == repo_probe.MISSING:
        return WorkspacePlan(resolved_repo_path, "", False, "", "",
                             note="target path is not a directory")

    root: Optional[str]
    if kind == repo_probe.NON_GIT:
        root = _git_init_in_place(resolved_repo_path)   # git init THIS folder, never the parent
        if not root:
            return WorkspacePlan(resolved_repo_path, "", False, "", "",
                                 note="git init failed on non-git target")
    else:
        root = _repo_root(resolved_repo_path)
        if not root:
            return WorkspacePlan(resolved_repo_path, "", False, "", "",
                                 note="could not resolve git toplevel")

    wt = Path(root) / TRAIN_WORKTREE_SUBDIR / run_id
    _ensure_gitignore(root, f"{TRAIN_WORKTREE_SUBDIR}/")
    branch = f"{TRAIN_BRANCH_PREFIX}/{run_id}"
    if _branch_exists(root, branch) or wt.exists():
        # Two boards (V1 on :8031, V2 on :8131) share this repo and mint per-day run ids
        # independently, so <run_id> may already be owned by the other board's live run.
        # Suffix BOTH the branch and the worktree dir so the pair stays consistent.
        suffix = f"-{int(time.time())}"
        branch = f"{branch}{suffix}"
        wt = wt.with_name(f"{run_id}{suffix}")
    try:
        wt.parent.mkdir(parents=True, exist_ok=True)
        r = _git(["worktree", "add", "-b", branch, str(wt), base_ref], cwd=root)
        if r.returncode == 0:
            return WorkspacePlan(str(wt), branch, True, root, base_ref)
        note = f"worktree add failed: {r.stderr.strip()[:200]}"
    except Exception as exc:  # noqa: BLE001
        note = f"worktree error: {exc}"
    return WorkspacePlan(resolved_repo_path, "", False, root or "", "", note=note)


def teardown(plan: Optional[WorkspacePlan], *, keep_branch: bool = True,
             force: bool = False) -> dict:
    """Remove the worktree, KEEP the branch by default (mirrors crew teardown semantics).

    Refuses to destroy UNSAVED work: if the worktree is dirty and ``force`` is False it
    skips removal and returns ``skipped_dirty=True``. Idempotent — a non-worktree / already
    gone plan is a clean no-op. The branch is left for the supervisor to merge (or reap):
    even with ``keep_branch=False`` we never touch a branch that isn't a plain descendant
    check here — v1 keeps the branch, the supervisor owns the merge lifecycle.
    """
    out: dict = {"ok": True, "removed": False, "branch_kept": True, "skipped_dirty": False}
    if plan is None or not plan.is_worktree or not plan.repo_root:
        return out
    if not force and is_dirty(plan):
        out["skipped_dirty"] = True
        out["reason"] = (
            f"worktree has uncommitted changes — refusing to destroy unsaved work "
            f"(use force=True to override). path={plan.path}")
        return out
    try:
        r = _git(["worktree", "remove", "--force", plan.path], cwd=plan.repo_root)
        out["removed"] = (r.returncode == 0)
        _git(["worktree", "prune"], cwd=plan.repo_root)
        if not keep_branch and plan.branch:
            d = _git(["branch", "-D", plan.branch], cwd=plan.repo_root)
            out["branch_kept"] = not (d.returncode == 0)
            out["branch_deleted"] = (d.returncode == 0)
    except Exception as exc:  # noqa: BLE001
        out["ok"] = False
        out["error"] = str(exc)
    return out
