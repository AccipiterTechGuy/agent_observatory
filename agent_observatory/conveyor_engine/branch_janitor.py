"""branch_janitor.py — deletes MERGED ``crew/*`` / ``train/*`` branches; THE RULE, once.

THE RULE (the whole policy, everywhere in this module — repo README / the card that added
it): a branch may be deleted ONLY when its tip is an ancestor of master
(``git merge-base --is-ancestor``) — i.e. fully merged. Everything else — unmerged, checked
out in a worktree, the current branch, not ours to touch — is left alone. "master" is the
landing branch as this checkout has it OR as it was pushed to origin
(``refs/remotes/origin/<master>``, which the SU's ``git push origin <branch>`` updates): a
supervisor may merge in a side worktree and push, leaving the local branch behind, and the
work is then on origin all the same (run 2026-10-20_0003: merged and pushed to origin/main,
the branch kept as "not merged" because local main still sat at the repo's first commit).

Two callers share the pure git core below (``is_merged`` / ``worktree_branches`` /
``delete_branch_if_merged`` / ``remove_worktree`` / ``reap_run``):

* :func:`sweep_reap` in THIS module — the per-ship janitor's obs-side tick (called from
  :mod:`conveyor_engine.autofeed`, the SAME "no cron beyond the per-merge hook" the card asks
  for): reaps a SHIPPED run's own worktree + branch once its LANDING WINDOW has actually
  closed (landed marker, or the same autoclose ceiling :mod:`conveyor_engine.landing` gates
  the next departure on) — never at ``_ship`` itself, which is the instant SU's own
  git merge/push/deploy-restart may still be running IN that worktree (the T4b lesson
  :mod:`conveyor_engine.loop` already learned about touching a live SU pane's resources).
* ``scripts/branch_janitor.py`` — the standalone backlog sweep (dry-run by default). That
  script is DELIBERATELY a separate, stdlib-only implementation of the same rule (mirrors
  ``workspace.py``'s own precedent of duplicating the small git surface rather than pulling
  a top-level tool through this package's ``__init__`` and its full observatory import
  chain) — keep the two ``is_merged``/worktree-parsing rules in sync if either changes.

The git-subprocess core (everything above :func:`sweep_reap`) touches only ``subprocess`` +
``pathlib`` — safe to exercise in isolation with zero train-store/observatory setup.
:func:`sweep_reap` itself is the one place this module reaches for ``runs``/``settings``.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

from . import runs as _runs, settings as _settings

DEFAULT_MASTER = "master"

def default_branch(repo_root: str) -> str:
    """The repo's OWN default branch — never an assumption.

    THE RULE ("delete a branch only when its tip is an ancestor of master") was implemented
    against a literal ``"master"``, and a repo on ``main`` fails that test for every branch it
    owns. Measured 2026-07-28: ~/example is on ``main``, has no ``master`` at all, and had
    **15 merged train/* branches** the janitor had silently declined to delete since the day it
    shipped — the reap "worked" only because worktree removal does not depend on the rule.

    Resolution order: the remote's published HEAD, then ``main``/``master`` if either exists,
    then whatever this checkout has checked out. Falls back to :data:`DEFAULT_MASTER` so a
    detached/bare oddity behaves exactly as before rather than raising.
    """
    if not repo_root:
        return DEFAULT_MASTER
    r = _git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=repo_root)
    if r.returncode == 0 and r.stdout.strip():
        name = r.stdout.strip().split("/", 1)[-1]
        if name:
            return name
    for candidate in ("main", "master"):
        if _git(["rev-parse", "--verify", "--quiet", candidate], cwd=repo_root).returncode == 0:
            return candidate
    r = _git(["symbolic-ref", "--short", "HEAD"], cwd=repo_root)
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    return DEFAULT_MASTER


#: Which run statuses the sweep will consider. ``shipped`` is the happy path (gated on its landing
#: window); ``orphaned`` is a run whose driver died — see the ORPHANED LANE note in sweep_reap.
_REAPABLE_STATUSES = frozenset({"shipped", "orphaned"})


def _human_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}TB"


def _git(args: list, cwd: Optional[str] = None, timeout: float = 30.0) -> subprocess.CompletedProcess:
    """Run git, NEVER raise. Every caller in this module reads ``.returncode``/``.stdout``, so a
    vanished ``cwd`` (a run.json pointing at a worktree someone already deleted — routine for a
    janitor) must come back as a failed process, not a FileNotFoundError from ``subprocess``."""
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                              timeout=timeout, encoding="utf-8")
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(args=["git", *args], returncode=127,
                                           stdout="", stderr=str(exc))


def branch_exists(repo_root: str, branch: str) -> bool:
    try:
        r = _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo_root)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def current_branch(repo_root: str) -> str:
    try:
        r = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def is_merged(repo_root: str, branch: str, *, master: str = DEFAULT_MASTER) -> bool:
    """True iff ``branch``'s tip is an ancestor of ``master`` or of ``origin/<master>`` — THE
    RULE, and the ONLY test this module runs before ever deleting a ref. Only the refs already
    in the repo are read (no fetch). False on any git failure (missing branch, missing master,
    a repo that isn't a repo at all) — never guesses a branch is safe."""
    try:
        for target in (master, f"refs/remotes/origin/{master}"):
            if _git(["merge-base", "--is-ancestor", branch, target], cwd=repo_root).returncode == 0:
                return True
        return False
    except Exception:  # noqa: BLE001
        return False


def worktree_branches(repo_root: str) -> dict:
    """``{branch_name: worktree_path}`` for every branch checked out in a linked worktree.

    Parsed from ``git worktree list --porcelain`` — the one ground truth for "is this ref
    attached to a checkout"; a plain ``git branch -d`` would otherwise refuse on this with
    no machine-readable reason, and a naive scan could delete a branch a live pane is sitting
    in. Detached-HEAD worktree entries (no ``branch`` line) contribute nothing."""
    out: dict = {}
    try:
        r = _git(["worktree", "list", "--porcelain"], cwd=repo_root)
        if r.returncode != 0:
            return out
        path: Optional[str] = None
        for line in r.stdout.splitlines():
            if line.startswith("worktree "):
                # git prints C:/x/y on Windows: the OS form, so callers' str(path) compares equal
                path = os.path.normpath(line[len("worktree "):].strip())
            elif line.startswith("branch ") and path:
                ref = line[len("branch "):].strip()
                name = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
                out[name] = path
                path = None
    except Exception:  # noqa: BLE001
        pass
    return out


def delete_branch_if_merged(repo_root: str, branch: str, *, master: str = DEFAULT_MASTER,
                            dry_run: bool = False) -> dict:
    """Delete ``branch`` iff THE RULE holds; else report exactly why not. Never raises.

    Returns ``{"deleted": bool, "reason": str}``. ``reason`` is always set on a non-delete
    (kept-unmerged / skipped-worktree / not-found / current-branch / dry-run); on a real
    delete it is ``"merged"``, the word the caller's "janitor: deleted <branch> (merged)"
    log line is built from."""
    if not branch:
        return {"deleted": False, "reason": "no branch given"}
    if not branch_exists(repo_root, branch):
        return {"deleted": False, "reason": "no such branch"}
    if current_branch(repo_root) == branch:
        return {"deleted": False, "reason": "current branch"}
    attached = worktree_branches(repo_root)
    if branch in attached:
        return {"deleted": False, "reason": f"checked out in worktree {attached[branch]}"}
    if not is_merged(repo_root, branch, master=master):
        return {"deleted": False, "reason": f"not merged (not an ancestor of {master} or origin/{master})"}
    if dry_run:
        return {"deleted": False, "reason": "dry-run"}
    # `-D`, not `-d`: THE RULE above is our own, already-run merge-base check against
    # MASTER — `git branch -d`'s built-in safety check is a DIFFERENT, narrower one (merged
    # into HEAD/upstream), which can refuse a branch we've already proven merged into master
    # whenever the repo's current checkout isn't master itself (audit 2026-07-19, FAIL #1:
    # `git branch -d` refused a master-ancestor branch while HEAD was on an unrelated
    # `feature` branch, and the sweep misreported it as kept-unmerged). Everything above this
    # line is what makes `-D` safe here: current-branch guard, worktree-attachment guard, and
    # the merge-base ancestry check itself.
    r = _git(["branch", "-D", branch], cwd=repo_root)
    if r.returncode != 0:
        return {"deleted": False, "reason": f"git branch -D failed: {r.stderr.strip()[:200]}"}
    return {"deleted": True, "reason": "merged"}


def is_worktree_dirty(worktree_path: str) -> bool:
    """True iff ``worktree_path`` has uncommitted or untracked changes (or is unreadable —
    fail SAFE, never remove a worktree this can't vouch for)."""
    try:
        if not Path(worktree_path).is_dir():
            return False
        r = _git(["status", "--porcelain"], cwd=worktree_path)
        if r.returncode != 0:
            return True
        return bool(r.stdout.strip())
    except Exception:  # noqa: BLE001
        return True


def remove_worktree(repo_root: str, worktree_path: str, *, dry_run: bool = False) -> dict:
    """Remove a linked worktree — refuses (never forces) on dirty/uncommitted state.

    Mirrors :func:`conveyor_engine.workspace.teardown`'s dirty guard: this module never
    destroys unsaved work, for either caller. The actual ``git worktree remove --force`` is
    used only AFTER our own clean check passes (same two-step pattern ``workspace.py`` uses)
    so a stray lock file / the worktree's own uncommitted git index never blocks a checkout
    we have already verified is safe."""
    if not worktree_path or not Path(worktree_path).is_dir():
        return {"removed": False, "reason": "no such worktree"}
    if is_worktree_dirty(worktree_path):
        return {"removed": False, "reason": "worktree has uncommitted/untracked changes"}
    if dry_run:
        return {"removed": False, "reason": "dry-run"}
    try:
        r = _git(["worktree", "remove", "--force", worktree_path], cwd=repo_root)
        if r.returncode != 0:
            return {"removed": False, "reason": f"worktree remove failed: {r.stderr.strip()[:200]}"}
        _git(["worktree", "prune"], cwd=repo_root)
        return {"removed": True, "reason": ""}
    except Exception as exc:  # noqa: BLE001
        return {"removed": False, "reason": f"worktree remove error: {exc}"}


#: Build output that is (a) gitignored, (b) rebuildable from source, and (c) the entire reason a
#: finished worktree is measured in gigabytes. Reclaimed from a MERGED run's worktree even when the
#: worktree itself must stay (uncommitted tracked changes) — deleting these loses nothing a human
#: could not regenerate with one command, and touches no tracked file.
RECLAIMABLE_ARTIFACT_DIRS = ("target", "node_modules", "dist", ".next", "build")


def _dir_bytes(path: Path) -> int:
    total = 0
    for f in path.rglob("*"):
        try:
            if f.is_file() and not f.is_symlink():
                total += f.stat().st_size
        except OSError:
            continue
    return total


def reclaim_artifacts(worktree_path: str, *, dry_run: bool = False) -> dict:
    """Delete the rebuildable build dirs inside a worktree. Returns ``{freed, dirs, skipped}``.

    THE DISK PROBLEM IS NOT THE WORKTREE, IT IS ``target/`` (measured 2026-07-28: an orphaned
    example run held 6.8 GB, of which 6.8 GB was ``target/`` and ~7 MB was source). The worktree
    could not be removed — it carries 29 modified tracked files, 263+/346- of real uncommitted
    work — and it MUST NOT be, but none of that is inside ``target/``.

    So this is deliberately a SEPARATE lane from :func:`remove_worktree`: that one refuses on any
    dirt, this one only ever touches paths git is ignoring anyway. Each candidate is verified with
    ``git check-ignore`` before deletion — a directory that is NOT ignored (someone committed a
    ``build/`` of source, say) is skipped and reported, never assumed.
    """
    out = {"freed": 0, "dirs": [], "skipped": []}
    root = Path(worktree_path or "")
    if not root.is_dir():
        out["skipped"].append("no such worktree")
        return out
    for name in RECLAIMABLE_ARTIFACT_DIRS:
        d = root / name
        if not d.is_dir() or d.is_symlink():
            continue
        chk = _git(["check-ignore", "-q", "--", name], cwd=str(root))
        if chk.returncode != 0:                      # 0 = ignored; anything else = tracked/unknown
            out["skipped"].append(f"{name} (not gitignored — left alone)")
            continue
        size = _dir_bytes(d)
        if dry_run:
            out["dirs"].append(f"{name} ({size} bytes, dry-run)")
            out["freed"] += size
            continue
        try:
            shutil.rmtree(d)
        except OSError as exc:
            out["skipped"].append(f"{name} ({exc})")
            continue
        out["dirs"].append(name)
        out["freed"] += size
    return out


def reap_run(repo_root: str, branch: str, worktree_path: str, *, merged: bool,
            master: str = DEFAULT_MASTER) -> dict:
    """Tear down ONE finished run: remove its worktree (only if clean), then delete its
    branch ONLY when both ``merged`` (the caller's own knowledge that THIS ship actually
    reported a merge — a branch-ready ship or a NEEDS_FIX/blocked run never even attempts
    this) and THE RULE hold.

    Returns ``{"worktree_removed": bool, "worktree_reason": str, "branch_deleted": bool,
    "branch_reason": str}`` — every field always set, never raises (a janitor hiccup must
    never be allowed to look like an unshipped card)."""
    result = {"worktree_removed": False, "worktree_reason": "",
              "branch_deleted": False, "branch_reason": ""}
    try:
        wt = remove_worktree(repo_root, worktree_path)
    except Exception as exc:  # noqa: BLE001
        wt = {"removed": False, "reason": f"worktree remove error: {exc}"}
    result["worktree_removed"] = bool(wt.get("removed"))
    result["worktree_reason"] = str(wt.get("reason") or "")
    if not merged:
        result["branch_reason"] = "not merged (branch-ready ship) — branch left in place"
        return result
    if not result["worktree_removed"]:
        result["branch_reason"] = (
            f"worktree not removed ({result['worktree_reason']}) — branch left in place")
        return result
    try:
        br = delete_branch_if_merged(repo_root, branch, master=master)
    except Exception as exc:  # noqa: BLE001
        br = {"deleted": False, "reason": f"branch delete error: {exc}"}
    result["branch_deleted"] = bool(br.get("deleted"))
    result["branch_reason"] = str(br.get("reason") or "")
    return result


def sweep_reap(*, now: Optional[float] = None,
               audit: Optional[Callable[[str], None]] = None) -> dict:
    """The DELAYED per-run reap: tear down every SHIPPED run whose LANDING WINDOW has closed.

    Called every tick from :mod:`conveyor_engine.autofeed` (item 4's "no cron, no
    auto-schedule beyond the per-merge hook" — THIS is that hook). Independent of the
    ``crew_train.autoclose_panes`` toggle that gates pane closing: a branch-ready or a merged
    ship both accumulate a worktree regardless of whether the operator ever wants panes
    auto-closed, so this runs unconditionally, gated only by the SAME landing-window timing
    :mod:`conveyor_engine.landing` already uses to hold the next departure —

    1. run must be ``shipped``, carry a parseable ``shipped_at``, and record a real
       ``branch``/``repo_root`` (an old run.json or a non-worktree departure has neither —
       skipped, nothing to reap).
    2. not already reaped (:func:`conveyor_engine.runs.is_reaped`) — a single attempt per run;
       anything left over (a worktree that stayed dirty, a branch delete that failed) is the
       standalone sweep's job (``scripts/branch_janitor.py``), not an infinite retry here.
    3. the landing window must be CLOSED: ``.landed`` marker present, OR
       ``now - shipped_at >= crew_train.autoclose_delay_minutes`` — the exact gate
       :func:`conveyor_engine.panes.sweep_shipped_panes` uses for the delayed pane close, so a
       run's worktree is never touched while its SU pane could still be mid merge/push/deploy.

    Returns ``{run_id: {worktree_removed, worktree_reason, branch_deleted, branch_reason}}``
    for every run this tick actually reaped (attempted, marked, and logged) — never raises;
    one bad run.json is skipped, never allowed to stop the sweep."""
    log = audit if audit is not None else (lambda _text: None)
    when = time.time() if now is None else now
    ceiling_s = _settings.autoclose_delay_minutes() * 60.0
    out: dict = {}
    # 🛤 LANES: never touch a run some lane is still driving — whatever its run.json says (a
    # stale `orphaned` stamp on a run a live driver holds must not cost it its worktree).
    try:
        from . import runlock
        active = {str(lk.get("run_id")) for lk in runlock.live_locks().values()}
    except Exception:  # noqa: BLE001 — unreadable locks: reap nothing this tick (fail-safe)
        return out
    for run_id in _runs.list_run_ids():
        if run_id in active:
            continue
        try:
            data = _runs.read_run(run_id) or {}
            status = str(data.get("status") or "")
            if status not in _REAPABLE_STATUSES or _runs.is_reaped(run_id):
                continue
            branch = str(data.get("branch") or "")
            repo_root = str(data.get("repo_root") or "")
            workspace = str(data.get("workspace") or "")
            if not branch or not repo_root:
                continue                              # nothing this janitor can identify
            if status == "shipped":
                shipped_ts = _runs.parse_iso(data.get("shipped_at") or "")
                if shipped_ts is None:
                    continue                          # unstamped/legacy — never reaped on a guess
                if not _runs.landed(run_id) and (when - shipped_ts) < ceiling_s:
                    continue                          # still inside the landing window — wait
                merged = bool(data.get("merge_hash") or "")
            else:
                # ORPHANED LANE (2026-07-28). A run whose driver died — an obs restart mid-run,
                # a crashed departure — never reaches `shipped`, so the sweep above skipped it
                # FOREVER and its worktree sat on disk for good: measured, one such run held
                # 6.8 GB. There is no landing window to wait for (nothing is landing) and no
                # merge_hash to trust (the ship never stamped one), so the ONLY authority is
                # THE RULE this module already enforces everywhere — the branch tip must be an
                # ancestor of master. That is what makes the work durable, however it got there
                # (a hand-merge counts); anything else is left completely alone.
                if not is_merged(repo_root, branch, master=default_branch(repo_root)):
                    continue
                merged = True
            result = reap_run(repo_root, branch, workspace, merged=merged,
                              master=default_branch(repo_root))
            # The worktree may legitimately survive (uncommitted tracked work — see
            # remove_worktree). Its BUILD OUTPUT should not: it is gitignored, rebuildable, and
            # it is where the gigabytes actually are. Only for a MERGED run, so a branch-ready
            # ship keeps a warm tree to be inspected in.
            if merged and not result["worktree_removed"]:
                rec = reclaim_artifacts(workspace)
                result["artifacts_freed"] = rec["freed"]
                result["artifacts_dirs"] = rec["dirs"]
                if rec["dirs"]:
                    log(f"{run_id}: janitor: reclaimed {_human_bytes(rec['freed'])} of build "
                        f"output ({', '.join(rec['dirs'])}) — worktree kept")
            # The coder's per-run SCRATCH MEMORY dies with the run. The run DIR itself survives
            # on purpose (its log/artifacts outlive the worktree), so the notes need an explicit
            # unlink — otherwise a finished run's scratch would sit there forever, readable as if
            # it were a deliverable. Reap time is the right moment: it is gated on the landing
            # window actually having closed, so the coder can no longer be mid-turn.
            if _runs.clear_coder_notes(run_id):
                log(f"{run_id}: janitor: cleared coder scratch notes")
            _runs.mark_reaped(run_id)
            if result["worktree_removed"]:
                log(f"{run_id}: janitor: removed worktree {workspace}")
            elif result["worktree_reason"]:
                log(f"{run_id}: janitor: worktree left in place — {result['worktree_reason']}")
            if result["branch_deleted"]:
                log(f"{run_id}: janitor: deleted {branch} (merged)")
            elif merged:
                log(f"{run_id}: janitor: kept {branch} — {result['branch_reason']}")
            try:
                _runs.append_log(run_id, "conveyor", "system",
                                 _reap_summary_line(branch, result))
            except OSError:
                pass
            out[run_id] = result
        except Exception:  # noqa: BLE001 — one bad run must never stop the sweep
            log(f"{run_id}: janitor: reap sweep failed (skipped this tick)")
    return out


def _reap_summary_line(branch: str, result: dict) -> str:
    if result["branch_deleted"]:
        return f"janitor: deleted {branch} (merged)"
    if result["worktree_removed"]:
        return f"janitor: removed worktree — branch kept ({result['branch_reason']})"
    return f"janitor: worktree left in place — {result['worktree_reason']}"
