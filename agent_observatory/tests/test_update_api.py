"""test_update_api — GET /api/update/status + POST /api/update/run (train card: self-update).

Driven over a FastAPI TestClient whose lifespan is never entered (test_train_stop.py's
pattern). The actual git/installer/restart work is proven separately against a real
fixture remote in tests/test_gitpull.py + tests/test_selfupdate.py — this file only
proves the HTTP surface: shape, honesty on failure, and the 409 refusal wiring (the
same status code + "refuse with a clear message" shape /api/train/stop already uses).
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api.update as update_api
from suite_control import gitpull


@pytest.fixture
def client():
    import app as appmod
    return TestClient(appmod.app)   # NOT entered as a context manager -> no lifespan/poller


def _status(**overrides):
    defaults = dict(
        branch="main", detached=False, current_commit="abc1234", current_subject="init",
        remote_commit="def5678", commits_behind=0, commits_ahead=0, dirty_files=[],
        commit_subjects=[], fetch_ok=True, fetch_error=None, cached=False, checked_at=0.0,
        last_fetch_at=0.0,
    )
    defaults.update(overrides)
    return gitpull.RemoteStatus(**defaults)


def test_status_endpoint_reports_up_to_date(client, monkeypatch):
    monkeypatch.setattr(update_api.gitpull, "cached_status", lambda *a, **k: _status())
    monkeypatch.setattr(update_api.selfupdate, "read_progress", lambda root: None)

    r = client.get("/api/update/status")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["unknown"] is False
    assert body["commits_behind"] == 0
    assert body["progress"] is None


def test_status_endpoint_reports_behind_with_commit_subjects(client, monkeypatch):
    status = _status(commits_behind=2, commit_subjects=["abc def", "123 ghi"])
    monkeypatch.setattr(update_api.gitpull, "cached_status", lambda *a, **k: status)
    monkeypatch.setattr(update_api.selfupdate, "read_progress", lambda root: None)

    r = client.get("/api/update/status")
    body = r.json()
    assert body["commits_behind"] == 2
    assert body["commit_subjects"] == ["abc def", "123 ghi"]


def test_status_endpoint_never_blocks_on_git_unavailable(client, monkeypatch):
    def boom(*a, **k):
        raise gitpull.GitUnavailable("git is not installed")
    monkeypatch.setattr(update_api.gitpull, "cached_status", boom)

    r = client.get("/api/update/status")
    assert r.status_code == 200          # never a 500 — the page must still load
    body = r.json()
    assert body["ok"] is True
    assert body["unknown"] is True
    assert "git is not installed" in body["error"]


def test_status_endpoint_never_blocks_on_unexpected_error(client, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(update_api.gitpull, "cached_status", boom)

    r = client.get("/api/update/status")
    assert r.status_code == 200
    assert r.json()["unknown"] is True


def test_status_endpoint_surfaces_progress(client, monkeypatch):
    progress = {"running": False, "ok": True, "steps": [{"step": "restart", "ok": True, "message": "ok", "at": 1.0}]}
    monkeypatch.setattr(update_api.gitpull, "cached_status", lambda *a, **k: _status())
    monkeypatch.setattr(update_api.selfupdate, "read_progress", lambda root: progress)

    r = client.get("/api/update/status")
    assert r.json()["progress"] == progress


def test_run_endpoint_refuses_with_409_when_gate_blocks(client, monkeypatch):
    monkeypatch.setattr(update_api.selfupdate, "idle_gate",
                        lambda root: "a train run is active (run_id=x)")

    spawned = []
    monkeypatch.setattr(update_api.selfupdate, "spawn_detached_update",
                        lambda root, **k: spawned.append(root) or 1)

    r = client.post("/api/update/run")
    assert r.status_code == 409
    body = r.json()
    assert body["ok"] is False
    assert "train run is active" in body["error"]
    assert spawned == []   # refused BEFORE anything was spawned


def test_run_endpoint_spawns_detached_helper_when_clear(client, monkeypatch):
    monkeypatch.setattr(update_api.selfupdate, "idle_gate", lambda root: None)
    spawned = []
    monkeypatch.setattr(update_api.selfupdate, "spawn_detached_update",
                        lambda root, **k: spawned.append(root) or 4242)

    r = client.post("/api/update/run")
    assert r.status_code == 200
    body = r.json()
    assert body == {"ok": True, "started": True, "pid": 4242}
    assert len(spawned) == 1
    assert isinstance(spawned[0], Path)


def test_run_endpoint_never_crashes_on_unexpected_error(client, monkeypatch):
    def boom(root):
        raise RuntimeError("gate check exploded")
    monkeypatch.setattr(update_api.selfupdate, "idle_gate", boom)

    r = client.post("/api/update/run")
    assert r.status_code == 500
    assert r.json()["ok"] is False
