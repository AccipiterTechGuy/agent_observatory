"""Train worktrees kept after their runs — listed on /train, deleted on the operator's ✕.

Every departure checks out ``<repo>/.train-worktrees/<run_id>`` on branch ``train/<run_id>``
(:mod:`conveyor_engine.workspace`). The delayed reap (:func:`branch_janitor.sweep_reap`) removes a
SHIPPED run's worktree once its landing window closes — but only a CLEAN one, and never a blocked
or orphaned run's. Those leftovers pile up (tens of GB), so the /train top bar lists them and lets
the operator delete one.

Safety rules, all enforced HERE (the route in ``api/train.py`` is a thin validator — the
observatory's service code stays read-only):

* only a path that IS ``<repo>/.train-worktrees/<run_id>`` AND is registered in that repo's
  ``git worktree list`` can be deleted — never an arbitrary directory;
* the OWNING run is found through its run.json ``workspace`` (a departure that found its run id
  taken names the folder ``<run_id>-<ts>``, so the folder name alone is not proof), and the
  folder must not be a symlink — ``.train-worktrees`` itself included;
* a worktree is never deleted while its run is DEPARTING/RUNNING, holds a live lane lock, or is
  SHIPPED but still inside its landing window (no ``.landed`` marker and younger than the
  autoclose delay — the SU may still be merging/pushing in it; the same gate
  :func:`branch_janitor.sweep_reap` waits for). Unreadable locks refuse every delete;
* a worktree with uncommitted/untracked changes is refused unless the caller passes
  ``force=True`` (the UI's explicit "Delete with changes" confirm), and the refusal names the files;
* the branch ``train/<run_id>`` is ALWAYS kept — only the folder goes.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from . import branch_janitor, runlock, runs
from . import settings as _settings
from .workspace import TRAIN_WORKTREE_SUBDIR

#: run statuses whose worktree an engine is still working in
IN_USE_STATUSES = frozenset({"departing", "running"})
#: how many changed paths a listing / refusal carries (the count is always exact)
CHANGED_PREVIEW = 20
#: the listing runs `du` over every worktree (tens of GB) — reuse it this long; a delete clears it
LIST_CACHE_S = 60.0
_list_cache: dict = {"at": 0.0, "rows": None}
# One rebuild at a time: the listing is a GET (never Origin-checked), and each rebuild spawns git
# + `du` per worktree — concurrent requests used to each start the whole set.
_list_lock = threading.Lock()


class WorktreeError(Exception):
    """A refused or failed delete; ``code`` is the HTTP-ish category the route maps."""

    def __init__(self, message: str, code: str = "bad", changes: Optional[list] = None):
        super().__init__(message)
        self.code = code
        self.changes = changes or []


def _git(args: list, cwd: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, encoding="utf-8")


def _read_git(args: list, cwd: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    """A READ query in a repo/worktree agents write to — through observatory.changes' hardening
    (no fsmonitor / hooks / filter / lazy-fetch programs from the repo's own config, no index
    rewrite under a working agent). Security audit 2026-11-14, item 5: the listing is a GET.
    Raises RuntimeError / OSError / SubprocessError; callers fail safe."""
    from observatory.changes import run_readonly_git
    return run_readonly_git(cwd, args, timeout=timeout)


def _expand(path: str) -> str:
    return os.path.realpath(os.path.expanduser(path)) if path else ""


def _known_repos() -> list:
    """Every repo a train run or card has pointed at (run.json ``repo_root``, card ``repo_path``),
    plus the suite's own checkout. Deduplicated, real git repos only."""
    seen: list = []

    def add(p: str) -> None:
        p = _expand(p)
        if p and p not in seen and Path(p, ".git").exists():
            seen.append(p)

    add(str(runs._main_suite_root()))
    try:
        for rj in sorted(runs._runs_root().glob("*/run.json")):
            try:
                add(json.loads(rj.read_text(encoding="utf-8")).get("repo_root") or "")
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    try:
        import train_store
        for card in train_store.list_cards():
            add(card.get("repo_path") or "")
    except Exception:  # noqa: BLE001 — a store hiccup must not hide the worktrees we can see
        pass
    return seen


