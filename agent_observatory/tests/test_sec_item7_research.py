"""Security audit 2026-11-14, item 7 — Research delete + upload.

* Delete: the jail checked the RESOLVED target, then handed back the UNRESOLVED path when the
  final component was a symlink, and research_store unlinked that. So any symlink anywhere on
  disk (absolute path, or ``..`` out of a root) that POINTS INTO a root passed the check, and
  the link OUTSIDE the root was deleted. The check must be made on the entry that is actually
  removed: its real parent directory plus its own name.
* Upload: the size cap was only enforced up front from ``Content-Length``; a chunked body (no
  Content-Length) was buffered whole by ``request.body()`` before the length check. It now goes
  through ``api.upload_body.read_capped`` like the other upload routes.
"""
from __future__ import annotations

import asyncio
import importlib
import os

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def roots(tmp_path, monkeypatch):
    import api.research as rmod
    repo = tmp_path.resolve() / "repo"
    crew = repo / "Research_from_Crew"
    main = repo / "Research_main"
    for d in (crew, main):
        d.mkdir(parents=True)
    monkeypatch.setattr(rmod, "_REPO_ROOT", repo)
    monkeypatch.setattr(rmod, "_RESEARCH_ROOTS", [
        {"key": "research_crew", "label": "c", "path": crew, "grouped": True},
        {"key": "research_main", "label": "m", "path": main, "hub": True},
    ])
    return repo, crew, main


def _delete(path):
    import app as appmod
    return TestClient(appmod.app).post("/api/research/delete", json={"path": path})


def _symlink(link, target):
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable ({exc})")


def test_an_outside_link_into_a_root_is_not_deleted_by_relative_path(roots):
    repo, crew, _main = roots
    victim = crew / "victim"
    victim.mkdir()
    (victim / "keep.md").write_text("keep", encoding="utf-8")
    outside = repo / "outside"
    outside.mkdir()
    link = outside / "evil_link"
    _symlink(link, victim)
    r = _delete("outside/evil_link")
    assert r.status_code == 400
    assert os.path.lexists(link), "a symlink OUTSIDE every research root was deleted"
    assert (victim / "keep.md").exists()


def test_an_outside_link_into_a_root_is_not_deleted_by_absolute_path(roots, tmp_path):
    _repo, crew, _main = roots
    (crew / "note.md").write_text("n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = elsewhere / "pointer.md"
    _symlink(link, crew / "note.md")
    r = _delete(str(link))
    assert r.status_code == 400
    assert os.path.lexists(link)
    assert (crew / "note.md").exists()


def test_dotdot_out_of_a_root_to_a_link_is_not_deleted(roots):
    repo, crew, _main = roots
    (crew / "x.md").write_text("x", encoding="utf-8")
    side = repo / "side"
    side.mkdir()
    link = side / "x_link.md"
    _symlink(link, crew / "x.md")
    r = _delete("Research_from_Crew/../side/x_link.md")
    assert r.status_code == 400
    assert os.path.lexists(link)


def test_a_link_inside_a_root_pointing_outside_deletes_only_the_link(roots, tmp_path):
    _repo, crew, _main = roots
    secret_dir = tmp_path / "secret_dir"
    secret_dir.mkdir()
    (secret_dir / "secret.md").write_text("s", encoding="utf-8")
    link = crew / "outlink"
    _symlink(link, secret_dir)
    r = _delete("Research_from_Crew/outlink")
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == "link"
    assert not os.path.lexists(link)
    assert (secret_dir / "secret.md").exists(), "the link's outside target was followed"


def test_a_link_inside_a_root_pointing_inside_still_deletes_the_link(roots):
    _repo, crew, _main = roots
    real = crew / "realdir"
    real.mkdir()
    (real / "keep.md").write_text("keep", encoding="utf-8")
    _symlink(crew / "linkdir", real)
    r = _delete("Research_from_Crew/linkdir")
    assert r.status_code == 200 and r.json()["deleted"] == "link"
    assert (real / "keep.md").exists()


def test_a_real_item_inside_a_root_still_deletes(roots):
    _repo, _crew, main = roots
    (main / "sub").mkdir()
    (main / "sub" / "a.md").write_text("a", encoding="utf-8")
    (main / "b.txt").write_text("b", encoding="utf-8")
    assert _delete("Research_main/sub").json()["deleted"] == "folder"
    assert _delete("Research_main/b.txt").json()["deleted"] == "file"
    assert not (main / "sub").exists() and not (main / "b.txt").exists()


@pytest.mark.parametrize("path", ["Research_main", "Research_main/.", "Research_main/sub/..",
                                  "Research_main/", ".", ""])
def test_a_root_itself_is_never_deletable(roots, path):
    _repo, _crew, main = roots
    (main / "sub").mkdir()
    assert _delete(path).status_code == 400
    assert main.is_dir() and (main / "sub").is_dir()


def test_a_file_through_a_linked_dir_pointing_outside_is_not_deleted(roots, tmp_path):
    _repo, _crew, main = roots
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "secret.md").write_text("s", encoding="utf-8")
    _symlink(main / "via", outside)
    assert _delete("Research_main/via/secret.md").status_code == 400
    assert (outside / "secret.md").exists()


