"""ptyd's Host + Origin guard (ptyd/request_guard.py) — audit 2026-11-14, item 2.

Before the guard, a request with ``Host: evil.example:8132`` + ``Origin: http://evil.example:8132``
reached the spawn handler (400 "argv (list) required" — one valid argv away from running a
command), and a WebSocket upgrade with ``Origin: http://evil.example`` was accepted. Both must now
be refused before any route runs, while Origin-less callers (the observatory's httpx and
websockets clients, the CLIs, curl) keep working.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from ptyd import daemon  # noqa: E402


def _guard():
    # imported here, not at module level, so that on the code BEFORE the guard the request tests
    # below still run — and fail for the reason this file exists (the request reached a handler)
    from ptyd import request_guard
    return request_guard


@pytest.fixture()
def client():
    return TestClient(daemon.app)   # no "with": the lifespan (pruner) never starts


def test_card_repro_rebinding_spawn_is_refused_before_the_handler(client):
    r = client.post("/sessions", json={},
                    headers={"Host": "evil.example:8132", "Origin": "http://evil.example:8132"})
    assert r.status_code == 403, r.text
    assert "argv" not in r.text


@pytest.mark.parametrize("host", ["evil.example:8132", "evil.example", "127.0.0.1.evil.example",
                                  "0.0.0.0:8132"])
def test_foreign_host_is_refused(client, host):
    assert client.get("/health", headers={"Host": host}).status_code == 403
    assert client.post("/sessions", json={}, headers={"Host": host}).status_code == 403


@pytest.mark.parametrize("origin", ["http://evil.example", "https://evil.example:8132", "null",
                                    "http://127.0.0.1:8131", "http://localhost:8177",
                                    "http://127.0.0.1:8787"])
def test_cross_origin_spawn_is_refused(client, origin):
    # an empty body: on unguarded code it reaches the handler (400 "argv (list) required") and
    # spawns nothing; guarded, it never gets that far
    r = client.post("/sessions", json={}, headers={"Origin": origin, "Content-Type": "text/plain"})
    assert r.status_code == 403 and "argv" not in r.text


def test_cross_origin_read_is_refused_too(client):
    # ptyd checks the Origin on EVERY method: no page has any business reading the session list.
    assert client.get("/sessions", headers={"Origin": "http://evil.example"}).status_code == 403


@pytest.mark.parametrize("origin", ["http://evil.example", "http://127.0.0.1:8131", "null"])
def test_cross_origin_websocket_is_refused(client, origin):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/attach/nope", headers={"Origin": origin}) as ws:
            ws.receive_json()
    assert exc.value.code == 1008


@pytest.mark.parametrize("host", ["127.0.0.1:8132", "localhost:8132", "[::1]:8132"])
def test_loopback_without_origin_reaches_the_routes(client, host):
    assert client.get("/health", headers={"Host": host}).status_code == 200
    r = client.post("/sessions", json={}, headers={"Host": host})
    assert r.status_code == 400 and "argv" in r.text      # the handler's own validation


def test_originless_websocket_still_attaches(client):
    with client.websocket_connect("/attach/nope") as ws:
        assert ws.receive_json() == {"type": "error", "error": "no such session"}


def test_own_port_origin_passes_and_the_env_ports_are_read(monkeypatch):
    request_guard = _guard()
    scope = {"type": "websocket", "server": ("127.0.0.1", 8132),
             "headers": [(b"host", b"127.0.0.1:8132"), (b"origin", b"http://127.0.0.1:8132")]}
    assert request_guard.check(scope, ports=frozenset()) is None
    scope["headers"][1] = (b"origin", b"http://127.0.0.1:8131")
    assert "cross-origin" in request_guard.check(scope, ports=frozenset())
    monkeypatch.setenv("PTYD_EXTRA_ALLOWED_ORIGIN_PORTS", "8131")
    assert request_guard.check(scope) is None
    monkeypatch.setenv("PTYD_PORT", "8232")
    monkeypatch.delenv("PTYD_EXTRA_ALLOWED_ORIGIN_PORTS")
    assert request_guard.allowed_origin_ports() == frozenset({8232})


def test_extra_hosts_escape_hatch(monkeypatch):
    request_guard = _guard()
    scope = {"type": "http", "method": "GET", "server": ("127.0.0.1", 8132),
             "headers": [(b"host", b"devbox.lan:8132")]}
    assert "foreign Host" in request_guard.check(scope)
    monkeypatch.setenv("PTYD_EXTRA_ALLOWED_HOSTS", "devbox.lan")
    assert request_guard.check(scope) is None


def test_the_standalone_webapp_relay_is_guarded_too():
    from webapp import server as web
    c = TestClient(web.app)
    assert c.post("/api/sessions", json={}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert c.get("/", headers={"Host": "evil.example:8121"}).status_code == 403
    with pytest.raises(WebSocketDisconnect) as exc:
        with c.websocket_connect("/ws/nope", headers={"Origin": "http://evil.example"}) as ws:
            ws.receive_json()
    assert exc.value.code == 1008


# --- audit 2026-11-14, item 7: security headers on every response ------------------------------

def test_ptyd_responses_carry_nosniff_no_referrer_no_framing_and_an_inert_csp(client):
    for r in (client.get("/health"), client.get("/health", headers={"Host": "evil.example"})):
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["x-frame-options"] == "DENY"
        csp = r.headers["content-security-policy"]
        assert "default-src 'none'" in csp and "sandbox" in csp


def test_the_webapp_page_gets_a_strict_page_csp():
    from webapp import server as web
    c = TestClient(web.app)
    page = c.get("/")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    csp = page.headers["content-security-policy"]
    assert "script-src 'self';" in csp            # no inline script on this page, so none allowed
    assert "frame-ancestors 'none'" in csp and "object-src 'none'" in csp
    assert "sandbox" not in csp
    assert page.headers["x-content-type-options"] == "nosniff"
    js = c.get("/app.js")
    assert js.status_code == 200 and "sandbox" in js.headers["content-security-policy"]


def test_the_webapp_page_has_no_inline_script_for_its_csp_to_break():
    import re
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text()
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S | re.I)
    assert scripts and all("src=" in attrs and not body.strip() for attrs, body in scripts)
    assert not re.search(r"\son[a-z]+\s*=", html, re.I)   # no inline event handlers either


# --- 2026-11-22: a 304 must not sandbox the cached page ------------------------------------------
# A 304 has no Content-Type, so the header layer gave it INERT_CSP, and a browser cache merges a
# 304's headers into the stored 200 (RFC 9111 4.3.4): after one revalidation the cached webapp
# page was sandboxed and its scripts blocked (the Observatory's floating head hit the same bug).

@pytest.mark.parametrize("path,is_page", [("/", True), ("/index.html", True), ("/app.js", False),
                                          ("/vendor/xterm.js", False)])
def test_a_webapp_revalidation_keeps_the_csp_of_the_200(path, is_page):
    """The 304 carries exactly the 200's CSP. A cache that merges it keeps the right one, and a
    cached page an older build sandboxed gets its page CSP back on the next revalidation."""
    from webapp import server as web
    c = TestClient(web.app)
    first = c.get(path)
    assert first.status_code == 200 and first.headers.get("etag")
    want = first.headers.get_list("content-security-policy")
    assert len(want) == 1 and ("sandbox" in want[0]) == (not is_page)
    for validator in ({"If-None-Match": first.headers["etag"]},
                      {"If-Modified-Since": first.headers["last-modified"]}):
        again = c.get(path, headers=validator)
        assert again.status_code == 304, validator
        assert again.headers.get_list("content-security-policy") == want, validator
        assert again.headers["x-content-type-options"] == "nosniff"


def test_the_header_layer_adds_no_csp_to_a_304():
    from fastapi import FastAPI, Response
    rg = _guard()
    mini = FastAPI()

    @mini.get("/bare.html")
    async def _bare():
        return Response(status_code=304, headers={"ETag": '"1"'})

    @mini.get("/own")
    async def _own():
        return Response(status_code=304, headers={"ETag": '"1"', "Content-Security-Policy": "sandbox"})

    rg.wrap_outermost(mini, rg.ResponseHeaders, page_csp=rg.WEBAPP_PAGE_CSP)
    c = TestClient(mini)
    r = c.get("/bare.html")
    assert r.status_code == 304 and "content-security-policy" not in r.headers
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "DENY"
    assert c.get("/own").headers.get_list("content-security-policy") == ["sandbox"]


# --- item 7, audit rework 2026-11-15: responses the FRAMEWORK sends carry the headers too --------
# add_middleware() places a layer INSIDE Starlette's own ServerErrorMiddleware, so the 500 it sends
# for an unhandled exception skipped ResponseHeaders. The auditor's production repro is the first
# test: int("bad") raises in POST /sessions before manager.spawn, and the 500 came back with only
# content-length/content-type.

def _assert_base_headers(r):
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-frame-options"] == "DENY"
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "sandbox" in csp


def test_auditor_repro_bad_cols_500_carries_the_headers(monkeypatch):
    spawned = []
    monkeypatch.setattr(daemon.manager, "spawn", lambda *a, **k: spawned.append(a))
    c = TestClient(daemon.app, raise_server_exceptions=False)
    r = c.post("/sessions", json={"argv": ["/usr/bin/true"], "cols": "bad"})
    assert r.status_code == 500 and spawned == []        # it fails before anything is spawned
    _assert_base_headers(r)


def test_an_unhandled_error_in_spawn_500_carries_the_headers(monkeypatch):
    def _raises(*_a, **_k):
        raise RuntimeError("unhandled test error")

    monkeypatch.setattr(daemon.manager, "spawn", _raises)
    c = TestClient(daemon.app, raise_server_exceptions=False)
    r = c.post("/sessions", json={"argv": ["/usr/bin/true"]})
    assert r.status_code == 500
    _assert_base_headers(r)
    # the header layer adds headers; it never swallows the error the server logs
    with pytest.raises(RuntimeError, match="unhandled test error"):
        TestClient(daemon.app).post("/sessions", json={"argv": ["/usr/bin/true"]})


def test_the_webapp_relay_s_unhandled_error_500_carries_the_headers(monkeypatch):
    from webapp import server as web

    class _BrokenClient:
        async def request(self, *_a, **_k):
            raise RuntimeError("unhandled test error")

    monkeypatch.setattr(web, "_client", _BrokenClient())
    r = TestClient(web.app, raise_server_exceptions=False).get("/api/health")
    assert r.status_code == 500
    _assert_base_headers(r)


def test_the_header_layer_is_outermost_outside_the_framework_s_error_handler():
    from starlette.middleware.errors import ServerErrorMiddleware
    from webapp import server as web
    rg = _guard()
    for app in (daemon.app, web.app):
        stack = app.build_middleware_stack()
        assert isinstance(stack, rg.ResponseHeaders)
        assert isinstance(stack.app, ServerErrorMiddleware)
        assert rg.LoopbackGuard in [m.cls for m in app.user_middleware]
    assert web.app.build_middleware_stack().page_csp == rg.WEBAPP_PAGE_CSP
    assert daemon.app.build_middleware_stack().page_csp == rg.INERT_CSP
