"""Local image picker endpoints — newest-image detection + $HOME clamp (read-only).

Drives the photo button: GET /api/fs/list (folders + newest image) and
GET /api/fs/image (preview). All reads; we monkeypatch ``api.fs._HOME`` to a tmp
tree so the clamp is exercised without touching the real home dir.

The routes live in ``api/fs.py`` (A7 architecture refactor) and read the
MODULE-level ``_HOME`` at call time, so the patch MUST target ``api.fs`` —
``app._HOME`` is only a re-export, and patching it would leave the handlers
pointing at the real home dir (the test would pass while testing nothing).
"""
from __future__ import annotations

import asyncio
import importlib
import os

import pytest


def _get(appmod, path):
    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get(path)

    return asyncio.run(_go())


@pytest.fixture
def app_home(monkeypatch, tmp_path):
    appmod = importlib.import_module("app")
    fsmod = importlib.import_module("api.fs")     # owns the live _HOME the routes read
    home = tmp_path.resolve()
    monkeypatch.setattr(fsmod, "_HOME", home)
    return appmod, home


def test_fs_list_finds_newest_image(app_home):
    appmod, home = app_home
    dl = home / "Downloads"
    dl.mkdir()
    (dl / "sub").mkdir()
    old = dl / "Screenshot_2026-06-02_09-00-00.png"
    new = dl / "Screenshot_2026-06-02_09-24-00.png"
    old.write_bytes(b"\x89PNG old")
    new.write_bytes(b"\x89PNG new")
    os.utime(old, (1000, 1000))
    os.utime(new, (2000, 2000))           # newer mtime

    r = _get(appmod, "/api/fs/list")       # empty dir -> defaults to ~/Downloads
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["dir"] == str(dl)
    assert d["latest"]["name"] == "Screenshot_2026-06-02_09-24-00.png"
    assert any(x["name"] == "sub" for x in d["dirs"])


def test_fs_list_refuses_outside_home(app_home):
    appmod, home = app_home
    r = _get(appmod, "/api/fs/list?dir=/etc")
    d = r.json()
    assert d["ok"] is False                 # clamped to the HOME tree


def test_fs_image_serves_and_clamps(app_home):
    appmod, home = app_home
    img = home / "shot.png"
    img.write_bytes(b"\x89PNG data")
    ok = _get(appmod, "/api/fs/image?path=" + str(img))
    assert ok.status_code == 200
    bad = _get(appmod, "/api/fs/image?path=/etc/passwd")
    assert bad.status_code == 403
    missing = _get(appmod, "/api/fs/image?path=" + str(home / "nope.txt"))
    assert missing.status_code in (403, 404)
