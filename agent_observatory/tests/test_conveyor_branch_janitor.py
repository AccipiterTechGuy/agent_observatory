"""conveyor_engine — the BRANCH JANITOR's per-ship hook, exercised end to end.

Unlike ``test_branch_janitor.py`` (which drills the pure git core + the standalone CLI
against throwaway repos), this file drives the REAL departure/ship path — a real
``workspace.prepare`` worktree + branch, a scripted CO/AU/SU turn loop, an actual
``git merge --no-ff`` (standing in for what SU's live pane would run), the SU's real
``bin/supervisor landed`` sign-off, and then :func:`conveyor_engine.branch_janitor.sweep_reap`
— to prove the whole chain: PASS + merge → branch gone + a "janitor: deleted …" log line;
NEEDS_FIX / merge-off → the branch stays.
"""
from __future__ import annotations

import importlib
import subprocess
import time

import pytest

import train_store as ts
from observatory import config
from conveyor_engine import branch_janitor, runs, transitions, workspace
from conveyor_engine.loop import ConveyorLoop, RunContext


# ------------------------------------------------------------------------------- git helpers
def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, encoding="utf-8")


def _init_git_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@train.test")
    _git(path, "config", "user.name", "train test")
    (path / "README.md").write_text("seed\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "seed")
    return path


# ------------------------------------------------------------------------------------- fixture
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


def _write_card(store, slug, *, repo_path):
    store._cards_dir().mkdir(parents=True, exist_ok=True)
    import json
    card = {
        "slug": slug, "title": slug, "status": "on_rails", "sealed": True,
        "track": None, "repo_path": repo_path, "order": 0.0, "spec": "do the thing",
        "loadout": {
            "SU": {"agent": "claude", "model": "opus", "effort": "high"},
            "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
            "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
        },
        "created_at": "2026-07-18T00:00:00+03:00",
    }
    store._card_file(slug).write_text(json.dumps(card), encoding="utf-8")
    return store.read_card(slug)


class FakeSensor:
    def is_done_with_turn(self, pane_id, now, *, settle_s=None):
        return (True, "IDLE")


class ScriptDriver:
    """Minimal fake driver — nudge posts the addressed role's next scripted line via the real
    ``bin/<role>`` CLI (mirrors ``test_conveyor_loop.ScriptDriver``, trimmed to what this file
    needs: verdict-only turns, no adjudication)."""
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
            elif kind == "log":
                subprocess.run([cli, "log", rest[0]], check=True)   # progress note — advances nothing
            else:
                # THE WORKER HANDOFF: `done` emits the anchored `DONE:` line the engine gates on.
                subprocess.run([cli, "done", rest[0]], check=True)
        return {"ok": True, "sent": True}


def _depart_with_real_worktree(env, repo, slug, run_id):
    """Real ``workspace.prepare`` worktree + branch (never a fake string), the way
    :func:`conveyor_engine.departure.depart_and_run` actually does it — the branch janitor
    needs a real git identity to reap."""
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


def _sign_off_landed(run_id):
    """The SU's real ``bin/supervisor landed`` — proves the sweep is driven off the SAME
    landing-window signal :mod:`conveyor_engine.landing` already gates the next departure on,
    not a special-cased test shortcut."""
    cli = str(runs.run_dir(run_id) / "bin" / "supervisor")
    r = subprocess.run([cli, "landed"], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stdout + r.stderr


# ============================================================ PASS + merge → branch gone + log
def test_pass_with_merge_reaps_worktree_and_deletes_branch_with_log_line(env, tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    _write_card(ts, "merged-card", repo_path=str(repo))
    run_id = "2026-07-18_9001"
    plan, ctx = _depart_with_real_worktree(env, repo, "merged-card", run_id)

    # CO does real work on the branch (a plain commit — no ptyd, no LLM).
    import pathlib
    (pathlib.Path(plan.path) / "feature.txt").write_text("new feature\n", encoding="utf-8")
    _git(plan.path, "add", "-A")
    _git(plan.path, "commit", "-q", "-m", "CO: implement feature")

    # SU merges it into master LOCALLY (standing in for the live pane's own `git merge`),
    # exactly the git identity the landing_block briefs it to produce.
    r = _git(plan.repo_root, "merge", "--no-ff", plan.branch, "-m", f"merge {plan.branch}")
    assert r.returncode == 0, r.stderr

    drv = ScriptDriver(run_id, {
        "CO": [("done", "implemented")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS", "verified + merged and pushed a1b2c3d4e5 to master")],
    })
    eng = ConveyorLoop(card=ts.read_card("merged-card"), ctx=ctx, driver=drv,
                      sensor=FakeSensor(), clock=time.time, sleep=lambda *_: None,
                      merge_enabled=True)
    from conveyor_engine.loop import SHIPPED
    status = eng.run()
    assert status == SHIPPED
    assert runs.get_merge_hash(run_id) == "a1b2c3d4e5"

    # Not yet reaped: landing window still open (no .landed marker, ceiling not passed).
    assert branch_janitor.sweep_reap() == {}
    assert runs.is_reaped(run_id) is False
    r = _git(plan.repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{plan.branch}")
    assert r.returncode == 0, "branch must still exist before the janitor has run"

    _sign_off_landed(run_id)
    result = branch_janitor.sweep_reap()
    assert run_id in result
    assert result[run_id]["worktree_removed"] is True
    assert result[run_id]["branch_deleted"] is True
    assert runs.is_reaped(run_id) is True

    r = _git(plan.repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{plan.branch}")
    assert r.returncode != 0, "the merged branch must be gone"
    import pathlib as _pl
    assert not _pl.Path(plan.path).is_dir(), "the worktree must be gone"

    log_text = runs.log_path(run_id).read_text(encoding="utf-8")
    assert f"janitor: deleted {plan.branch} (merged)" in log_text

    # a second sweep is a clean no-op (idempotent — never re-reaps)
    assert branch_janitor.sweep_reap() == {}


# =========================================================== branch-ready ship → branch stays
def test_branch_ready_ship_never_deletes_the_branch(env, tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    _write_card(ts, "branch-ready-card", repo_path=str(repo))
    run_id = "2026-07-18_9002"
    plan, ctx = _depart_with_real_worktree(env, repo, "branch-ready-card", run_id)

    drv = ScriptDriver(run_id, {
        "CO": [("done", "implemented")],
        "AU": [("verdict", "PASS")],
        "SU": [("verdict", "PASS", "branch-ready; go/no-go: green")],
    })
    eng = ConveyorLoop(card=ts.read_card("branch-ready-card"), ctx=ctx, driver=drv,
                      sensor=FakeSensor(), clock=time.time, sleep=lambda *_: None,
                      merge_enabled=False)
    from conveyor_engine.loop import SHIPPED
    assert eng.run() == SHIPPED
    assert runs.get_merge_hash(run_id) == ""

    _sign_off_landed(run_id)
    result = branch_janitor.sweep_reap()
    assert result[run_id]["branch_deleted"] is False
    assert "branch-ready" in result[run_id]["branch_reason"]

    r = _git(plan.repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{plan.branch}")
    assert r.returncode == 0, "an un-merged (branch-ready) ship must NEVER delete its branch"

    log_text = runs.log_path(run_id).read_text(encoding="utf-8")
    assert "janitor: deleted" not in log_text


# =========================================================== NEEDS_FIX (blocked) → branch stays
def test_needs_fix_blocked_run_is_never_reaped(env, tmp_path, monkeypatch):
    """AU NEEDS_FIX, then CO never reworks (idle-timeout) — a TERMINAL ⛔ that never ships, so
    the branch janitor's ``_ship``-gated hook never even records a merge_hash, and the run
    never becomes eligible for :func:`branch_janitor.sweep_reap` at all."""
    monkeypatch.setattr(config, "CREW_TURN_IDLE_TIMEOUT_S", 3.0)
    monkeypatch.setattr(config, "CREW_TURN_TIMEOUT_S", 100.0)
    repo = _init_git_repo(tmp_path / "repo")
    _write_card(ts, "blocked-card", repo_path=str(repo))
    run_id = "2026-07-18_9003"
    plan, ctx = _depart_with_real_worktree(env, repo, "blocked-card", run_id)

    class FakeClock:
        def __init__(self, step=1.0):
            self.t = 0.0
            self.step = step

        def __call__(self):
            self.t += self.step
            return self.t

    drv = ScriptDriver(run_id, {
        "CO": [("done", "implemented")],
        "AU": [("verdict", "NEEDS_FIX", "missing tests")],
        "SU": [],
    })
    eng = ConveyorLoop(card=ts.read_card("blocked-card"), ctx=ctx, driver=drv,
                      sensor=FakeSensor(), clock=FakeClock(step=1.0), sleep=lambda *_: None,
                      merge_enabled=True)
    from conveyor_engine.loop import BLOCKED
    status = eng.run()
    assert status == BLOCKED
    assert runs.get_shipped_at(run_id) == ""          # never shipped ⇒ never eligible to reap
    assert runs.get_merge_hash(run_id) == ""

    assert branch_janitor.sweep_reap() == {}
    r = _git(plan.repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{plan.branch}")
    assert r.returncode == 0, "a blocked run's branch must never be touched"
    import pathlib as _pl
    assert _pl.Path(plan.path).is_dir(), "a blocked run's worktree must never be touched"


# ===================================================== the ORPHANED lane (a run whose driver died)
def test_sweep_reap_reaps_an_orphaned_run_whose_branch_is_merged(env, monkeypatch):
    """A run whose driver died never reaches `shipped`, so the sweep skipped it FOREVER.

    Measured 2026-07-28: three such runs, 7.7 GB between them, none of which anything would ever
    reclaim. There is no landing window to wait for and no merge_hash to trust (the ship never
    stamped one), so the ONLY authority is THE RULE this module already enforces — the tip must be
    an ancestor of the repo's default branch.
    """
    import json
    repo = env / "repo"
    _init_git_repo(repo)
    _git(repo, "branch", "-m", "main")            # a `main` repo — the literal "master" fails here
    wt = env / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "train/2026-01-01_0001", str(wt))
    _git(repo, "merge", "-q", "--no-ff", "train/2026-01-01_0001", "-m", "merge")

    rid = "2026-01-01_0001"
    runs.run_dir(rid).mkdir(parents=True, exist_ok=True)
    (runs.run_dir(rid) / "run.json").write_text(json.dumps({
        "run_id": rid, "status": "orphaned", "branch": "train/2026-01-01_0001",
        "repo_root": str(repo), "workspace": str(wt),
    }), encoding="utf-8")

    out = branch_janitor.sweep_reap()
    assert rid in out, "an orphaned run with a merged branch must be reaped"
    assert out[rid]["worktree_removed"] is True
    assert out[rid]["branch_deleted"] is True
    assert not wt.exists()


def test_sweep_reap_leaves_an_orphaned_run_whose_branch_is_NOT_merged(env):
    """Unmerged = the work exists nowhere else. The rule is the whole safety story."""
    import json
    repo = env / "repo2"
    _init_git_repo(repo)
    wt = env / "wt2"
    _git(repo, "worktree", "add", "-q", "-b", "train/2026-01-01_0002", str(wt))
    (wt / "work.txt").write_text("unmerged work\n", encoding="utf-8")
    _git(wt, "add", "-A"); _git(wt, "commit", "-q", "-m", "work")

    rid = "2026-01-01_0002"
    runs.run_dir(rid).mkdir(parents=True, exist_ok=True)
    (runs.run_dir(rid) / "run.json").write_text(json.dumps({
        "run_id": rid, "status": "orphaned", "branch": "train/2026-01-01_0002",
        "repo_root": str(repo), "workspace": str(wt),
    }), encoding="utf-8")

    assert branch_janitor.sweep_reap() == {}
    assert wt.is_dir(), "an unmerged orphan must be left completely alone"
    assert _git(repo, "rev-parse", "--verify", "--quiet",
                "refs/heads/train/2026-01-01_0002").returncode == 0


def test_sweep_reap_reclaims_build_output_from_a_kept_worktree(env):
    """The worktree stays (uncommitted tracked work) but its gitignored build output goes.

    This is where the gigabytes actually are: the orphaned example run measured 7.7 GB of
    `target/` beside 29 modified tracked files that must never be touched.
    """
    import json
    repo = env / "repo3"
    _init_git_repo(repo)
    _git(repo, "branch", "-m", "main")
    (repo / ".gitignore").write_text("target/\n", encoding="utf-8")
    _git(repo, "add", "-A"); _git(repo, "commit", "-q", "-m", "ignore target")
    wt = env / "wt3"
    _git(repo, "worktree", "add", "-q", "-b", "train/2026-01-01_0003", str(wt))
    _git(repo, "merge", "-q", "--no-ff", "train/2026-01-01_0003", "-m", "merge")
    (wt / "target").mkdir(); (wt / "target" / "big.rlib").write_bytes(b"x" * 8192)
    (wt / "f.txt").write_text("uncommitted work the human still needs\n", encoding="utf-8")

    rid = "2026-01-01_0003"
    runs.run_dir(rid).mkdir(parents=True, exist_ok=True)
    (runs.run_dir(rid) / "run.json").write_text(json.dumps({
        "run_id": rid, "status": "orphaned", "branch": "train/2026-01-01_0003",
        "repo_root": str(repo), "workspace": str(wt),
    }), encoding="utf-8")

    out = branch_janitor.sweep_reap()
    assert out[rid]["worktree_removed"] is False, "dirty worktree must survive"
    assert out[rid]["artifacts_freed"] >= 8192
    assert not (wt / "target").exists()
    assert (wt / "f.txt").read_text(encoding="utf-8").startswith("uncommitted work")
