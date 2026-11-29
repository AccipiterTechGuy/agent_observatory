"""branch janitor — THE RULE (a branch may be deleted ONLY when its tip is an ancestor of
master) exercised against REAL tmp git repos, for both halves of the tool:

1. ``conveyor_engine.branch_janitor`` — the pure git core the per-ship engine hook uses.
2. ``scripts/branch_janitor.py`` — the standalone backlog sweep CLI, driven as a subprocess
   (it is deliberately stdlib-only / not importable as a package from here — see its own
   docstring for why).

All offline: every repo here is a throwaway ``tmp_path`` git init, never the suite's own repo.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from conveyor_engine import branch_janitor as core

_SCRIPT = Path(__file__).resolve().parent.parent.parent / "scripts" / "branch_janitor.py"


# ------------------------------------------------------------------------------ git fixtures
def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, encoding="utf-8")


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "master")   # never the machine's init.defaultBranch
    _git(path, "config", "user.email", "t@train.test")
    _git(path, "config", "user.name", "train test")
    (path / "f.txt").write_text("seed\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "seed")
    return path


def _branch_from_current(path: Path, name: str, *, merge_back: bool) -> None:
    """New branch off HEAD with one extra commit; optionally ``--no-ff`` merged back."""
    base = _git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    _git(path, "checkout", "-q", "-b", name)
    (path / f"{name.replace('/', '_')}.txt").write_text("work\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", f"work on {name}")
    _git(path, "checkout", "-q", base)
    if merge_back:
        _git(path, "merge", "-q", "--no-ff", name, "-m", f"merge {name}")


@pytest.fixture
def repo(tmp_path) -> Path:
    return _init_repo(tmp_path / "repo")


# ============================================================= core: is_merged / branch_exists
def test_is_merged_true_for_a_no_ff_merged_branch(repo):
    _branch_from_current(repo, "train/merged", merge_back=True)
    assert core.is_merged(str(repo), "train/merged") is True


def test_is_merged_false_for_a_diverged_unmerged_branch(repo):
    _branch_from_current(repo, "train/unmerged", merge_back=False)
    assert core.is_merged(str(repo), "train/unmerged") is False


def test_is_merged_false_for_a_missing_branch(repo):
    assert core.is_merged(str(repo), "train/does-not-exist") is False


def test_branch_exists(repo):
    _branch_from_current(repo, "train/x", merge_back=True)
    assert core.branch_exists(str(repo), "train/x") is True
    assert core.branch_exists(str(repo), "train/nope") is False


# ==================================================================== core: worktree_branches
def test_worktree_branches_maps_branch_to_path(repo):
    wt = repo.parent / "wt1"
    _git(repo, "worktree", "add", "-q", "-b", "train/wt-branch", str(wt))
    mapping = core.worktree_branches(str(repo))
    assert mapping.get("train/wt-branch") == str(wt)


# ======================================================== core: delete_branch_if_merged (RULE)
def test_delete_branch_if_merged_deletes_a_merged_branch(repo):
    _branch_from_current(repo, "train/merged", merge_back=True)
    out = core.delete_branch_if_merged(str(repo), "train/merged")
    assert out == {"deleted": True, "reason": "merged"}
    assert core.branch_exists(str(repo), "train/merged") is False


def test_delete_branch_if_merged_deletes_even_when_head_is_elsewhere(repo):
    """Regression (audit 2026-07-19, FAIL #1): a branch fully merged into MASTER must delete
    even when the repo's CURRENT checkout is some unrelated third branch — ``git branch -d``'s
    own HEAD-relative safety check can refuse it there (it checks ancestry of HEAD/upstream,
    not master), which is exactly why this function must use ``-D`` once ITS OWN
    merge-base-against-master check (THE RULE) has already passed."""
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _branch_from_current(repo, "train/merged", merge_back=True)
    _git(repo, "checkout", "-q", "-b", "feature", base)   # HEAD now sees NEITHER commit
    out = core.delete_branch_if_merged(str(repo), "train/merged")
    assert out == {"deleted": True, "reason": "merged"}
    assert core.branch_exists(str(repo), "train/merged") is False


def test_delete_branch_if_merged_keeps_an_unmerged_branch(repo):
    _branch_from_current(repo, "train/unmerged", merge_back=False)
    out = core.delete_branch_if_merged(str(repo), "train/unmerged")
    assert out["deleted"] is False
    assert "not merged" in out["reason"]
    assert core.branch_exists(str(repo), "train/unmerged") is True


def test_delete_branch_if_merged_skips_current_branch(repo):
    _git(repo, "checkout", "-q", "-b", "train/current")
    (repo / "extra.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "extra")
    out = core.delete_branch_if_merged(str(repo), "train/current")
    assert out == {"deleted": False, "reason": "current branch"}
    assert core.branch_exists(str(repo), "train/current") is True


def test_delete_branch_if_merged_skips_worktree_attached_branch(repo):
    wt = repo.parent / "wt2"
    _git(repo, "worktree", "add", "-q", "-b", "train/attached", str(wt))
    # merge it back so THE RULE alone would allow deletion — the worktree attachment must
    # still refuse it, and say why.
    _git(repo, "merge", "-q", "--no-ff", "train/attached", "-m", "merge attached")
    out = core.delete_branch_if_merged(str(repo), "train/attached")
    assert out["deleted"] is False
    assert "checked out in worktree" in out["reason"]
    assert str(wt) in out["reason"]
    assert core.branch_exists(str(repo), "train/attached") is True


def test_delete_branch_if_merged_dry_run_deletes_nothing(repo):
    _branch_from_current(repo, "train/merged", merge_back=True)
    out = core.delete_branch_if_merged(str(repo), "train/merged", dry_run=True)
    assert out == {"deleted": False, "reason": "dry-run"}
    assert core.branch_exists(str(repo), "train/merged") is True


def test_delete_branch_if_merged_no_such_branch(repo):
    out = core.delete_branch_if_merged(str(repo), "train/ghost")
    assert out == {"deleted": False, "reason": "no such branch"}


# ============================================================================= core: worktree
def test_remove_worktree_clean(repo):
    wt = repo.parent / "wt3"
    _git(repo, "worktree", "add", "-q", "-b", "train/wt3", str(wt))
    out = core.remove_worktree(str(repo), str(wt))
    assert out == {"removed": True, "reason": ""}
    assert not wt.is_dir()
    # the branch survives — worktree removal never deletes a ref
    assert core.branch_exists(str(repo), "train/wt3") is True


def test_remove_worktree_refuses_dirty(repo):
    wt = repo.parent / "wt4"
    _git(repo, "worktree", "add", "-q", "-b", "train/wt4", str(wt))
    (wt / "scratch.txt").write_text("uncommitted\n", encoding="utf-8")
    out = core.remove_worktree(str(repo), str(wt))
    assert out["removed"] is False
    assert "uncommitted" in out["reason"]
    assert wt.is_dir()


def test_remove_worktree_dry_run_removes_nothing(repo):
    wt = repo.parent / "wt5"
    _git(repo, "worktree", "add", "-q", "-b", "train/wt5", str(wt))
    out = core.remove_worktree(str(repo), str(wt), dry_run=True)
    assert out == {"removed": False, "reason": "dry-run"}
    assert wt.is_dir()


# ================================================================================ core: reap_run
def test_reap_run_merged_removes_worktree_and_deletes_branch(repo):
    wt = repo.parent / "wt6"
    _git(repo, "worktree", "add", "-q", "-b", "train/reap1", str(wt))
    _git(repo, "merge", "-q", "--no-ff", "train/reap1", "-m", "merge reap1")
    out = core.reap_run(str(repo), "train/reap1", str(wt), merged=True)
    assert out["worktree_removed"] is True
    assert out["branch_deleted"] is True
    assert core.branch_exists(str(repo), "train/reap1") is False


def test_reap_run_branch_ready_ship_keeps_branch_but_removes_worktree(repo):
    """``merged=False`` (a branch-ready ship / toggle OFF) — worktree still reclaimed, branch
    NEVER even attempted, regardless of what THE RULE would say."""
    wt = repo.parent / "wt7"
    _git(repo, "worktree", "add", "-q", "-b", "train/reap2", str(wt))
    _git(repo, "merge", "-q", "--no-ff", "train/reap2", "-m", "merge reap2")  # coincidentally merged
    out = core.reap_run(str(repo), "train/reap2", str(wt), merged=False)
    assert out["worktree_removed"] is True
    assert out["branch_deleted"] is False
    assert "branch-ready" in out["branch_reason"]
    assert core.branch_exists(str(repo), "train/reap2") is True


def test_reap_run_dirty_worktree_leaves_branch_alone(repo):
    wt = repo.parent / "wt8"
    _git(repo, "worktree", "add", "-q", "-b", "train/reap3", str(wt))
    _git(repo, "merge", "-q", "--no-ff", "train/reap3", "-m", "merge reap3")
    (wt / "dirty.txt").write_text("x\n", encoding="utf-8")
    out = core.reap_run(str(repo), "train/reap3", str(wt), merged=True)
    assert out["worktree_removed"] is False
    assert out["branch_deleted"] is False
    assert "worktree not removed" in out["branch_reason"]
    assert core.branch_exists(str(repo), "train/reap3") is True


# =========================================================================== CLI: scripts/
def _run_cli(repo: Path, *extra) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(_SCRIPT), "--repo", str(repo), *extra],
                          capture_output=True, text=True, timeout=30, encoding="utf-8")


def test_script_exists_and_is_the_expected_module():
    assert _SCRIPT.is_file(), f"scripts/branch_janitor.py not found at {_SCRIPT}"


def test_cli_dry_run_deletes_nothing_and_reports_would_delete(repo):
    _branch_from_current(repo, "train/merged", merge_back=True)
    _branch_from_current(repo, "train/unmerged", merge_back=False)
    r = _run_cli(repo)
    assert r.returncode == 0, r.stderr
    assert "would delete: train/merged" in r.stdout
    assert "kept (unmerged): train/unmerged" in r.stdout
    assert "DRY-RUN" in r.stdout
    # nothing touched
    assert core.branch_exists(str(repo), "train/merged") is True
    assert core.branch_exists(str(repo), "train/unmerged") is True


def test_cli_apply_deletes_merged_keeps_unmerged(repo):
    _branch_from_current(repo, "train/merged", merge_back=True)
    _branch_from_current(repo, "train/unmerged", merge_back=False)
    r = _run_cli(repo, "--apply")
    assert r.returncode == 0, r.stderr
    assert "deleted: train/merged" in r.stdout
    assert core.branch_exists(str(repo), "train/merged") is False
    assert core.branch_exists(str(repo), "train/unmerged") is True


def test_cli_apply_deletes_merged_branch_even_when_head_is_elsewhere(repo):
    """Regression (audit 2026-07-19, FAIL #1) — the auditor's exact repro: a branch merged
    into master must delete even while some unrelated third branch is checked out."""
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _branch_from_current(repo, "train/merged", merge_back=True)
    _git(repo, "checkout", "-q", "-b", "feature", base)
    r = _run_cli(repo, "--apply")
    assert r.returncode == 0, r.stderr
    assert "deleted: train/merged" in r.stdout
    assert core.branch_exists(str(repo), "train/merged") is False


def test_cli_never_touches_non_crew_train_branch_names(repo):
    _branch_from_current(repo, "feature/whatever", merge_back=True)
    r = _run_cli(repo, "--apply")
    assert r.returncode == 0, r.stderr
    assert "feature/whatever" not in r.stdout
    assert core.branch_exists(str(repo), "feature/whatever") is True


def test_cli_never_touches_current_branch(repo):
    _git(repo, "checkout", "-q", "-b", "train/current")
    (repo / "extra.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "extra")
    r = _run_cli(repo, "--apply")
    assert r.returncode == 0, r.stderr
    assert "skipped (current branch): train/current" in r.stdout
    assert core.branch_exists(str(repo), "train/current") is True


def test_cli_skips_worktree_attached_branch_with_reason(repo):
    wt = repo.parent / "wt_cli"
    _git(repo, "worktree", "add", "-q", "-b", "train/attached", str(wt))
    _git(repo, "merge", "-q", "--no-ff", "train/attached", "-m", "merge attached")
    r = _run_cli(repo, "--apply")
    assert r.returncode == 0, r.stderr
    assert "checked out in worktree" in r.stdout
    assert "train/attached" in r.stdout
    assert core.branch_exists(str(repo), "train/attached") is True


def test_cli_summary_line_counts(repo):
    _branch_from_current(repo, "train/merged", merge_back=True)
    _branch_from_current(repo, "train/unmerged", merge_back=False)
    r = _run_cli(repo, "--apply")
    assert r.returncode == 0, r.stderr
    summary = [ln for ln in r.stdout.splitlines() if ln.startswith("summary:")]
    assert summary, r.stdout
    assert "deleted=1" in summary[0]
    assert "kept-unmerged=1" in summary[0]


# ------------------------------------------------------------------- CLI: train worktree janitor
def _write_run_json(train_runs_dir: Path, run_id: str, status: str) -> None:
    d = train_runs_dir / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps({"status": status}), encoding="utf-8")


def test_cli_removes_shipped_train_worktree_backlog(repo):
    run_id = "2026-01-01_0001"
    _write_run_json(repo / "train_runs", run_id, "shipped")
    wt = repo / ".train-worktrees" / run_id
    _git(repo, "worktree", "add", "-q", "-b", f"train/{run_id}", str(wt))
    r = _run_cli(repo, "--apply")
    assert r.returncode == 0, r.stderr
    assert f"removed (shipped {run_id})" in r.stdout
    assert not wt.is_dir()


def test_cli_reports_but_never_removes_blocked_or_unknown_train_worktree(repo):
    blocked_id, unknown_id = "2026-01-01_0002", "2026-01-01_0003"
    _write_run_json(repo / "train_runs", blocked_id, "blocked")
    wt_blocked = repo / ".train-worktrees" / blocked_id
    _git(repo, "worktree", "add", "-q", "-b", f"train/{blocked_id}", str(wt_blocked))
    wt_unknown = repo / ".train-worktrees" / unknown_id  # no run.json at all
    wt_unknown.mkdir(parents=True)
    r = _run_cli(repo, "--apply")
    assert r.returncode == 0, r.stderr
    assert f"report-only (blocked, run {blocked_id})" in r.stdout
    assert unknown_id in r.stdout
    assert wt_blocked.is_dir()
    assert wt_unknown.is_dir()


def test_cli_reports_crew_worktrees_only_never_removes(repo):
    crew_dir = repo / ".crew-worktrees" / "some-crew"
    crew_dir.mkdir(parents=True)
    r = _run_cli(repo, "--apply")
    assert r.returncode == 0, r.stderr
    assert str(crew_dir) in r.stdout
    assert crew_dir.is_dir()


def test_cli_dry_run_removes_no_worktree(repo):
    run_id = "2026-01-01_0004"
    _write_run_json(repo / "train_runs", run_id, "shipped")
    wt = repo / ".train-worktrees" / run_id
    _git(repo, "worktree", "add", "-q", "-b", f"train/{run_id}", str(wt))
    r = _run_cli(repo)
    assert r.returncode == 0, r.stderr
    assert f"would remove (shipped {run_id})" in r.stdout
    assert wt.is_dir()


def test_cli_refuses_non_git_repo(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    r = _run_cli(plain)
    assert r.returncode != 0
    assert "not a git repository" in r.stderr


# ================================================= the default branch is the REPO's, not "master"
def test_default_branch_prefers_the_repos_own_head_name(tmp_path):
    """THE RULE was implemented against a literal "master", so a repo on `main` failed it for
    every branch it owned. Measured 2026-07-28: ~/example is on `main`, has no `master`, and had
    FIFTEEN merged train/* branches the janitor had silently declined to delete since it shipped
    — the reap looked healthy only because worktree removal never consults the rule."""
    repo = tmp_path / "mainrepo"
    _init_repo(repo)
    _git(repo, "branch", "-m", "main")
    assert core.default_branch(str(repo)) == "main"
    assert _git(repo, "rev-parse", "--verify", "--quiet", "master").returncode != 0


def test_default_branch_still_finds_master_and_degrades_safely(tmp_path):
    repo = _init_repo(tmp_path / "masterrepo")
    _git(repo, "branch", "-m", "master")
    assert core.default_branch(str(repo)) == "master"
    assert core.default_branch("") == core.DEFAULT_MASTER
    assert core.default_branch(str(tmp_path / "nope")) == core.DEFAULT_MASTER


def test_is_merged_against_a_main_repo_only_passes_with_the_real_default(tmp_path):
    """The bug in one assertion: the same merged branch reads False against "master", True
    against the branch the repo actually uses."""
    repo = _init_repo(tmp_path / "r")
    _git(repo, "branch", "-m", "main")
    _branch_from_current(repo, "train/2026-01-01_0001", merge_back=True)
    assert core.is_merged(str(repo), "train/2026-01-01_0001", master="master") is False
    assert core.is_merged(str(repo), "train/2026-01-01_0001",
                                    master=core.default_branch(str(repo))) is True


def _landed_on_origin_only(tmp_path) -> tuple:
    """Run 2026-10-20_0003's landing: a main-only repo with a bare origin; the SU merged the run
    branch in a detached side worktree and pushed HEAD to origin/main, so origin/main holds the
    merge and the local main still sits at the first commit."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], capture_output=True, check=True)
    repo = _init_repo(tmp_path / "r")
    _git(repo, "branch", "-m", "main")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "main")
    branch = "train/2026-10-20_0003"
    _branch_from_current(repo, branch, merge_back=False)
    land = tmp_path / "land"
    _git(repo, "worktree", "add", "-q", "--detach", str(land), "main")
    _git(land, "merge", "-q", "--no-ff", branch, "-m", f"merge {branch}")
    _git(land, "push", "-q", "origin", "HEAD:main")
    _git(repo, "worktree", "remove", "--force", str(land))
    assert _git(repo, "rev-parse", "main").stdout != _git(repo, "rev-parse", "origin/main").stdout
    return repo, branch


def test_a_branch_merged_and_pushed_from_a_side_worktree_counts_as_merged(tmp_path):
    repo, branch = _landed_on_origin_only(tmp_path)
    assert core.is_merged(str(repo), branch, master="main") is True
    assert core.delete_branch_if_merged(str(repo), branch, master="main") == {"deleted": True, "reason": "merged"}
    assert core.branch_exists(str(repo), branch) is False


def test_cli_apply_deletes_a_branch_merged_only_on_origin(tmp_path):
    repo, branch = _landed_on_origin_only(tmp_path)
    r = _run_cli(repo, "--master", "main", "--apply")
    assert r.returncode == 0, r.stderr
    assert f"deleted: {branch}" in r.stdout
    assert core.branch_exists(str(repo), branch) is False


def test_unmerged_reason_names_the_branch_it_checked(tmp_path):
    repo = _init_repo(tmp_path / "r")
    _git(repo, "branch", "-m", "main")
    _branch_from_current(repo, "train/unmerged", merge_back=False)
    out = core.delete_branch_if_merged(str(repo), "train/unmerged", master="main")
    assert out == {"deleted": False, "reason": "not merged (not an ancestor of main or origin/main)"}
    assert core.branch_exists(str(repo), "train/unmerged") is True


# ============================================================== artifact reclaim (the disk lane)
def test_reclaim_artifacts_frees_ignored_build_dirs_and_spares_everything_else(tmp_path):
    """The gigabytes are in `target/`, not in the worktree. A worktree that must be KEPT (real
    uncommitted work) can still give its build output back — measured 2026-07-28: an orphaned run
    held 7.7 GB of `target/` beside 29 modified tracked files that must never be touched."""
    repo = _init_repo(tmp_path / "r")
    (repo / ".gitignore").write_text("target/\nnode_modules/\n", encoding="utf-8")
    _git(repo, "add", "-A"); _git(repo, "commit", "-q", "-m", "ignore build output")
    (repo / "target").mkdir(); (repo / "target" / "big.rlib").write_bytes(b"x" * 4096)
    (repo / "node_modules").mkdir(); (repo / "node_modules" / "dep.js").write_bytes(b"y" * 512)
    (repo / "build").mkdir(); (repo / "build" / "kept.txt").write_text("tracked source\n", encoding="utf-8")
    _git(repo, "add", "-f", "build/kept.txt"); _git(repo, "commit", "-q", "-m", "a REAL build dir")
    (repo / "src.rs").write_text("modified but uncommitted\n", encoding="utf-8")

    out = core.reclaim_artifacts(str(repo))
    assert set(out["dirs"]) == {"target", "node_modules"}
    assert out["freed"] >= 4096 + 512
    assert not (repo / "target").exists() and not (repo / "node_modules").exists()
    # a `build/` that git TRACKS is not build output — skipped, reported, never deleted
    assert (repo / "build" / "kept.txt").is_file()
    assert any("build" in s for s in out["skipped"])
    # and nothing touched the uncommitted work
    assert (repo / "src.rs").read_text(encoding="utf-8") == "modified but uncommitted\n"


def test_reclaim_artifacts_dry_run_deletes_nothing(tmp_path):
    repo = _init_repo(tmp_path / "r")
    (repo / ".gitignore").write_text("target/\n", encoding="utf-8")
    _git(repo, "add", "-A"); _git(repo, "commit", "-q", "-m", "ignore")
    (repo / "target").mkdir(); (repo / "target" / "a.o").write_bytes(b"z" * 2048)
    out = core.reclaim_artifacts(str(repo), dry_run=True)
    assert out["freed"] >= 2048 and (repo / "target").is_dir()
