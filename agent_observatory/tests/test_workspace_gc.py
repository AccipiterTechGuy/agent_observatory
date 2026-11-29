"""test_workspace_gc — the worktree/branch reaper (close + gc).

Each test builds a REAL git repo in a tmp dir so the helpers' `subprocess.run(['git', …])`
calls see real refs / worktrees / porcelain status. The repo holds one initial commit on
`master`, plus whatever crew/X branch + worktree the test stages. No network, no real
observatory — registry/cli are exercised separately.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from crew import workspace


# ---- helpers ---------------------------------------------------------------
def _run(args, cwd):
    return subprocess.run(args, cwd=str(cwd), check=True, capture_output=True, text=True, encoding="utf-8")


def _make_repo(tmp_path: Path) -> Path:
    """Init a real git repo with one commit on `master` (default Branch=master)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(["git", "init", "--initial-branch=master"], cwd=repo)
    _run(["git", "config", "user.email", "t@t"], cwd=repo)
    _run(["git", "config", "user.name", "t"], cwd=repo)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _run(["git", "add", "README.md"], cwd=repo)
    _run(["git", "commit", "-m", "init"], cwd=repo)
    return repo


def _commit(cwd: Path, msg: str, fname: str = "x.txt", body: str = "x") -> None:
    (cwd / fname).write_text(body, encoding="utf-8")
    _run(["git", "add", fname], cwd=cwd)
    _run(["git", "commit", "-m", msg], cwd=cwd)


# ---- is_dirty / is_branch_merged -----------------------------------------
def test_is_dirty_clean(tmp_path):
    repo = _make_repo(tmp_path)
    plan = workspace.prepare("c1", str(repo), base_ref="HEAD")
    assert plan.is_worktree
    assert workspace.is_dirty(plan) is False
    workspace.teardown("c1", plan, force=True)


def test_is_dirty_uncommitted_file(tmp_path):
    repo = _make_repo(tmp_path)
    plan = workspace.prepare("c1", str(repo), base_ref="HEAD")
    (Path(plan.path) / "wip.md").write_text("wip\n", encoding="utf-8")
    assert workspace.is_dirty(plan) is True
    # teardown must REFUSE without force, surface the reason
    out = workspace.teardown("c1", plan, keep_branch=True)
    assert out["skipped_dirty"] is True
    assert "uncommitted" in out["reason"]
    assert Path(plan.path).is_dir()                    # survived
    # force=True overrides the safety (this is what abort uses)
    out2 = workspace.teardown("c1", plan, keep_branch=True, force=True)
    assert out2.get("removed") is True


def test_is_dirty_plain_plan_is_never_dirty():
    plan = workspace.WorkspacePlan("/nonexistent", "", False, "", "")
    assert workspace.is_dirty(plan) is False


def test_is_branch_merged_yes_no(tmp_path):
    repo = _make_repo(tmp_path)
    plan = workspace.prepare("c2", str(repo), base_ref="HEAD")
    _commit(Path(plan.path), "crew c2 work", "c2.txt", "c2")
    # not merged into master yet → False
    assert workspace.is_branch_merged(repo, plan.branch, "HEAD") is False
    # merge into master, then it's an ancestor of master/HEAD → True
    _run(["git", "merge", "--no-ff", plan.branch, "-m", "merge c2"], cwd=repo)
    assert workspace.is_branch_merged(repo, plan.branch, "HEAD") is True
    workspace.teardown("c2", plan, force=True)


