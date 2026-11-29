"""workspace.py — the shared directory where a crew's agents do real work + share files.

Default: a git **worktree** of the target repo on branch `crew/<crew_id>` — isolated tree +
branch per crew (concurrent crews never collide; the Integrator merges natively). The
coordination manifest lives OUTSIDE this tree (under CREW_RUNS_DIR) so the branch stays
clean. Plain-dir fallback when the target is not a git repo.

Runs `git` via subprocess — allowed here because crew/ is a sibling of observatory/ and
is not scanned by the read-only self-check. Never raises out of prepare()/teardown():
degrades to a plain dir / no-op with a reason.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from observatory import config
from . import manifest


@dataclass
class WorkspacePlan:
    path: str
    branch: str
    is_worktree: bool
    repo_root: str
    base_ref: str
    note: str = ""


def _git(args: list, cwd: Optional[str] = None, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", timeout=timeout)


# A crew's base_ref arrives in the POST /api/crew body and used to reach `git worktree add` as a
# raw positional: git parses a value starting with "-" as an OPTION (--no-checkout, --force,
# --lock, --orphan, -B<branch> ...). Security audit 2026-11-14, item 7: every caller-supplied ref
# is text-checked here (never option-shaped, one token, one commit), base_ref is resolved to a
# commit id with `rev-parse --verify <ref>^{commit}`, and `worktree add` gets that id after `--`.
# (`--end-of-options` is not used: git < 2.30's rev-parse would read it as a ref. The leading-"-"
# refusal is what keeps every ref out of option position.)
_REF_MAX = 256
_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def ref_text_error(ref, what: str = "base_ref") -> Optional[str]:
    """Why ``ref`` may not be handed to git as a commit-ish — or None when it may."""
    if not isinstance(ref, str) or not ref:
        return f"{what} must be a non-empty string"
    if len(ref) > _REF_MAX:
        return f"{what} is longer than {_REF_MAX} characters"
    if ref.startswith("-"):
        return f"{what} must not start with '-'"
    if any(ch.isspace() or not ch.isprintable() for ch in ref):
        return f"{what} must not contain whitespace or control characters"
    if ".." in ref:
        return f"{what} must name one commit, not a range"
    return None


def _resolve_commit(repo_root: str, ref: str) -> Optional[str]:
    """The full commit id ``ref`` names in ``repo_root`` (``ref`` already text-checked)."""
    try:
        r = _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo_root)
    except Exception:
        return None
    sha = r.stdout.strip()
    return sha if r.returncode == 0 and _SHA_RE.fullmatch(sha) else None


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
    """True when the worktree has uncommitted (or untracked-staged) changes.

    Plain-dir workspaces / missing paths / non-git workspaces are treated as clean
    (teardown is a no-op for those — they can't accidentally destroy work)."""
    if plan is None or not plan.is_worktree or not plan.repo_root:
        return False
    try:
        if not Path(plan.path).is_dir():
            return False
        r = _git(["status", "--porcelain"], cwd=plan.path)
        return bool(r.stdout.strip())
    except Exception:
        return False


def is_branch_merged(repo_root: str, branch: str, base: str = "HEAD") -> bool:
    """True when `branch` is fully reachable from `base` (already merged into the trunk).

    Returns False on any error — never report a merged branch we couldn't prove; the
    policy is to KEEP work we can't prove is safe to delete."""
    if not repo_root or not branch:
        return False
    if ref_text_error(branch) or ref_text_error(base):    # never an option-shaped positional
        return False
    try:
        r = _git(["merge-base", "--is-ancestor", branch, base], cwd=repo_root)
        return r.returncode == 0
    except Exception:
        return False


def _crew_subdir_prefix(repo_root: str) -> str:
    """Absolute directory prefix for crew worktrees under this repo (no trailing sep)."""
    return str(Path(repo_root) / config.CREW_WORKTREE_SUBDIR)


def list_crew_worktrees(repo_root: str) -> list:
    """Every registered git worktree under <repo_root>/<CREW_WORKTREE_SUBDIR>/ on a crew/* branch.

    Each entry: {path, branch, head}. Excludes the main worktree (which is at repo_root itself,
    not under the subdir) and any worker that isn't on a crew/* branch."""
    out: list = []
    if not repo_root:
        return out
    prefix = _crew_subdir_prefix(repo_root)
    try:
        r = _git(["worktree", "list", "--porcelain"], cwd=repo_root)
    except Exception:
        return out
    cur: dict = {}
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line:
            if cur:
                out.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur = {"path": os.path.normpath(line[len("worktree "):].strip())}
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            cur["branch"] = ref.removeprefix("refs/heads/")
    if cur:
        out.append(cur)
    keep = []
    for w in out:
        p = w.get("path", "")
        b = w.get("branch", "")
        # os.sep + normcase: both sides are OS-form paths (normalised at parse), "\\" on Windows
        if os.path.normcase(p).startswith(os.path.normcase(prefix) + os.sep) and b.startswith("crew/"):
            keep.append(w)
    return keep


def list_crew_branches(repo_root: str) -> list:
    """Every local branch named `crew/*` in this repo."""
    if not repo_root:
        return []
    try:
        r = _git(["for-each-ref", "--format=%(refname:short)", "refs/heads/crew"],
                 cwd=repo_root)
        return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    except Exception:
        return []


def delete_branch(repo_root: str, branch: str) -> bool:
    """Hard-delete a local branch (`git branch -D`). Refuses to delete the current HEAD
    branch or a branch checked out in a worktree — both raise. Returns True if removed."""
    if not repo_root or not branch or ref_text_error(branch):
        return False
    try:
        r = _git(["branch", "-D", "--", branch], cwd=repo_root)
        return r.returncode == 0
    except Exception:
        return False


def _ensure_gitignore(repo_root: str, entry: str) -> None:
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


def prepare(crew_id: str, target_repo: Optional[str], *,
            mode: str = "worktree", base_ref: str = "HEAD") -> WorkspacePlan:
    """Create the crew's workspace. Worktree if target_repo is a git repo, else plain dir."""
    target = (target_repo or config.AGENT_SPAWN_CWD)
    root = _repo_root(target) if mode != "plain" else None

    problem = ref_text_error(base_ref) if root else None
    base_sha = _resolve_commit(root, base_ref) if root and not problem else None
    if root and not base_sha:
        # Refused BEFORE anything touches the repo (.gitignore, the worktree dir, a branch).
        note = (f"base_ref refused: {problem}" if problem
                else f"base_ref {base_ref[:80]!r} does not name a commit in {root}")
    elif root:
        sub = config.CREW_WORKTREE_SUBDIR
        wt = Path(root) / sub / crew_id
        _ensure_gitignore(root, f"{sub}/")
        branch = f"crew/{crew_id}"
        if _branch_exists(root, branch):
            branch = f"{branch}-{int(time.time())}"
        try:
            wt.parent.mkdir(parents=True, exist_ok=True)
            # positionals after "--", and the RESOLVED commit id — not the caller's text
            r = _git(["worktree", "add", "-b", branch, "--", str(wt), base_sha], cwd=root)
            if r.returncode == 0:
                return WorkspacePlan(str(wt), branch, True, root, base_ref)
            note = f"worktree add failed: {r.stderr.strip()[:200]}"
        except Exception as exc:  # noqa: BLE001
            note = f"worktree error: {exc}"
    else:
        note = "target is not a git repo" if mode != "plain" else "plain mode requested"

    # plain-dir fallback
    plain = manifest.crew_dir(crew_id) / "workspace"
    plain.mkdir(parents=True, exist_ok=True)
    return WorkspacePlan(str(plain), "", False, "", "", note=note)


def teardown(crew_id: str, plan: Optional[WorkspacePlan], *, keep_branch: bool = True,
             force: bool = False) -> dict:
    """Remove the worktree (keep the branch for the human/IN by default). Idempotent.

    By default refuses to destroy UNSAVED WORK: if the worktree has uncommitted changes
    (`is_dirty(plan) == True`), it skips removal entirely and returns
    `{"ok": True, "removed": False, "skipped_dirty": True, "reason": "..."}`. Pass
    `force=True` to override — used by abort, where we WANT to discard in-progress work.

    The branch is deleted only if `keep_branch=False` AND the branch is fully merged
    into `base_ref` of the plan (or HEAD when base_ref is empty). Unmerged branches are
    kept regardless — preventing accidental loss of committed-but-not-yet-merged work."""
    out: dict = {"ok": True, "removed": False, "branch_kept": bool(keep_branch),
                 "skipped_dirty": False}
    if plan is None or not plan.is_worktree or not plan.repo_root:
        # plain-dir workspaces are retained for gc_old(); nothing to do here.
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
            base = plan.base_ref or "HEAD"
            if is_branch_merged(plan.repo_root, plan.branch, base=base):
                ok = delete_branch(plan.repo_root, plan.branch)
                out["branch_kept"] = not ok
                out["branch_deleted"] = ok
            else:
                out["branch_kept"] = True
                out["reason"] = (
                    f"branch {plan.branch!r} is not merged into {base!r} — refusing to delete")
    except Exception as exc:  # noqa: BLE001
        out["ok"] = False
        out["error"] = str(exc)
    return out


def gc_crew(repo_root: str, *, apply: bool = False, base: str = "HEAD") -> dict:
    """Reap stale crew artifacts (worktrees + branches) under a single repo.

    Sweeps:
      - Worktrees at <repo_root>/<CREW_WORKTREE_SUBDIR>/<crew_id>/ on crew/* branches.
        DIRTY worktrees (uncommitted changes) are SKIPPED — never destroyed.
      - Local branches named crew/*. Branches NOT fully merged into `base` are KEPT;
        merged ones are deleted (when apply=True).

    When `apply=False` (the default) reports only — no removal happens. Always runs
    `git worktree prune` so stale admin entries vanish. Returns:
      {ok, apply, removed_worktrees, skipped_dirty, kept_unmerged_branches,
       removed_branches, base}
    """
    out: dict = {
        "ok": True, "apply": bool(apply), "base": base,
        "removed_worktrees": [], "skipped_dirty": [],
        "removed_branches": [], "kept_unmerged_branches": [],
    }
    if not repo_root:
        out["ok"] = False
        out["error"] = "no repo_root"
        return out
    for w in list_crew_worktrees(repo_root):
        path = w["path"]
        branch = w.get("branch", "")
        # Reconstruct a plan for is_dirty/teardown semantics without round-tripping through
        # manifest — these are the worktrees git itself registered.
        plan = WorkspacePlan(path=path, branch=branch, is_worktree=True,
                            repo_root=repo_root, base_ref=base)
        if is_dirty(plan):
            out["skipped_dirty"].append({"path": path, "branch": branch,
                                         "reason": "uncommitted changes"})
            continue
        if apply:
            r = teardown(crew_id=branch.removeprefix("crew/"), plan=plan,
                         keep_branch=True)
            if r.get("removed"):
                out["removed_worktrees"].append({"path": path, "branch": branch})
            else:
                # teardown can still decline (none expected after the dirty check)
                out["skipped_dirty"].append({
                    "path": path, "branch": branch,
                    "reason": r.get("reason", r.get("error", "teardown declined"))})
        else:
            out["removed_worktrees"].append({"path": path, "branch": branch,
                                             "would_remove": True})
    for branch in list_crew_branches(repo_root):
        if is_branch_merged(repo_root, branch, base=base):
            if apply:
                if delete_branch(repo_root, branch):
                    out["removed_branches"].append(branch)
                    continue
            out["removed_branches"].append(branch)        # dry-run report
        else:
            out["kept_unmerged_branches"].append(branch)
    try:
        _git(["worktree", "prune"], cwd=repo_root)
    except Exception:
        pass
    return out


def gc_old(retain_days: Optional[int] = None) -> int:
    """Sweep stale plain-dir workspaces (worktrees are reaped by teardown/prune). Returns count."""
    retain = config.CREW_RETAIN_DAYS if retain_days is None else retain_days
    cutoff = time.time() - retain * 86400
    removed = 0
    try:
        for d in Path(config.CREW_RUNS_DIR).iterdir():
            ws = d / "workspace"
            if ws.is_dir() and ws.stat().st_mtime < cutoff:
                shutil.rmtree(ws, ignore_errors=True)
                removed += 1
    except OSError:
        pass
    return removed


def status(plan: Optional[WorkspacePlan]) -> dict:
    if plan is None:
        return {"exists": False}
    p = Path(plan.path)
    out = {"exists": p.is_dir(), "is_worktree": plan.is_worktree, "branch": plan.branch}
    if plan.is_worktree and plan.repo_root and p.is_dir():
        try:
            r = _git(["status", "--porcelain"], cwd=plan.path)
            out["dirty"] = bool(r.stdout.strip())
        except Exception:
            out["dirty"] = None
    return out