def _registered_train_worktrees(repo: str) -> dict:
    """``{path: branch}`` for this repo's registered worktrees directly under ``.train-worktrees/``."""
    try:
        r = _read_git(["worktree", "list", "--porcelain"], cwd=repo)
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return {}
    if r.returncode != 0:
        return {}
    entries, cur = {}, None
    for line in r.stdout.splitlines():
        if line.startswith("worktree "):
            cur = os.path.normpath(line[len("worktree "):])   # git prints C:/x/y on Windows
            entries[cur] = ""
        elif line.startswith("branch ") and cur is not None:
            entries[cur] = line[len("branch "):].replace("refs/heads/", "", 1)
    base = os.path.realpath(os.path.join(repo, TRAIN_WORKTREE_SUBDIR))
    return {p: b for p, b in entries.items() if os.path.dirname(os.path.realpath(p)) == base}


def _changes(path: str) -> list:
    """``git status --porcelain`` lines of a worktree (["?? <unreadable>"] if git fails: fail safe).

    The hardened status does not descend into submodules (each has its own config, whose programs
    it would run), so a worktree WITH submodules gets a fail-safe line too: their changes are not
    inspected, and a delete then needs the explicit "Delete with changes" confirm."""
    try:
        r = _read_git(["status", "--porcelain"], cwd=path)
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return ["?? <could not read git status>"]
    if r.returncode != 0:
        return ["?? <could not read git status>"]
    lines = [l for l in r.stdout.splitlines() if l.strip()]
    if os.path.lexists(os.path.join(path, ".gitmodules")):
        lines.append("?? <submodules not inspected>")
    return lines


def _size_bytes(path: str) -> Optional[int]:
    try:
        r = subprocess.run(["du", "-sk", path], capture_output=True, text=True, timeout=60, encoding="utf-8")
        return int(r.stdout.split()[0]) * 1024 if r.returncode == 0 and r.stdout else None
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return None


def _in_use_run_ids() -> Optional[set]:
    """Run ids a live lane lock holds — or None when the locks cannot be read (fail SAFE: the
    caller then treats every worktree as busy, exactly like sweep_reap reaps nothing)."""
    try:
        return {str(l.get("run_id")) for l in runlock.live_locks().values() if l.get("run_id")}
    except Exception:  # noqa: BLE001
        return None


def _owner_map() -> dict:
    """``{realpath(workspace): run_id}`` from every run.json — the worktree's REAL owner."""
    out = {}
    for rid in runs.list_run_ids():
        try:
            ws = (runs.read_run(rid) or {}).get("workspace") or ""
        except Exception:  # noqa: BLE001
            continue
        if ws:
            out[os.path.realpath(ws)] = rid
    return out


def _busy_reason(run_id: str, data: dict, locked: Optional[set], now: float) -> str:
    """Why this run's worktree must not be deleted right now ("" = free to delete)."""
    if locked is None:
        return "train lane locks could not be read"
    if run_id and run_id in locked:
        return "a train lane is driving this run"
    status = str(data.get("status") or "")
    if status in IN_USE_STATUSES:
        return f"the run is {status}"
    if status == "shipped" and run_id and not runs.landed(run_id):
        shipped = runs.parse_iso(data.get("shipped_at") or "")
        if shipped is None or now - shipped < _settings.autoclose_delay_minutes() * 60.0:
            return "the run is still landing (merge/push may be running in it)"
    return ""


def _card_title(slug: str) -> str:
    if not slug:
        return ""
    try:
        import train_store
        card = train_store.read_card(slug)
        return (card or {}).get("title") or slug
    except Exception:  # noqa: BLE001
        return slug


def _owner(path: str, owners: dict) -> str:
    """The run that owns this worktree: its run.json ``workspace``, else the folder name."""
    return owners.get(os.path.realpath(path)) or os.path.basename(path)


def _describe(repo: str, path: str, branch: str, locked: Optional[set], owners: dict, now: float) -> dict:
    folder = os.path.basename(path)
    owner = _owner(path, owners)
    run = runs.read_run(owner) or {}
    status = run.get("status") or ""
    busy = _busy_reason(owner, run, locked, now)
    changes = _changes(path)
    return {
        "repo": repo,
        "repo_display": repo.replace(os.path.expanduser("~"), "~", 1),
        "run_id": folder,
        "owner_run_id": owner,
        "path": path,
        "branch": branch,
        "card_slug": run.get("card_slug") or "",
        "card_title": _card_title(run.get("card_slug") or ""),
        "status": status or "no record",
        "in_use": bool(busy),
        "busy_reason": busy,
        "changed": len(changes),
        "changes": changes[:CHANGED_PREVIEW],
        "size_bytes": _size_bytes(path),
    }