# ---- teardown policy ------------------------------------------------------
def test_teardown_keeps_unmerged_branch(tmp_path):
    repo = _make_repo(tmp_path)
    plan = workspace.prepare("c3", str(repo), base_ref="HEAD")
    _commit(Path(plan.path), "crew c3 work", "c3.txt", "c3")
    out = workspace.teardown("c3", plan, keep_branch=False)
    assert out.get("removed") is True
    assert out.get("branch_kept") is True       # refused to delete unmerged
    assert "not merged" in (out.get("reason") or "")
    # branch still exists
    r = subprocess.run(["git", "rev-parse", "--verify", "--quiet", plan.branch],
                       cwd=repo, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0


def test_teardown_deletes_merged_branch(tmp_path):
    repo = _make_repo(tmp_path)
    plan = workspace.prepare("c4", str(repo), base_ref="HEAD")
    _commit(Path(plan.path), "crew c4 work", "c4.txt", "c4")
    _run(["git", "merge", "--no-ff", plan.branch, "-m", "merge c4"], cwd=repo)
    out = workspace.teardown("c4", plan, keep_branch=False)
    assert out.get("removed") is True
    assert out.get("branch_deleted") is True
    assert out.get("branch_kept") is False
    r = subprocess.run(["git", "rev-parse", "--verify", "--quiet", plan.branch],
                       cwd=repo, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode != 0


def test_teardown_keep_branch_does_not_delete(tmp_path):
    repo = _make_repo(tmp_path)
    plan = workspace.prepare("c5", str(repo), base_ref="HEAD")
    _commit(Path(plan.path), "crew c5 work", "c5.txt", "c5")
    # even after merging, keep_branch=True should keep it
    _run(["git", "merge", "--no-ff", plan.branch, "-m", "merge c5"], cwd=repo)
    out = workspace.teardown("c5", plan, keep_branch=True)
    assert out.get("branch_kept") is True
    assert out.get("branch_deleted") in (False, None)
    r = subprocess.run(["git", "rev-parse", "--verify", "--quiet", plan.branch],
                       cwd=repo, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0


# ---- gc_crew (dry-run / apply) -------------------------------------------
def test_gc_dry_run_reports_would_remove(tmp_path):
    repo = _make_repo(tmp_path)
    plan_clean = workspace.prepare("cA", str(repo), base_ref="HEAD")
    _commit(Path(plan_clean.path), "cA work", "a.txt", "a")
    plan_dirty = workspace.prepare("cB", str(repo), base_ref="HEAD")
    (Path(plan_dirty.path) / "wip.md").write_text("wip", encoding="utf-8")
    res = workspace.gc_crew(str(repo), apply=False)
    assert res["apply"] is False
    paths = {w["path"] for w in res["removed_worktrees"]}
    assert plan_clean.path in paths
    assert plan_dirty.path not in paths
    skipped_paths = {w["path"] for w in res["skipped_dirty"]}
    assert plan_dirty.path in skipped_paths
    # nothing actually removed
    assert Path(plan_clean.path).is_dir()
    assert Path(plan_dirty.path).is_dir()
    workspace.teardown("cA", plan_clean, force=True)
    workspace.teardown("cB", plan_dirty, force=True)


def test_gc_apply_removes_clean_keeps_dirty(tmp_path):
    repo = _make_repo(tmp_path)
    plan_clean = workspace.prepare("cC", str(repo), base_ref="HEAD")
    _commit(Path(plan_clean.path), "cC work", "c.txt", "c")
    plan_dirty = workspace.prepare("cD", str(repo), base_ref="HEAD")
    (Path(plan_dirty.path) / "wip.md").write_text("wip", encoding="utf-8")
    res = workspace.gc_crew(str(repo), apply=True)
    assert res["apply"] is True
    removed_paths = {w["path"] for w in res["removed_worktrees"]}
    assert plan_clean.path in removed_paths
    assert Path(plan_clean.path).is_dir() is False
    # dirty one stayed put
    assert Path(plan_dirty.path).is_dir() is True
    skipped_paths = {w["path"] for w in res["skipped_dirty"]}
    assert plan_dirty.path in skipped_paths
    # cleanup the dirty one
    workspace.teardown("cD", plan_dirty, force=True)


def test_gc_deletes_merged_branch_keeps_unmerged(tmp_path):
    repo = _make_repo(tmp_path)
    p_clean = workspace.prepare("cE", str(repo), base_ref="HEAD")
    _commit(Path(p_clean.path), "cE", "e.txt", "e")
    _run(["git", "merge", "--no-ff", p_clean.branch, "-m", "merge e"], cwd=repo)
    p_unmerged = workspace.prepare("cF", str(repo), base_ref="HEAD")
    _commit(Path(p_unmerged.path), "cF", "f.txt", "f")

    res = workspace.gc_crew(str(repo), apply=True)
    assert p_clean.branch in res["removed_branches"]
    assert p_unmerged.branch in res["kept_unmerged_branches"]

    # cE branch is GONE; cF branch remains
    r_e = subprocess.run(["git", "rev-parse", "--verify", "--quiet", p_clean.branch],
                         cwd=repo, capture_output=True, text=True, encoding="utf-8")
    assert r_e.returncode != 0
    r_f = subprocess.run(["git", "rev-parse", "--verify", "--quiet", p_unmerged.branch],
                         cwd=repo, capture_output=True, text=True, encoding="utf-8")
    assert r_f.returncode == 0
    # Both clean worktrees are reaped (gc sweeps clean worktrees regardless of merge status);
    # the branch keeps the committed work alive independently.
    assert Path(p_clean.path).is_dir() is False
    assert Path(p_unmerged.path).is_dir() is False


def test_gc_handles_dangling_worktree_admin_entry(tmp_path):
    """If the worktree dir was blown away externally, gc_crew must not crash — and
    `git worktree prune` should clean the dangling admin entry."""
    repo = _make_repo(tmp_path)
    plan = workspace.prepare("cG", str(repo), base_ref="HEAD")
    _commit(Path(plan.path), "cG", "g.txt", "g")
    # blow away the directory externally (simulate a half-cleaned leak)
    shutil.rmtree(plan.path)
    # unmerged branch so it survives deletion-of-worktree-admin only if not pointed at
    res = workspace.gc_crew(str(repo), apply=True)
    # nothing clean to remove (the dir is already gone), nothing to skip (it's gone)
    assert res["ok"]
    # branch lives on (unmerged)
    assert plan.branch in res["kept_unmerged_branches"]


# ---- cli gc subcommand ---------------------------------------------------
def test_cli_gc_dry_run_prints_plan(tmp_path, capsys):
    from crew import cli
    repo = _make_repo(tmp_path)
    plan = workspace.prepare("cH", str(repo), base_ref="HEAD")
    _commit(Path(plan.path), "cH", "h.txt", "h")
    p = cli.build_parser()
    args = p.parse_args(["gc", "--repo", str(repo)])
    rc = cli.cmd_gc(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "cH" in out
    assert "WOULD REMOVE worktree" in out or "would remove" in out.lower()
    assert "--yes" in out
    # nothing removed
    assert Path(plan.path).is_dir() is True
    workspace.teardown("cH", plan, force=True)


def test_cli_gc_yes_applies(tmp_path, capsys):
    from crew import cli
    repo = _make_repo(tmp_path)
    plan = workspace.prepare("cI", str(repo), base_ref="HEAD")
    _commit(Path(plan.path), "cI", "i.txt", "i")
    p = cli.build_parser()
    args = p.parse_args(["gc", "--repo", str(repo), "--yes"])
    rc = cli.cmd_gc(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "apply" in out
    assert Path(plan.path).is_dir() is False


def test_cli_gc_help_text_mentions_safety():
    from crew import cli
    p = cli.build_parser()
    # The `gc` subparser must exist AND its help string must warn about dry-run/--yes,
    # so an operator running `crewctl gc --help` sees the safety knob.
    sub_actions = {a.dest: a for a in p._actions if hasattr(a, "choices")}
    # alternative: introspect using print_help via _SubParsersAction
    found = False
    for action in p._actions:
        if hasattr(action, "choices") and action.choices and "gc" in action.choices:
            gc_p = action.choices["gc"]
            assert "dry-run" in gc_p.format_help() or "--yes" in gc_p.format_help()
            found = True
    assert found, "no `gc` subparser found"
