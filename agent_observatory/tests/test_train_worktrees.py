"""🌿 /train worktree chip: GET /api/train/worktrees + POST /api/train/worktrees/delete over
conveyor_engine/worktrees.py. Every test works on a throwaway git repo with a real
`.train-worktrees/<run>` worktree, and pins repo discovery to it — no real worktree is ever touched."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as app_mod
from conveyor_engine import worktrees as wt


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "root")
    runs_dir = tmp_path / "train_runs"
    runs_dir.mkdir()
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(runs_dir))
    monkeypatch.setattr(wt, "_known_repos", lambda: [str(r.resolve())])
    wt._list_cache.update(at=0.0, rows=None)          # the 60 s listing cache must not leak between tests
    monkeypatch.setattr(wt, "LIST_CACHE_S", 0.0)
    return r


def _worktree(repo: Path, run_id: str, status: str = "shipped", dirty: bool = False,
              folder: str = "", landed: bool = True, shipped_at: str = "2026-01-01T00:00:00+00:00") -> Path:
    path = repo / ".train-worktrees" / (folder or run_id)
    _git(repo, "worktree", "add", "-q", "-b", f"train/{folder or run_id}", str(path))
    run_dir = Path(wt.runs._runs_root()) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(json.dumps({"run_id": run_id, "status": status, "workspace": str(path),
                                                  "repo_root": str(repo), "card_slug": "zz-card",
                                                  "shipped_at": shipped_at}), encoding="utf-8")
    if landed:
        (run_dir / ".landed").write_text(shipped_at, encoding="utf-8")
    if dirty:
        (path / "work.txt").write_text("unsaved deliverable", encoding="utf-8")
    return path


@pytest.fixture()
def client():
    return TestClient(app_mod.app)   # no lifespan


def test_list_shows_each_worktree_with_status_changes_and_size(client, repo):
    _worktree(repo, "2026-10-16_0001")
    _worktree(repo, "2026-10-16_0002", dirty=True)
    d = client.get("/api/train/worktrees").json()
    rows = {r["run_id"]: r for r in d["worktrees"]}
    assert set(rows) == {"2026-10-16_0001", "2026-10-16_0002"}
    assert rows["2026-10-16_0001"]["changed"] == 0 and rows["2026-10-16_0002"]["changed"] == 1
    assert rows["2026-10-16_0001"]["status"] == "shipped" and rows["2026-10-16_0001"]["in_use"] is False
    assert rows["2026-10-16_0002"]["size_bytes"] > 0 and d["changed"] == 1


def test_a_clean_worktree_is_deleted_and_its_branch_kept(client, repo):
    path = _worktree(repo, "2026-10-16_0003")
    r = client.post("/api/train/worktrees/delete", json={"repo": str(repo), "run_id": "2026-10-16_0003"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert not path.exists()
    assert "train/2026-10-16_0003" in _git(repo, "branch", "--list", "train/*").stdout


def test_uncommitted_work_is_refused_then_deleted_only_with_force(client, repo):
    path = _worktree(repo, "2026-10-16_0004", dirty=True)
    r = client.post("/api/train/worktrees/delete", json={"repo": str(repo), "run_id": "2026-10-16_0004"})
    assert r.status_code == 409 and r.json()["code"] == "dirty"
    assert any("work.txt" in c for c in r.json()["changes"]) and path.exists()
    r = client.post("/api/train/worktrees/delete",
                    json={"repo": str(repo), "run_id": "2026-10-16_0004", "force": True})
    assert r.status_code == 200 and r.json()["discarded_changes"] == 1 and not path.exists()


@pytest.mark.parametrize("status", ["running", "departing"])
def test_a_worktree_a_run_still_uses_is_never_deleted(client, repo, status):
    path = _worktree(repo, "2026-10-16_0005", status=status)
    assert client.get("/api/train/worktrees").json()["worktrees"][0]["in_use"] is True
    r = client.post("/api/train/worktrees/delete",
                    json={"repo": str(repo), "run_id": "2026-10-16_0005", "force": True})
    assert r.status_code == 409 and r.json()["code"] == "busy" and path.exists()


@pytest.mark.parametrize("body,status", [
    ({"repo": "/tmp/not-a-train-repo", "run_id": "2026-10-16_0001"}, 404),
    ({"repo": "REPO", "run_id": "../../etc"}, 400),
    ({"repo": "REPO", "run_id": "2026-10-16_9999"}, 404),      # not a registered worktree
    ({"repo": "REPO", "run_id": 5}, 400),
    ([], 400),
])
def test_bad_or_unknown_targets_are_refused(client, repo, body, status):
    if isinstance(body, dict) and body.get("repo") == "REPO":
        body = dict(body, repo=str(repo))
    (repo / ".train-worktrees" / "2026-10-16_9999").mkdir(parents=True)   # a plain dir, not a worktree
    assert client.post("/api/train/worktrees/delete", json=body).status_code == status
    assert (repo / ".train-worktrees" / "2026-10-16_9999").exists()


def test_repos_are_discovered_from_run_records(tmp_path, monkeypatch):
    r = tmp_path / "other"
    r.mkdir()
    _git(r, "init", "-q")
    runs_dir = tmp_path / "train_runs"
    (runs_dir / "2026-10-16_0007").mkdir(parents=True)
    (runs_dir / "2026-10-16_0007" / "run.json").write_text(json.dumps({"repo_root": str(r)}), encoding="utf-8")
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(runs_dir))
    assert str(r.resolve()) in wt._known_repos()


# ---- audit findings: the owning run, symlinks, the landing window, unreadable locks
def test_a_suffixed_folder_belongs_to_its_run_and_is_busy_while_it_runs(client, repo):
    """A departure that found its run id taken names the folder <run_id>-<ts>: the owner comes
    from run.json `workspace`, so a RUNNING run's suffixed worktree is still protected."""
    path = _worktree(repo, "2026-10-16_0010", status="running", folder="2026-10-16_0010-1789210781")
    row = client.get("/api/train/worktrees").json()["worktrees"][0]
    assert row["owner_run_id"] == "2026-10-16_0010" and row["in_use"] is True
    r = client.post("/api/train/worktrees/delete",
                    json={"repo": str(repo), "run_id": "2026-10-16_0010-1789210781", "force": True})
    assert r.status_code == 409 and r.json()["code"] == "busy" and path.exists()


def test_a_symlink_alias_cannot_reach_another_worktree(client, repo):
    target = _worktree(repo, "2026-10-16_0011", status="running")
    (repo / ".train-worktrees" / "evil").symlink_to(target)
    r = client.post("/api/train/worktrees/delete", json={"repo": str(repo), "run_id": "evil", "force": True})
    assert r.status_code in (400, 404) and target.exists()


def test_a_shipped_run_still_landing_is_busy(client, repo, monkeypatch):
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    path = _worktree(repo, "2026-10-16_0012", landed=False, shipped_at=now)
    r = client.post("/api/train/worktrees/delete", json={"repo": str(repo), "run_id": "2026-10-16_0012"})
    assert r.status_code == 409 and "landing" in r.json()["error"] and path.exists()


def test_unreadable_lane_locks_refuse_every_delete(client, repo, monkeypatch):
    path = _worktree(repo, "2026-10-16_0013")
    def boom():
        raise OSError("locks unreadable")
    monkeypatch.setattr(wt.runlock, "live_locks", boom)
    r = client.post("/api/train/worktrees/delete", json={"repo": str(repo), "run_id": "2026-10-16_0013"})
    assert r.status_code == 409 and path.exists()
