"""The voice sidecar's Host + Origin guard (voice/sidecar_guard.py) — audit 2026-11-14, item 4.

Before: the sidecar answered any ``Host`` (DNS rebinding), and its CORS allow-list only hid
responses — a cross-site multipart / ``text/plain`` POST still ran. The sidecar app itself needs
python-multipart at import (a sidecar-venv-only dep), so the guard is a stdlib module driven here
in front of a stand-in app with the sidecar's own CORS setup, plus a check of the real wiring.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

_VOICE = Path(__file__).resolve().parent.parent / "voice"
if str(_VOICE) not in sys.path:
    sys.path.insert(0, str(_VOICE))

_ORIGINS = ["http://127.0.0.1:8131", "http://localhost:8131"]


@pytest.fixture()
def sidecar_guard():
    # imported here (not at module level) so the wiring check at the bottom still runs — and
    # fails for the right reason — on the sidecar before the guard existed
    import sidecar_guard as module
    return module


@pytest.fixture()
def client(sidecar_guard):
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.post("/speak")
    async def speak():
        return {"ok": True, "ran": True}

    app.add_middleware(CORSMiddleware, allow_origins=_ORIGINS,
                       allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["*"])
    app.add_middleware(sidecar_guard.SidecarGuard, allowed_origins=_ORIGINS)
    return TestClient(app)


@pytest.mark.parametrize("host", ["evil.example:8178", "evil.example", "0.0.0.0:8178"])
def test_foreign_host_is_refused(client, host):
    assert client.get("/health", headers={"Host": host}).status_code == 403
    assert client.post("/speak", headers={"Host": host}).status_code == 403


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "http://127.0.0.1:8177",
                                    "http://localhost:8787"])
def test_cross_site_simple_post_is_refused(client, origin):
    r = client.post("/speak", content="text=hi",
                    headers={"Origin": origin, "Content-Type": "text/plain"})
    assert r.status_code == 403


@pytest.mark.parametrize("origin", _ORIGINS)
def test_observatory_page_origin_still_works_with_cors(client, origin):
    r = client.post("/speak", headers={"Origin": origin})
    assert r.status_code == 200 and r.json()["ran"] is True
    assert r.headers["access-control-allow-origin"] == origin
    pre = client.options("/speak", headers={"Origin": origin,
                                            "Access-Control-Request-Method": "POST"})
    assert pre.status_code == 200


@pytest.mark.parametrize("host", ["127.0.0.1:8178", "localhost:8178", "[::1]:8178"])
def test_originless_clients_still_work(client, host):
    # the desktop HologramChat (urllib / URLSession) and server-side callers send no Origin
    assert client.get("/health", headers={"Host": host}).status_code == 200
    assert client.post("/speak", headers={"Host": host}).status_code == 200


def test_cross_origin_get_is_not_refused(client):
    # reads stay governed by CORS alone (the browser hides the body from a foreign page)
    r = client.get("/health", headers={"Origin": "https://evil.example"})
    assert r.status_code == 200 and "access-control-allow-origin" not in r.headers


def test_extra_hosts_escape_hatch(monkeypatch, sidecar_guard):
    scope = {"type": "http", "method": "GET", "headers": [(b"host", b"devbox.lan:8178")]}
    assert "foreign Host" in sidecar_guard.check(scope, _ORIGINS)
    monkeypatch.setenv("STT_EXTRA_ALLOWED_HOSTS", "devbox.lan")
    assert sidecar_guard.check(scope, _ORIGINS) is None


def test_the_real_sidecar_adds_the_guard_outermost_with_its_cors_list():
    src = (_VOICE / "stt_sidecar.py").read_text(encoding="utf-8")
    calls = [n for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "add_middleware"]
    names = [c.args[0].id for c in calls]
    # add_middleware wraps: the LAST one added runs FIRST, so the guard must follow CORS
    assert names.index("SidecarGuard") > names.index("CORSMiddleware")
    guard = calls[names.index("SidecarGuard")]
    assert [(k.arg, k.value.id) for k in guard.keywords] == [("allowed_origins", "_ALLOWED_ORIGINS")]


def test_the_real_sidecar_wraps_the_response_headers_around_the_whole_app():
    # add_middleware() can only place a layer INSIDE Starlette's ServerErrorMiddleware (its 500
    # skipped the headers) and inside the @app.middleware("http") size cap registered after it
    # (its 413 did too). wrap_outermost() puts the header layer around all of it.
    tree = ast.parse((_VOICE / "stt_sidecar.py").read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    added = [c.args[0].id for c in calls if getattr(c.func, "attr", "") == "add_middleware"]
    wrapped = [[a.id for a in c.args] for c in calls
               if getattr(c.func, "id", getattr(c.func, "attr", "")) == "wrap_outermost"]
    assert "ResponseHeaders" not in added
    assert wrapped == [["app", "ResponseHeaders"]]


def test_response_headers_on_framework_and_late_middleware_answers(sidecar_guard):
    """The real sidecar's wiring on a stand-in app: CORS, the guard, the header layer wrapped
    around everything, the size cap as a later @app.middleware("http"), a route that raises."""
    from fastapi.responses import JSONResponse
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.post("/speak")
    async def speak():
        raise RuntimeError("unhandled test error")

    app.add_middleware(CORSMiddleware, allow_origins=_ORIGINS,
                       allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["*"])
    app.add_middleware(sidecar_guard.SidecarGuard, allowed_origins=_ORIGINS)
    sidecar_guard.wrap_outermost(app, sidecar_guard.ResponseHeaders)

    @app.middleware("http")
    async def _cap_body(request, call_next):
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > 10:
            return JSONResponse({"ok": False, "error": "audio too large"}, status_code=413)
        return await call_next(request)

    c = TestClient(app, raise_server_exceptions=False)
    answers = (c.post("/speak", content=b"{}"), c.post("/speak", content=b"x" * 64),
               c.get("/health", headers={"Host": "evil.example"}), c.get("/health"))
    assert [r.status_code for r in answers] == [500, 413, 403, 200]
    for r in answers:
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["x-frame-options"] == "DENY"
        assert "sandbox" in r.headers["content-security-policy"]
        assert len(r.headers.get_list("content-security-policy")) == 1


def test_response_headers_on_every_answer(sidecar_guard):
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"ok": True}

    app.add_middleware(sidecar_guard.SidecarGuard, allowed_origins=_ORIGINS)
    app.add_middleware(sidecar_guard.ResponseHeaders)
    c = TestClient(app)
    for r in (c.get("/health"), c.get("/health", headers={"Host": "evil.example"})):
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["x-frame-options"] == "DENY"
        assert "sandbox" in r.headers["content-security-policy"]
