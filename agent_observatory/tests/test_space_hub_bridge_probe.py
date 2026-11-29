"""HUB-05: /space-hub only treats 127.0.0.1:8787 as the Space Hub bridge when it IS this install's
bridge — /health answers {"ok": true} and / serves the HUD page byte-for-byte (the same identity
test as the add-on's `hubctl serve status`). Any 2xx/3xx used to count, so a foreign server on the
port got the operator redirected to it."""
from __future__ import annotations

import asyncio
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import api.space_hub as connector

HUD = b"<!doctype html><title>Spaceship HUD</title>hud-bytes"


def _serve(routes):
    """Start a throwaway loopback server answering ``routes`` {path: (status, body)}; return its URL."""
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            status, body = routes.get(self.path, (404, b"nope"))
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


@pytest.fixture()
def marker(tmp_path, monkeypatch):
    m = tmp_path / "Spaceship HUD.dc.html"
    m.write_bytes(HUD)
    monkeypatch.setattr(connector, "SPACE_HUB_MARKER", m)
    return m


def _probe(monkeypatch, url):
    monkeypatch.setattr(connector, "SPACE_HUB_URL", url)
    return asyncio.run(connector._bridge_reachable())


def test_the_real_bridge_shape_is_recognised(marker, monkeypatch):
    srv, url = _serve({"/health": (200, json.dumps({"ok": True}).encode()), "/": (200, HUD)})
    try:
        assert _probe(monkeypatch, url) is True
    finally:
        srv.shutdown()


@pytest.mark.parametrize("routes", [
    {"/": (200, b"some other app"), "/health": (200, b"<html>ok</html>")},        # foreign app
    {"/": (200, b"some other app"), "/health": (200, b'{"ok": true}')},           # right health, wrong page
    {"/": (302, b""), "/health": (404, b"")},                                       # a redirecting service
    {"/": (200, HUD), "/health": (200, b'{"ok": true, "extra": 1}')},              # not exactly {"ok": true}
])
def test_a_foreign_server_on_the_port_is_not_the_hub(marker, monkeypatch, routes):
    srv, url = _serve(routes)
    try:
        assert _probe(monkeypatch, url) is False
    finally:
        srv.shutdown()


def test_a_closed_port_is_not_the_hub(marker, monkeypatch):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    assert _probe(monkeypatch, f"http://127.0.0.1:{port}") is False
