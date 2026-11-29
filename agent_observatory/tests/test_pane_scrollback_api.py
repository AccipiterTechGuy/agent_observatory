"""Tests for api/pane_scrollback.py — the reconstructed-scrollback read endpoint.

ptyd_client is mocked (the live loopback round-trip is covered by the card's
separate live evidence); these pin the endpoint's contract: 404 on a gone pane,
byte-signature mode reporting, the ring_newlines metric the card asks for, and
the html page the tile's Scroll button opens.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

from api import pane_scrollback as ps  # noqa: E402
# Sibling module, NOT `from tests.…`: this directory has no __init__.py, so `tests` is not
# an importable package and that spelling made the whole module a collection ERROR — it
# never ran once. pytest's default prepend import mode puts this directory on sys.path.
from test_scrollback_recon import _grok_like_stream  # noqa: E402


def _grok_ring():
    raw, _ = _grok_like_stream()
    return raw


class _FakeClient:
    def __init__(self, raw=b""):
        self._raw = raw

    def get_session(self, sid):
        return {"id": sid, "cols": 40, "rows": 10} if sid == "p1" else None

    def snapshot_bytes(self, sid, timeout=15.0):
        return self._raw


def _client(monkeypatch, raw):
    monkeypatch.setattr(ps, "ptyd_client", _FakeClient(raw))
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(ps.pane_scrollback_router)
    return TestClient(app)


def test_404_on_gone_pane(monkeypatch):
    c = _client(monkeypatch, _grok_ring())
    r = c.get("/api/pane/nope/scrollback")
    assert r.status_code == 404
    assert r.json()["ok"] is False


def test_json_contract_and_newline_metric(monkeypatch):
    c = _client(monkeypatch, _grok_ring())
    r = c.get("/api/pane/p1/scrollback")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["mode"] == "frames"
    assert body["ring_newlines"] == 0               # the card's BEFORE number
    assert body["recon_newlines"] > 10              # the AFTER number
    for n in range(1, 20):
        assert "CONTENT_%03d" % n in body["text"]


def test_html_page(monkeypatch):
    c = _client(monkeypatch, _grok_ring())
    r = c.get("/api/pane/p1/scrollback?fmt=html")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "CONTENT_005" in r.text
    assert "&lt;" not in r.text or "<pre>" in r.text


def test_tail_param(monkeypatch):
    c = _client(monkeypatch, _grok_ring())
    full = c.get("/api/pane/p1/scrollback").json()
    tailed = c.get("/api/pane/p1/scrollback?tail=3").json()
    assert tailed["rows"] == 3
    assert tailed["text"].split("\n") == full["text"].split("\n")[-3:]
