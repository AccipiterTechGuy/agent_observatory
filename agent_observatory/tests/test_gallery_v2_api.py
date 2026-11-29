from __future__ import annotations

import asyncio
import importlib
import io

import httpx
import pytest
from PIL import Image

from gallery_store import manifest, store
from gallery_store.model import empty_manifest, empty_set


def _png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (480, 480), "navy").save(out, "PNG")
    return out.getvalue()


@pytest.fixture()
def v2(tmp_path, monkeypatch):
    data = tmp_path / "data"
    library = tmp_path / "library"
    monkeypatch.setattr(manifest, "DATA_ROOT", data)
    monkeypatch.setattr(manifest, "LIBRARY_ROOT", library)
    monkeypatch.setattr(manifest, "MANIFEST_PATH", data / "gallery_manifest.json")
    monkeypatch.setattr(manifest, "PENDING_PATH", data / "gallery_manifest.pending.json")
    monkeypatch.setattr(store, "DATA_ROOT", data)
    monkeypatch.setattr(store, "V2_INBOX_DIR", data / "inbox")
    monkeypatch.setattr(store, "V2_STAGING_DIR", data / "staging")
    base = empty_manifest({"codex": {"label": "Azure Bot", "set_id": None}})
    base["sets"]["robot-01"] = empty_set("Robot 1")
    for status in base["statuses"]:
        base["sets"]["robot-01"]["slots"][status]["photo"] = {
            "path": f"robot-01/{status}.png", "sha256": "a" * 64, "bytes": 10,
            "width": 480, "height": 480, "media_type": "image/png",
            "imported_at": "2026-06-20T00:00:00Z",
        }
    manifest.write(base, expected_revision=None)
    return data, library


def _request(method, path, **kwargs):
    app = importlib.import_module("app").app

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(go())


def test_state_has_seven_locked_statuses(v2):
    response = _request("GET", "/api/gallery/state")
    assert response.status_code == 200
    body = response.json()
    assert body["schema_version"] == 2 and len(body["statuses"]) == 7
    assert list(body["sets"]["robot-01"]["slots"]) == body["statuses"]


def test_photo_upload_stage_preview_commit(v2):
    uploaded = _request(
        "POST", "/api/gallery/inbox?name=idle.png", content=_png()).json()
    assert uploaded["ok"] and uploaded["kind"] == "photo"
    staged = _request("POST", "/api/gallery/sets/robot-01/stage", json={
        "status": "idle", "kind": "photo", "inbox_id": uploaded["id"], "revision": 1})
    assert staged.status_code == 200
    # Preview points to the private content route; the public library is untouched.
    state = _request("GET", "/api/gallery/state").json()
    assert state["manifest_pending"] if "manifest_pending" in state else state["pending"]
    assert state["sets"]["robot-01"]["slots"]["idle"]["photo"]["url"].startswith(
        "/api/gallery/inbox/")
    assert not (v2[1] / "robot-01" / "idle.png").exists()
    committed = _request(
        "POST", "/api/gallery/sets/robot-01/commit", json={"revision": 1})
    assert committed.status_code == 200 and committed.json()["revision"] == 2
    assert (v2[1] / "robot-01" / "idle.png").read_bytes() == _png()
    state = _request("GET", "/api/gallery/state").json()
    assert state["sets"]["robot-01"]["slots"]["idle"]["photo"]["url"].startswith(
        "/static/holo/library/")


def test_discard_and_revision_conflict(v2):
    uploaded = _request(
        "POST", "/api/gallery/inbox?name=idle.png", content=_png()).json()
    assert _request("POST", "/api/gallery/sets/robot-01/stage", json={
        "status": "idle", "kind": "photo", "inbox_id": uploaded["id"], "revision": 1,
    }).status_code == 200
    assert _request("POST", "/api/gallery/discard-all").status_code == 200
    assert not manifest.PENDING_PATH.exists()
    stale = _request("POST", "/api/gallery/assignments/stage", json={
        "target_id": "codex", "set_id": "robot-01", "revision": 0})
    assert stale.status_code == 409


def test_wrong_kind_bad_decode_and_unknown_ids(v2):
    bad = _request("POST", "/api/gallery/inbox?name=bad.png", content=b"not png")
    assert bad.status_code == 400
    uploaded = _request(
        "POST", "/api/gallery/inbox?name=idle.png", content=_png()).json()
    wrong = _request("POST", "/api/gallery/sets/robot-01/stage", json={
        "status": "idle", "kind": "video", "inbox_id": uploaded["id"], "revision": 1})
    assert wrong.status_code == 400 and "cannot fill" in wrong.json()["error"]
    unknown = _request("POST", "/api/gallery/sets/..%2Fbad/stage", json={
        "status": "idle", "kind": "photo", "inbox_id": uploaded["id"], "revision": 1})
    assert unknown.status_code in (400, 404)


def test_private_inbox_metadata_cannot_escape_data_root(v2):
    uploaded = _request(
        "POST", "/api/gallery/inbox?name=idle.png", content=_png()).json()
    meta = store.V2_INBOX_DIR / f"{uploaded['id']}.json"
    import json
    body = json.loads(meta.read_text(encoding="utf-8"))
    body["stored_name"] = "../escape.png"
    meta.write_text(json.dumps(body), encoding="utf-8")
    response = _request("GET", f"/api/gallery/inbox/{uploaded['id']}/content")
    assert response.status_code == 404


def test_assignment_stage_commit_and_cancel(v2):
    stage = _request("POST", "/api/gallery/assignments/stage", json={
        "target_id": "codex", "set_id": "robot-01", "revision": 1})
    assert stage.status_code == 200
    preview = _request("GET", "/api/gallery/state").json()
    assert preview["bot_targets"]["codex"]["set_id"] == "robot-01"
    assert preview["saved_bot_targets"]["codex"]["set_id"] is None
    commit = _request("POST", "/api/gallery/assignments/commit", json={"revision": 1})
    assert commit.status_code == 200 and commit.json()["revision"] == 2
    assert manifest.read()["bot_targets"]["codex"]["set_id"] == "robot-01"
