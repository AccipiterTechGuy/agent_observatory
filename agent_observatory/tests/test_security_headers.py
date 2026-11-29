"""Response security headers — security audit 2026-11-14, items 1 and 7.

Item 1: ``GET /api/fs/image`` served any ``.svg`` under ``$HOME`` as ``200 image/svg+xml`` with no
CSP, ``nosniff`` or ``Content-Disposition`` — even on a cross-site navigation — so a script inside a
downloaded SVG ran in the ``127.0.0.1:8131`` origin and passed ``LoopbackGuard``. Every other route
that hands back an operator/agent file (``/head_animator/{path}``, gallery inbox content) had the
same gap. Item 7: no page sent a CSP, a framing policy, ``nosniff`` or a Referrer-Policy, and
``/head_animator/{path}`` served Python source.

Every test here fails on the code before the fix (``runtime/security_headers.py`` did not exist).
"""
from __future__ import annotations

import asyncio
import importlib
import io
import os
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import app as app_mod

PKG = Path(__file__).resolve().parents[1]
SANDBOX_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
EVIL_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" onload="fetch(\'/api/settings\',{method:\'POST\'})">'
            '<script>fetch("/api/settings", {method: "POST", body: "{}"})</script></svg>')
# What a browser sends when another site navigates the operator's tab to the URL.
CROSS_SITE_NAV = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                  "Sec-Fetch-Dest": "document", "Accept": "text/html,*/*"}


@pytest.fixture()
def client():
    return TestClient(app_mod.app)   # no "with": the lifespan never starts


def _csp(resp) -> str:
    return resp.headers.get("content-security-policy", "")


def _directives(csp: str) -> dict:
    out = {}
    for part in csp.split(";"):
        words = part.split()
        if words:
            out[words[0]] = words[1:]
    return out


def _assert_inert(resp):
    csp = _directives(_csp(resp))
    assert csp.get("default-src") == ["'none'"], _csp(resp)
    assert "sandbox" in csp and csp["sandbox"] == [], _csp(resp)   # no allow-scripts, no allow-*
    assert "script-src" not in csp
    assert resp.headers.get("x-content-type-options") == "nosniff"


# --------------------------------------------------------------------------- item 1: /api/fs/image

@pytest.fixture()
def home(tmp_path, monkeypatch):
    import api.fs as fs
    root = tmp_path.resolve()
    monkeypatch.setattr(fs, "_HOME", root)
    return root


def test_card_repro_svg_cannot_render_as_the_dashboard(client, home):
    (home / "Downloads").mkdir()
    svg = home / "Downloads" / "cat.svg"
    svg.write_text(EVIL_SVG)
    r = client.get("/api/fs/image", params={"path": str(svg)}, headers=CROSS_SITE_NAV)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/svg+xml")
    # a top-level navigation DOWNLOADS it — the browser never renders it as a document …
    assert r.headers.get("content-disposition", "").startswith("attachment")
    # … and if anything ever did render it, it is a sandboxed document with no script and no fetch
    assert _csp(r) == SANDBOX_CSP
    _assert_inert(r)


@pytest.mark.parametrize("name,media", [
    ("a.png", "image/png"), ("a.jpg", "image/jpeg"), ("a.JPEG", "image/jpeg"),
    ("a.gif", "image/gif"), ("a.webp", "image/webp"), ("a.bmp", "image/bmp"),
    ("a.heic", "image/heic"),
])
def test_raster_previews_still_render_inline_with_a_fixed_type(client, home, name, media):
    (home / name).write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 16)
    r = client.get("/api/fs/image", params={"path": str(home / name)})
    assert r.status_code == 200
    assert r.headers["content-type"] == media           # never the platform mimetypes guess
    assert "content-disposition" not in r.headers       # the picker's <img> preview is inline
    _assert_inert(r)


def test_html_named_like_an_image_is_still_served_as_the_image_type(client, home):
    p = home / "trap.png"
    p.write_text("<html><script>alert(1)</script></html>")
    r = client.get("/api/fs/image", params={"path": str(p)})
    assert r.headers["content-type"] == "image/png" and r.headers["x-content-type-options"] == "nosniff"
    _assert_inert(r)


