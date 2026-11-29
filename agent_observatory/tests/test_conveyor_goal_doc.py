"""conveyor_engine — SHIP archives the card's goal doc todo/ -> archive/ (T6).

Two layers: direct unit tests of :func:`conveyor_engine.goal_doc.archive_goal_doc` against a
throwaway git repo (fast, exercises every no-op path), plus end-to-end loop tests (mirroring
``test_conveyor_branch_janitor.py``'s real-worktree pattern) proving the wiring through
``ConveyorLoop._ship`` — a real SU merge lands the doc in ``archive/`` with the banner and a
run-log line; a branch-ready ship / a terminal block leave it untouched in ``todo/``.
"""
from __future__ import annotations

import importlib
import json
import subprocess
import time

import pytest

import train_store as ts
from observatory import config
from conveyor_engine import goal_doc, runs, transitions, workspace
from conveyor_engine.loop import ConveyorLoop, RunContext, SHIPPED, BLOCKED


# ------------------------------------------------------------------------------- git helpers
def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, encoding="utf-8")


def _init_git_repo(path, *, todo_file="docs/todo/PLAN.md", extra_files=None):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@train.test")
    _git(path, "config", "user.name", "train test")
    (path / "README.md").write_text("seed\n", encoding="utf-8")
    if todo_file:
        doc = path / todo_file
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("do the thing\n", encoding="utf-8")
    for rel, text in (extra_files or {}).items():
        f = path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "seed")
    return path


