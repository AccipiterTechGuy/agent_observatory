"""Regressions for the verified low-severity bugs fixed in LAB / Research / Settings
(observatory_bug_report/LOW_CANDIDATES_VERIFIED.md: LAB-13, RES-12, RES-13, SET-10)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import app as app_mod
import api.research as research
from llm_lab import chat


@pytest.fixture()
def client():
    return TestClient(app_mod.app)  # no lifespan


# ---- SET-10: malformed settings bodies are 400s, and a failing request writes nothing
@pytest.mark.parametrize("body", [
    '{"crew":5}', '{"crew":"abc"}', "[1]", "5",
    '{"crew":{"all_aboard_timeout_seconds":Infinity}}',
    '{"crew":{"all_aboard_timeout_seconds":"inf"}}',
    '{"crew":{"all_aboard_timeout_seconds":true}}',
])
def test_bad_settings_bodies_are_400(client, body):
    r = client.post("/api/settings", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 400


def test_a_400_settings_request_does_not_save_its_loop_engine_part(client):
    rev = client.get("/api/loop_engine").json()["revision"]
    r = client.post("/api/settings", json={
        "loop_engine": {"enabled": True, "auto_enroll": True, "revision": rev}, "crew": 5})
    assert r.status_code == 400
    assert client.get("/api/loop_engine").json()["revision"] == rev


def test_valid_settings_still_save(client):
    r = client.post("/api/settings", json={"crew": {"all_aboard_timeout_seconds": 600}})
    assert r.status_code == 200


# ---- RES-12: one bad entry does not drop the rest of a session's files
def test_session_listing_survives_an_escaping_symlink(tmp_path, monkeypatch):
    root = tmp_path / "repo" / "Research_from_Crew"
    sess = root / "x_research_2026-10-16"
    sess.mkdir(parents=True)
    for n in ("a.md", "b.md", "c.md"):
        (sess / n).write_text("# " + n, encoding="utf-8")
    (tmp_path / "outside.md").write_text("x", encoding="utf-8")
    (sess / "a2.md").symlink_to(tmp_path / "outside.md")
    monkeypatch.setattr(research, "_REPO_ROOT", tmp_path / "repo")
    labels = sorted(f["label"] for s in research._research_scan_sessions(root) for f in s["files"])
    assert labels == ["a.md", "b.md", "c.md"]


# ---- RES-13: bad delete input is a 400; a symlinked folder deletes the LINK, not its target
def test_delete_refuses_a_non_string_path(client):
    assert client.post("/api/research/delete", json={"path": 123}).status_code == 400


def test_deleting_a_symlinked_folder_keeps_the_real_folder(tmp_path, monkeypatch):
    root = tmp_path / "Research_from_Crew"
    real = root / "realdir"
    real.mkdir(parents=True)
    (real / "keep.md").write_text("keep", encoding="utf-8")
    (root / "linkdir").symlink_to(real)
    monkeypatch.setattr(research, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(research, "_research_roots_resolved", lambda: [("crew", root.resolve())])
    target = research._research_resolve_deletable("Research_from_Crew/linkdir")
    assert target == tmp_path / "Research_from_Crew" / "linkdir"   # the link, unresolved
    import research_store
    assert research_store.delete(target)["deleted"] == "link"
    assert (real / "keep.md").exists()


def test_fs_routes_refuse_an_unknown_user_home(client):
    assert client.get("/api/fs/image", params={"path": "~nosuchuserzz/x.png"}).status_code == 403
    assert client.get("/api/fs/list", params={"dir": "~nosuchuserzz"}).json()["ok"] is False


# ---- LAB-13: an empty assistant reply is not persisted (as the docstring says)
def test_empty_assistant_reply_is_not_persisted(tmp_path):
    sid = "20261016T000000_abcd1234"
    chat._persist_assistant(tmp_path, sid, "   ", {})
    assert not (tmp_path / f"{sid}.jsonl").exists()
    chat._persist_assistant(tmp_path, sid, "hello", {})
    assert "hello" in (tmp_path / f"{sid}.jsonl").read_text(encoding="utf-8")
