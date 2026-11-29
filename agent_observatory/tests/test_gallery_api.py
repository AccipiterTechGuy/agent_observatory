"""Gallery editor HTTP API — in-process (httpx ASGITransport), plus the TOS-name guard.

The store is redirected to a pytest tmp tree so the endpoints never touch real media.
We drive the ASGI app directly (starlette TestClient is incompatible with httpx 0.28,
mirroring test_endpoints.py). Importing ``app`` also re-runs the read-only self-check —
if these changes had introduced a write into the scanned core, this import would raise.
"""
from __future__ import annotations

import asyncio
import importlib
from pathlib import Path

import pytest

store = importlib.import_module("gallery_store.store")

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 64


@pytest.fixture()
def holo(tmp_path, monkeypatch):
    root = tmp_path / "holo"
    monkeypatch.setattr(store, "HOLO_ROOT", root.resolve())
    monkeypatch.setattr(store, "AGENTS_ROOT", root / "agents")
    monkeypatch.setattr(store, "INBOX_DIR", root / "_inbox")
    monkeypatch.setattr(store, "STAGING_DIR", root / "_staging")
    monkeypatch.setattr(store, "BACKUP_DIR", root / "_backups")
    for prov in store.PROVIDERS:
        (root / "agents" / prov / "anim").mkdir(parents=True, exist_ok=True)
    return root


def _app():
    return importlib.import_module("app").app


def _req(method, path, **kw):
    import httpx

    async def _go():
        transport = httpx.ASGITransport(app=_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.request(method, path, **kw)

    return asyncio.run(_go())


# ----------------------------------------------------------------- endpoints
def test_state_endpoint_shape(holo):
    r = _req("GET", "/api/gallery/state")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] and d["slots"] and d["formats"]


def test_upload_stage_commit_roundtrip(holo):
    # Compatibility adapter: seed the legacy inbox directly. The shared upload route
    # is schema-v2 and now performs full media decode (covered in test_gallery_v2_api).
    name = store.inbox_add(WEBM, "loop.webm")["name"]

    # stage it onto a slot — live slot still absent (only-by-save)
    st = _req("POST", "/api/gallery/stage",
              json={"provider": "codex", "state": "working", "kind": "clip", "source": name})
    assert st.json()["ok"]
    live = store.slot_path("codex", "working", "clip")
    assert not live.exists()
    assert len(_req("GET", "/api/gallery/state").json()["pending"]) == 1

    # commit (Save) -> the live slot now exists with the uploaded bytes
    cm = _req("POST", "/api/gallery/commit",
              json={"provider": "codex", "state": "working", "kind": "clip"})
    assert cm.json()["ok"]
    assert live.exists() and live.read_bytes() == WEBM
    assert _req("GET", "/api/gallery/state").json()["pending"] == []


def test_upload_rejected_returns_400(holo):
    r = _req("POST", "/api/gallery/inbox?name=bad.png", content=b"not-a-png")
    assert r.status_code == 400 and not r.json()["ok"]


def test_export_then_delete(holo):
    live = store.slot_path("local", "idle", "sprite")
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_bytes(PNG)
    ex = _req("POST", "/api/gallery/export",
              json={"provider": "local", "state": "idle", "kind": "sprite"})
    assert ex.json()["ok"]
    nm = ex.json()["name"]
    assert any(i["name"] == nm for i in _req("GET", "/api/gallery/state").json()["inbox"])
    d = _req("DELETE", "/api/gallery/inbox/" + nm)
    assert d.json()["ok"]
    assert not any(i["name"] == nm for i in _req("GET", "/api/gallery/state").json()["inbox"])


# ----------------------------------------------------------------- TOS-name guard
def test_gallery_section_labels_carry_no_trademark():
    """Gallery v2 gets target labels from the manifest, never a hard-coded provider list."""
    js = (Path(__file__).resolve().parent.parent / "static" / "app.js").read_text(encoding="utf-8")
    segment = js[js.find("function startGallery(opts)"):]
    assert "const PROVIDERS" not in segment
    assert "state.bot_targets" in segment and "state.sets" in segment