def list_worktrees(*, fresh: bool = False) -> list:
    """Every kept train worktree across the known repos, biggest first (cached LIST_CACHE_S)."""
    now = time.time()
    if not fresh and _list_cache["rows"] is not None and now - _list_cache["at"] < LIST_CACHE_S:
        return _list_cache["rows"]
    if not _list_lock.acquire(blocking=_list_cache["rows"] is None or fresh):
        return _list_cache["rows"]          # a rebuild is running: serve the last listing meanwhile
    try:
        now = time.time()
        if not fresh and _list_cache["rows"] is not None and now - _list_cache["at"] < LIST_CACHE_S:
            return _list_cache["rows"]      # it finished while this request waited
        locked = _in_use_run_ids()
        owners = _owner_map()
        rows = []
        for repo in _known_repos():
            for path, branch in _registered_train_worktrees(repo).items():
                rows.append(_describe(repo, path, branch, locked, owners, now))
        rows.sort(key=lambda r: -(r["size_bytes"] or 0))
        _list_cache.update(at=now, rows=rows)
        return rows
    finally:
        _list_lock.release()


def delete_worktree(repo: str, run_id: str, *, force: bool = False) -> dict:
    """Delete ONE train worktree (keeping its branch). Raises :class:`WorktreeError`.

    ``repo`` must be one of :func:`_known_repos` and ``<repo>/.train-worktrees/<run_id>`` must be a
    registered worktree there; a run still using it is refused; uncommitted/untracked changes are
    refused (code ``dirty``, with the changed paths) unless ``force``."""
    if not isinstance(repo, str) or not isinstance(run_id, str) or not repo or not run_id:
        raise WorktreeError("repo and run_id are required")
    if "/" in run_id or "\\" in run_id or run_id in (".", "..") or "\x00" in run_id:
        raise WorktreeError("invalid run_id")
    repo_real = _expand(repo)
    if repo_real not in _known_repos():
        raise WorktreeError("not a repo the train has worked in", code="notfound")
    base = os.path.join(repo_real, TRAIN_WORKTREE_SUBDIR)
    path = os.path.join(base, run_id)
    if os.path.islink(base) or os.path.islink(path):
        raise WorktreeError("refusing a symlinked worktree path")
    registered = _registered_train_worktrees(repo_real)
    match = [p for p in registered if os.path.basename(p) == run_id
             and os.path.realpath(p) == os.path.realpath(path)]
    if not match:
        raise WorktreeError("no such train worktree", code="notfound")
    path = match[0]
    owner = _owner(path, _owner_map())
    now = time.time()
    busy = _busy_reason(owner, runs.read_run(owner) or {}, _in_use_run_ids(), now)
    if not busy and owner != run_id:      # the folder name may itself be a run id a lane holds
        busy = _busy_reason(run_id, runs.read_run(run_id) or {}, _in_use_run_ids(), now)
    if busy:
        raise WorktreeError(f"not deleted — {busy}", code="busy")
    changes = _changes(path)
    if changes and not force:
        raise WorktreeError(f"{len(changes)} uncommitted/untracked change(s) — confirm to delete them",
                            code="dirty", changes=changes[:CHANGED_PREVIEW])
    size = _size_bytes(path)
    if changes:
        # explicit operator confirm: the same command the clean path uses after its own check
        r = _git(["worktree", "remove", "--force", path], cwd=repo_real)
        if r.returncode != 0:
            raise WorktreeError(f"git worktree remove failed: {r.stderr.strip()[:200]}", code="err")
        _git(["worktree", "prune"], cwd=repo_real)
    else:
        res = branch_janitor.remove_worktree(repo_real, path)
        if not res.get("removed"):
            raise WorktreeError(res.get("reason") or "worktree remove failed", code="err")
    _list_cache.update(at=0.0, rows=None)
    return {"run_id": run_id, "repo": repo_real, "path": path, "freed_bytes": size,
            "discarded_changes": len(changes), "branch_kept": registered.get(path) or "(detached)"}
