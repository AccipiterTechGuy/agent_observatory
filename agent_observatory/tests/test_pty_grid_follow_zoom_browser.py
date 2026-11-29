"""Terminal Page follow-the-zoom, end to end in a real headless Chrome.

The node test (test_pty_grid_follow_zoom.py) drives the layout functions directly. This one proves
the WIRING it cannot reach: the grid ResizeObserver + debounce, the first-load pack inside
reconcile(), a real mouse drag (and a shaky click) on a header, the corner grabber, a reload, and a
second tab. The page is the real /live_pty render with this checkout's static files; /api/terminals
is a fake list of dead panes, so nothing attaches a socket and nothing reaches a live observatory.
Zoom is emulated the way the page sees it: a wider CSS viewport at a smaller device pixel ratio.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")

try:
    import websocket  # noqa: F401  (websocket-client, used by the shared CDP harness)
    HAVE_WS = True
except ImportError:
    HAVE_WS = False

pytestmark = pytest.mark.skipif(not (CHROME and HAVE_WS), reason="needs google-chrome + websocket-client")

N = 12
TERMINALS = {
    "terminals": [{"pane_id": f"p{i:02d}", "session": f"agent {i}", "command": "bash", "agent_kind": "bash",
                   "alive": False, "pane_spawn_width": 120, "pane_spawn_height": 40} for i in range(1, N + 1)],
    "pane_grid": {"max_live": 6, "scrollback": 3000, "detached_render": "snapshot",
                  "attach_margin_px": 400, "repaint_ms": 700},
}
TILES_JS = """JSON.stringify([...document.querySelectorAll('.tile')].map(el => ({
  num: +el.querySelector('.num').textContent, left: el.offsetLeft, top: el.offsetTop,
  w: el.offsetWidth, h: el.offsetHeight})))"""
MODE_JS = """JSON.stringify({mode: localStorage.getItem('obs.pty.layout'),
  on: document.querySelector('.arrange-tiles').classList.contains('on')})"""


def _harness():
    path = ROOT / "tests" / "lab_frontend_v2" / "harness.py"
    spec = importlib.util.spec_from_file_location("lab_frontend_v2_harness_for_grid", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render_page() -> bytes:
    import httpx
    import app as appmod

    async def go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.get("/live_pty")
    r = asyncio.run(go())
    assert r.status_code == 200 and "arrange-tiles" in r.text
    return r.content


@pytest.fixture(scope="module")
def site():
    page = _render_page()
    static = (ROOT / "static").resolve()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/live_pty":
                body, ctype = page, "text/html; charset=utf-8"
            elif path == "/api/terminals":
                body, ctype = json.dumps(TERMINALS).encode(), "application/json"
            elif path.startswith("/static/"):
                f = (ROOT / path.lstrip("/")).resolve()
                if static not in f.parents or not f.is_file():
                    self.send_error(404)
                    return
                body = f.read_bytes()
                ctype = {".js": "text/javascript", ".css": "text/css", ".png": "image/png"}.get(
                    f.suffix, "application/octet-stream")
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/live_pty"
    srv.shutdown()


@pytest.fixture(scope="module")
def chrome():
    h = _harness()
    proc, ws_url = h.start_chrome(1868, 965)
    try:
        yield h, ws_url
    finally:
        proc.kill()
        proc.wait(timeout=10)


class Tab:
    def __init__(self, h, ws_url):
        self.cdp = h.CDP(ws_url)
        for domain in ("Runtime", "Page"):
            self.cdp.send(domain + ".enable")

    def size(self, width, dsf=1.0, height=965):
        self.cdp.send("Emulation.setDeviceMetricsOverride",
                      {"width": width, "height": height, "deviceScaleFactor": dsf, "mobile": False})

    def go(self, url):
        self.cdp.send("Page.navigate", {"url": url})
        self.wait(f"document.readyState === 'complete' && document.querySelectorAll('.tile').length === {N}")
        time.sleep(0.4)

    def wait(self, expr, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.cdp.eval(expr):
                    return
            except Exception:
                pass
            time.sleep(0.1)
        raise AssertionError(f"timed out waiting for: {expr}")

    def tiles(self):
        return json.loads(self.cdp.eval(TILES_JS))

    def mode(self):
        return json.loads(self.cdp.eval(MODE_JS))

    def cols(self):
        return len({t["left"] for t in self.tiles()})

    def wait_cols(self, n, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.cols() == n:
                return n
            time.sleep(0.1)
        return self.cols()

    def mouse(self, kind, x, y):
        self.cdp.send("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": "left",
                                                   "buttons": 0 if kind == "mouseReleased" else 1,
                                                   "clickCount": 1})

    def drag(self, x, y, dx, dy, steps=5):
        self.mouse("mousePressed", x, y)
        for i in range(1, steps + 1):
            self.mouse("mouseMoved", x + dx * i / steps, y + dy * i / steps)
        self.mouse("mouseReleased", x + dx, y + dy)
        time.sleep(0.2)

    def rect(self, num, sub=""):
        return self.cdp.eval_json(
            "JSON.stringify([...document.querySelectorAll('.tile')].find(el => "
            f"el.querySelector('.num').textContent === '{num}'){sub}.getBoundingClientRect())")

    def page_exceptions(self):
        out = []
        for ev in self.cdp.events:
            if ev.get("method") == "Runtime.exceptionThrown":
                d = ev["params"].get("exceptionDetails", {})
                text = json.dumps(d)
                if "pty_grid" in text or "pane_num" in text:
                    out.append(text[:400])
        return out


def _ordered(tiles):
    by_num = sorted(tiles, key=lambda t: t["num"])
    return all((a["top"], a["left"]) < (b["top"], b["left"]) for a, b in zip(by_num, by_num[1:]))


def test_the_real_page_follows_zoom_and_keeps_a_hand_made_layout(chrome, site):
    h, ws_url = chrome
    a = Tab(h, ws_url)
    a.size(1868)
    a.go(site)
    a.cdp.eval("localStorage.clear()")
    a.go(site)                                           # a browser that never saw this page

    # fresh browser: auto, stored at once, packed in panel order
    assert a.mode() == {"mode": "auto", "on": True}
    assert a.cols() == 2 and _ordered(a.tiles())

    # zoom out to 50% and 25% of a 1868px window, then back: grid ResizeObserver -> debounce -> pack
    a.size(3736, 0.5)
    assert a.wait_cols(4) == 4
    a.size(7472, 0.25)
    assert a.wait_cols(8) == 8 and _ordered(a.tiles())
    a.size(3736, 0.5)
    assert a.wait_cols(4) == 4

    # reload: still auto (the stored guess survived the geometry the packs saved), packed for this width
    a.go(site)
    assert a.mode() == {"mode": "auto", "on": True} and a.cols() == 4

    # a shaky click on a header (2 CSS px = 1 screen px at 50%) is not a drag
    r = a.rect(3, ".querySelector('.hd .name')")
    before = a.tiles()
    a.drag(r["left"] + 4, r["top"] + 4, 2, 1, steps=2)
    assert a.mode()["mode"] == "auto" and a.tiles() == before

    # a real drag: manual, Arrange goes dark, and no zoom moves anything any more
    a.drag(r["left"] + 4, r["top"] + 4, 220, 160)
    assert a.mode() == {"mode": "manual", "on": False}
    dragged = a.tiles()
    a.size(7472, 0.25)
    time.sleep(0.6)
    assert a.tiles() == dragged

    # Arrange: packs for the current width and lights up again
    a.cdp.eval("document.querySelector('.arrange-tiles').click()")
    time.sleep(0.2)
    assert a.mode() == {"mode": "auto", "on": True} and a.cols() == 8 and _ordered(a.tiles())

    # the corner grabber: manual
    a.size(3736, 0.5)
    assert a.wait_cols(4) == 4
    t = a.rect(1)
    a.drag(t["right"] - 3, t["bottom"] - 3, 120, 80)
    assert a.mode() == {"mode": "manual", "on": False}
    assert a.page_exceptions() == []
    a.cdp.close()


def test_a_tab_left_in_auto_never_repacks_over_a_drag_in_another_tab(chrome, site):
    h, ws_url = chrome
    port = urlparse(ws_url).port
    a = Tab(h, ws_url)
    a.size(1868)
    a.go(site)
    a.cdp.eval("document.querySelector('.arrange-tiles').click()")   # both tabs start in auto
    # A real second tab of the same profile (Target.createTarget gets its OWN storage in headless
    # Chrome, so it would never see this tab's localStorage or its storage events).
    before = {t["id"] for t in json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json"))}
    a.cdp.send("Runtime.evaluate", {"expression": "window.open(location.href, '_blank'); 1", "userGesture": True})
    new = []
    for _ in range(50):
        new = [t for t in json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json"))
               if t.get("type") == "page" and t["id"] not in before and t.get("webSocketDebuggerUrl")]
        if new:
            break
        time.sleep(0.1)
    assert new, "window.open made no second tab"
    target = new[0]["id"]
    b = Tab(h, new[0]["webSocketDebuggerUrl"])
    b.size(1868)
    b.wait(f"document.readyState === 'complete' && document.querySelectorAll('.tile').length === {N}")
    assert a.mode()["mode"] == "auto" and b.mode()["mode"] == "auto"

    r = b.rect(3, ".querySelector('.hd .name')")
    b.drag(r["left"] + 4, r["top"] + 4, 300, 200)
    assert b.mode()["mode"] == "manual"
    saved = json.loads(b.cdp.eval("localStorage.getItem('obs.pty.geom')"))["p03"]

    a.wait("localStorage.getItem('obs.pty.layout') === 'manual' && "
           "!document.querySelector('.arrange-tiles').classList.contains('on')")
    a.cdp.send("Page.bringToFront")                      # visible again: its timers run at full speed
    a.size(7472, 0.25)                                   # would cross 3 column boundaries in auto
    time.sleep(1.2)
    assert a.cols() == 2
    assert json.loads(a.cdp.eval("localStorage.getItem('obs.pty.geom')"))["p03"] == saved
    # positive control in the same tab and setup: back in auto, the same kind of resize does pack
    a.cdp.eval("document.querySelector('.arrange-tiles').click()")
    a.size(3736, 0.5)
    assert a.wait_cols(4) == 4
    assert a.page_exceptions() == [] and b.page_exceptions() == []
    a.cdp.send("Target.closeTarget", {"targetId": target})
    a.cdp.close()