@pytest.mark.parametrize("path", ["/etc/passwd", "~nosuchuserzz/x.png"])
def test_refusals_are_inert_too(client, home, path):
    r = client.get("/api/fs/image", params={"path": path})
    assert r.status_code in (403, 404)
    _assert_inert(r)


def test_not_an_image_is_refused(client, home):
    (home / "x.html").write_text("<script>1</script>")
    r = client.get("/api/fs/image", params={"path": str(home / "x.html")})
    assert r.status_code == 404
    _assert_inert(r)


# ------------------------------------------------- items 1 + 7: /head_animator/{path} allow-list

@pytest.fixture()
def head_tree(tmp_path, monkeypatch):
    import api.gcg_gallery as gg
    root = tmp_path / "head_animator"
    (root / "shell_lab" / "vendor").mkdir(parents=True)
    (root / "heads" / "h1").mkdir(parents=True)
    (root / "lumencore_avatar.html").write_text("<html>legacy</html>")
    (root / "shell_lab" / "lumencore_avatar_v2.html").write_text("<html>v2</html>")
    (root / "shell_lab" / "avatar_controller.js").write_text("window.x = 1;")
    (root / "shell_lab" / "vendor" / "three.min.js").write_text("var THREE={};")
    (root / "versions" / "v1").mkdir(parents=True)
    (root / "versions" / "v1" / "lumencore_avatar.html").write_text("<html>legacy v1</html>")
    (root / "versions" / "v1" / "x.js").write_text("window.v1 = 1;")
    (root / "heads.py").write_text("SECRET = 1\n")
    (root / "README.md").write_text("# notes\n")
    (root / "start.sh").write_text("#!/bin/sh\n")
    (root / ".env").write_text("KEY=1\n")
    h = root / "heads" / "h1"
    (h / "head.json").write_text('{"model": "model.glb"}')
    (h / "model.glb").write_bytes(b"glTF" + b"\0" * 16)
    (h / "scene.gltf").write_text("{}")
    (h / "scene.bin").write_bytes(b"\0" * 8)
    (h / "preview.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (h / "preview.webp").write_bytes(b"RIFF0000WEBP")
    (h / "evil.html").write_text("<script>alert(1)</script>")
    (h / "evil.js").write_text("alert(1)")
    (h / "evil.svg").write_text(EVIL_SVG)
    (h / "notes.json").write_text("{}")
    (h / "voice").mkdir()
    (h / "voice" / "ref.wav").write_bytes(b"RIFF")
    os.symlink(root / "heads.py", h / "link.png.py")
    monkeypatch.setattr(gg, "_HEAD_ANIMATOR_DIR", root)
    return root


@pytest.mark.parametrize("path", [
    "heads.py", "README.md", "start.sh", ".env", "heads/h1/voice/ref.wav",
    "heads/h1/evil.html", "heads/h1/evil.js", "heads/h1/evil.svg", "heads/h1/notes.json",
    "heads/h1/link.png.py",
])
def test_head_animator_serves_nothing_the_pages_do_not_load(client, head_tree, path):
    r = client.get("/head_animator/" + path)
    assert r.status_code == 404, (path, r.status_code)
    assert "SECRET" not in r.text and "alert" not in r.text


@pytest.mark.parametrize("path,media", [
    ("heads/h1/model.glb", "model/gltf-binary"), ("heads/h1/scene.gltf", "model/gltf+json"),
    ("heads/h1/scene.bin", "application/octet-stream"), ("heads/h1/preview.png", "image/png"),
    ("heads/h1/preview.webp", "image/webp"), ("heads/h1/head.json", "application/json"),
])
def test_head_files_are_served_inert(client, head_tree, path, media):
    r = client.get("/head_animator/" + path)
    assert r.status_code == 200
    assert r.headers["content-type"].split(";")[0] == media
    _assert_inert(r)
    assert r.headers.get("etag")                        # the 304 revalidation path is kept
    again = client.get("/head_animator/" + path, headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304 and again.headers.get("x-content-type-options") == "nosniff"
    assert _csp(again) == SANDBOX_CSP                   # the route's own inert CSP rides the 304 too


@pytest.mark.parametrize("path,media", [
    ("lumencore_avatar.html", "text/html"), ("shell_lab/lumencore_avatar_v2.html", "text/html"),
    ("shell_lab/avatar_controller.js", "text/javascript"),
    ("shell_lab/vendor/three.min.js", "text/javascript"),
])
def test_the_avatar_pages_and_scripts_still_load(client, head_tree, path, media):
    r = client.get("/head_animator/" + path)
    assert r.status_code == 200
    assert r.headers["content-type"].split(";")[0] == media
    assert r.headers["x-content-type-options"] == "nosniff"
    if media == "text/html":
        csp = _directives(_csp(r))
        assert csp["frame-ancestors"] == ["'self'"] and csp["object-src"] == ["'none'"]
        assert "sandbox" not in csp                     # the avatar page must run its scripts
    else:                                               # a page's script, opened on its own: inert
        assert r.headers.get_list("content-security-policy") == [SANDBOX_CSP]


@pytest.mark.parametrize("path,csp_name", [("lumencore_avatar.html", "AVATAR_PAGE_CSP"),
                                           ("shell_lab/lumencore_avatar_v2.html", "PAGE_CSP"),
                                           ("shell_lab/avatar_controller.js", "INERT_CSP"),
                                           ("shell_lab/vendor/three.min.js", "INERT_CSP"),
                                           ("versions/v1/lumencore_avatar.html", "AVATAR_PAGE_CSP"),
                                           ("versions/v1/x.js", "INERT_CSP")])
def test_a_page_revalidation_keeps_the_page_csp(client, head_tree, path, csp_name):
    """2026-11-21: the floating head drew nothing. Its WebKit revalidates the cached avatar page;
    the 304 (no body, no Content-Type) got INERT_CSP from the header layer, and a cache merges a
    304's headers into the stored 200 (RFC 9111 4.3.4) — the cached page became sandboxed and
    'Blocked script execution … allow-scripts'. The route's 304 carries the page's own CSP, which
    also repairs a cache entry that an older server already sandboxed. The page's scripts keep
    the inert CSP on both (2026-11-22: the first route fix gave them the page CSP)."""
    from runtime import security_headers
    want = getattr(security_headers, csp_name)
    first = client.get("/head_animator/" + path)
    assert first.status_code == 200 and first.headers.get("etag")
    assert first.headers.get_list("content-security-policy") == [want]
    again = client.get("/head_animator/" + path, headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304
    assert again.headers.get_list("content-security-policy") == [want]
    stored = dict(first.headers)
    stored.update(again.headers)                        # what a browser cache keeps after the 304
    assert stored["content-security-policy"] == want
    poisoned = dict(first.headers, **{"content-security-policy": SANDBOX_CSP})
    poisoned.update(again.headers)                      # an entry the old server sandboxed
    assert poisoned["content-security-policy"] == want


def test_the_header_layer_adds_no_csp_to_a_304():
    """A 304 has no Content-Type, so the layer cannot tell a page from an inert file; whatever
    CSP it added would replace the stored 200's in the cache. A route's own CSP still passes."""
    from fastapi import FastAPI, Response
    from runtime.security_headers import SecurityHeaders
    mini = FastAPI()

    @mini.get("/bare")
    async def _bare():
        return Response(status_code=304, headers={"ETag": '"1"'})

    @mini.get("/app.js")
    async def _js():
        return Response(status_code=304, headers={"ETag": '"1"'})

    @mini.get("/x/page.html")
    async def _page():
        return Response(status_code=304, headers={"ETag": '"1"'})

    @mini.get("/own.html")
    async def _own():
        return Response(status_code=304, headers={"ETag": '"1"', "Content-Security-Policy": SANDBOX_CSP})

    mini.add_middleware(SecurityHeaders)
    c = TestClient(mini)
    for path in ("/bare", "/app.js", "/x/page.html"):
        r = c.get(path)
        assert r.status_code == 304 and "content-security-policy" not in r.headers, path
        assert r.headers["x-content-type-options"] == "nosniff"
    assert c.get("/own.html").headers.get_list("content-security-policy") == [SANDBOX_CSP]


def test_the_real_avatar_tree_still_serves_its_pages(client):
    for path in ("shell_lab/lumencore_avatar_v2.html", "shell_lab/avatar_controller.js",
                 "shell_lab/vendor/three.min.js", "shell_lab/vendor/GLTFLoader.js",
                 "lumencore_avatar.html"):
        assert client.get("/head_animator/" + path).status_code == 200, path
    assert client.get("/head_animator/heads.py").status_code == 404
    assert client.get("/head_animator/../app.py").status_code in (403, 404)


# --------------------------------------------------------------- item 1: gallery inbox content

def test_gallery_inbox_content_is_inert(tmp_path, monkeypatch):
    from gallery_store import manifest, store
    data = tmp_path / "data"
    monkeypatch.setattr(manifest, "DATA_ROOT", data)
    monkeypatch.setattr(manifest, "LIBRARY_ROOT", tmp_path / "library")
    monkeypatch.setattr(manifest, "MANIFEST_PATH", data / "gallery_manifest.json")
    monkeypatch.setattr(manifest, "PENDING_PATH", data / "gallery_manifest.pending.json")
    monkeypatch.setattr(store, "DATA_ROOT", data)
    monkeypatch.setattr(store, "V2_INBOX_DIR", data / "inbox")
    monkeypatch.setattr(store, "V2_STAGING_DIR", data / "staging")
    png = io.BytesIO()
    Image.new("RGB", (480, 480), "navy").save(png, "PNG")
    app = importlib.import_module("app").app

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test") as c:
            up = (await c.post("/api/gallery/inbox?name=idle.png", content=png.getvalue())).json()
            return await c.get(f"/api/gallery/inbox/{up['id']}/content")

    r = asyncio.run(go())
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    _assert_inert(r)
    assert r.headers["cache-control"] == "no-store"     # the route's own header is kept


# ------------------------------------------------------- item 7: every response, every page

@pytest.mark.parametrize("path", ["/", "/settings", "/closed", "/gallery", "/gcg-gallery",
                                  "/crew", "/train"])
def test_pages_send_csp_framing_nosniff_and_referrer_policy(client, path):
    r = client.get(path)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "same-origin"
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    csp = _directives(_csp(r))
    assert csp["frame-ancestors"] == ["'self'"]
    assert csp["object-src"] == ["'none'"] and csp["base-uri"] == ["'self'"]
    assert csp["worker-src"] == ["'none'"]
    # only this origin's scripts (plus the inline ones the templates need — reported)
    assert csp["script-src"] == ["'self'", "'unsafe-inline'"]
    assert "'unsafe-eval'" not in _csp(r)


@pytest.mark.parametrize("path", ["/api/health", "/static/app.js", "/api/gcg-gallery/heads"])
def test_non_page_responses_are_inert_if_opened_as_a_document(client, path):
    r = client.get(path)
    assert r.status_code == 200
    _assert_inert(r)
    assert r.headers["referrer-policy"] == "same-origin"


def test_refusals_carry_the_headers(client):
    r = client.get("/api/health", headers={"Host": "evil.example:8131"})
    assert r.status_code == 403
    _assert_inert(r)


def test_a_route_s_own_csp_wins():
    from fastapi import FastAPI, Response
    from runtime.security_headers import SecurityHeaders
    mini = FastAPI()

    @mini.get("/own")
    async def _own():
        return Response(b"x", media_type="image/png",
                        headers={"Content-Security-Policy": "default-src 'none'"})

    mini.add_middleware(SecurityHeaders)
    r = TestClient(mini).get("/own")
    assert r.headers.get_list("content-security-policy") == ["default-src 'none'"]
    assert r.headers["x-content-type-options"] == "nosniff"


def test_the_header_layer_is_outermost_outside_the_framework_s_error_handler():
    # add_middleware() can only place a layer INSIDE Starlette's own ServerErrorMiddleware, which
    # the framework always puts first. The header layer must wrap that too (and so still wraps
    # the request guard, whose refusals carry the headers — test above).
    from starlette.middleware.errors import ServerErrorMiddleware
    from runtime.request_guard import LoopbackGuard
    from runtime.security_headers import SecurityHeaders
    stack = app_mod.app.build_middleware_stack()
    assert isinstance(stack, SecurityHeaders)
    assert isinstance(stack.app, ServerErrorMiddleware)
    assert LoopbackGuard in [m.cls for m in app_mod.app.user_middleware]


# ----- item 7, audit rework 2026-11-15: responses the FRAMEWORK sends carry the headers too
#
# The auditor's repro: a route that raises, through the real app with
# TestClient(raise_server_exceptions=False), came back 500 with only content-length/content-type.
# Starlette's ServerErrorMiddleware sends that 500 straight to the server, around every layer
# added with add_middleware(). The same held for a response returned by an @app.middleware("http")
# function registered after the header layer (app.py's _no_stale_static is one).

@pytest.fixture()
def raising_route():
    """A route that raises an unhandled error, placed FIRST in the real app's routing table."""
    from fastapi.routing import APIRoute

    async def _unhandled():
        raise RuntimeError("unhandled test error")

    route = APIRoute("/__test_unhandled_error", _unhandled, methods=["GET", "POST"])
    app_mod.app.router.routes.insert(0, route)
    try:
        yield "/__test_unhandled_error"
    finally:
        app_mod.app.router.routes.remove(route)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_auditor_repro_an_unhandled_error_500_carries_the_headers(raising_route, method):
    r = TestClient(app_mod.app, raise_server_exceptions=False).request(method, raising_route)
    assert r.status_code == 500
    _assert_inert(r)
    assert r.headers["referrer-policy"] == "same-origin"
    assert r.headers["x-frame-options"] == "SAMEORIGIN"


def test_the_unhandled_error_still_reaches_the_server(raising_route):
    # the header layer adds headers; it never swallows the error the server logs
    with pytest.raises(RuntimeError, match="unhandled test error"):
        TestClient(app_mod.app).get(raising_route)


def test_wrap_outermost_covers_every_response_the_app_can_send():
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from runtime.security_headers import SecurityHeaders, wrap_outermost
    mini = FastAPI()
    wrap_outermost(mini, SecurityHeaders)

    @mini.get("/raises")
    async def _raises():
        raise RuntimeError("unhandled test error")

    @mini.middleware("http")                 # registered AFTER the header layer was installed
    async def _late(request, call_next):
        if request.url.path == "/too-big":
            return JSONResponse({"ok": False}, status_code=413)
        return await call_next(request)

    c = TestClient(mini, raise_server_exceptions=False)
    for path, status in (("/raises", 500), ("/too-big", 413), ("/missing", 404)):
        r = c.get(path)
        assert r.status_code == status, path
        _assert_inert(r)
        assert r.headers["x-frame-options"] == "SAMEORIGIN", path
        assert len(r.headers.get_list("x-content-type-options")) == 1, path
    with pytest.raises(RuntimeError):        # once the app has started, the stack is fixed
        wrap_outermost(mini, SecurityHeaders)


# ----------------- the page CSP stays truthful: what the pages load is what the CSP allows

def _page_sources():
    for folder in ("templates", "static"):
        for p in (PKG / folder).rglob("*"):
            if p.suffix in (".html", ".js") and "vendor" not in p.parts:
                yield p, p.read_text(encoding="utf-8", errors="replace")


def test_no_page_starts_a_worker():   # worker-src 'none' would break it
    hits = [str(p) for p, text in _page_sources()
            if re.search(r"new\s+(Shared)?Worker\s*\(|serviceWorker\s*\.\s*register", text)]
    assert not hits


def test_no_page_loads_script_from_another_origin():   # script-src 'self' 'unsafe-inline'
    hits = [str(p) for p, text in _page_sources()
            if re.search(r"<script[^>]+src=[\"']?(https?:)?//", text, re.I)]
    assert not hits


def test_every_external_stylesheet_host_is_in_the_page_csp():
    from runtime.security_headers import PAGE_CSP
    hosts = set()
    for _p, text in _page_sources():
        hosts |= set(re.findall(r"<link[^>]+href=[\"'](https://[^/\"']+)", text, re.I))
    assert hosts, "expected the Space Hub page's Google Fonts link"
    for host in hosts:
        assert host in PAGE_CSP, host


def test_every_form_posts_to_this_origin_or_the_space_hub():
    from runtime.security_headers import PAGE_CSP
    actions = set()
    for _p, text in _page_sources():
        actions |= set(re.findall(r"<form[^>]+action=[\"']([^\"']*)", text, re.I))
    assert all(a.startswith("/") and not a.startswith("//") for a in actions), actions
    # /space-hub/start answers with a redirect to the bridge: form-action must allow it
    from runtime.space_hub import SPACE_HUB_URL
    assert SPACE_HUB_URL in _directives(PAGE_CSP)["form-action"]
