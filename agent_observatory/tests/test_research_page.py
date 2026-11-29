"""Research page endpoints — grouped listing + read-only .md fetch with a hard
path-traversal guard, plus drag-drop upload into the Research Main hub.

Drives the surfaces exposed by the /research page:
  GET  /research               → the page renders (200)
  GET  /api/research/tree      → grouped listing of .md files across the source roots
  GET  /api/research/file?path= → the text of ONE .md file, or 403 on any escape
  POST /api/research/file      → save edits to an existing .md file
  POST /api/research/upload    → multipart drag-drop upload (Research Main hub only)

We monkeypatch ``api.research._REPO_ROOT`` + ``api.research._RESEARCH_ROOTS`` onto
a tmp fixture tree so the guards are exercised without touching the real repo, and
so an *absent* root (the gitignored ``Research_from_Crew/`` in a worktree) is covered.

The routes live in ``api/research.py`` (A7 architecture refactor) and read those
MODULE-level names at call time, so the patches MUST target ``api.research`` —
``app._REPO_ROOT``/``app._RESEARCH_ROOTS`` are only re-exports, and patching them
would leave the handlers pointing at the REAL repo (every assertion here would then
be testing the operator's actual research tree, not the fixture).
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


def _post(appmod, path, body):
    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post(path, json=body)

    return asyncio.run(_go())


def _post_multipart(appmod, path, body, content_type):
    """Raw-body POST (we build the multipart body ourselves — the agent_observatory
    deps don't include python-multipart, so the route parses multipart with stdlib)."""
    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post(path, content=body, headers={"Content-Type": content_type})

    return asyncio.run(_go())


def _write(p, text="# doc\n\nbody\n"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")   # the bytes written, on every OS (no CRLF)
    return p


def _build_multipart(parts, boundary="----RTEST"):
    """Build a multipart/form-data body for ``parts``: a list of
    ``(rel_path, filename, content_bytes, extra_headers)``. Each part becomes
    one Content-Disposition block; ``extra_headers`` (dict) is appended after
    Content-Type so callers can attach X-Rel-Path etc."""
    chunks: list = []
    for rel, filename, content, extra in parts:
        chunks.append(b"--" + boundary.encode("ascii"))
        chunks.append(b'Content-Disposition: form-data; name="file"; filename="' +
                      filename.encode("utf-8") + b'"')
        chunks.append(b"Content-Type: text/plain; charset=utf-8")
        for k, v in (extra or {}).items():
            chunks.append(k.encode("ascii") + b": " + str(v).encode("utf-8"))
        chunks.append(b"")
        if isinstance(content, str):
            content = content.encode("utf-8")
        chunks.append(content)
    chunks.append(b"--" + boundary.encode("ascii") + b"--")
    chunks.append(b"")
    return b"\r\n".join(chunks)


@pytest.fixture
def app_research(monkeypatch, tmp_path):
    """A fixture repo tree with the two new roots populated + one out-of-root file.

    ``Research_from_Crew/`` holds research-crew sessions (grouped scan);
    ``Research_main/`` is the operator's personal hub with subfolders + loose .md
    (hub scan). The Voice/Talking_head folders are GONE — they are now
    gitignored, and the new layout moves them under the hub.
    """
    appmod = importlib.import_module("app")
    repo = tmp_path.resolve()

    rcrew = repo / "Research_from_Crew"
    rmain = repo / "Research_main"
    voice = rmain / "Voice_playback_research"
    head = rmain / "Talking_head_research"

    # a research-crew session: per-agent research.md + synthesis
    sess = rcrew / "sqlite-wal-vs-parquet_research_2026-06-10_181659"
    _write(sess / "1_claude" / "research.md", "# claude\n")
    _write(sess / "2_codex" / "research.md", "# codex\n")
    _write(sess / "synthesis" / "synthesis.md", "# synthesis\n")
    # a second, older session to check newest-first ordering
    sess2 = rcrew / "backoff_research_2026-06-01_090000"
    _write(sess2 / "1_claude" / "research.md", "# older\n")

    # personal hub: two subfolders + a loose .md
    _write(voice / "01-kokoro.md", "# kokoro\n")
    _write(voice / "00_INDEX.md", "# index\n")
    _write(head / "Talking_head_research_1.md", "# head\n")
    # a non-.md file inside a hub subfolder (must never be served)
    _write(head / "GOAL.txt", "not markdown")
    # one loose .md sitting directly in the hub root
    _write(rmain / "notes.md", "# loose\n")

    # a file OUTSIDE every root (target for traversal / symlink escape tests)
    outside = repo / "outside"
    secret = _write(outside / "secret.md", "# SECRET — must never be served\n")

    rmod = importlib.import_module("api.research")   # owns the live roots the routes read
    monkeypatch.setattr(rmod, "_REPO_ROOT", repo)
    monkeypatch.setattr(rmod, "_RESEARCH_ROOTS", [
        {"key": "research_crew", "label": "Research Crew Sessions",
         "path": rcrew, "grouped": True},
        {"key": "research_main", "label": "Research Main",
         "path": rmain, "hub": True},
    ])
    return appmod, repo, secret


# --------------------------------------------------------------------- tree API
def test_tree_groups_roots(app_research):
    appmod, repo, _secret = app_research
    r = _get(appmod, "/api/research/tree")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    groups = {g["key"]: g for g in d["groups"]}
    assert set(groups) == {"research_crew", "research_main"}

    # research_crew is grouped into sessions, newest first
    rc = groups["research_crew"]
    assert rc["kind"] == "grouped" and rc["present"] is True
    slugs = [s["slug"] for s in rc["sessions"]]
    assert slugs == ["sqlite-wal-vs-parquet", "backoff"]        # 2026-06-10 before 2026-06-01
    newest = rc["sessions"][0]
    assert newest["date"] == "2026-06-10_181659"
    labels = [f["label"] for f in newest["files"]]
    assert labels == ["1_claude/research.md", "2_codex/research.md", "synthesis/synthesis.md"]
    # the path id is repo-relative and points back into Research_from_Crew
    assert newest["files"][0]["path"].startswith("Research_from_Crew/")

    # research_main (hub): one group per subfolder + a (loose) group for files
    # sitting directly in the hub root.
    rm = groups["research_main"]
    assert rm["kind"] == "hub" and rm["present"] is True
    hg_names = [g["slug"] for g in rm["groups"]]
    assert hg_names == ["Talking_head_research", "Voice_playback_research", "(loose)"], hg_names
    # each hub group's files carry the repo-relative id (Research_main/...)
    head_grp = next(g for g in rm["groups"] if g["slug"] == "Talking_head_research")
    head_files = [f["name"] for f in head_grp["files"]]
    assert head_files == ["Talking_head_research_1.md"]      # GOAL.txt excluded
    assert head_grp["files"][0]["path"].startswith("Research_main/Talking_head_research/")
    voice_grp = next(g for g in rm["groups"] if g["slug"] == "Voice_playback_research")
    vlabels = [f["label"] for f in voice_grp["files"]]
    assert vlabels == ["00_INDEX.md", "01-kokoro.md"]         # 00_INDEX first
    loose = next(g for g in rm["groups"] if g["slug"] == "(loose)")
    assert [f["name"] for f in loose["files"]] == ["notes.md"]


def test_tree_missing_root_is_empty_group(monkeypatch, tmp_path):
    """A configured-but-absent root (Research_from_Crew in a fresh worktree) => empty group,
    still ``ok`` and no crash."""
    appmod = importlib.import_module("app")
    repo = tmp_path.resolve()
    rmod = importlib.import_module("api.research")   # owns the live roots the routes read
    monkeypatch.setattr(rmod, "_REPO_ROOT", repo)
    monkeypatch.setattr(rmod, "_RESEARCH_ROOTS", [
        {"key": "research_crew", "label": "Research Crew Sessions",
         "path": repo / "Research_from_Crew", "grouped": True},   # does not exist
        {"key": "research_main", "label": "Research Main",
         "path": repo / "Research_main", "hub": True},
    ])
    r = _get(appmod, "/api/research/tree")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    rc, rm = d["groups"]
    assert rc["present"] is False and rc["sessions"] == []
    assert rm["present"] is False and rm["groups"] == []


# --------------------------------------------------------------------- fetch API
def test_fetch_returns_md(app_research):
    appmod, repo, _secret = app_research
    r = _get(appmod, "/api/research/file?path=Research_main/Voice_playback_research/00_INDEX.md")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["name"] == "00_INDEX.md"
    assert d["content"] == "# index\n"
    assert d["path"] == "Research_main/Voice_playback_research/00_INDEX.md"


def test_fetch_session_file(app_research):
    appmod, repo, _secret = app_research
    p = "Research_from_Crew/sqlite-wal-vs-parquet_research_2026-06-10_181659/synthesis/synthesis.md"
    r = _get(appmod, "/api/research/file?path=" + p)
    assert r.status_code == 200
    assert r.json()["content"] == "# synthesis\n"


def test_fetch_missing_file_403(app_research):
    appmod, repo, _secret = app_research
    r = _get(appmod, "/api/research/file?path=Research_main/Voice_playback_research/nope.md")
    assert r.status_code == 403


def test_reject_non_md(app_research):
    appmod, repo, _secret = app_research
    r = _get(appmod, "/api/research/file?path=Research_main/Talking_head_research/GOAL.txt")
    assert r.status_code == 403


def test_reject_dotdot_traversal(app_research):
    appmod, repo, _secret = app_research
    # ..-escape that resolves to the out-of-root secret.md
    r = _get(appmod, "/api/research/file?path=Research_main/../outside/secret.md")
    assert r.status_code == 403
    # plain out-of-root path (no ..): also rejected (containment check)
    r2 = _get(appmod, "/api/research/file?path=outside/secret.md")
    assert r2.status_code == 403


def test_reject_absolute_path(app_research):
    appmod, repo, secret = app_research
    # absolute path to a real .md that lives outside every root
    r = _get(appmod, "/api/research/file?path=" + str(secret))
    assert r.status_code == 403
    # absolute non-.md system file
    r2 = _get(appmod, "/api/research/file?path=/etc/hosts")
    assert r2.status_code == 403


def test_reject_symlink_escape(app_research, tmp_path):
    appmod, repo, secret = app_research
    link = repo / "Research_main" / "Voice_playback_research" / "escape.md"
    try:
        link.symlink_to(secret)
    except (OSError, NotImplementedError) as exc:  # pragma: no cover
        pytest.skip(f"symlinks unavailable ({exc})")
    # the link sits INSIDE a root, but resolves to the out-of-root secret => rejected
    r = _get(appmod, "/api/research/file?path=Research_main/Voice_playback_research/escape.md")
    assert r.status_code == 403


# --------------------------------------------------------------------- save API
_VOICE = "Research_main/Voice_playback_research"


def test_fetch_includes_mtime_and_size(app_research):
    appmod, repo, _secret = app_research
    r = _get(appmod, "/api/research/file?path=" + _VOICE + "/00_INDEX.md")
    assert r.status_code == 200
    d = r.json()
    assert isinstance(d["mtime"], (int, float))
    assert d["size"] == len(b"# index\n")


def test_save_round_trip(app_research):
    appmod, repo, _secret = app_research
    rel = _VOICE + "/00_INDEX.md"
    disk = repo / "Research_main" / "Voice_playback_research" / "00_INDEX.md"

    load = _get(appmod, "/api/research/file?path=" + rel).json()
    new_text = "# index\n\nedited by the editor\n"
    r = _post(appmod, "/api/research/file",
              {"path": rel, "content": new_text, "base_mtime": load["mtime"]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True
    assert d["path"] == rel and d["name"] == "00_INDEX.md"
    assert isinstance(d["mtime"], (int, float))
    # the bytes really landed on disk, atomically (no .part litter beside it)
    assert disk.read_text(encoding="utf-8") == new_text
    leftovers = [p.name for p in disk.parent.iterdir() if p.name != "00_INDEX.md"]
    assert leftovers == ["01-kokoro.md"], leftovers
    # a subsequent GET returns the fresh content + the new mtime
    after = _get(appmod, "/api/research/file?path=" + rel).json()
    assert after["content"] == new_text
    assert after["mtime"] == d["mtime"]


def test_save_stale_mtime_409(app_research):
    appmod, repo, _secret = app_research
    rel = _VOICE + "/00_INDEX.md"
    disk = repo / "Research_main" / "Voice_playback_research" / "00_INDEX.md"
    load = _get(appmod, "/api/research/file?path=" + rel).json()
    # simulate an outside edit AFTER load by bumping the mtime forward
    os.utime(disk, (load["mtime"] + 5, load["mtime"] + 5))
    r = _post(appmod, "/api/research/file",
              {"path": rel, "content": "# clobber\n", "base_mtime": load["mtime"]})
    assert r.status_code == 409, r.text
    assert r.json()["ok"] is False
    # the file was NOT overwritten
    assert disk.read_text(encoding="utf-8") == "# index\n"


def test_save_missing_base_mtime_rejected(app_research):
    appmod, repo, _secret = app_research
    rel = _VOICE + "/00_INDEX.md"
    disk = repo / "Research_main" / "Voice_playback_research" / "00_INDEX.md"
    r = _post(appmod, "/api/research/file",
              {"path": rel, "content": "# no token\n"})
    assert r.status_code == 409, r.text
    assert disk.read_text(encoding="utf-8") == "# index\n"


def test_save_rejects_traversal_403(app_research):
    appmod, repo, secret = app_research
    r = _post(appmod, "/api/research/file",
              {"path": "Research_main/../outside/secret.md",
               "content": "# pwned\n", "base_mtime": 0})
    assert r.status_code == 403, r.text
    r2 = _post(appmod, "/api/research/file",
               {"path": "outside/secret.md", "content": "# pwned\n", "base_mtime": 0})
    assert r2.status_code == 403
    assert secret.read_text(encoding="utf-8") == "# SECRET — must never be served\n"


def test_save_rejects_absolute_403(app_research):
    appmod, repo, secret = app_research
    r = _post(appmod, "/api/research/file",
              {"path": str(secret), "content": "# pwned\n", "base_mtime": 0})
    assert r.status_code == 403
    assert secret.read_text(encoding="utf-8") == "# SECRET — must never be served\n"


def test_save_rejects_non_md_403(app_research):
    appmod, repo, _secret = app_research
    disk = repo / "Research_main" / "Talking_head_research" / "GOAL.txt"
    r = _post(appmod, "/api/research/file",
              {"path": "Research_main/Talking_head_research/GOAL.txt",
               "content": "pwned", "base_mtime": 0})
    assert r.status_code == 403
    assert disk.read_text(encoding="utf-8") == "not markdown"


def test_save_missing_file_403(app_research):
    appmod, repo, _secret = app_research
    r = _post(appmod, "/api/research/file",
              {"path": _VOICE + "/nope.md", "content": "# new\n", "base_mtime": 0})
    assert r.status_code == 403  # edit-existing only: a non-existent .md is not created


def test_save_too_large_413(app_research):
    appmod, repo, _secret = app_research
    rel = _VOICE + "/00_INDEX.md"
    disk = repo / "Research_main" / "Voice_playback_research" / "00_INDEX.md"
    load = _get(appmod, "/api/research/file?path=" + rel).json()
    big = "x" * (2 * 1024 * 1024 + 1)
    r = _post(appmod, "/api/research/file",
              {"path": rel, "content": big, "base_mtime": load["mtime"]})
    assert r.status_code == 413, r.text
    assert disk.read_text(encoding="utf-8") == "# index\n"   # untouched


def test_save_non_string_content_400(app_research):
    appmod, repo, _secret = app_research
    r = _post(appmod, "/api/research/file",
              {"path": _VOICE + "/00_INDEX.md", "content": 123, "base_mtime": 0})
    assert r.status_code == 400


# ------------------------------------------------- observer core stays read-only
def test_observer_core_read_only():
    """app.py + observatory/ must contain NO real filesystem mutation — the save
    route delegates the write to the research_store SIBLING module. This is the
    same self-check the service runs at startup, over the full runtime source set."""
    appmod = importlib.import_module("app")
    offenders = []
    for py in appmod._runtime_sources(appmod._PKG_ROOT):
        offenders.extend(appmod._scan_ast_for_mutation(py, py.read_text(encoding="utf-8")))
    assert offenders == [], "observer core is not read-only:\n" + "\n".join(offenders)


# ------------------------------------------------------------------- page route
def test_research_page_renders(app_research):
    appmod, repo, _secret = app_research
    r = _get(appmod, "/research")
    assert r.status_code == 200
    body = r.text
    assert "research-tree" in body
    assert "/static/vendor/marked.min.js" in body
    assert "/static/research.js" in body


def test_research_page_has_editor_controls(app_research):
    appmod, repo, _secret = app_research
    body = _get(appmod, "/research").text
    assert 'id="rr-edit"' in body and 'id="rr-save"' in body and 'id="rr-cancel"' in body
    assert 'id="rr-editor"' in body


# ----------------------------------------------------------- upload API (hub)
# The drag-drop upload lands ONLY under Research_main/. Each test below drives
# POST /api/research/upload with a hand-built multipart body (the route parses
# multipart itself — agent_observatory has no python-multipart dependency).

_HUB = "Research_main"


def test_upload_writes_md_under_hub(app_research):
    appmod, repo, _secret = app_research
    body = _build_multipart([
        ("uploaded.md", "uploaded.md", "# dropped\n\nvia API\n",
         {"X-Rel-Path": "uploaded.md"}),
    ])
    r = _post_multipart(appmod, "/api/research/upload", body,
                        "multipart/form-data; boundary=----RTEST")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True
    assert d["hub"] == _HUB
    assert d["written"] == ["Research_main/uploaded.md"]
    assert d["rejected"] == []
    # the file really landed on disk under the hub
    disk = repo / "Research_main" / "uploaded.md"
    assert disk.read_text(encoding="utf-8") == "# dropped\n\nvia API\n"
    # it now appears in the tree under the (loose) group
    t = _get(appmod, "/api/research/tree").json()
    hub = next(g for g in t["groups"] if g["key"] == "research_main")
    loose = next(g for g in hub["groups"] if g["slug"] == "(loose)")
    assert any(f["name"] == "uploaded.md" for f in loose["files"])


def test_upload_preserves_subfolder(app_research):
    """A folder drop sends each file with ``X-Rel-Path`` = its path under the
    dropped folder; the file lands at that exact subpath under the hub."""
    appmod, repo, _secret = app_research
    body = _build_multipart([
        ("newfolder/01.md", "01.md", "# one\n",
         {"X-Rel-Path": "newfolder/01.md"}),
        ("newfolder/nested/02.md", "02.md", "# two\n",
         {"X-Rel-Path": "newfolder/nested/02.md"}),
    ])
    r = _post_multipart(appmod, "/api/research/upload", body,
                        "multipart/form-data; boundary=----RTEST")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True
    assert d["written"] == ["Research_main/newfolder/01.md",
                            "Research_main/newfolder/nested/02.md"]
    # both files exist on disk; the hub scan now shows ``newfolder`` as a group
    assert (repo / "Research_main" / "newfolder" / "01.md").read_text(encoding="utf-8") == "# one\n"
    assert (repo / "Research_main" / "newfolder" / "nested" / "02.md").read_text(encoding="utf-8") == "# two\n"
    t = _get(appmod, "/api/research/tree").json()
    hub = next(g for g in t["groups"] if g["key"] == "research_main")
    assert any(g["slug"] == "newfolder" for g in hub["groups"])


def test_upload_rejects_traversal(app_research):
    """An X-Rel-Path that escapes the hub via ``..`` is REJECTED — the file is
    NOT written and the reason is surfaced verbatim."""
    appmod, repo, secret = app_research
    body = _build_multipart([
        ("../outside/escaped.md", "escaped.md", "# pwned\n",
         {"X-Rel-Path": "../outside/escaped.md"}),
    ])
    r = _post_multipart(appmod, "/api/research/upload", body,
                        "multipart/form-data; boundary=----RTEST")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True
    assert d["written"] == []
    assert len(d["rejected"]) == 1
    assert "traversal" in d["rejected"][0]["reason"]
    assert not (repo / "outside" / "escaped.md").exists()
    # the secret file is still untouched
    assert secret.read_text(encoding="utf-8") == "# SECRET — must never be served\n"


def test_upload_rejects_non_text_extension(app_research):
    """Only .md / .txt / .markdown are accepted — anything else is rejected."""
    appmod, repo, _secret = app_research
    body = _build_multipart([
        ("payload.png", "payload.png", b"\x89PNG\r\n\x1a\nfakepng",
         {"X-Rel-Path": "payload.png"}),
    ])
    r = _post_multipart(appmod, "/api/research/upload", body,
                        "multipart/form-data; boundary=----RTEST")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True
    assert d["written"] == []
    assert len(d["rejected"]) == 1
    assert "non-text extension" in d["rejected"][0]["reason"]
    assert not (repo / "Research_main" / "payload.png").exists()


def test_upload_rejects_absolute_path(app_research):
    """An X-Rel-Path that is absolute (starts with ``/``) is REJECTED."""
    appmod, repo, _secret = app_research
    body = _build_multipart([
        ("/etc/evil.md", "evil.md", "# pwned\n",
         {"X-Rel-Path": "/etc/evil.md"}),
    ])
    r = _post_multipart(appmod, "/api/research/upload", body,
                        "multipart/form-data; boundary=----RTEST")
    d = r.json()
    assert d["written"] == []
    assert len(d["rejected"]) == 1
    assert "absolute path" in d["rejected"][0]["reason"]


def test_upload_400_on_non_multipart(app_research):
    appmod, repo, _secret = app_research
    r = _post_multipart(appmod, "/api/research/upload", b"not multipart",
                        "text/plain")
    assert r.status_code == 400


def test_upload_400_on_empty_body(app_research):
    appmod, repo, _secret = app_research
    # multipart declared but no parts at all
    body = b"--BOUND--\r\n--BOUND--\r\n"
    r = _post_multipart(appmod, "/api/research/upload", body,
                        "multipart/form-data; boundary=BOUND")
    assert r.status_code == 400


def test_hub_scan_groups_subfolder_and_loose(app_research):
    """The hub scan groups a subfolder's .md files under that subfolder's name
    AND surfaces .md files sitting directly in the hub under a "(loose)" group."""
    appmod, repo, _secret = app_research
    t = _get(appmod, "/api/research/tree").json()
    hub = next(g for g in t["groups"] if g["key"] == "research_main")
    by_slug = {g["slug"]: g for g in hub["groups"]}
    # subfolder → its files, recursively, with repo-relative ids
    assert "Voice_playback_research" in by_slug
    assert "Talking_head_research" in by_slug
    v = by_slug["Voice_playback_research"]
    assert [f["name"] for f in v["files"]] == ["00_INDEX.md", "01-kokoro.md"]
    assert all(f["path"].startswith("Research_main/Voice_playback_research/")
               for f in v["files"])
    # loose .md at the hub root → "(loose)" group, pinned LAST
    assert "(loose)" in by_slug
    assert by_slug["(loose)"]["files"][0]["name"] == "notes.md"
    assert hub["groups"][-1]["slug"] == "(loose)"

# --------------------------------------------------------------- delete API (X-in-corner)
def test_delete_hub_folder_removes_it(app_research):
    appmod, repo, _secret = app_research
    folder = repo / "Research_main" / "Voice_playback_research"
    assert folder.is_dir()
    r = _post(appmod, "/api/research/delete", {"path": "Research_main/Voice_playback_research"})
    assert r.status_code == 200 and r.json().get("ok") is True
    assert not folder.exists()                       # copy on disk really removed
    # and the tree no longer lists it
    tree = _get(appmod, "/api/research/tree").json()
    rm = next(g for g in tree["groups"] if g["key"] == "research_main")
    assert "Voice_playback_research" not in [g["slug"] for g in rm["groups"]]


def test_delete_refuses_a_root_itself(app_research):
    appmod, repo, _secret = app_research
    r = _post(appmod, "/api/research/delete", {"path": "Research_main"})
    assert r.status_code == 400
    assert (repo / "Research_main").is_dir()          # untouched


def test_delete_refuses_path_outside_roots(app_research):
    appmod, repo, secret = app_research
    for bad in ("outside/secret.md", "Research_main/../outside/secret.md", "../outside/secret.md"):
        r = _post(appmod, "/api/research/delete", {"path": bad})
        assert r.status_code == 400, bad
    assert secret.exists()                            # never touched


def test_delete_a_crew_session(app_research):
    appmod, repo, _secret = app_research
    sess = repo / "Research_from_Crew" / "backoff_research_2026-06-01_090000"
    assert sess.is_dir()
    r = _post(appmod, "/api/research/delete", {"path": "Research_from_Crew/backoff_research_2026-06-01_090000"})
    assert r.status_code == 200 and r.json().get("ok") is True
    assert not sess.exists()