# ======================================================================= unit: archive_goal_doc
def test_archives_doc_moves_file_prepends_banner_commits(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    msg = goal_doc.archive_goal_doc(
        {"slug": "my-card", "spec_file": "docs/todo/PLAN.md"}, repo_root=str(repo),
        run_id="2026-07-19_0001", merge_hash="a1b2c3d")
    assert msg == "goal doc archived to docs/archive/PLAN.md"
    assert not (repo / "docs" / "todo" / "PLAN.md").exists()
    dest = repo / "docs" / "archive" / "PLAN.md"
    assert dest.is_file()
    text = dest.read_text(encoding="utf-8")
    assert text.startswith("> ARCHIVED ")
    assert "shipped; card my-card, run 2026-07-19_0001, merge a1b2c3d." in text
    assert "do the thing\n" in text
    log = _git(repo, "log", "-1", "--format=%s").stdout.strip()
    assert "archive goal doc for my-card" in log


def test_no_spec_file_recorded_is_noop(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    msg = goal_doc.archive_goal_doc(
        {"slug": "x"}, repo_root=str(repo), run_id="r1", merge_hash="deadbeef")
    assert msg == "goal doc archive: no-op — no spec_file recorded on this card"
    assert (repo / "docs" / "todo" / "PLAN.md").is_file()


def test_merge_toggle_off_no_hash_is_noop(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    msg = goal_doc.archive_goal_doc(
        {"slug": "x", "spec_file": "docs/todo/PLAN.md"}, repo_root=str(repo),
        run_id="r1", merge_hash="")
    assert msg == "goal doc archive: no-op — branch-ready ship (no merge landed)"
    assert (repo / "docs" / "todo" / "PLAN.md").is_file()


def test_spec_file_outside_todo_dir_is_noop(tmp_path):
    repo = _init_git_repo(tmp_path / "repo", todo_file=None,
                          extra_files={"plans/PLAN_x.md": "no todo dir here\n"})
    msg = goal_doc.archive_goal_doc(
        {"slug": "x", "spec_file": "plans/PLAN_x.md"}, repo_root=str(repo),
        run_id="r1", merge_hash="abc123")
    assert msg == "goal doc archive: no-op — plans/PLAN_x.md is not under a todo/ dir"
    assert (repo / "plans" / "PLAN_x.md").is_file()


def test_spec_file_missing_on_disk_is_noop(tmp_path):
    repo = _init_git_repo(tmp_path / "repo", todo_file=None)
    msg = goal_doc.archive_goal_doc(
        {"slug": "x", "spec_file": "docs/todo/gone.md"}, repo_root=str(repo),
        run_id="r1", merge_hash="abc123")
    assert msg == "goal doc archive: no-op — docs/todo/gone.md not found in repo"


def test_nested_todo_segment_archives_to_sibling_dir(tmp_path):
    repo = _init_git_repo(tmp_path / "repo", todo_file="site/plans/todo/sub/x.md")
    msg = goal_doc.archive_goal_doc(
        {"slug": "x", "spec_file": "site/plans/todo/sub/x.md"}, repo_root=str(repo),
        run_id="r1", merge_hash="abc123")
    assert msg == "goal doc archived to site/plans/archive/sub/x.md"
    assert (repo / "site" / "plans" / "archive" / "sub" / "x.md").is_file()


# rework #1 (auditor NEEDS_FIX): store-time normalization (train_store._relativize_spec_file)
# is the primary fix, but archive_goal_doc stays defensive against a stray ABSOLUTE spec_file
# that still resolves inside repo_root (hand-edited JSON, a legacy card written before the
# store fix, a direct API call made before the card had a repo_path) — treated the same as
# its relative form rather than a hard no-op.
def test_absolute_spec_file_under_repo_root_is_still_archived(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    abs_spec = str(repo / "docs" / "todo" / "PLAN.md")
    msg = goal_doc.archive_goal_doc(
        {"slug": "x", "spec_file": abs_spec}, repo_root=str(repo),
        run_id="r1", merge_hash="abc123")
    assert msg == "goal doc archived to docs/archive/PLAN.md"
    assert (repo / "docs" / "archive" / "PLAN.md").is_file()


def test_absolute_spec_file_outside_repo_root_is_noop(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    outside = tmp_path / "elsewhere" / "PLAN.md"
    outside.parent.mkdir(parents=True)
    outside.write_text("x\n", encoding="utf-8")
    msg = goal_doc.archive_goal_doc(
        {"slug": "x", "spec_file": str(outside)}, repo_root=str(repo),
        run_id="r1", merge_hash="abc123")
    assert msg == f"goal doc archive: no-op — {outside} is outside the repo"
    assert outside.is_file()


# ================================================================== end-to-end loop wiring
class FakeSensor:
    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")


class ScriptDriver:
    def __init__(self, run_id, script):
        self.run_id = run_id
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []
        self._bin = runs.run_dir(run_id) / "bin"

    def pane_id(self, role):
        return f"pane:{role}"

    def pane_exists(self, role):
        return True

    def nudge(self, role, text):
        self.calls.append((role, text))
        actions = self.script.get(role)
        if actions:
            kind, *rest = actions.pop(0)
            tok = runs.ROLE_TOKEN[role]
            cli = str(self._bin / tok)
            if kind == "verdict":
                decision, reason = rest[0], (rest[1] if len(rest) > 1 else "scripted")
                subprocess.run([cli, "verdict", decision, reason], check=True)
            elif kind == "blocker":
                subprocess.run([cli, "blocker", rest[0]], check=True)
            elif kind == "adjudicate":
                sub = "blocker-real" if rest[0] == "REAL" else "blocker-overruled"
                subprocess.run([cli, sub, rest[1]], check=True)
            elif kind == "log":
                subprocess.run([cli, "log", rest[0]], check=True)
            else:
                subprocess.run([cli, "done", rest[0]], check=True)
        return {"ok": True, "sent": True}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    importlib.reload(ts)
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 30.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 120.0)
    return tmp_path


def _write_card(store, slug, *, repo_path, spec_file=""):
    store._cards_dir().mkdir(parents=True, exist_ok=True)
    card = {
        "slug": slug, "title": slug, "status": "on_rails", "sealed": True,
        "track": None, "repo_path": repo_path, "order": 0.0, "spec": "do the thing",
        "spec_file": spec_file,
        "loadout": {
            "SU": {"agent": "claude", "model": "opus", "effort": "high"},
            "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
            "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
        },
        "created_at": "2026-07-19T00:00:00+03:00",
    }
    store._card_file(slug).write_text(json.dumps(card), encoding="utf-8")
    return store.read_card(slug)


def _depart_with_real_worktree(repo, slug, run_id):
    plan = workspace.prepare(run_id, str(repo))
    assert plan.is_worktree, plan.note
    transitions.depart(slug, run_id)
    runs.prepare_run(run_id, card_slug=slug, workspace=plan.path, status="departing",
                     branch=plan.branch, repo_root=plan.repo_root)
    binp = runs.run_dir(run_id) / "bin"
    for role in ("CO", "AU", "SU"):
        subprocess.run([str(binp / runs.ROLE_TOKEN[role]), "join"], check=True)
    ctx = RunContext(run_id=run_id, run_dir=str(runs.run_dir(run_id)), workspace=plan.path,
                     branch=plan.branch, base="master", repo_root=plan.repo_root, card_slug=slug)
    return plan, ctx


def test_ship_with_real_merge_archives_goal_doc_and_logs_it(env, tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    _write_card(ts, "filed-card", repo_path=str(repo), spec_file="docs/todo/PLAN.md")
    run_id = "2026-07-19_9001"
    plan, ctx = _depart_with_real_worktree(repo, "filed-card", run_id)

    import pathlib
    (pathlib.Path(plan.path) / "feature.txt").write_text("new feature\n", encoding="utf-8")
    _git(plan.path, "add", "-A")
    _git(plan.path, "commit", "-q", "-m", "CO: implement feature")
    r = _git(plan.repo_root, "merge", "--no-ff", plan.branch, "-m", f"merge {plan.branch}")
    assert r.returncode == 0, r.stderr

    drv = ScriptDriver(run_id, {
        "CO": [("done", "implemented")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS", "verified + merged and pushed a1b2c3d4e5 to master")],
    })
    eng = ConveyorLoop(card=ts.read_card("filed-card"), ctx=ctx, driver=drv,
                       sensor=FakeSensor(), clock=time.time, sleep=lambda *_: None,
                       merge_enabled=True)
    assert eng.run() == SHIPPED

    assert not (repo / "docs" / "todo" / "PLAN.md").exists()
    dest = repo / "docs" / "archive" / "PLAN.md"
    assert dest.is_file()
    assert "shipped; card filed-card, run 2026-07-19_9001, merge a1b2c3d4e5." in dest.read_text(encoding="utf-8")

    log_text = runs.log_path(run_id).read_text(encoding="utf-8")
    assert "goal doc archived to docs/archive/PLAN.md" in log_text


def test_branch_ready_ship_leaves_goal_doc_in_todo(env, tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    _write_card(ts, "unmerged-card", repo_path=str(repo), spec_file="docs/todo/PLAN.md")
    run_id = "2026-07-19_9002"
    plan, ctx = _depart_with_real_worktree(repo, "unmerged-card", run_id)

    drv = ScriptDriver(run_id, {
        "CO": [("done", "implemented")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS", "branch-ready; go/no-go: green")],
    })
    eng = ConveyorLoop(card=ts.read_card("unmerged-card"), ctx=ctx, driver=drv,
                       sensor=FakeSensor(), clock=time.time, sleep=lambda *_: None,
                       merge_enabled=False)
    assert eng.run() == SHIPPED

    assert (repo / "docs" / "todo" / "PLAN.md").is_file()
    assert not (repo / "docs" / "archive").exists()
    log_text = runs.log_path(run_id).read_text(encoding="utf-8")
    assert "goal doc archive: no-op — branch-ready ship (no merge landed)" in log_text


def test_terminal_block_never_touches_goal_doc(env, tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    _write_card(ts, "stuck-card", repo_path=str(repo), spec_file="docs/todo/PLAN.md")
    run_id = "2026-07-19_9003"
    plan, ctx = _depart_with_real_worktree(repo, "stuck-card", run_id)

    drv = ScriptDriver(run_id, {
        "CO": [("blocker", "cannot install the toolchain (needs sudo)")],
        "AU": [],
        "SU": [("adjudicate", "REAL", "truly needs root — outside the card's spec")],
    })
    eng = ConveyorLoop(card=ts.read_card("stuck-card"), ctx=ctx, driver=drv,
                       sensor=FakeSensor(), clock=time.time, sleep=lambda *_: None,
                       merge_enabled=True)
    assert eng.run() == BLOCKED
    assert ts.read_card("stuck-card")["status"] == "blocked"

    assert (repo / "docs" / "todo" / "PLAN.md").is_file()
    assert not (repo / "docs" / "archive").exists()
    log_text = runs.log_path(run_id).read_text(encoding="utf-8")
    assert "goal doc archive" not in log_text        # _ship never ran — no archive attempt at all