def test_store_refuses_a_path_whose_parent_is_not_resolved(roots, tmp_path):
    """research_store.delete deletes exactly what it is told, so it insists on being told a
    canonical entry (real parent + name) — a raw client path through a symlinked directory
    cannot slip past the jail's decision."""
    import research_store
    _repo, crew, _main = roots
    (crew / "d").mkdir()
    (crew / "d" / "f.md").write_text("f", encoding="utf-8")
    _symlink(tmp_path / "via", crew / "d")
    with pytest.raises(research_store.ResearchStoreError):
        research_store.delete(tmp_path / "via" / "f.md")
    assert (crew / "d" / "f.md").exists()


# --------------------------------------------------------------------------------------------
# upload: the cap holds without Content-Length
# --------------------------------------------------------------------------------------------

def _multipart(name: str, payload: bytes, boundary: str = "----SEC7"):
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{name}\"\r\nContent-Type: text/markdown\r\nX-Rel-Path: {name}\r\n\r\n")
    return head.encode() + payload + f"\r\n--{boundary}--\r\n".encode(), boundary


def test_chunked_upload_is_cut_off_at_the_cap(roots, monkeypatch):
    import httpx
    import api.research as rmod
    monkeypatch.setattr(rmod, "_MAX_UPLOAD_BYTES", 4096)
    body, boundary = _multipart("big.md", b"x" * 200_000)
    chunk = 1024
    pulled = {"bytes": 0}

    async def gen():                     # no Content-Length: httpx sends it chunked
        for i in range(0, len(body), chunk):
            pulled["bytes"] += len(body[i:i + chunk])
            yield body[i:i + chunk]

    appmod = importlib.import_module("app")

    async def go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post("/api/research/upload", content=gen(),
                                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})

    r = asyncio.run(go())
    assert r.status_code == 413, r.text
    assert "too large" in r.json()["error"]
    # the server stopped reading right after the cap instead of buffering the whole body
    assert pulled["bytes"] <= 4096 + 2 * chunk, pulled
    assert not (roots[2] / "big.md").exists()


def test_declared_oversize_upload_is_refused_up_front(roots, monkeypatch):
    import api.research as rmod
    monkeypatch.setattr(rmod, "_MAX_UPLOAD_BYTES", 4096)
    body, boundary = _multipart("big.md", b"x" * 10_000)
    import app as appmod
    r = TestClient(appmod.app).post(
        "/api/research/upload", content=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert r.status_code == 413


def test_small_chunked_upload_still_lands(roots):
    import httpx
    body, boundary = _multipart("small.md", b"# small\n")
    appmod = importlib.import_module("app")

    async def gen():
        yield body[:10]
        yield body[10:]

    async def go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post("/api/research/upload", content=gen(),
                                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})

    r = asyncio.run(go())
    assert r.status_code == 200, r.text
    assert r.json()["written"] == ["Research_main/small.md"]
    assert (roots[2] / "small.md").read_bytes() == b"# small\n"
