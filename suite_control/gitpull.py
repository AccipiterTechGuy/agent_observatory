"""suite_control.gitpull — the safe half of self-update: read remote state, fast-forward only.

Every mutating git call here is exactly one thing: ``git fetch`` (reads the remote into
``refs/remotes/origin/*``, touches no tracked file) or ``git merge --ff-only`` (only ever
succeeds when the working tree can move forward with zero conflict resolution — it aborts
cleanly, untouched, otherwise). Nothing here ever stashes, resets, or checks out — a dirty
tree or a local commit that diverges from origin is reported, never silently discarded.

:func:`cached_status` is the read path (``GET /api/update/status``): it throttles the
network ``fetch`` to at most once per ``max_age`` seconds (default one hour) but always
recomputes dirty/ahead/behind LIVE from already-fetched refs, so a page load is never
blocked on the network. :func:`preflight` + :func:`fast_forward` are the write path
(``suitectl update`` / ``POST /api/update/run``), used only after the caller has decided
to actually pull.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

_STATUS_CACHE_NAME = "update_status_cache.json"
DEFAULT_MAX_AGE = 3600.0
DEFAULT_TIMEOUT = 30.0
# A FAILED fetch writes no ``last_fetch_at``, so ``max_age`` alone never throttled an unreachable
# origin: every status read re-ran ``git fetch``. Attempts — failed ones too — are spaced by this.
DEFAULT_RETRY_AFTER_FAILURE = 300.0
_FETCH_LOCK = threading.Lock()   # one throttled fetch in flight per process


def _log_dir(root: Path) -> Path:
    path = root / ".suite_install_logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _git(args: list[str], *, cwd: Path, timeout: float = DEFAULT_TIMEOUT) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout,
    )


class GitUnavailable(RuntimeError):
    """``git`` is not on PATH, or ``root`` is not a git checkout at all."""


def _require_repo(root: Path) -> None:
    import shutil
    if not shutil.which("git"):
        raise GitUnavailable("git is not installed / not on PATH")
    probe = _git(["rev-parse", "--is-inside-work-tree"], cwd=root, timeout=5.0)
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        raise GitUnavailable(f"{root} is not a git checkout")


@dataclass
class RemoteStatus:
    branch: Optional[str]
    detached: bool
    current_commit: str
    current_subject: str
    remote_commit: Optional[str]
    commits_behind: int
    commits_ahead: int
    dirty_files: list[str] = field(default_factory=list)
    commit_subjects: list[str] = field(default_factory=list)  # behind commits, newest first
    local_only_subjects: list[str] = field(default_factory=list)  # ahead commits, newest first
    fetch_ok: bool = True
    fetch_error: Optional[str] = None
    cached: bool = False
    checked_at: float = 0.0
    last_fetch_at: Optional[float] = None

    @property
    def dirty(self) -> bool:
        return bool(self.dirty_files)

    @property
    def diverged(self) -> bool:
        """Local history holds ANY commit origin does not — even with nothing new to pull
        (behind == 0), this is a checkout under active local development, and the card's
        rule is that updating it stays a manual act, not just "cannot fast-forward"."""
        return self.commits_ahead > 0

    def to_dict(self) -> dict:
        return {
            "branch": self.branch,
            "detached": self.detached,
            "current_commit": self.current_commit,
            "current_subject": self.current_subject,
            "remote_commit": self.remote_commit,
            "commits_behind": self.commits_behind,
            "commits_ahead": self.commits_ahead,
            "dirty": self.dirty,
            "dirty_files": list(self.dirty_files),
            "diverged": self.diverged,
            "commit_subjects": list(self.commit_subjects),
            "local_only_subjects": list(self.local_only_subjects),
            "fetch_ok": self.fetch_ok,
            "fetch_error": self.fetch_error,
            "cached": self.cached,
            "checked_at": self.checked_at,
            "last_fetch_at": self.last_fetch_at,
        }


def current_branch(root: Path) -> tuple[Optional[str], bool]:
    """(branch_name, detached) — branch_name is None only when even HEAD fails."""
    out = _git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=root, timeout=5.0)
    if out.returncode == 0 and out.stdout.strip():
        return out.stdout.strip(), False
    head = _git(["rev-parse", "--short", "HEAD"], cwd=root, timeout=5.0)
    if head.returncode == 0:
        return None, True  # detached HEAD — no branch to track
    return None, True


def _upstream_ref(root: Path, branch: Optional[str]) -> str:
    """The remote-tracking ref to compare against — ``@{u}`` if configured, else ``origin/<branch>``."""
    if branch:
        probe = _git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], cwd=root, timeout=5.0)
        if probe.returncode == 0 and probe.stdout.strip():
            return probe.stdout.strip()
        return f"origin/{branch}"
    return "origin/HEAD"


def is_dirty(root: Path) -> list[str]:
    """Porcelain status lines (working tree + index) — empty means clean."""
    out = _git(["status", "--porcelain"], cwd=root, timeout=10.0)
    if out.returncode != 0:
        return []
    return [line for line in out.stdout.splitlines() if line.strip()]


def fetch(root: Path, *, timeout: float = DEFAULT_TIMEOUT) -> tuple[bool, Optional[str]]:
    """``git fetch origin`` — the only network call in this module. Never mutates the tree."""
    try:
        out = _git(["fetch", "origin", "--prune", "--quiet"], cwd=root, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"git fetch timed out after {timeout:.0f}s (network unreachable?)"
    except OSError as exc:
        return False, f"git fetch failed to start: {exc}"
    if out.returncode != 0:
        return False, (out.stderr or out.stdout or "git fetch failed").strip()
    return True, None


def compute_status(root: Path) -> RemoteStatus:
    """Local-only (no network): current/remote commits, ahead/behind, dirty files."""
    branch, detached = current_branch(root)
    head = _git(["rev-parse", "HEAD"], cwd=root, timeout=5.0)
    current_commit = head.stdout.strip() if head.returncode == 0 else ""
    subj = _git(["log", "-1", "--format=%s"], cwd=root, timeout=5.0)
    current_subject = subj.stdout.strip() if subj.returncode == 0 else ""
    upstream = _upstream_ref(root, branch)
    remote_commit: Optional[str] = None
    behind = ahead = 0
    subjects: list[str] = []
    local_subjects: list[str] = []
    rc = _git(["rev-parse", "--verify", "-q", upstream], cwd=root, timeout=5.0)
    if rc.returncode == 0:
        remote_commit = rc.stdout.strip()
        counts = _git(["rev-list", "--left-right", "--count", f"{upstream}...HEAD"], cwd=root, timeout=10.0)
        if counts.returncode == 0:
            parts = counts.stdout.split()
            if len(parts) == 2:
                behind, ahead = int(parts[0]), int(parts[1])
        if behind:
            log = _git(["log", f"HEAD..{upstream}", "--format=%h %s"], cwd=root, timeout=10.0)
            if log.returncode == 0:
                subjects = [line for line in log.stdout.splitlines() if line.strip()]
        if ahead:
            local_log = _git(["log", f"{upstream}..HEAD", "--format=%h %s"], cwd=root, timeout=10.0)
            if local_log.returncode == 0:
                local_subjects = [line for line in local_log.stdout.splitlines() if line.strip()]
    return RemoteStatus(
        branch=branch, detached=detached, current_commit=current_commit,
        current_subject=current_subject, remote_commit=remote_commit,
        commits_behind=behind, commits_ahead=ahead,
        dirty_files=is_dirty(root), commit_subjects=subjects,
        local_only_subjects=local_subjects,
    )


def _cache_path(root: Path) -> Path:
    return _log_dir(root) / _STATUS_CACHE_NAME


def _read_cache(cache_path: Path) -> dict:
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _cache_time(data: dict, key: str) -> Optional[float]:
    try:
        return float(data[key])
    except (KeyError, ValueError, TypeError):
        return None


def _write_cache(cache_path: Path, data: dict) -> None:
    temp = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temp, cache_path)


def _write_last_fetch_at(cache_path: Path, when: float) -> None:
    _write_cache(cache_path, {"last_fetch_at": when, "last_attempt_at": when, "last_error": None})


def cached_status(root: Path, *, force: bool = False, max_age: float = DEFAULT_MAX_AGE,
                   timeout: float = DEFAULT_TIMEOUT,
                   retry_after_failure: float = DEFAULT_RETRY_AFTER_FAILURE) -> RemoteStatus:
    """The read path for ``GET /api/update/status``.

    The network ``fetch`` is throttled to at most once per ``max_age`` seconds unless
    ``force`` — dirty/ahead/behind are always recomputed live from local refs (cheap,
    no network), so a stale cache never shows a stale WORKING-TREE state, only a
    possibly-stale remote-commit view. On a fetch failure the previous remote-tracking
    refs are kept and reported honestly via ``fetch_ok=False`` / ``fetch_error``.

    Unforced, the throttle also holds when the remote is unreachable (security audit
    2026-11-14, item 5 — the route is a GET any web page can fire): every ATTEMPT is recorded,
    and a new one waits ``min(max_age, retry_after_failure)`` after the last, success or not;
    a read in that window reports the last failure instead of fetching again. And only one
    unforced fetch runs per process at a time — a read arriving while one is in flight is
    answered from local refs rather than queueing a second ``git fetch``. ``force`` (the
    update pipeline itself, never an HTTP read) bypasses both.
    """
    _require_repo(root)
    cache_path = _cache_path(root)
    cache = _read_cache(cache_path)
    last_fetch_at = _cache_time(cache, "last_fetch_at")
    last_attempt_at = _cache_time(cache, "last_attempt_at")
    last_error = cache.get("last_error") if isinstance(cache.get("last_error"), str) else None
    now = time.time()
    due = last_fetch_at is None or (now - last_fetch_at) >= max_age
    retry_gap = min(max_age, retry_after_failure)
    may_retry = last_attempt_at is None or not (0 <= now - last_attempt_at < retry_gap)
    do_fetch = force or (due and may_retry)
    locked = False
    if do_fetch:
        locked = _FETCH_LOCK.acquire(blocking=force)
        do_fetch = locked
    # A skipped fetch whose LAST attempt failed still reports that failure (the remote view is
    # stale) — a throttled read must not flip the pill to "up to date".
    stale_failure = (last_error is not None and last_attempt_at is not None
                     and (last_fetch_at is None or last_attempt_at > last_fetch_at))
    fetch_ok, fetch_error = (False, last_error) if stale_failure else (True, None)
    try:
        if do_fetch:
            fetch_ok, fetch_error = fetch(root, timeout=timeout)
            if fetch_ok:
                _write_last_fetch_at(cache_path, now)
                last_fetch_at = now
            else:
                _write_cache(cache_path, {"last_fetch_at": last_fetch_at, "last_attempt_at": now,
                                          "last_error": fetch_error or "git fetch failed"})
    finally:
        if locked:
            _FETCH_LOCK.release()
    status = compute_status(root)
    status.fetch_ok = fetch_ok
    status.fetch_error = fetch_error
    status.cached = not do_fetch
    status.checked_at = now
    status.last_fetch_at = last_fetch_at
    return status


@dataclass
class PreflightResult:
    ok: bool
    reasons: list[str]


def preflight(status: RemoteStatus) -> PreflightResult:
    """The refusal gate: dirty tree, diverged history, or a detached checkout all block.

    Never called with a network-failed status by :func:`run_update` (that refuses one
    level up with the fetch error) — this only judges the WORKING TREE / HISTORY shape.
    """
    reasons: list[str] = []
    if status.detached:
        reasons.append("repository is in a detached HEAD state (no branch to fast-forward)")
    if status.dirty_files:
        shown = status.dirty_files[:20]
        more = f" (+{len(status.dirty_files) - 20} more)" if len(status.dirty_files) > 20 else ""
        reasons.append("working tree is dirty: " + "; ".join(shown) + more)
    if status.diverged:
        shown = status.local_only_subjects[:20]
        if status.commits_behind:
            reasons.append(
                f"local branch has {status.commits_ahead} commit(s) not on origin and is "
                f"{status.commits_behind} behind — cannot fast-forward: " + "; ".join(shown)
            )
        else:
            reasons.append(
                f"local branch has {status.commits_ahead} commit(s) not pushed to origin — "
                f"updating a checkout with local work stays a manual act: " + "; ".join(shown)
            )
    return PreflightResult(ok=not reasons, reasons=reasons)


def fast_forward(root: Path, branch: Optional[str], *, timeout: float = DEFAULT_TIMEOUT) -> tuple[bool, str]:
    """``git merge --ff-only`` — the ONLY history-mutating call. Aborts untouched on failure."""
    upstream = _upstream_ref(root, branch)
    try:
        out = _git(["merge", "--ff-only", upstream], cwd=root, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"git merge --ff-only timed out after {timeout:.0f}s"
    except OSError as exc:
        return False, f"git merge --ff-only failed to start: {exc}"
    message = (out.stdout or out.stderr or "").strip()
    return out.returncode == 0, message
