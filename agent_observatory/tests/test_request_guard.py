"""Loopback request guard (runtime/request_guard.py) + the easy-fix regressions from
observatory_bug_report: DNS rebinding / CSRF, the /recordings 404 XSS, and lab session ids."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app as app_mod
from llm_lab import runs


@pytest.fixture()
def client():
    return TestClient(app_mod.app)  # no "with": the lifespan never starts


def test_foreign_host_is_refused(client):
    assert client.get("/api/health", headers={"Host": "evil.example:8131"}).status_code == 403


@pytest.mark.parametrize("host", ["127.0.0.1:8131", "localhost:8131", "[::1]:8131"])
def test_loopback_hosts_pass(client, host):
    assert client.get("/api/health", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("origin", ["https://evil.example", "null"])
def test_cross_origin_post_is_refused(client, origin):
    r = client.post("/api/settings", content="{}",
                    headers={"Origin": origin, "Content-Type": "text/plain"})
    assert r.status_code == 403


def test_same_origin_and_originless_posts_reach_the_route(client):
    for headers in ({"Origin": "http://127.0.0.1:8131"}, {}):
        r = client.post("/api/lab/runs/append", json={"session_id": "x"}, headers=headers)
        assert r.status_code == 400   # the route's own validation, not the guard


def test_cross_origin_get_is_allowed(client):
    assert client.get("/api/health", headers={"Origin": "https://evil.example"}).status_code == 200


def test_cross_origin_websocket_is_closed(client):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws", headers={"Origin": "https://evil.example"}):
            pass
    assert exc.value.code == 1008


def test_recordings_404_escapes_the_id(client):
    r = client.get("/recordings/%3Cimg%20src=x%20onerror=alert(1)%3E")
    assert r.status_code == 404
    assert "<img" not in r.text and "&lt;img" in r.text


@pytest.mark.parametrize("sid", ["../x", "..", "/etc/x", "a/b", "", ".hidden"])
def test_bad_session_ids_are_refused(tmp_path, sid):
    with pytest.raises(ValueError):
        runs.append_event(tmp_path, sid, {"role": "user", "content": "x"})
    assert not any(tmp_path.parent.glob("x*.jsonl"))


def test_minted_session_id_is_valid(tmp_path):
    sid = runs.new_session_id()
    runs.append_event(tmp_path, sid, {"role": "user", "content": "hi"})
    assert runs.read_session(tmp_path, sid)[0]["content"] == "hi"


def test_lab_append_route_refuses_traversal(client):
    r = client.post("/api/lab/runs/append",
                    json={"session_id": "../../zz", "event": {"role": "user", "content": "x"}})
    assert r.status_code == 400


# --- audit 2026-11-14, item 4: an allowed Origin is scheme + loopback host + an allowed PORT ----
# The old guard compared only the Origin's hostname, so script on ANY loopback port (vtt :8177,
# Space Hub :8787, a dev server) passed for unsafe methods and WebSockets.

@pytest.mark.parametrize("origin", [
    "http://127.0.0.1:8177",          # vtt's page
    "http://127.0.0.1:8787",          # Space Hub HUD
    "http://localhost:5173",          # a dev server
    "http://[::1]:8132",              # ptyd's port
    "http://user@127.0.0.1:8131",     # userinfo is never in a real Origin
    "http://127.0.0.1:8131/x",        # nor is a path
    "ftp://127.0.0.1:8131",           # nor another scheme
    "http://127.0.0.1:notaport",
])
def test_other_loopback_port_origin_post_is_refused(client, origin):
    r = client.post("/api/lab/runs/append", json={"session_id": "x"}, headers={"Origin": origin})
    assert r.status_code == 403, (origin, r.status_code, r.text)


@pytest.mark.parametrize("origin", ["http://127.0.0.1:8131", "http://localhost:8131",
                                    "http://[::1]:8131", "https://127.0.0.1:8131"])
def test_own_port_origins_reach_the_route(client, origin):
    r = client.post("/api/lab/runs/append", json={"session_id": "x"}, headers={"Origin": origin})
    assert r.status_code == 400   # the route's own validation, not the guard


def test_other_loopback_port_websocket_is_closed(client):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws", headers={"Origin": "http://127.0.0.1:8177"}):
            pass
    assert exc.value.code == 1008


def test_other_loopback_port_get_is_still_allowed(client):
    # GETs are not Origin-checked: links and plain reads from any page keep working.
    assert client.get("/api/health", headers={"Origin": "http://127.0.0.1:8787"}).status_code == 200


def test_extra_allowed_origin_ports_escape_hatch(monkeypatch):
    from fastapi import FastAPI
    from runtime import request_guard
    from runtime.request_guard import LoopbackGuard

    def build():
        mini = FastAPI()

        @mini.post("/p")
        async def _p():
            return {"ok": True}

        mini.add_middleware(LoopbackGuard)
        return TestClient(mini)

    hdr = {"Origin": "http://127.0.0.1:8787"}
    monkeypatch.delenv("OBSERVATORY_EXTRA_ALLOWED_ORIGIN_PORTS", raising=False)
    assert build().post("/p", headers=hdr).status_code == 403
    monkeypatch.setenv("OBSERVATORY_EXTRA_ALLOWED_ORIGIN_PORTS", " 8787 , junk,70000")
    assert request_guard._allowed_origin_ports() >= {8131, 8787}
    assert 70000 not in request_guard._allowed_origin_ports()
    assert build().post("/p", headers=hdr).status_code == 200
    # the hatch widens ports only — a foreign host on that port is still refused
    assert build().post("/p", headers={"Origin": "http://evil.example:8787"}).status_code == 403


def test_the_port_the_request_arrived_on_counts_as_own(monkeypatch):
    from runtime import request_guard
    scope = {"type": "http", "method": "POST", "server": ("127.0.0.1", 9431),
             "headers": [(b"host", b"127.0.0.1:9431"), (b"origin", b"http://127.0.0.1:9431")]}
    assert request_guard.check(scope) is None
    scope["headers"][1] = (b"origin", b"http://127.0.0.1:9432")
    assert "cross-origin" in request_guard.check(scope)
