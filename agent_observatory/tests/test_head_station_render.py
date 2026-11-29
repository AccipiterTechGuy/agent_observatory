"""REAL render checks for /talk — the HologramChat desktop activation page (not source grepping).

The browser HologramChat (talk.html + startTalk) was RETIRED on 2026-10-30 (train
2026-10-30_0001). These tests mount the branch's actual routers in-process and assert
what a browser receives: /talk is always the desktop activation/setup/status page; the
old ways of reaching the browser product — ``/talk?mode=web``, a stored
``holo.talk_mode: web``, ``HOLO_TALK_MODE=web`` — land on that same page (the query adds
a retirement notice), with no redirect; and a desktop-status failure is reported
honestly, never swapped for a browser conversation.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.head_station as head_station
from api.head_station import head_station_router
from api.pages import TALK_BROWSER_RETIRED_NOTICE, pages_router

_ROOT = Path(head_station.APP_HOME)

# Markers only the retired browser conversation page carried (mic, TTS toggle, composer,
# the conversation scripts). None may ever come back on /talk.
_BROWSER_PRODUCT_MARKERS = ('id="talk-mic"', 'id="talk-tts"', 'id="talk-input"',
                            "/static/voice.js", "/static/app.js", "startTalk",
                            "desk-migration-chip", 'id="local-send"')


@pytest.fixture()
def settings_file(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH",
                       str(tmp_path / "operator_settings.yaml"))
    monkeypatch.delenv("HOLO_TALK_MODE", raising=False)
    return tmp_path / "operator_settings.yaml"


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(head_station_router)
    app.include_router(pages_router)
    with TestClient(app) as c:
        yield c


def _assert_desktop_page(r):
    assert r.status_code == 200, r.text[:200]
    body = r.text
    assert "Open HologramChat Station" in body
    assert 'id="hc-restart"' in body and "/api/heads/restart" in body
    for gone in _BROWSER_PRODUCT_MARKERS:
        assert gone not in body, f"retired browser-product marker {gone!r} is back on /talk"
    # no rollback offer survives
    assert "hc-rollback" not in body and "mode=web" not in body and "talk_mode" not in body
    # no redirect chain: the route renders in place (an old URL cannot loop)
    assert r.history == () or all(h.status_code < 300 for h in r.history)
    return body


@pytest.mark.skipif(sys.platform == "win32",
                    reason="the page offers the POSIX bin/heads launcher, which Windows cannot run")
def test_default_talk_renders_the_desktop_page(client, settings_file):
    body = _assert_desktop_page(client.get("/talk"))
    assert 'id="hc-retired-notice"' not in body, "no retirement notice on the plain URL"
    # setup is this checkout's launcher (no installed copy)
    assert "bin/heads install" in body and "install.sh" not in body
    # the baker persona editor moved here from the retired page (holy.js wires it)
    assert 'id="holy-center"' in body and "/static/holy.js" in body


@pytest.mark.parametrize("query", ["?mode=web", "?mode=WEB", "?mode=browser", "?mode=web&x=1"])
def test_old_browser_mode_url_lands_on_the_desktop_page_with_a_notice(client, settings_file, query):
    body = _assert_desktop_page(client.get("/talk" + query))
    assert 'id="hc-retired-notice"' in body
    assert "retired on 2026-10-30" in body and "desktop app" in body


def test_explicit_desktop_mode_is_just_the_page(client, settings_file):
    body = _assert_desktop_page(client.get("/talk?mode=desktop"))
    assert 'id="hc-retired-notice"' not in body


def test_a_stored_web_mode_cannot_resurrect_the_browser_product(client, settings_file):
    # an operator file written before the retirement still says talk_mode: web
    settings_file.write_text(yaml.safe_dump({"holo": {"talk_mode": "web"}}), encoding="utf-8")
    _assert_desktop_page(client.get("/talk"))


def test_the_env_override_is_ignored(client, settings_file, monkeypatch):
    monkeypatch.setenv("HOLO_TALK_MODE", "web")
    body = _assert_desktop_page(client.get("/talk"))
    assert 'id="hc-retired-notice"' not in body


def test_desktop_status_failure_is_honest_not_a_browser_chat(client, settings_file, monkeypatch):
    def boom(nonce=""):
        raise RuntimeError("config dir unreadable")
    monkeypatch.setattr(head_station, "status", boom)
    r = client.get("/talk?mode=web")
    assert r.status_code == 500
    assert "desktop status unavailable: config dir unreadable" in r.text
    assert "--station" in r.text, "the page must say how to start the desktop app by hand"
    assert TALK_BROWSER_RETIRED_NOTICE.split(";")[0] in r.text
    for gone in _BROWSER_PRODUCT_MARKERS:
        assert gone not in r.text


def test_the_browser_product_files_are_gone():
    assert not (_ROOT / "templates" / "talk.html").exists()
    app_js = (_ROOT / "static" / "app.js").read_text(encoding="utf-8")
    assert "function startTalk" not in app_js and "startTalk:" not in app_js
    assert "function togglePopover" not in app_js and "holo-tts-spoke" not in app_js


def test_head_station_status_endpoint_shape(client, settings_file, monkeypatch):
    # The Linux (GTK + XDG) status contract. Pin that branch so a macOS host exercises it
    # too; the native-Mac shape has its own test (heads/tests/test_native_mac_bridge.py).
    from api import head_station as hs
    monkeypatch.setattr(hs, "native_status", lambda: None)
    r = client.get("/api/head_station/status")
    assert r.status_code == 200, r.text[:200]
    d = r.json()
    for key in ("ok", "installed", "launcher", "running", "pid", "desktop_entry",
                "autostart_on", "runtime_modules", "runtime_modules_missing",
                "config", "launch_command", "retired_browser_mode"):
        assert key in d, f"status payload missing {key}"
    assert d["ok"] is True
    assert "rollback" not in d, "no rollback is offered any more"
    assert d["retired_browser_mode"]["retired_at"] == "2026-10-30"


def test_other_pages_are_untouched_by_the_cutover(client, settings_file):
    # routes owned by api/pages.py (the Lab/Research boards live in other
    # routers and are not mounted by this minimal app)
    for path in ("/settings", "/gallery", "/gcg-gallery", "/closed", "/",
                 "/live_pty", "/live_text"):
        r = client.get(path)
        assert r.status_code == 200, f"{path} -> {r.status_code}"
