"""train_history.py + /api/train/history* — T3a CREW TRAIN HISTORY (read-only).

Fixture run dirs are built with ``conveyor_engine.runs`` (prepare_run/append_log) so the
log.md/run.json shapes stay honest — the same artifacts a real departure leaves behind.
Everything lives under a tmp ``OBSERVATORY_TRAIN_RUNS_DIR``; nothing here touches the real
``train_runs/``. The API half drives the ASGI app in-process (httpx ASGITransport mirrors
test_gallery_api.py — starlette's TestClient is incompatible with the pinned httpx).
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from conveyor_engine import runs
import train_history
from service_python import service_python

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
_APP_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture
def run_root(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    return tmp_path


def _make_run(run_id, *, card_slug="widget-fix", status="departing", workspace="/tmp/wt",
              entries=()):
    runs.prepare_run(run_id, card_slug=card_slug, workspace=workspace, status=status)
    for name, role, text in entries:
        runs.append_log(run_id, name, role, text)
    return run_id


# ------------------------------------------------------------------- run_meta / terminal_state
def test_run_meta_shipped_from_run_json(run_root):
    _make_run("2026-07-01_0001", status="shipped", entries=[
        ("Coder", "coder", "did the thing"),
        ("Auditor", "auditor", "DECISION: PASS — looks good"),
        ("Supervisor", "supervisor", "DECISION: PASS — branch-ready"),
        ("conveyor", "system", "SU PASS — shipped (branch-ready)"),
    ])
    meta = train_history.run_meta("2026-07-01_0001")
    assert meta["terminal_state"] == "shipped"
    assert meta["card_slug"] == "widget-fix"
    assert meta["verdict_tail"]["kind"] == "PASS"
    assert meta["verdict_tail"]["role"] == "supervisor"  # the LAST gate verdict, not AU's


def test_run_meta_blocked_from_run_json(run_root):
    _make_run("2026-07-01_0002", status="blocked", entries=[
        ("Coder", "coder", "BLOCKER: need a human to run sudo apt install"),
        ("conveyor", "system", "aborted by operator"),
    ])
    meta = train_history.run_meta("2026-07-01_0002")
    assert meta["terminal_state"] == "blocked"


def test_run_meta_infers_shipped_when_status_missing(run_root):
    _make_run("2026-07-01_0003", status="", entries=[
        ("conveyor", "system", "SU PASS — shipped (merged abc1234)"),
    ])
    meta = train_history.run_meta("2026-07-01_0003")
    assert meta["terminal_state"] == "shipped"


def test_run_meta_infers_blocked_when_status_missing(run_root):
    _make_run("2026-07-01_0004", status="", entries=[
        ("conveyor", "system", "turn timeout for auditor — run blocked"),
    ])
    meta = train_history.run_meta("2026-07-01_0004")
    assert meta["terminal_state"] == "blocked"


def test_run_meta_unknown_when_nothing_conclusive(run_root):
    _make_run("2026-07-01_0005", status="", entries=[
        ("conveyor", "system", "all aboard — every role joined"),
    ])
    meta = train_history.run_meta("2026-07-01_0005")
    assert meta["terminal_state"] == "unknown"


def test_run_meta_missing_run_returns_none(run_root):
    assert train_history.run_meta("2026-07-01_9999") is None


def test_run_meta_pane_session_ids_absent_degrades_to_empty_list(run_root):
    _make_run("2026-07-01_0006", status="shipped")
    meta = train_history.run_meta("2026-07-01_0006")
    assert meta["pane_session_ids"] == []


# ------------------------------------------------------------------- list_runs
def test_list_runs_newest_first(run_root):
    _make_run("2026-07-01_0001", status="shipped")
    _make_run("2026-07-02_0001", status="shipped")
    _make_run("2026-07-01_0002", status="blocked")
    ids = [r["run_id"] for r in train_history.list_runs()]
    assert ids == ["2026-07-02_0001", "2026-07-01_0002", "2026-07-01_0001"]


def test_list_runs_empty_root(run_root):
    assert train_history.list_runs() == []


# ------------------------------------------------------------------- get_run (detail)
def test_get_run_detail_shape(run_root):
    _make_run("2026-07-01_0007", status="shipped", entries=[
        ("conveyor", "system", "SU PASS — shipped (branch-ready)"),
    ])
    detail = train_history.get_run("2026-07-01_0007")
    assert detail["run_id"] == "2026-07-01_0007"
    assert "SU PASS" in detail["log_text"]
    assert detail["run_json"]["status"] == "shipped"
    assert detail["meta"]["terminal_state"] == "shipped"


def test_get_run_missing_returns_none(run_root):
    assert train_history.get_run("2026-07-01_9999") is None


# ------------------------------------------------------------------- run_id safety
@pytest.mark.parametrize("bad_id", [
    "../../etc/passwd", "..", "", "not-a-run-id", "2026-07-01_0001/../../x",
    "2026-07-01", "2026-07-01_0001; rm -rf /",
])
def test_invalid_run_id_rejected(run_root, bad_id):
    with pytest.raises(train_history.InvalidRunId):
        train_history.run_meta(bad_id)
    with pytest.raises(train_history.InvalidRunId):
        train_history.get_run(bad_id)


# ==================================================================== HTTP API
def _app():
    return importlib.import_module("app").app


def _req(method, path, **kw):
    import httpx

    async def _go():
        transport = httpx.ASGITransport(app=_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.request(method, path, **kw)

    return asyncio.run(_go())


def test_api_history_list(run_root):
    _make_run("2026-07-01_0001", status="shipped", card_slug="widget-fix", entries=[
        ("conveyor", "system", "SU PASS — shipped (branch-ready)"),
    ])
    r = _req("GET", "/api/train/history")
    assert r.status_code == 200
    d = r.json()
    assert d["total"] == 1
    assert d["runs"][0]["run_id"] == "2026-07-01_0001"
    assert d["runs"][0]["terminal_state"] == "shipped"


def test_api_history_detail(run_root):
    _make_run("2026-07-01_0002", status="blocked", entries=[
        ("conveyor", "system", "aborted by operator"),
    ])
    r = _req("GET", "/api/train/history/2026-07-01_0002")
    assert r.status_code == 200
    d = r.json()
    assert d["meta"]["terminal_state"] == "blocked"
    assert "aborted by operator" in d["log_text"]


def test_api_history_detail_missing_is_404(run_root):
    r = _req("GET", "/api/train/history/2026-07-01_9999")
    assert r.status_code == 404


@pytest.mark.parametrize("bad_id", ["not-a-run-id", "..", "2026-07-01"])
def test_api_history_detail_traversal_refused(run_root, bad_id):
    r = _req("GET", "/api/train/history/" + bad_id)
    assert r.status_code in (400, 404)  # 404 if starlette's own path normalization eats it first
    assert r.status_code != 200


def test_train_history_page_redirects_to_closed_tab(run_root):
    # TRAIN-MODULE: T3a.1 relocated the browser UI into /closed's tab strip; the
    # /train_history route (and its #<run_id> deep links, via the board's "history ▸"
    # links) now only redirects there, fragment preserved by the browser.
    _make_run("2026-07-01_0001", status="shipped")
    r = _req("GET", "/train_history", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/closed?tab=train-history"


def test_closed_page_has_train_history_tab(run_root):
    r = _req("GET", "/closed")
    assert r.status_code == 200
    assert "Train History" in r.text
    assert "train-history-section" in r.text


def test_no_template_carries_standalone_train_history_nav_entry():
    # T3a.1: the only way in is now /closed's tab strip; no top-nav template should
    # still link to a standalone /train_history page.
    assert not (_TEMPLATES_DIR / "train_history.html").exists()
    offenders = []
    for path in sorted(_TEMPLATES_DIR.glob("*.html")):
        text = path.read_text(encoding="utf-8")
        if 'href="/train_history"' in text:
            offenders.append(path.name)
    assert offenders == []


def test_the_nav_sweep_walks_the_templates_it_claims():
    # The single-file assert above pins ONE absence; the glob itself could come back
    # empty (a renamed templates/ dir) and report zero offenders over zero templates.
    # The walked set must equal an independent recount, failing in BOTH directions.
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    assert _TEMPLATES_DIR.is_dir(), f"templates/ missing — the nav sweep is vacuous: {_TEMPLATES_DIR}"
    assert_sweep_matches_recount(
        sorted(_TEMPLATES_DIR.glob("*.html")),
        recount_tree_files([_TEMPLATES_DIR], suffixes=(".html",), recursive=False),
        what="the train-history nav sweep")


# ============================================================ headless-DOM deep link
# The isolated uvicorn runs on the observatory venv `suitectl install` built (changed
# 2026-11-12; was the test runner's python first, then a hard-coded V1 venv). See
# service_python.py for the breakage that prompted it.

def _free_port():
    """A port that is free AND STAYS free until the caller binds it.

    bind -> getsockname -> close -> return is a textbook TOCTOU: the port is free when checked and
    can be taken by anything else on the box between the close and the server's own bind. Under
    load that window is wide enough to matter — this helper was traced as the mechanism behind a
    flake that hit 4 of ~12 full suite runs, always in a test that spawns a real service, always
    passing in isolation. A gate that fails one run in three is a gate whose green cannot be
    trusted, and the harness being trustworthy is this card's own Phase 2.

    So the socket is HELD, with SO_REUSEADDR, and handed back with the port. The caller closes it
    immediately before spawning its server, and SO_REUSEADDR means the lingering TIME_WAIT from our
    own probe does not block the rebind.

    THIS NARROWS THE WINDOW, IT DOES NOT CLOSE IT. The server binds inside a subprocess that starts
    after we let go, so a gap remains — it goes from "however long uvicorn takes to come up" to the
    scheduling delay between two adjacent statements. Eliminating it needs the socket passed to the
    child (`uvicorn --fd`), which changes how these tests launch the app and is a larger change
    than the one this flake justifies today. Recorded so the next sighting is measured against the
    right claim.
    """
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    return s.getsockname()[1], s


def _cdp(ws, mid, method, params=None):
    ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
    while True:
        m = json.loads(ws.recv())
        if m.get("id") == mid:
            return m


_UVICORN_PYTHON = service_python(_APP_DIR)
_CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")

try:
    import websocket as _websocket_client  # noqa: F401
    _HAS_WEBSOCKET_CLIENT = True
except ImportError:
    _HAS_WEBSOCKET_CLIENT = False


@pytest.mark.skipif(
    _UVICORN_PYTHON is None or _CHROME is None or not _HAS_WEBSOCKET_CLIENT,
    reason="requires a python that can serve the observatory (its installer venv, or the test "
           "python with requirements.txt) + google-chrome + websocket-client for a real "
           "headless-DOM proof",
)
def test_deep_link_anchor_auto_opens_run_detail_in_browser(run_root):
    """Real-browser proof (§ goal item 5): navigating to /closed?tab=train-history#<run_id>
    (what the /train_history redirect + the board's history▸ links resolve to) must
    auto-open that run's detail — same mechanism ``openFromHash`` in train_history.js
    always used. Drives an isolated uvicorn instance (lifespan off, so no poller/loop_engine
    fires) over Chrome DevTools Protocol; no playwright dependency needed."""
    from websocket import create_connection

    _make_run("2026-07-01_0008", status="shipped", entries=[
        ("conveyor", "system", "SU PASS — shipped (branch-ready)"),
    ])

    port, _port_hold = _free_port()

    _port_hold.close()
    env = dict(os.environ)
    server = subprocess.Popen(
        [_UVICORN_PYTHON, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
         "--port", str(port), "--lifespan", "off"],
        cwd=str(_APP_DIR), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    chrome_port, _chrome_port_hold = _free_port()
    _chrome_port_hold.close()
    chrome = None
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/closed" % port, timeout=1)
                break
            except Exception:
                time.sleep(0.2)
        else:
            pytest.fail("isolated uvicorn instance never came up")

        chrome = subprocess.Popen(
            ["google-chrome" if shutil.which("google-chrome") else _CHROME,
             "--headless=new", "--disable-gpu", "--no-sandbox", "--remote-allow-origins=*",
             "--remote-debugging-port=%d" % chrome_port, "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        ws_url = None
        for _ in range(50):
            try:
                targets = json.load(urllib.request.urlopen("http://127.0.0.1:%d/json" % chrome_port, timeout=1))
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        ws_url = t["webSocketDebuggerUrl"]
                        break
                if ws_url:
                    break
            except Exception:
                pass
            time.sleep(0.2)
        assert ws_url, "could not reach Chrome CDP"

        ws = create_connection(ws_url, max_size=None)
        try:
            _cdp(ws, 1, "Page.enable")
            _cdp(ws, 2, "Runtime.enable")
            url = "http://127.0.0.1:%d/closed?tab=train-history#2026-07-01_0008" % port
            _cdp(ws, 3, "Page.navigate", {"url": url})

            probe = (
                "(function(){"
                "var row = document.getElementById('2026-07-01_0008');"
                "if (!row) return JSON.stringify({found:false});"
                "var log = row.querySelector('.th-log');"
                "return JSON.stringify({"
                "found:true,"
                "open: row.classList.contains('open'),"
                "logText: log ? log.textContent : ''"
                "});"
                "})()"
            )
            result = None
            for _ in range(60):
                r = _cdp(ws, 100, "Runtime.evaluate", {"expression": probe, "returnByValue": True})
                value = r.get("result", {}).get("result", {}).get("value")
                if value:
                    parsed = json.loads(value)
                    # NOT MERELY TRUTHY. The panel renders a `loading…` placeholder before the
                    # fetch resolves, and `loading…` is a non-empty string — so this loop exited
                    # on the very state it was waiting to leave, and the assertion below then
                    # compared "SU PASS" against the placeholder. Under load the fetch is slower
                    # and the placeholder is what the first poll sees, which is the whole of this
                    # test's intermittency: 1 in 6 in ISOLATION at loadavg ~19, and it was filed
                    # for six passes as a wall-clock/load flake in a headless browser.
                    #
                    # A wait condition that accepts the pre-state is not a wait. Same defect as the
                    # paste test one file over, which asserted a ledger event without establishing
                    # that the write had landed.
                    settled = (parsed.get("logText") or "").strip().lower()
                    if (parsed.get("found") and parsed.get("open")
                            and settled and not settled.startswith("loading")):
                        result = parsed
                        break
                time.sleep(0.25)
        finally:
            ws.close()

        assert result is not None, "deep-link row never opened with populated log"
        assert result["open"] is True
        assert "SU PASS" in result["logText"]
    finally:
        if chrome is not None:
            chrome.terminate()
            chrome.wait(timeout=10)
        server.terminate()
        server.wait(timeout=10)


def test_get_run_survives_an_undecodable_byte_in_log_md(run_root):
    """An agent's byte-truncated em dash used to make the run log unreadable (TRAINENG-03)."""
    _make_run("2026-07-01_0901", status="shipped", entries=[
        ("conveyor", "system", "SU PASS — shipped (branch-ready)"),
    ])
    with open(runs.log_path("2026-07-01_0901"), "ab") as fh:
        fh.write(b"[2026-07-01T00:00:01+03:00] Coder (coder): progress: ab \xe2\n")
    detail = train_history.get_run("2026-07-01_0901")
    assert "SU PASS" in detail["log_text"]
    assert "progress: ab" in detail["log_text"]
