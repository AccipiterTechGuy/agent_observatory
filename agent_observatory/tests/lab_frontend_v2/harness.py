#!/usr/bin/env python3
"""Real-browser acceptance harness for the LLM Lab page (``/lab``).

Drives Chrome over the DevTools Protocol (``websocket-client``; no playwright dependency) against
the fixture server (``fixture_server.py``) that serves THIS worktree's real lab.html/assets and
owns deterministic ``/api/lab/*`` answers. Nothing here touches :8131/:8132 or a real GPU model.

CLI (run from ``agent_observatory/``):

    python3 tests/lab_frontend_v2/harness.py --scenario ready --out docs/train/llm_lab_workbench_2026-11/results/ready
    python3 tests/lab_frontend_v2/harness.py --scenario offline --out .../results/offline
    python3 tests/lab_frontend_v2/harness.py --scenario empty-models --out .../results/empty-models
    python3 tests/lab_frontend_v2/harness.py --scenario status-error --out .../results/status-error
    python3 tests/lab_frontend_v2/harness.py --scenario sse-matrix --out .../results/sse-matrix
    python3 tests/lab_frontend_v2/harness.py --scenario models-network-error --out .../results/models-network-error

The ``sse-matrix`` scenario also writes ``split_utf8_proof.json``: the bytes the page's real
TextDecoder received on every split-UTF-8 attempt, for the real controller and its negative controls.

Each run writes ``checks.json`` (every assertion with expected/actual), ``requests.json`` (the
fixture's request log), ``geometry.json`` (1920x1080, 1366x768, 390x844 bounds) and PNG
screenshots. Exit status is 0 only when every assertion passes.
"""
from __future__ import annotations

import argparse
import base64
import codecs
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).resolve().parent / "fixture_server.py"
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")

THEMES = ["cyber-cyan", "emerald-amber", "violet-rose", "neutral"]
THEME_ACCENTS = {
    # (user bar, llm bar) as RGB triplets — the card's palette contract
    "cyber-cyan": ((90, 166, 255), (51, 214, 255)),
    "emerald-amber": ((255, 180, 84), (56, 217, 154)),
    "violet-rose": ((255, 126, 182), (179, 136, 255)),
    "neutral": ((148, 163, 184), (100, 116, 139)),
}
THEME_THINK = {
    "cyber-cyan": (51, 214, 255),
    "emerald-amber": (56, 217, 154),
    "violet-rose": (201, 139, 255),
    "neutral": (148, 163, 184),
}
CHAT_TEXT = "Fixture reply part 1. Part 2 streams to the transcript."
REFERENCE_SIZE = (1920, 1080)
SCREENSHOT_SCENARIOS = ("ready", "offline")


def png_size(path: Path):
    header = path.read_bytes()[16:24]
    return (int.from_bytes(header[:4], "big"), int.from_bytes(header[4:], "big"))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class CDP:
    def __init__(self, ws_url):
        import websocket
        self.ws = websocket.create_connection(ws_url, max_size=None)
        self.events = []
        self.mid = 1

    def send(self, method, params=None):
        self.mid += 1
        self.ws.send(json.dumps({"id": self.mid, "method": method, "params": params or {}}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == self.mid:
                return m
            self.events.append(m)

    def eval(self, expr, await_promise=False):
        r = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True,
                                           "awaitPromise": await_promise})
        if "exceptionDetails" in r.get("result", {}):
            raise RuntimeError(f"JS exception: {r['result']['exceptionDetails']}")
        return r.get("result", {}).get("result", {}).get("value")

    def eval_json(self, expr):
        v = self.eval(expr)
        return json.loads(v) if v else None

    def screenshot(self, path: Path):
        r = self.send("Page.captureScreenshot", {"format": "png"})
        data = r.get("result", {}).get("data")
        if not data:
            raise RuntimeError("captureScreenshot returned no data")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(data))

    def errors(self):
        out = []
        for ev in self.events:
            m = ev.get("method")
            if m == "Runtime.exceptionThrown":
                d = ev["params"].get("exceptionDetails", {})
                out.append({"kind": "exception", "text": d.get("text", "") + " " +
                            (d.get("exception", {}).get("description") or "")})
            elif m == "Runtime.consoleAPICalled":
                p = ev["params"]
                if p.get("type") in ("error", "warning"):
                    txt = " ".join(str(a.get("value") or a.get("description") or "")
                                   for a in p.get("args", []))
                    out.append({"kind": "console." + p["type"], "text": txt})
            elif m == "Log.entryAdded":
                e = ev["params"].get("entry", {})
                if e.get("level") in ("error", "warning"):
                    out.append({"kind": "log." + e["level"], "text": e.get("text", "")})
            elif m == "Network.loadingFailed":
                out.append({"kind": "network", "text": ev["params"].get("errorText", "")})
            elif m == "Network.responseReceived":
                r = ev["params"].get("response", {})
                if int(r.get("status", 0)) >= 400:
                    out.append({"kind": "http", "text": f"{r.get('status')} {r.get('url')}",
                                "url": r.get("url")})
        return out

    def http_statuses(self):
        """Every response status the page received, for the tracked HTTP log."""
        rows = []
        for ev in self.events:
            if ev.get("method") == "Network.responseReceived":
                r = ev["params"].get("response", {})
                rows.append({"url": r.get("url"), "status": int(r.get("status", 0)),
                             "mime": r.get("mimeType")})
        return rows

    def rect(self, selector):
        return self.eval_json(f"(()=>{{const e=document.querySelector({json.dumps(selector)});"
                              f"return e?JSON.stringify(e.getBoundingClientRect()):null}})()")

    def mouse(self, x, y, kind="mousePressed"):
        self.send("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y,
                                               "button": "left", "clickCount": 1})

    def scroll(self, selector):
        self.eval(f"(()=>{{const e=document.querySelector({json.dumps(selector)});"
                  f"if(e) e.scrollIntoView({{block:'center'}});}})()")

    def click_real(self, selector):
        """A real browser click at the element's on-screen coordinates (not element.click()).
        The element is scrolled into view first so the coordinates are inside the viewport."""
        self.scroll(selector)
        r = self.rect(selector)
        if not r:
            raise RuntimeError(f"no element for click_real: {selector}")
        x, y = r["left"] + r["width"] / 2, r["top"] + r["height"] / 2
        self.mouse(x, y, "mousePressed")
        self.mouse(x, y, "mouseReleased")
        return (x, y)

    def click_xy(self, x, y):
        self.mouse(x, y, "mousePressed")
        self.mouse(x, y, "mouseReleased")

    def type_text(self, selector, text):
        """Focus the field with a real click, then type through the browser input path."""
        self.click_real(selector)
        self.send("Input.insertText", {"text": text})

    def key(self, key, code, modifiers=0, vk=0):
        """A real key press (Input.dispatchKeyEvent), not a synthetic KeyboardEvent."""
        for kind in ("keyDown", "keyUp"):
            self.send("Input.dispatchKeyEvent", {"type": kind, "key": key, "code": code,
                                                 "modifiers": modifiers,
                                                 "windowsVirtualKeyCode": vk,
                                                 "nativeVirtualKeyCode": vk})

    def drag_slider(self, selector, fraction):
        """Real mouse drag on a range control: press the track at the target fraction."""
        self.scroll(selector)
        r = self.rect(selector)
        if not r:
            raise RuntimeError(f"no slider for drag: {selector}")
        x = r["left"] + r["width"] * fraction
        y = r["top"] + r["height"] / 2
        self.mouse(x, y, "mousePressed")
        self.mouse(x, y, "mouseReleased")

    def close(self):
        self.ws.close()


def wait_for(cdp: CDP, expr, timeout=20.0, every=0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = cdp.eval(expr)
        if v:
            return v
        time.sleep(every)
    return None


def wait_value(cdp: CDP, expr, want, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = cdp.eval(expr)
        if v == want:
            return True
        time.sleep(0.2)
    return False


HELPERS_JS = """
window.__h = {
  rect(el){const r=el.getBoundingClientRect();return {left:r.left,top:r.top,width:r.width,height:r.height,right:r.right,bottom:r.bottom};},
  rgb(s){const m=String(s).match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/);return m?[+m[1],+m[2],+m[3]]:null;},
  cs(el){const s=getComputedStyle(el);return {bg:s.backgroundColor,bgImg:s.backgroundImage,border:s.borderTopColor,borderLeft:s.borderLeftColor,color:s.color,align:s.alignSelf,display:s.display,badge:getComputedStyle(el,'::before').content};},
  el(id){return document.getElementById(id);},
  click(id){const e=document.getElementById(id); if(!e) return false; e.click(); return true;},
  setValue(id, v){const e=document.getElementById(id); if(!e) return false; e.value=v; e.dispatchEvent(new Event('input',{bubbles:true})); e.dispatchEvent(new Event('change',{bubbles:true})); return true;},
  key(key, mods){document.dispatchEvent(new KeyboardEvent('keydown', Object.assign({key,bubbles:true}, mods||{})));},
  inputKey(id, key, mods){const e=document.getElementById(id); e.dispatchEvent(new KeyboardEvent('keydown', Object.assign({key,bubbles:true}, mods||{})));},
  transcriptMsgs(){return Array.from(document.getElementById('transcript').children).map(c=>{const cl=c.className;return cl;});},
  transcriptText(){return document.getElementById('transcript').textContent;},
};
"""


THEME_PROBE = """(()=>{const h=window.__h;const T="{THEME}";
  const u=document.querySelector('.msg.user'),a=document.querySelector('.msg.assistant');
  const tc=document.querySelector('.think-card'),th=h.el('thinking');
  return JSON.stringify({body:document.body.getAttribute('data-chat-theme'),
    saved:localStorage.getItem('lab_chat_theme'),
    pressed:document.querySelector('.theme-btn[data-theme="'+T+'"]').getAttribute('aria-pressed'),
    activeCount:document.querySelectorAll('.theme-btn.active').length,
    userBar:h.rgb(h.cs(u).borderLeft), llmBar:h.rgb(h.cs(a).borderLeft),
    userBg:h.cs(u).bgImg, llmBg:h.cs(a).bgImg,
    userColor:h.rgb(h.cs(u).color), llmColor:h.rgb(h.cs(a).color),
    thinkColor:h.rgb(h.cs(th).color), thinkBorder:h.rgb(h.cs(tc).border),
    thinkDot:h.rgb(h.cs(th).borderLeft)})})()"""


def check(checks, name, ok, expected, actual):
    checks.append({"name": name, "ok": bool(ok), "expected": expected, "actual": actual})


def start_fixture(scenario, lab_js_mutation=None):
    port = free_port()
    mutation = ["--lab-js-mutation", lab_js_mutation] if lab_js_mutation else []
    proc = subprocess.Popen([sys.executable, str(FIXTURE), "--scenario", scenario,
                             "--port", str(port), *mutation], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    line = proc.stdout.readline().strip()
    if not line.startswith("LISTENING"):
        proc.kill()
        raise RuntimeError(f"fixture did not bind: {line!r}")
    return proc, int(line.split()[1])


def start_chrome(width, height):
    port = free_port()
    proc = subprocess.Popen([CHROME, "--headless=new", "--disable-gpu", "--no-sandbox",
                             "--remote-allow-origins=*", "--disable-dev-shm-usage",
                             f"--window-size={width},{height}",
                             f"--remote-debugging-port={port}", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            targets = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=1))
            for t in targets:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return proc, t["webSocketDebuggerUrl"]
        except Exception:
            pass
        time.sleep(0.2)
    proc.kill()
    raise RuntimeError("chrome CDP never answered")


def fetch_status(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, r.read()
    except Exception as e:
        return 0, str(e).encode()


def control(port, payload):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/fixture/control",
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=10).read()


def click_proven(cdp, selector, port, path, timeout=10):
    """Real click that must actually reach the fixture: retries until the request count grows."""
    before = len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == path])
    for _ in range(3):
        cdp.click_real(selector)
        deadline = time.time() + timeout
        while time.time() < deadline:
            reqs = fixture_requests(port)
            if len([r for r in reqs if r["method"] == "POST" and r["path"] == path]) > before:
                return True
            time.sleep(0.2)
    return False


def fixture_chat_raw(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/fixture/chat_raw", timeout=10) as r:
        return json.loads(r.read())


def fixture_requests(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/fixture/requests", timeout=10) as r:
        return json.loads(r.read())["requests"]


def run(scenario, out_dir):
    checks = []
    out_dir.mkdir(parents=True, exist_ok=True)

    fixture, port = start_fixture(scenario)
    chrome, ws_url = start_chrome(1920, 1080)
    cdp = CDP(ws_url)
    try:
        cdp.send("Page.enable")
        cdp.send("Runtime.enable")
        cdp.send("Log.enable")
        cdp.send("Network.enable")
        # --window-size includes the browser's own chrome, which leaves a 1920x937 page; the card's
        # reference states are 1920x1080, so pin the viewport itself before anything renders. Only
        # the screenshot scenarios: the lifecycle-errors Switch step depends on native-popup timing
        # that this override changes (REPORT.md, rework #4).
        if scenario in SCREENSHOT_SCENARIOS:
            cdp.send("Emulation.setDeviceMetricsOverride",
                     {"width": REFERENCE_SIZE[0], "height": REFERENCE_SIZE[1],
                      "deviceScaleFactor": 1, "mobile": False})

        # --- asset/page HTTP statuses, before the browser loads anything ---
        http = {}
        for p in ["/lab", "/lab/assets/lab_base.css", "/lab/assets/lab_components.css",
                  "/lab/assets/lab_themes.css", "/lab/assets/lab_themes.js",
                  "/lab/assets/lab_telemetry.js", "/lab/assets/lab.js", "/lab/assets/lab.css",
                  "/static/holo-army.png"]:
            code, body = fetch_status(f"http://127.0.0.1:{port}{p}")
            http[p] = code
            check(checks, f"http {p}", code == 200 and bool(body), 200, code)

        if scenario == "delayed-models":
            # Configure the delay BEFORE navigation so the page's own initial models request hits it.
            control(port, {"models_delay_ms": 3000})
        elif scenario == "models-network-error":
            control(port, {"models_abort": True})
        cdp.send("Page.navigate", {"url": f"http://127.0.0.1:{port}/lab"})
        ready = wait_for(cdp, "document.readyState==='complete' && !!document.getElementById('transcript') && !!window.LabThemes && !!window.LabTelemetry", 30)
        check(checks, "page booted (markup + both helper modules)", bool(ready), True, bool(ready))
        cdp.eval(HELPERS_JS)

        if scenario == "delayed-models":
            first = cdp.eval_json("(()=>JSON.stringify({options:document.getElementById('model-select').options.length,"
                                  "pill:document.getElementById('samp-summary-pill').textContent}))()")
            check(checks, "delayed models: the sampling pill is complete before the models answer",
                  first["options"] == 0 and first["pill"] == "T 0.70 · P 0.95 · 4096",
                  "no options yet, T 0.70 · P 0.95 · 4096", first)
            ok = wait_for(cdp, "document.getElementById('model-select').options.length>0", 30)
            models_req = [r for r in fixture_requests(port)
                          if r["method"] == "GET" and r["path"] == "/api/lab/models"]
            check(checks, "delayed models: the select still populates after a late /api/lab/models",
                  bool(ok), True, bool(ok))
            check(checks, "delayed models: the fixture actually held the models request",
                  bool(models_req) and models_req[-1].get("duration_ms", 0) >= 2500,
                  ">=2500ms", models_req[-1].get("duration_ms") if models_req else None)
            check(checks, "delayed models: page stays usable (empty stage + disabled chat)",
                  cdp.eval("document.getElementById('transcript').textContent.trim()") ==
                  "Start a model, then send a message." and
                  cdp.eval("document.getElementById('btn-start').disabled") is False, True,
                  cdp.eval("document.getElementById('btn-start').disabled"))
            control(port, {"models_delay_ms": 0})
        elif scenario == "ready":
            run_ready(cdp, checks, port, out_dir)
        elif scenario == "offline":
            run_offline(cdp, checks, port, out_dir)
        elif scenario == "empty-models":
            run_empty_models(cdp, checks)
        elif scenario == "missing-fields":
            run_missing_fields(cdp, checks)
        elif scenario == "status-error":
            run_status_error(cdp, checks)
        elif scenario == "status-recovery":
            run_status_recovery(cdp, checks, port)
            run_vram_readouts(cdp, checks, port)
        elif scenario == "held-replay":
            run_held_replay(cdp, checks, port)
        elif scenario == "sse-matrix":
            run_sse_matrix(cdp, checks, port)
            run_split_utf8_proof(checks, out_dir)
        elif scenario == "lifecycle-errors":
            run_lifecycle_errors(cdp, checks, port)
        elif scenario == "models-network-error":
            run_models_network_error(cdp, checks)

        for shot in sorted((out_dir / "screenshots").glob("*.png")):
            size = png_size(shot)
            check(checks, f"screenshot {shot.name} is exactly {REFERENCE_SIZE[0]}x{REFERENCE_SIZE[1]}",
                  size == REFERENCE_SIZE, REFERENCE_SIZE, size)

        geometry = run_geometry(cdp)
        (out_dir / "geometry.json").write_text(json.dumps(geometry, indent=2))
        check(checks, "geometry: no horizontal overflow at every size",
              all(g["scrollWidth"] <= g["innerWidth"] for g in geometry.values()),
              "scrollWidth <= innerWidth", {k: [v["scrollWidth"], v["innerWidth"]] for k, v in geometry.items()})
        check(checks, "geometry: composer reachable at every size",
              all(g["composer"]["bottom"] <= (g["innerHeight"] if not g["stacked"]
                                             else g["scrollHeight"]) for g in geometry.values()),
              "composer.bottom <= innerHeight", {k: g["composer"]["bottom"] for k, g in geometry.items()})

        errs = cdp.errors()
        intentional = set()
        intentional_texts = set()
        if scenario in ("status-error", "status-recovery"):
            intentional = {"/api/lab/status"}
        elif scenario == "lifecycle-errors":
            intentional = {"/api/lab/stop", "/api/lab/switch", "/api/lab/thinking"}
        elif scenario == "sse-matrix":
            intentional = {"/api/lab/chat"}
            intentional_texts = {"ERR_INCOMPLETE_CHUNKED_ENCODING"}
        elif scenario == "models-network-error":
            intentional = {"/api/lab/models"}
            intentional_texts = {"ERR_EMPTY_RESPONSE"}
        # Explicit identification: only a 4xx/5xx response on an intentional URL (plus the log
        # line Chrome emits for exactly that status) is excluded.
        intentional_statuses = {int(e["text"].split()[0]) for e in errs
                                if e.get("kind") == "http"
                                and e.get("url") and any(str(e["url"]).endswith(p) for p in intentional)}
        def _status_of(text):
            m = re.search(r"\b(\d{3})\b", str(text))
            return int(m.group(1)) if m else None
        errs = [e for e in errs
                if not (e.get("url") and any(str(e["url"]).endswith(p) for p in intentional))
                and not (e.get("kind") == "log.error" and intentional_statuses
                         and _status_of(e.get("text", "")) in intentional_statuses)
                and not any(t in str(e.get("text", "")) for t in intentional_texts)]
        check(checks, "zero console/page errors (only explicitly identified intentional requests excluded)",
              not errs, [], errs)
        reqs = fixture_requests(port)
        (out_dir / "requests.json").write_text(json.dumps(reqs, indent=2))
        (out_dir / "http.json").write_text(json.dumps(
            {"preflight": http, "browser_responses": cdp.http_statuses()}, indent=2))
        (out_dir / "checks.json").write_text(json.dumps(checks, indent=2))
    finally:
        cdp.close()
        chrome.terminate()
        chrome.wait(timeout=10)
        fixture.terminate()
        fixture.wait(timeout=10)

    failed = [c for c in checks if not c["ok"]]
    print(f"scenario={scenario} checks={len(checks)} failed={len(failed)}")
    for c in failed:
        print(f"  FAIL {c['name']}: expected={c['expected']} actual={c['actual']}")
    return len(failed) == 0


def run_ready(cdp, checks, port, out_dir):
    # ---- 1. sidebar/composer agree on a fixture READY server ----
    st = cdp.eval_json("(()=>{const h=window.__h;return JSON.stringify({"
                       "pulse:h.el('pulse').className, pulseLabel:h.el('pulse-label').textContent,"
                       "server:h.el('st-server').textContent, ready:h.el('st-ready').textContent,"
                       "port:h.el('st-port').textContent, pid:h.el('st-pid').textContent,"
                       "model:h.el('st-model').textContent, vram:h.el('st-vram').textContent,"
                       "composer:h.el('composer-state-pill').textContent,"
                       "composerClass:h.el('composer-state-pill').className,"
                       "inputDisabled:h.el('chat-input').disabled, sendDisabled:h.el('btn-send').disabled,"
                       "startDisabled:h.el('btn-start').disabled, stopDisabled:h.el('btn-stop').disabled,"
                       "thinkDisabled:h.el('btn-think').disabled, thinkState:h.el('think-state').textContent,"
                       "enginePill:h.el('model-engine-pill').textContent})})()")
    check(checks, "ready: pulse online", st["pulse"] == "pulse online" and st["pulseLabel"] == "ready",
          "pulse online/ready", st["pulse"] + "/" + st["pulseLabel"])
    check(checks, "ready: bento telemetry", (st["server"], st["ready"], st["port"], st["pid"], st["model"]) ==
          ("running", "yes", "8090", "4242", "fixture-a"), ("running", "yes", "8090", "4242", "fixture-a"),
          (st["server"], st["ready"], st["port"], st["pid"], st["model"]))
    check(checks, "ready: composer pill agrees", st["composer"] == "● Engine Ready" and
          "ready" in st["composerClass"], "● Engine Ready / composer-pill ready", st["composer"])
    check(checks, "ready: chat enabled, lifecycle buttons match status",
          st["inputDisabled"] is False and st["sendDisabled"] is False and st["startDisabled"] is True
          and st["stopDisabled"] is False and st["thinkDisabled"] is False and st["thinkState"] == "ON",
          "chat on; start off; stop/think on; think ON",
          (st["inputDisabled"], st["sendDisabled"], st["startDisabled"], st["stopDisabled"],
           st["thinkDisabled"], st["thinkState"]))
    check(checks, "ready: engine pill names the fixture engine", st["enginePill"] == "llama.cpp",
          "llama.cpp", st["enginePill"])
    check(checks, "ready: sampling summary pill", cdp.eval("document.getElementById('samp-summary-pill').textContent")
          == "T 0.70 · P 0.95 · 4096", "T 0.70 · P 0.95 · 4096",
          cdp.eval("document.getElementById('samp-summary-pill').textContent"))

    # ---- 2. top-left brand link: 28x28 logo + Agent Observatory title ----
    brand = cdp.eval_json("(()=>{const h=window.__h;const a=document.querySelector('a.sb-back');"
                          "const img=a.querySelector('.sb-back-logo');const t=a.querySelector('.sb-back-title');"
                          "return JSON.stringify({href:a.getAttribute('href'),logoW:img.naturalWidth,logoH:img.naturalHeight,"
                          "rect:h.rect(img),title:t.textContent,titleSize:getComputedStyle(t).fontSize})})()")
    check(checks, "brand: logo loaded (naturalWidth>0)", brand["logoW"] > 0, ">0", brand["logoW"])
    check(checks, "brand: logo renders 28x28", (rnd(brand["rect"]["width"]), rnd(brand["rect"]["height"])) == (28, 28),
          (28, 28), (rnd(brand["rect"]["width"]), rnd(brand["rect"]["height"])))
    check(checks, "brand: Agent Observatory title + href /",
          brand["title"] == "Agent Observatory" and brand["href"] == "/", "Agent Observatory -> /",
          (brand["title"], brand["href"]))
    check(checks, "brand: title is 1.25rem", brand["titleSize"] == "20px", "20px", brand["titleSize"])

    # ---- 3. clean .main-head ----
    head = cdp.eval_json("(()=>{const h=window.__h;const mh=document.querySelector('.main-head');"
                         "const sid=h.el('session-id');return JSON.stringify({"
                         "left:mh.querySelector('.mh-left').textContent.trim(),"
                         "themeButtons:mh.querySelectorAll('.theme-btn').length,"
                         "hasSwitcher:!!mh.querySelector('#theme-switcher'),"
                         "sidDisplay:h.cs(sid).display, sidClass:sid.className,"
                         "text:mh.textContent})})()")
    check(checks, "head: left is Chat only", head["left"] == "Chat", "Chat", head["left"])
    check(checks, "head: 4 theme buttons in #theme-switcher",
          head["themeButtons"] == 4 and head["hasSwitcher"], 4, head["themeButtons"])
    check(checks, "head: session-id hidden", head["sidDisplay"] == "none", "none", head["sidDisplay"])
    check(checks, "head: no server ready / sampling pills",
          "server ready" not in head["text"] and "Temp" not in head["text"] and "Top-p" not in head["text"]
          and "Max" not in head["text"], "no server-ready/Temp/Top-p/Max", head["text"])

    # ---- 3b. longest registry labels render whole; nothing clips inside the sidebar ----
    wide = cdp.eval_json("(()=>{const h=window.__h;const sb=document.querySelector('.sidebar');"
                          "const opts=Array.from(document.getElementById('model-select').options).map(o=>o.textContent);"
                          "const hints=document.querySelector('.composer-hints'),box=document.querySelector('.composer-box');"
                          "return JSON.stringify({opts,sidebarScroll:sb.scrollWidth,sidebarClient:sb.clientWidth,"
                          "hintsW:h.rect(hints).width,boxW:h.rect(box).width})})()")
    check(checks, "labels: the longest fixture model name shows whole in the select",
          wide["opts"] == ["Fixture Model A ★", "Fixture Model B (unavailable)",
                          "Fixture Long Name — Qwen3.x MoE 128 layers (Q4_K_M) example row (unavailable)",
                          "Fixture Identifier Row", "Fixture Notes Row"],
          "five full option labels", wide["opts"])
    check(checks, "layout: sidebar has no hidden horizontal overflow",
          wide["sidebarScroll"] <= wide["sidebarClient"] + 1, "scrollWidth <= clientWidth",
          (wide["sidebarScroll"], wide["sidebarClient"]))
    check(checks, "layout: composer hints fit inside the composer box",
          wide["hintsW"] <= wide["boxW"], "hints <= box width",
          (wide["hintsW"], wide["boxW"]))
    label = cdp.eval_json("(()=>{const sel=document.getElementById('model-select');"
                          "const opt=sel.options[sel.selectedIndex];const cs=getComputedStyle(sel);"
                          "const c=document.createElement('canvas').getContext('2d');"
                          "c.font=cs.fontWeight+' '+cs.fontSize+' '+cs.fontFamily;"
                          "const w=c.measureText(opt.textContent).width;"
                          "const avail=sel.getBoundingClientRect().width-parseFloat(cs.paddingLeft)"
                          "-parseFloat(cs.paddingRight)-2;"
                          "return JSON.stringify({text:opt.textContent,w,avail,rect:window.__h.rect(sel)})})()")
    check(checks, "labels: the initial selected label fits inside the visible select box",
          label["w"] <= label["avail"], "measured label width <= select content width",
          (label["w"], label["avail"], label["text"]))
    # Select the longest registry name through the native dropdown and prove the operator can read
    # it whole (rendered name block + select title tooltip), not just option.textContent.
    cdp.click_real("#model-select")
    cdp.key("ArrowDown", "ArrowDown", vk=40)
    cdp.key("ArrowDown", "ArrowDown", vk=40)
    cdp.key("Escape", "Escape", vk=27)
    time.sleep(0.5)
    long_full = "Fixture Long Name — Qwen3.x MoE 128 layers (Q4_K_M) example row"
    long = cdp.eval_json("(()=>{const h=window.__h;const sel=document.getElementById('model-select');"
                         "const name=document.querySelector('.model-meta-name');const meta=document.getElementById('model-meta');"
                         "return JSON.stringify({value:sel.value,title:sel.title,nameText:name?name.textContent:null,"
                         "nameRect:name?h.rect(name):null,nameScroll:name?name.scrollWidth:0,"
                         "metaClient:meta.clientWidth,metaRect:h.rect(meta),"
                         "metaPadL:parseFloat(getComputedStyle(meta).paddingLeft),"
                         "metaPadR:parseFloat(getComputedStyle(meta).paddingRight)})})()")
    check(checks, "labels: native dropdown selects the longest fixture model",
          long["value"] == "fixture-long", "fixture-long", long["value"])
    check(checks, "labels: the longest name renders whole in the model-meta name block",
          long["nameText"] == long_full and long["nameScroll"] <= long["metaClient"] + 1,
          (long_full, "scrollWidth <= meta clientWidth"),
          (long["nameText"], long["nameScroll"], long["metaClient"]))
    check(checks, "labels: the select carries the full longest name as its title tooltip",
          long["title"] == long_full, long_full, long["title"])
    content = rnd(long["metaClient"]) - rnd(long["metaPadL"]) - rnd(long["metaPadR"])
    check(checks, "labels: the rendered longest name block spans the visible meta content width",
          long["nameRect"] is not None
          and long["nameRect"]["width"] <= long["metaRect"]["width"]
          and abs(rnd(long["nameRect"]["width"]) - content) <= 2,
          "name block width == meta content width (padding excluded)",
          (long["nameRect"], long["metaRect"], content))
    # restore the active model before the chat probes
    cdp.click_real("#model-select")
    cdp.key("ArrowUp", "ArrowUp", vk=38)
    cdp.key("ArrowUp", "ArrowUp", vk=38)
    cdp.key("Escape", "Escape", vk=27)
    time.sleep(0.4)

    run_real_length_rows(cdp, checks, out_dir)

    # ---- 4. send one fixture chat: SSE frames land in the right places ----
    cdp.type_text("#chat-input", "fixture question")
    cdp.click_real("#btn-send")
    done = wait_value(cdp, "document.querySelector('.msg.assistant') && document.querySelector('.msg.assistant').textContent",
                       CHAT_TEXT, 20)
    check(checks, "chat: assistant reply streams to the transcript", done, CHAT_TEXT,
          cdp.eval("document.querySelector('.msg.assistant')?.textContent || ''"))
    chat = cdp.eval_json("(()=>{const h=window.__h;const a=document.querySelector('.msg.assistant');"
                         "return JSON.stringify({sid:h.el('session-id').textContent,"
                         "metrics:h.el('metrics').textContent, metricsHidden:h.el('metrics').className,"
                         "thinking:h.el('thinking').textContent, badge:h.cs(a).badge,"
                         "roles:h.transcriptMsgs(), userText:h.transcriptText()})})()")
    check(checks, "chat: X-Session-Id retained", chat["sid"] == "fixture-session-1",
          "fixture-session-1", chat["sid"])
    check(checks, "chat: metrics from real usage fields",
          chat["metrics"] == "prompt 12 · completion 7 · ttft 110ms · total 420ms" and
          "hidden" not in chat["metricsHidden"], "prompt 12 · completion 7 · ttft 110ms · total 420ms",
          chat["metrics"])
    check(checks, "chat: reasoning stays in the thinking console", chat["thinking"] == "[step 1] Fixture reasoning trace.",
          "[step 1] Fixture reasoning trace.", chat["thinking"])
    check(checks, "chat: transcript holds only user+assistant boxes",
          chat["roles"] == ["msg user", "msg assistant"], ["msg user", "msg assistant"], chat["roles"])
    check(checks, "chat: LLM badge survives streaming", chat["badge"] == '"LLM"', '"LLM"', chat["badge"])
    thinkbadge = cdp.eval("document.getElementById('think-char-badge').textContent")
    check(checks, "chat: thinking char badge counts the trace",
          thinkbadge == f"{len('[step 1] Fixture reasoning trace.')} chars captured",
          f"{len('[step 1] Fixture reasoning trace.')} chars captured", thinkbadge)

    # ---- 5. left-aligned full-width roles ----
    align = cdp.eval_json("(()=>{const h=window.__h;const t=h.el('transcript');const u=document.querySelector('.msg.user');"
                          "const a=document.querySelector('.msg.assistant');const tu=h.rect(t),ur=h.rect(u),ar=h.rect(a);"
                          "return JSON.stringify({transcript:tu,user:ur,assistant:ar,"
                          "userAlign:h.cs(u).align,assistantAlign:h.cs(a).align,"
                          "userBar:h.rgb(h.cs(u).borderLeft),assistantBar:h.rgb(h.cs(a).borderLeft),"
                          "userBadge:h.cs(u).badge,assistantBadge:h.cs(a).badge})})()")
    check(checks, "align: both roles left-align across the stage",
          align["userAlign"] == "flex-start" and align["assistantAlign"] == "flex-start"
          and rnd(align["user"]["left"]) == rnd(align["assistant"]["left"])
          and abs(rnd(align["user"]["left"]) - rnd(align["transcript"]["left"])) <= 25,
          "flex-start, equal left edges inside the transcript padding",
          (align["userAlign"], align["assistantAlign"], rnd(align["user"]["left"]),
           rnd(align["assistant"]["left"]), rnd(align["transcript"]["left"])))
    check(checks, "align: both boxes span the transcript width",
          rnd(align["user"]["width"]) == rnd(align["assistant"]["width"])
          and abs(rnd(align["user"]["width"]) - rnd(align["transcript"]["width"])) <= 45,
          "equal widths = transcript content box (padding+border excluded)",
          (rnd(align["user"]["width"]), rnd(align["assistant"]["width"]), rnd(align["transcript"]["width"])))
    check(checks, "align: USER/LLM CSS badges", align["userBadge"] == '"USER"' and
          align["assistantBadge"] == '"LLM"', ('"USER"', '"LLM"'), (align["userBadge"], align["assistantBadge"]))

    # ---- 5b. Stop posts one request while the server runs ----
    stop_before = len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/stop"])
    cdp.click_real("#btn-stop")
    time.sleep(0.8)
    stop_req = len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/stop"])
    check(checks, "ready: Stop posts one request", stop_req == stop_before + 1, stop_before + 1, stop_req)
    check(checks, "ready: Stop success reports ok",
          cdp.eval("document.getElementById('op-status').textContent") == "ok", "ok",
          cdp.eval("document.getElementById('op-status').textContent"))

    # ---- 6. four themes: click, persist, computed surfaces + Pure White text ----
    theme_out = {}
    for theme in THEMES:
        cdp.click_real(f'.theme-btn[data-theme="{theme}"]')
        time.sleep(0.4)                                  # border-color transition settles
        probe = cdp.eval_json(THEME_PROBE.replace("{THEME}", theme))
        theme_out[theme] = probe
        want_user, want_llm = THEME_ACCENTS[theme]
        want_think = THEME_THINK[theme]
        check(checks, f"theme {theme}: body dataset + localStorage + aria",
              probe["body"] == theme and probe["saved"] == theme and probe["pressed"] == "true"
              and probe["activeCount"] == 1, f"{theme}/persisted/1 active",
              (probe["body"], probe["saved"], probe["pressed"], probe["activeCount"]))
        check(checks, f"theme {theme}: user/LLM accent bars",
              probe["userBar"] == list(want_user) and probe["llmBar"] == list(want_llm),
          (list(want_user), list(want_llm)), (probe["userBar"], probe["llmBar"]))
        check(checks, f"theme {theme}: box backgrounds are themed gradients",
              "linear-gradient" in probe["userBg"] and "linear-gradient" in probe["llmBg"],
          "linear-gradient on both boxes", (probe["userBg"][:60], probe["llmBg"][:60]))
        check(checks, f"theme {theme}: Pure White written text",
              probe["userColor"] == [255, 255, 255] and probe["llmColor"] == [255, 255, 255]
              and probe["thinkColor"] == [255, 255, 255], "rgb(255,255,255) everywhere",
          (probe["userColor"], probe["llmColor"], probe["thinkColor"]))
        check(checks, f"theme {theme}: thinking console vibe follows the theme",
              probe["thinkBorder"] == list(want_think) and probe["thinkDot"] == list(want_think),
          list(want_think), (probe["thinkBorder"], probe["thinkDot"]))
    # reload keeps the saved theme
    cdp.send("Page.navigate", {"url": f"http://127.0.0.1:{port}/lab"})
    wait_for(cdp, "document.readyState==='complete' && !!document.getElementById('transcript')", 20)
    cdp.eval(HELPERS_JS)
    after = cdp.eval_json("(()=>JSON.stringify({body:document.body.getAttribute('data-chat-theme'),"
                           "saved:localStorage.getItem('lab_chat_theme'),"
                           "pressed:document.querySelector('.theme-btn.active')?.getAttribute('data-theme')}))()")
    check(checks, "theme: reload keeps the saved theme", after["body"] == "neutral" and
          after["pressed"] == "neutral", "neutral after reload", after)
    # denied storage falls back harmlessly
    denied = cdp.eval_json("(()=>{try{localStorage.setItem('lab_chat_theme','bogus');"
                           "window.LabThemes.setChatTheme('bogus');"
                           "return JSON.stringify({body:document.body.getAttribute('data-chat-theme'),"
                           "saved:localStorage.getItem('lab_chat_theme')});}"
                           "catch(e){return JSON.stringify({err:String(e)});}})()")
    check(checks, "theme: invalid saved id falls back to cyber-cyan without breaking chat",
          denied["body"] == "cyber-cyan", "cyber-cyan", denied)
    # hash bootstrap (#theme-4)
    cdp.send("Page.navigate", {"url": f"http://127.0.0.1:{port}/lab?hashprobe=1#theme-4"})
    wait_for(cdp, "document.readyState==='complete' && !!document.getElementById('transcript')", 20)
    hash_theme = cdp.eval("document.body.getAttribute('data-chat-theme')")
    check(checks, "theme: #theme-4 hash bootstraps neutral", hash_theme == "neutral", "neutral", hash_theme)
    # restore the default theme for screenshots
    cdp.eval("window.LabThemes.setChatTheme('cyber-cyan');")
    cdp.send("Page.navigate", {"url": f"http://127.0.0.1:{port}/lab"})
    wait_for(cdp, "document.readyState==='complete' && !!document.getElementById('transcript')", 20)
    cdp.eval(HELPERS_JS)

    # ---- 7. screenshots for the 4 themes (chat present) ----
    cdp.type_text("#chat-input", "Explain how a transformer attention head works.")
    cdp.click_real("#btn-send")
    wait_value(cdp, "document.querySelector('.msg.assistant')?.textContent || ''", CHAT_TEXT, 20)
    for i, theme in enumerate(THEMES, 1):
        cdp.eval(f"window.LabThemes.setChatTheme('{theme}');")
        time.sleep(0.3)
        name = {"cyber-cyan": "lab_theme1_cyan.png", "emerald-amber": "lab_theme2_emerald.png",
                "violet-rose": "lab_theme3_violet.png", "neutral": "lab_theme4_neutral.png"}[theme]
        cdp.screenshot(out_dir / "screenshots" / name)

    # ---- 8. sampling controls update the pill AND the chat payload ----
    # Open the Sampling section first (the controls are hidden until it is expanded).
    cdp.click_real('[data-target="samp-body"]')
    # Real slider drags (mouse press on the track) and real typing for max tokens.
    cdp.drag_slider("#inp-temp", 0.2333)                # target 0.35 of [0..1.5]
    cdp.drag_slider("#inp-topp", 0.6)                   # drag off the default 0.95
    cdp.eval("document.getElementById('inp-maxtok').value='';")
    cdp.type_text("#inp-maxtok", "2048")
    vals = cdp.eval_json("(()=>JSON.stringify({t:document.getElementById('inp-temp').value,"
                         "p:document.getElementById('inp-topp').value,"
                         "m:document.getElementById('inp-maxtok').value,"
                         "pill:document.getElementById('samp-summary-pill').textContent}))()")
    want = f"T {float(vals['t']):.2f} · P {float(vals['p']):.2f} · {vals['m']}"
    check(checks, "sampling: pill tracks the real dragged/typed inputs", vals["pill"] == want,
          want, vals)
    cdp.click_real("#btn-new")
    cdp.type_text("#chat-input", "sampling probe")
    cdp.click_real("#btn-send")
    wait_value(cdp, "document.querySelector('.msg.assistant')?.textContent || ''", CHAT_TEXT, 20)
    chat_req = [r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/chat"]
    last = chat_req[-1]["body"] if chat_req else {}
    check(checks, "sampling: chat payload carries temp/top_p/max_tokens",
          last.get("temperature") == float(vals["t"]) and last.get("top_p") == float(vals["p"])
          and last.get("max_tokens") == int(vals["m"]),
          (float(vals["t"]), float(vals["p"]), int(vals["m"])),
          (last.get("temperature"), last.get("top_p"), last.get("max_tokens")))

    # ---- 9. collapsibles toggle cleanly ----
    collapsed = {}
    for body_id in ("spec-body", "sys-body", "samp-body", "presets-body"):
        head_sel = f'[data-target="{body_id}"]'
        if not cdp.eval(f"document.getElementById('{body_id}').classList.contains('hidden')"):
            cdp.click_real(head_sel)                     # close sections the earlier probes opened
        cdp.click_real(head_sel)
        collapsed[body_id] = cdp.eval(f"document.getElementById('{body_id}').classList.contains('hidden')")
        cdp.click_real(head_sel)
        collapsed[body_id + "2"] = cdp.eval(f"document.getElementById('{body_id}').classList.contains('hidden')")
    check(checks, "collapsibles: every section opens and closes", all(v is False for k, v in collapsed.items() if not k.endswith("2")),
          "no body hidden after click", collapsed)
    check(checks, "collapsibles: every section closes again", all(v is True for k, v in collapsed.items() if k.endswith("2")),
          "body hidden after second click", collapsed)

    # ---- 10. presets + recents + replay + delete ----
    presets = cdp.eval_json("(()=>JSON.stringify({items:document.querySelectorAll('.preset-item').length,"
                            "buckets:document.querySelectorAll('.preset-bucket').length}))()")
    check(checks, "presets: buckets + items render", presets["items"] == 3 and presets["buckets"] == 2,
          (3, 2), (presets["items"], presets["buckets"]))
    cdp.click_real('[data-target="presets-body"]')
    cdp.click_real(".preset-item")
    preset_pick = cdp.eval_json("(()=>JSON.stringify({input:document.getElementById('chat-input').value}))()")
    cdp.click_real('[data-target="presets-body"]')
    check(checks, "presets: clicking a preset fills the composer", preset_pick["input"] == "Explain how a transformer attention head works.",
          "preset prompt", preset_pick["input"])
    rec = cdp.eval_json("(()=>JSON.stringify({count:document.getElementById('recents-count').textContent,"
                         "rows:document.querySelectorAll('.recent-item').length}))()")
    check(checks, "recents: count pill + rows from /api/lab/runs", rec["count"] == "2" and rec["rows"] == 2,
          ("2", 2), (rec["count"], rec["rows"]))
    cdp.click_real(".recent-item a")
    replay = wait_for(cdp, "document.getElementById('transcript').querySelectorAll('.msg').length===2 && "
                           "document.getElementById('transcript').querySelector('.msg.assistant') && "
                           "document.getElementById('transcript').querySelector('.msg.assistant').textContent.includes('attention head')", 20)
    roles = cdp.eval_json("(()=>JSON.stringify({roles:window.__h.transcriptMsgs(),"
                          "badges:Array.from(document.getElementById('transcript').querySelectorAll('.msg')).map(m=>getComputedStyle(m,'::before').content),"
                          "sid:document.getElementById('session-id').textContent}))()")
    check(checks, "recents: replay renders USER/LLM correctly",
          bool(replay) and roles["roles"] == ["msg user", "msg assistant"] and
          roles["badges"] == ['"USER"', '"LLM"'] and roles["sid"] == "fixture-session-1",
          ("msg user/msg assistant", '"USER"/"LLM"'), roles)
    del_before = len([r for r in fixture_requests(port) if r["method"] == "DELETE"])
    cdp.click_real(".recent-item .recent-del")
    time.sleep(0.4)
    del_after = len([r for r in fixture_requests(port) if r["method"] == "DELETE"])
    check(checks, "recents: delete issues one DELETE for that id",
          del_after == del_before + 1 and any(r["path"].endswith("/api/lab/runs/fixture-session-1")
                                             for r in fixture_requests(port) if r["method"] == "DELETE"),
          "DELETE /api/lab/runs/fixture-session-1",
          [r["path"] for r in fixture_requests(port) if r["method"] == "DELETE"])

    # ---- 11. thinking Clear is visual only ----
    cdp.click_real("#btn-new")
    cdp.type_text("#chat-input", "clear probe")
    cdp.click_real("#btn-send")
    wait_value(cdp, "document.getElementById('thinking').textContent", "[step 1] Fixture reasoning trace.", 20)
    cdp.click_real('[data-target="think-body"]')
    cdp.click_real("#btn-think-clear")
    cdp.click_real('[data-target="think-body"]')
    cleared = cdp.eval_json("(()=>JSON.stringify({thinking:document.getElementById('thinking').textContent,"
                            "badge:document.getElementById('think-char-badge').textContent}))()")
    check(checks, "thinking: Clear empties the buffer + badge (visual only)",
          cleared["thinking"] == "" and cleared["badge"] == "trace idle", ("", "trace idle"), cleared)

    # ---- 12. HTML-like registry text stays inert ----
    inert = cdp.eval_json("(()=>{const meta=document.getElementById('model-meta');"
                          "return JSON.stringify({text:meta.textContent,"
                          "scriptChildren:meta.querySelectorAll('script,b').length})})()")
    check(checks, "model metadata: HTML-like text renders inert",
          "<script>alert(1)</script>" in inert["text"] and "<b>bold</b>" in inert["text"]
          and inert["scriptChildren"] == 0, "literal text, no script/b element", inert)

    # ---- 13. VRAM gauge: active model vs non-fitting candidate, no NaN ----
    vram = cdp.eval_json("(()=>{const h=window.__h;return JSON.stringify({"
                         "vram:h.el('st-vram').textContent, used:parseFloat(h.el('vram-bar-used').style.width),"
                         "req:parseFloat(h.el('vram-bar-req').style.width), fit:h.el('vram-fit-status').textContent,"
                         "reqLabel:h.el('vram-req-label').textContent})})()")
    check(checks, "vram: free/total readout from the fixture status", vram["vram"] == "18000 / 24576 MiB",
          "18000 / 24576 MiB", vram["vram"])
    check(checks, "vram: selected-active candidate shows the active footprint",
          vram["fit"] == "● 6576 MiB active" and vram["used"] == 27 and vram["req"] == 0,
          ("● 6576 MiB active", 27, 0), (vram["fit"], vram["used"], vram["req"]))
    cdp.click_real("#model-select")                      # opens the native dropdown
    cdp.key("ArrowDown", "ArrowDown", vk=40)             # moves the highlight to fixture-b
    cdp.key("Escape", "Escape", vk=27)                   # closes the popup, committing fixture-b
    time.sleep(0.6)
    check(checks, "select: ArrowDown on the focused dropdown selects the next model",
          cdp.eval("document.getElementById('model-select').value") == "fixture-b", "fixture-b",
          cdp.eval("document.getElementById('model-select').value"))
    vram2 = cdp.eval_json("(()=>{const h=window.__h;return JSON.stringify({"
                           "reqLabel:h.el('vram-req-label').textContent, fit:h.el('vram-fit-status').textContent,"
                           "req:parseFloat(h.el('vram-bar-req').style.width),used:parseFloat(h.el('vram-bar-used').style.width),"
                           "pressure:h.el('vram-bar-used').classList.contains('high-pressure'),"
                           "vram:h.el('st-vram').textContent})})()")
    check(checks, "vram: non-fitting candidate needs 21000 MiB and stays 0..100%",
          vram2["reqLabel"] == "Req: 21000 MiB" and vram2["fit"] == "⚠ 6576 MiB used"
          and vram2["pressure"] is True and 0 <= vram2["req"] <= 100 and 0 <= vram2["used"] <= 100,
          ("Req: 21000 MiB", "⚠ 6576 MiB used", True), vram2)
    check(checks, "vram: readout distinguishes actual free VRAM",
          vram2["vram"] == "18000 / 24576 MiB", "18000 / 24576 MiB", vram2["vram"])

    # ---- 13b. unknown VRAM inputs: never invent an allocation, never print NaN ----
    unknown_cases = [
        ("missing free/total", {"running": True, "active_model_id": "fixture-a"}),
        ("null free", {"running": True, "active_model_id": "fixture-a", "vram_free_mib": None,
                       "vram_total_mib": 24576}),
        ("null total", {"running": True, "active_model_id": "fixture-a", "vram_free_mib": 18000,
                        "vram_total_mib": None}),
        ("zero total", {"running": True, "active_model_id": "fixture-a", "vram_free_mib": 18000,
                        "vram_total_mib": 0}),
        ("nonfinite free", {"running": True, "active_model_id": "fixture-a", "vram_free_mib": "Infinity",
                            "vram_total_mib": 24576}),
        ("NaN total", {"running": True, "active_model_id": "fixture-a", "vram_free_mib": 18000,
                       "vram_total_mib": "NaN"}),
    ]
    for label, body in unknown_cases:
        probe = cdp.eval_json("(()=>{window.LabTelemetry.updateVramGauge(" + json.dumps(body) +
                              ", {id:'fixture-a',vram_mib:16000});"
                              "return JSON.stringify({fit:document.getElementById('vram-fit-status').textContent,"
                              "used:parseFloat(document.getElementById('vram-bar-used').style.width),"
                              "req:parseFloat(document.getElementById('vram-bar-req').style.width),"
                              "reqLabel:document.getElementById('vram-req-label').textContent})})()")
        check(checks, f"vram unknown ({label}): unavailable label, finite 0% bars, no NaN",
              probe["fit"] == "VRAM telemetry unavailable" and probe["used"] == 0 and probe["req"] == 0
              and "NaN" not in probe["fit"] and probe["reqLabel"] == "Req: 16000 MiB",
              ("VRAM telemetry unavailable", 0, 0), probe)
    bad_req = cdp.eval_json("(()=>{window.LabTelemetry.updateVramGauge({running:false,vram_free_mib:24000,vram_total_mib:24576},"
                            "{id:'fixture-a',vram_mib:'NaN'});"
                            "return JSON.stringify({fit:document.getElementById('vram-fit-status').textContent,"
                            "reqLabel:document.getElementById('vram-req-label').textContent,"
                            "used:parseFloat(document.getElementById('vram-bar-used').style.width)})})()")
    check(checks, "vram unknown candidate requirement: Req: —, allocated % stays finite",
          bad_req["reqLabel"] == "Req: —" and bad_req["fit"] == "2% GPU VRAM allocated"
          and bad_req["used"] == 2 and "NaN" not in bad_req["fit"],
          ("Req: —", "2% GPU VRAM allocated"), bad_req)
    # restore the real gauge for the remaining checks
    cdp.eval("refreshStatus()", await_promise=True)

    # ---- 14. spec editor saves the production payload ----
    cdp.click_real("#model-select")
    cdp.key("ArrowUp", "ArrowUp", vk=38)                 # fixture-b -> fixture-a highlight
    cdp.key("Escape", "Escape", vk=27)                   # commit fixture-a
    time.sleep(0.4)
    cdp.click_real('[data-target="spec-body"]')
    spec_before = len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/settings"])
    cdp.eval("(()=>{const el=document.getElementById('spec-fields').querySelector('[data-key=\"name\"]');"
             "el.value='';})()")
    cdp.type_text('[data-key="name"]', "Fixture Model A edited")
    cdp.click_real("#btn-spec-save")
    wait_for(cdp, "document.getElementById('spec-status').textContent.length>0", 20)
    time.sleep(0.4)
    spec_req = [r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/settings"]
    check(checks, "spec: Save posts model_id + every untouched field",
          len(spec_req) == spec_before + 1 and spec_req[-1]["body"].get("model_id") == "fixture-a"
          and spec_req[-1]["body"]["fields"].get("name") == "Fixture Model A edited"
          and spec_req[-1]["body"]["fields"].get("port") == "8090"
          and spec_req[-1]["body"]["fields"].get("available") is True,
          "model_id fixture-a; name edited; port 8090 kept", spec_req[-1]["body"] if spec_req else None)
    check(checks, "spec: saved status reports ok", cdp.eval("document.getElementById('spec-status').textContent") == "saved.",
          "saved.", cdp.eval("document.getElementById('spec-status').textContent"))

    # ---- 15. held stream barrier: theme switch mid-stream, New chat isolation ----
    # wait until the previous reply's stream is finished (STREAMING false -> send enabled) so the
    # held probe actually issues its request.
    wait_value(cdp, "document.getElementById('btn-send').disabled", False, 20)
    control(port, {"chat_hold_ms": 1500})
    cdp.click_real("#btn-new")
    cdp.type_text("#chat-input", "held stream probe")
    cdp.click_real("#btn-send")
    time.sleep(0.6)
    if os.environ.get("LAB_HARNESS_DEBUG"):
        print("DEBUG transcript:", cdp.eval("document.getElementById('transcript').innerHTML"))
        print("DEBUG chat disabled:", cdp.eval("document.getElementById('chat-input').disabled"))
        print("DEBUG chat requests:", [r for r in fixture_requests(port) if r["path"] == "/api/lab/chat"])
        print("DEBUG errors:", cdp.errors())
    first = wait_value(cdp, "document.querySelector('.msg.assistant')?.textContent || ''",
                       "Fixture reply part 1. ", 20)
    mid = cdp.eval_json("(()=>{const a=document.querySelector('.msg.assistant');"
                        "window.LabThemes.setChatTheme('emerald-amber');"
                        "return JSON.stringify({text:a.textContent,badge:getComputedStyle(a,'::before').content,"
                        "bar:window.__h.rgb(getComputedStyle(a).borderLeft),"
                        "color:window.__h.rgb(getComputedStyle(a).color),"
                        "body:document.body.getAttribute('data-chat-theme')})})()")
    check(checks, "held stream: theme switch mid-stream keeps the LLM badge + white text",
          bool(first) and mid["badge"] == '"LLM"' and mid["color"] == [255, 255, 255]
          and mid["bar"] == list(THEME_ACCENTS["emerald-amber"][1]) and mid["body"] == "emerald-amber",
          ('"LLM"', [255, 255, 255], list(THEME_ACCENTS["emerald-amber"][1])), mid)
    cdp.click_real("#btn-new")
    time.sleep(2.0)                                    # let the held stream finish
    iso = cdp.eval_json("(()=>JSON.stringify({roles:window.__h.transcriptMsgs(),"
                        "text:document.getElementById('transcript').textContent,"
                        "sid:document.getElementById('session-id').textContent}))()")
    check(checks, "held stream: New chat owns the transcript (late deltas cannot bleed in)",
          iso["roles"] == ["empty"] and iso["text"] == "Start a model, then send a message."
          and iso["sid"] == "no session", ("empty", "Start a model...", "no session"), iso)
    control(port, {"chat_hold_ms": 0})
    cdp.eval("window.LabThemes.setChatTheme('cyber-cyan');")

    # ---- 16. keyboard: Enter sends, Shift+Enter does not, Ctrl+N new chat ----
    cdp.type_text("#chat-input", "enter probe")
    chat_before = len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/chat"])
    cdp.key("Enter", "Enter", vk=13)
    sent = wait_value(cdp, "document.querySelector('.msg.assistant')?.textContent || ''", CHAT_TEXT, 20)
    chat_after = len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/chat"])
    check(checks, "keyboard: Enter sends one chat request", bool(sent) and chat_after == chat_before + 1,
          chat_before + 1, chat_after)
    cdp.eval("document.getElementById('chat-input').value='';")
    cdp.type_text("#chat-input", "line one")
    before2 = chat_after
    cdp.key("Enter", "Enter", modifiers=8, vk=13)       # Shift+Enter key -> no send
    # The browser's own editing command: a CDP character event with text "\r" under Shift inserts
    # the newline into the production textarea (no synthetic KeyboardEvent, no extra insertText).
    cdp.send("Input.dispatchKeyEvent", {"type": "char", "text": "\r", "unmodifiedText": "\r",
                                        "key": "Enter", "code": "Enter", "modifiers": 8,
                                        "windowsVirtualKeyCode": 13})
    time.sleep(0.3)
    after2 = len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/chat"])
    shift_val = cdp.eval("document.getElementById('chat-input').value")
    check(checks, "keyboard: Shift+Enter inserts a real newline and does not send",
          after2 == before2 and shift_val == "line one\n", ("no request, 'line one\n'"),
          (after2, shift_val))
    cdp.key("n", "KeyN", modifiers=2, vk=78)
    time.sleep(0.3)
    ctrl = cdp.eval_json("(()=>JSON.stringify({roles:window.__h.transcriptMsgs(),"
                          "sid:document.getElementById('session-id').textContent}))()")
    check(checks, "keyboard: Ctrl+N (advertised in the button) opens a new chat",
          ctrl["roles"] == ["empty"] and ctrl["sid"] == "no session", ("empty", "no session"), ctrl)


def run_offline(cdp, checks, port, out_dir):
    st = cdp.eval_json("(()=>{const h=window.__h;return JSON.stringify({"
                       "pulse:h.el('pulse').className,pulseLabel:h.el('pulse-label').textContent,"
                       "server:h.el('st-server').textContent,ready:h.el('st-ready').textContent,"
                       "port:h.el('st-port').textContent,pid:h.el('st-pid').textContent,"
                       "model:h.el('st-model').textContent,vram:h.el('st-vram').textContent,"
                       "composer:h.el('composer-state-pill').textContent,"
                       "inputDisabled:h.el('chat-input').disabled,sendDisabled:h.el('btn-send').disabled,"
                       "startDisabled:h.el('btn-start').disabled,stopDisabled:h.el('btn-stop').disabled,"
                       "switchDisabled:h.el('btn-switch').disabled,thinkDisabled:h.el('btn-think').disabled,"
                       "thinkState:h.el('think-state').textContent})})()")
    check(checks, "offline: pulse offline", st["pulse"] == "pulse offline" and st["pulseLabel"] == "offline",
          "pulse offline/offline", (st["pulse"], st["pulseLabel"]))
    check(checks, "offline: bento telemetry", (st["server"], st["ready"], st["port"], st["pid"], st["model"]) ==
          ("stopped", "no", "—", "—", "—"), ("stopped", "no", "—", "—", "—"),
          (st["server"], st["ready"], st["port"], st["pid"], st["model"]))
    check(checks, "offline: composer pill agrees", st["composer"] == "Engine Stopped — Click Start in sidebar",
          "Engine Stopped — Click Start in sidebar", st["composer"])
    check(checks, "offline: chat disabled; Start enabled, Stop/Switch/Think disabled",
          st["inputDisabled"] is True and st["sendDisabled"] is True and st["startDisabled"] is False
          and st["stopDisabled"] is True and st["switchDisabled"] is True and st["thinkDisabled"] is True
          and st["thinkState"] == "—", "chat off; start on; rest off",
          (st["inputDisabled"], st["sendDisabled"], st["startDisabled"], st["stopDisabled"],
           st["switchDisabled"], st["thinkDisabled"], st["thinkState"]))

    empty = cdp.eval_json("(()=>{const h=window.__h;const t=h.el('transcript');const e=t.querySelector('.empty');"
                          "const tr=h.rect(t),er=h.rect(e);return JSON.stringify({text:e.textContent,"
                          "centeredX:Math.abs((er.left+er.width/2)-(tr.left+tr.width/2)),"
                          "insideY:er.top>=tr.top&&er.bottom<=tr.bottom})})()")
    check(checks, "offline: empty stage says 'Start a model, then send a message.' centered",
          empty["text"] == "Start a model, then send a message." and empty["centeredX"] < 3 and empty["insideY"],
          "centered inside #transcript", empty)

    # screenshot of the clean empty/offline state (before any lifecycle probe writes op-status)
    cdp.screenshot(out_dir / "screenshots" / "lab_view_empty_offline.png")

    # Start click: one request with the production payload; pending state released
    start_before = len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/start"])
    cdp.click_real("#btn-start")
    time.sleep(1.0)
    start_req = [r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/start"]
    check(checks, "offline: Start posts one request with model_id",
          len(start_req) == start_before + 1 and start_req[-1]["body"] == {"model_id": "fixture-a"},
          {"model_id": "fixture-a"}, start_req[-1]["body"] if start_req else None)
    check(checks, "offline: Start success releases the pending button",
          cdp.eval("document.getElementById('btn-start').disabled") is False, False,
          cdp.eval("document.getElementById('btn-start').disabled"))
    check(checks, "offline: Start success reports ok", cdp.eval("document.getElementById('op-status').textContent") == "ok",
          "ok", cdp.eval("document.getElementById('op-status').textContent"))

    # Start failure path: fixture error keeps the button usable, status err
    control(port, {"start_error": "fixture start refused (VRAM)"})
    cdp.click_real("#btn-start")
    wait_for(cdp, "document.getElementById('op-status').textContent.includes('fixture start refused')", 20)
    fail = cdp.eval_json("(()=>JSON.stringify({status:document.getElementById('op-status').textContent,"
                         "cls:document.getElementById('op-status').className,"
                         "disabled:document.getElementById('btn-start').disabled}))()")
    check(checks, "offline: Start failure shows the error and hands the button back",
          fail["status"].startswith("fixture start refused") and "err" in fail["cls"] and fail["disabled"] is False,
          ("err status, button enabled"), fail)
    control(port, {"start_error": None})


    # VRAM: offline gauge shows allocated %, labels stay finite
    vram = cdp.eval_json("(()=>{const h=window.__h;return JSON.stringify({vram:h.el('st-vram').textContent,"
                         "used:parseFloat(h.el('vram-bar-used').style.width),req:parseFloat(h.el('vram-bar-req').style.width),"
                         "fit:h.el('vram-fit-status').textContent,reqLabel:h.el('vram-req-label').textContent})})()")
    check(checks, "offline: VRAM gauge separates used VRAM from the candidate requirement",
          vram["vram"] == "24000 / 24576 MiB" and vram["fit"] == "✓ +8000 MiB free"
          and vram["used"] == 2 and vram["req"] == 65 and vram["reqLabel"] == "Req: 16000 MiB",
          ("24000 / 24576 MiB", "✓ +8000 MiB free", "Req: 16000 MiB", 2, 65), vram)

    sel = cdp.eval_json("(()=>JSON.stringify({options:Array.from(document.getElementById('model-select').options).map(o=>o.textContent),"
                        "value:document.getElementById('model-select').value}))()")
    check(checks, "offline: dynamic model select (no sample model invented)",
          sel["options"] == ["Fixture Model A ★", "Fixture Model B (unavailable)",
                          "Fixture Long Name — Qwen3.x MoE 128 layers (Q4_K_M) example row (unavailable)",
                          "Fixture Identifier Row", "Fixture Notes Row"]
          and sel["value"] == "fixture-a", "fixture rows, fixture-a selected", sel)



SIDEBAR_ROW_JS = """(()=>{const h=window.__h,sel=h.el('model-select'),sum=h.el('spec-summary'),
  head=sum.closest('.card-head'),caret=head.querySelector('.caret'),
  label=[...head.children].find(c=>c.textContent.trim()==='Model spec'),
  meta=h.el('model-meta'),notes=meta.querySelector('.model-meta-notes'),start=h.el('btn-start'),
  range=document.createRange(),hr=h.rect(head),cr=h.rect(caret),sr=h.rect(sum),mr=h.rect(meta);
  range.selectNodeContents(label);
  const nr=notes?h.rect(notes):null;
  return JSON.stringify({value:sel.value,summary:sum.textContent,title:sum.title,
    headRight:hr.right,headHeight:hr.height,caretLeft:cr.left,caretRight:cr.right,pillRight:sr.right,
    pillClient:sum.clientWidth,pillScroll:sum.scrollWidth,labelLines:range.getClientRects().length,
    labelWidth:h.rect(label).width,labelScroll:label.scrollWidth,labelClient:label.clientWidth,
    tagRows:new Set([...meta.querySelectorAll('.tag')].map(t=>Math.round(t.getBoundingClientRect().top))).size,
    notesText:notes?notes.clientHeight-parseFloat(getComputedStyle(notes).paddingTop)-parseFloat(getComputedStyle(notes).paddingBottom):null,
    notesFull:notes?notes.scrollHeight-parseFloat(getComputedStyle(notes).paddingTop)-parseFloat(getComputedStyle(notes).paddingBottom):null,
    notesScroll:notes?notes.scrollHeight:0,notesClient:notes?notes.clientHeight:0,
    tagsClipped:[...meta.querySelectorAll('.tag')].filter(t=>t.getBoundingClientRect().bottom>mr.bottom+0.5).length,
    startBottom:h.rect(start).bottom,innerHeight:window.innerHeight})})()"""

# The most notes BASE showed on any real registry row, in px. Notes must show this or their full height.
NOTES_VISIBLE_MIN = 99.7
NOTES_BOUND = 104.5        # 6.5rem of text


PILL_STYLE_JS = """(()=>{const e=document.getElementById('spec-summary'),r=e.getBoundingClientRect(),c=getComputedStyle(e);
  return JSON.stringify({left:r.left,right:r.right,top:r.top,height:r.height,display:c.display,overflowX:c.overflowX,
    textOverflow:c.textOverflow,paddingRight:parseFloat(c.paddingRight),borderRight:parseFloat(c.borderRightWidth),
    client:e.clientWidth,scroll:e.scrollWidth})})()"""


def pill_paint(cdp, x, width, top, height):
    shot = cdp.send("Page.captureScreenshot", {"format": "png", "clip": {
        "x": x, "y": top, "width": width, "height": height, "scale": 1}})
    return shot["result"]["data"]


def pill_ellipsis_probe(cdp):
    """What the pill actually paints. A real ellipsis stops the text at the content edge, so no glyph
    reaches the right padding; a plain clip paints text through it. Computed text-overflow cannot tell
    these apart, so compare the padding strip's pixels with the text made transparent."""
    cdp.scroll("#spec-summary")
    p = cdp.eval_json(PILL_STYLE_JS)
    inner = p["right"] - p["borderRight"]
    start = math.ceil(inner - p["paddingRight"])
    strip_w = max(1, math.floor(inner) - start)
    top, height = math.ceil(p["top"]) + 1, math.floor(p["height"]) - 2
    strip = pill_paint(cdp, start, strip_w, top, height)
    content = pill_paint(cdp, start - 24, 24, top, height)
    cdp.eval("document.getElementById('spec-summary').style.color='transparent'")
    strip_blank = pill_paint(cdp, start, strip_w, top, height)
    content_blank = pill_paint(cdp, start - 24, 24, top, height)
    cdp.eval("document.getElementById('spec-summary').style.color=''")
    p["paddingStripClean"] = strip == strip_blank
    p["contentPainted"] = content != content_blank
    return p


def pill_ellipsis_verdict(p):
    """True only for a real rendered ellipsis on an overflowing pill."""
    return (p["display"] not in ("flex", "inline-flex", "grid", "inline-grid")
            and p["overflowX"] == "hidden" and p["textOverflow"] == "ellipsis"
            and p["scroll"] > p["client"] and p["paddingRight"] > 0
            and p["paddingStripClean"] and p["contentPainted"])


def pick_model(cdp, key, vk, presses):
    """Move the native select with real keys, then commit with Escape as the other label checks do."""
    cdp.click_real("#model-select")
    for _ in range(presses):
        cdp.key(key, key, vk=vk)
    cdp.key("Escape", "Escape", vk=27)
    time.sleep(0.4)


def run_real_length_rows(cdp, checks, out_dir):
    """A 33-character id and long notes, measured by rects: the sizes the real registry reaches."""
    rows = {}
    for row_id, down in (("fixture-identifier-of-33-chars-xx", 3), ("fixture-notes", 1)):
        pick_model(cdp, "ArrowDown", 40, down)
        got = rows[row_id] = cdp.eval_json(SIDEBAR_ROW_JS)
        cdp.screenshot(out_dir / "screenshots" / f"real_length_{row_id}.png")
        if row_id == "fixture-identifier-of-33-chars-xx":
            real_pill = pill_ellipsis_probe(cdp)
            cdp.eval("(()=>{const s=document.createElement('style');s.id='__old_pill_rule';"
                     "s.textContent='.card-head > .badge{display:inline-flex}';document.head.appendChild(s)})()")
            old_rule_pill = pill_ellipsis_probe(cdp)
            cdp.eval("document.getElementById('__old_pill_rule').remove()")
        check(checks, f"real-length {row_id}: selected through the native dropdown", got["value"] == row_id,
              row_id, got["value"])
        check(checks, f"real-length {row_id}: the caret sits fully inside the Model spec header, after the pill",
              got["caretRight"] <= got["headRight"] and got["pillRight"] <= got["caretLeft"],
              "pill.right <= caret.left, caret.right <= head.right",
              (got["pillRight"], got["caretLeft"], got["caretRight"], got["headRight"]))
        check(checks, f"real-length {row_id}: the Model spec label stays on one line, whole",
              got["labelLines"] == 1 and got["labelScroll"] <= got["labelClient"],
              "one line box, no clipped text", (got["labelLines"], got["labelScroll"], got["labelClient"]))
        check(checks, f"real-length {row_id}: the pill keeps the full id in its text and title",
              got["summary"] == row_id and got["title"] == row_id, row_id, (got["summary"], got["title"]))
        check(checks, f"real-length {row_id}: notes show BASE's height or all of their text, under any tag rows",
              got["notesText"] is not None and got["notesText"] >= min(got["notesFull"], NOTES_VISIBLE_MIN) - 0.5,
              f"visible text >= min(full text, {NOTES_VISIBLE_MIN}px)",
              (got["tagRows"], got["notesText"], got["notesFull"]))
        check(checks, f"real-length {row_id}: the notes bound holds, no tag clipped, engine buttons on screen",
              got["notesText"] <= NOTES_BOUND and got["tagsClipped"] == 0
              and got["startBottom"] <= got["innerHeight"],
              f"notes <= {NOTES_BOUND}px, 0 clipped tags, Start inside the viewport",
              (got["notesText"], got["tagsClipped"], got["startBottom"], got["innerHeight"]))
    check(checks, "real-length id: a 33-character id paints a real ellipsis, no text in the pill's right padding",
          pill_ellipsis_verdict(real_pill), "not flex, overflowing, padding strip free of glyphs", real_pill)
    check(checks, "real-length id negative control: the old inline-flex rule is rejected as a plain clip",
          not pill_ellipsis_verdict(old_rule_pill) and old_rule_pill["display"] in ("flex", "inline-flex")
          and not old_rule_pill["paddingStripClean"], "rejected, glyphs painted in the padding", old_rule_pill)
    long_notes = rows["fixture-notes"]
    check(checks, "real-length notes: notes past the bound scroll inside their own box",
          long_notes["notesScroll"] > long_notes["notesClient"] and long_notes["tagRows"] >= 2,
          "notes scrollHeight > clientHeight", (long_notes["notesScroll"], long_notes["notesClient"], long_notes["tagRows"]))
    pick_model(cdp, "ArrowUp", 38, 4)
    short = cdp.eval_json(SIDEBAR_ROW_JS)
    check(checks, "real-length restore: a short id shows whole, not ellipsized",
          short["value"] == "fixture-a" and short["pillScroll"] <= short["pillClient"], "fixture-a, no ellipsis",
          (short["value"], short["pillScroll"], short["pillClient"]))

    # The longest value the Max tokens input allows must not be ellipsized in the Sampling pill.
    pill = ("(()=>{const p=window.__h.el('samp-summary-pill'),head=p.closest('.card-head'),"
            "c=head.querySelector('.caret');return JSON.stringify({text:p.textContent,client:p.clientWidth,"
            "scroll:p.scrollWidth,caretRight:c.getBoundingClientRect().right,"
            "headRight:head.getBoundingClientRect().right})})()")
    before = cdp.eval("document.getElementById('inp-maxtok').value")
    cdp.eval("window.__h.setValue('inp-maxtok','32768')")
    longest = cdp.eval_json(pill)
    cdp.eval(f"window.__h.setValue('inp-maxtok',{json.dumps(before)})")
    check(checks, "sampling pill: the longest allowed max tokens shows whole with the caret inside",
          longest["text"].endswith("· 32768") and longest["scroll"] <= longest["client"]
          and longest["caretRight"] <= longest["headRight"], "no ellipsis, caret inside", longest)

    names = cdp.eval_json("(()=>JSON.stringify({deck:document.querySelectorAll('.action-deck').length,"
                          "deckButtons:document.querySelectorAll('.action-deck button').length,"
                          "oldDeck:document.querySelectorAll('.engine-deck').length,"
                          "kbd:document.querySelectorAll('button#btn-new kbd.nc-kbd').length,"
                          "kbdFont:getComputedStyle(document.querySelector('kbd.nc-kbd')).fontSize,"
                          "title:document.getElementById('btn-new').title}))()")
    check(checks, "card names: the action deck holds the four engine buttons and the hint is a kbd",
          names["deck"] == 1 and names["deckButtons"] == 4 and names["oldDeck"] == 0 and names["kbd"] == 1,
          "1 .action-deck with 4 buttons, 1 kbd.nc-kbd", names)
    check(checks, "Ctrl+N hint: the button says a normal tab keeps the shortcut and an app window passes it",
          "normal browser tab keeps Ctrl+N" in names["title"] and "app window" in names["title"],
          "plain limit in the title", names["title"])


VRAM_READOUTS = [
    ({"vram_free_mib": None, "vram_total_mib": 24576}, "? / 24576 MiB", True),
    ({"vram_free_mib": None, "vram_total_mib": None}, "? MiB", True),
    ({"vram_free_mib": 0, "vram_total_mib": 0}, "? MiB", True),
    ({"vram_free_mib": -1, "vram_total_mib": -1}, "? MiB", True),
    ({}, "? MiB", True),
    ({"vram_free_mib": 0, "vram_total_mib": 24576}, "0 / 24576 MiB", False),
    ({"vram_free_mib": 18000, "vram_total_mib": 24576}, "18000 / 24576 MiB", False),
]


def run_vram_readouts(cdp, checks, port):
    """#st-vram through the real refreshStatus: unknown stays "?", a real zero free stays a zero."""
    base = {"running": True, "ready": True, "active_model_id": "fixture-a", "pid": 4242, "port": 8090, "thinking": True}
    for fields, want, unknown in VRAM_READOUTS:
        control(port, {"status_override": {**base, **fields}})
        got = json.loads(cdp.eval("refreshStatus().then(()=>JSON.stringify({vram:document.getElementById('st-vram').textContent,"
                                  "fit:document.getElementById('vram-fit-status').textContent}))", await_promise=True))
        check(checks, f"st-vram {fields or 'keys missing'}: readout through refreshStatus",
              got["vram"] == want and ("unavailable" in got["fit"]) == unknown,
              (want, "gauge unavailable" if unknown else "gauge known"), got)
    control(port, {})


def run_models_network_error(cdp, checks):
    """/api/lab/models never answers: no invented model, a complete sampling pill, a usable page."""
    time.sleep(1.0)
    got = cdp.eval_json("(()=>JSON.stringify({pill:document.getElementById('samp-summary-pill').textContent,"
                        "options:document.getElementById('model-select').options.length,"
                        "meta:document.getElementById('model-meta').textContent,"
                        "name:document.getElementById('model-meta-name').textContent,"
                        "start:document.getElementById('btn-start').disabled,"
                        "pulse:document.getElementById('pulse-label').textContent}))()")
    check(checks, "models network failure: the sampling pill is complete", got["pill"] == "T 0.70 · P 0.95 · 4096",
          "T 0.70 · P 0.95 · 4096", got["pill"])
    check(checks, "models network failure: no invented model, Start disabled, status still live",
          got["options"] == 0 and got["meta"] == "" and got["name"] == "" and got["start"] is True
          and got["pulse"].lower() == "ready", "empty select and meta; Start disabled; ready from status", got)


def run_empty_models(cdp, checks):
    em = cdp.eval_json("(()=>{const h=window.__h;return JSON.stringify({options:document.getElementById('model-select').options.length,"
                       "meta:document.getElementById('model-meta').textContent,"
                       "spec:h.el('spec-summary').textContent,"
                       "startDisabled:h.el('btn-start').disabled,switchDisabled:h.el('btn-switch').disabled,"
                       "empty:document.getElementById('transcript').textContent.trim(),"
                       "recents:h.el('recents').textContent.trim()})})()")
    check(checks, "empty models: select stays empty, no sample model appears",
          em["options"] == 0 and em["meta"] == "" and em["spec"] == "select a model", (0, "", "select a model"), em)
    check(checks, "empty models: lifecycle buttons disabled, page usable",
          em["startDisabled"] is True and em["switchDisabled"] is True and em["empty"] == "Start a model, then send a message."
          and em["recents"] == "no chats yet", "disabled; empty stage; no chats", em)


def run_missing_fields(cdp, checks):
    mf = cdp.eval_json("(()=>{const h=window.__h;return JSON.stringify({"
                       "options:Array.from(document.getElementById('model-select').options).map(o=>o.textContent),"
                       "value:document.getElementById('model-select').value,"
                       "meta:document.getElementById('model-meta').textContent,"
                       "metaName:document.querySelector('.model-meta-name')?.textContent ?? null,"
                       "spec:h.el('spec-summary').textContent,startDisabled:h.el('btn-start').disabled,"
                       "empty:document.getElementById('transcript').textContent.trim()})})()")
    check(checks, "missing fields: the id stands in as the label; metadata is only the derived facts",
          mf["options"] == ["fixture-min (unavailable)"] and mf["value"] == "fixture-min"
          and mf["metaName"] == "fixture-min" and mf["meta"].endswith("model missing")
          and mf["spec"] == "fixture-min",
          ("fixture-min (unavailable)", "name block fixture-min + tag model missing", "fixture-min"), mf)
    check(checks, "missing fields: page stays usable with lifecycle disabled",
          mf["startDisabled"] is True and mf["empty"] == "Start a model, then send a message.",
          "disabled; empty stage", mf)


def run_status_error(cdp, checks):
    se = cdp.eval_json("(()=>{const h=window.__h;return JSON.stringify({pulse:h.el('pulse').className,"
                       "label:h.el('pulse-label').textContent,server:h.el('st-server').textContent,"
                       "ready:h.el('st-ready').textContent,composer:h.el('composer-state-pill').textContent,"
                       "inputDisabled:h.el('chat-input').disabled,sendDisabled:h.el('btn-send').disabled})})()")
    check(checks, "status error: pulse unreachable, no invented readiness",
          se["pulse"] == "pulse offline" and se["label"] == "unreachable" and se["server"] == "unknown"
          and se["ready"] == "?" and se["composer"] == "Backend Unreachable" and se["inputDisabled"] is True,
          "offline/unreachable/unknown/Backend Unreachable", se)


def _chat_count(port):
    return len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/chat"])


def run_status_recovery(cdp, checks, port):
    """Ready -> status failure -> ready again: the gauge must clear on failure and restore after."""
    ready = cdp.eval_json("(()=>JSON.stringify({fit:document.getElementById('vram-fit-status').textContent,"
                          "readout:document.getElementById('st-vram').textContent,"
                          "pulse:document.getElementById('pulse-label').textContent}))()")
    check(checks, "recovery: ready gauge before the failure", ready["fit"] == "● 6576 MiB active"
          and ready["readout"] == "18000 / 24576 MiB" and ready["pulse"] == "ready", "ready gauge", ready)
    cdp.eval("fetch('/fixture/control',{method:'POST',headers:{'Content-Type':'application/json'},"
             "body:JSON.stringify({status_error:true})}).then(()=>refreshStatus())", await_promise=True)
    fail = cdp.eval_json("(()=>JSON.stringify({fit:document.getElementById('vram-fit-status').textContent,"
                         "readout:document.getElementById('st-vram').textContent,"
                         "used:parseFloat(document.getElementById('vram-bar-used').style.width),"
                         "req:parseFloat(document.getElementById('vram-bar-req').style.width),"
                         "reqLabel:document.getElementById('vram-req-label').textContent,"
                         "pulse:document.getElementById('pulse-label').textContent,"
                         "composer:document.getElementById('composer-state-pill').textContent}))()")
    check(checks, "recovery: failure clears the gauge (no stale success)",
          fail["fit"] == "VRAM telemetry unavailable" and fail["readout"] == "?"
          and fail["used"] == 0 and fail["req"] == 0 and fail["reqLabel"] == "Req: —"
          and fail["pulse"] == "unreachable" and fail["composer"] == "Backend Unreachable",
          ("VRAM telemetry unavailable", "?", 0, 0, "Req: —"), fail)
    cdp.eval("fetch('/fixture/control',{method:'POST',headers:{'Content-Type':'application/json'},"
             "body:JSON.stringify({status_error:false})}).then(()=>refreshStatus())", await_promise=True)
    back = cdp.eval_json("(()=>JSON.stringify({fit:document.getElementById('vram-fit-status').textContent,"
                         "readout:document.getElementById('st-vram').textContent,"
                         "used:parseFloat(document.getElementById('vram-bar-used').style.width),"
                         "pulse:document.getElementById('pulse-label').textContent,"
                         "composer:document.getElementById('composer-state-pill').textContent}))()")
    check(checks, "recovery: ready restores the gauge and pills",
          back["fit"] == "● 6576 MiB active" and back["readout"] == "18000 / 24576 MiB"
          and back["used"] == 27 and back["pulse"] == "ready" and back["composer"] == "● Engine Ready",
          ("● 6576 MiB active", "18000 / 24576 MiB", 27, "ready"), back)


def run_held_replay(cdp, checks, port):
    """A held stream plus a replay of another chat: replay owns CHAT_GEN, late deltas cannot bleed."""
    wait_value(cdp, "document.getElementById('btn-send').disabled", False, 20)
    control(port, {"chat_hold_ms": 1500})
    cdp.click_real("#btn-new")
    cdp.type_text("#chat-input", "held replay probe")
    cdp.click_real("#btn-send")
    first = wait_value(cdp, "document.querySelector('.msg.assistant')?.textContent || ''",
                       "Fixture reply part 1. ", 20)
    check(checks, "held replay: first delta arrived before the replay", bool(first), True, bool(first))
    cdp.click_real(".recent-item a")                    # replaySession bumps CHAT_GEN
    replay = wait_for(cdp, "document.getElementById('transcript').querySelectorAll('.msg').length===2 && "
                           "document.getElementById('transcript').querySelector('.msg.assistant') && "
                           "document.getElementById('transcript').querySelector('.msg.assistant').textContent"
                           ".includes('attention head')", 20)
    time.sleep(2.0)                                     # let the held stream finish
    iso = cdp.eval_json("(()=>JSON.stringify({roles:window.__h.transcriptMsgs(),"
                        "text:document.getElementById('transcript').textContent,"
                        "sid:document.getElementById('session-id').textContent,"
                        "history:MESSAGES}))()")
    check(checks, "held replay: replay owns the transcript; late deltas cannot bleed into it",
          bool(replay) and iso["roles"] == ["msg user", "msg assistant"]
          and iso["sid"] == "fixture-session-1"
          and [m["role"] for m in iso["history"]] == ["user", "assistant"]
          and iso["history"][1]["content"] == "An attention head maps a sequence of query/key/value vectors.",
          ("msg user/msg assistant, fixture-session-1, replay history"), iso)
    check(checks, "held replay: the held probe's reply never reaches the replayed history",
          "Fixture reply part 1." not in iso["text"] and "held replay probe" not in iso["text"],
          "no held-stream text in the replay", iso["text"])
    control(port, {"chat_hold_ms": 0})


def run_sse_matrix(cdp, checks, port):
    """Required SSE frame matrix: thinking_only, error, empty, interrupt, network-abort. Split UTF-8
    and frame boundaries have their own run_split_utf8_proof, because they need a controlled reader."""
    wait_value(cdp, "document.getElementById('btn-send').disabled", False, 20)
    modes = ["thinking_only", "error", "empty", "interrupt", "network-abort"]
    for mode in modes:
        control(port, {"chat_mode": mode})
        cdp.click_real("#btn-new")
        cdp.type_text("#chat-input", f"sse {mode}")
        before = _chat_count(port)
        cdp.click_real("#btn-send")
        wait_value(cdp, "document.getElementById('btn-send').disabled", False, 25)
        reqs = [r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/chat"]
        got = cdp.eval_json("(()=>JSON.stringify({roles:window.__h.transcriptMsgs(),"
                            "text:document.getElementById('transcript').textContent,"
                            "thinking:document.getElementById('thinking').textContent,"
                            "metrics:document.getElementById('metrics').textContent,"
                            "metricsHidden:document.getElementById('metrics').className,"
                            "history:MESSAGES,sid:document.getElementById('session-id').textContent}))()")
        check(checks, f"sse {mode}: one chat request with the production payload",
              len(reqs) == before + 1 and reqs[-1]["body"].get("messages")
              and reqs[-1]["body"]["messages"][-1] == {"role": "user", "content": f"sse {mode}"},
              "POST /api/lab/chat, messages[] ending with the typed turn", reqs[-1]["body"] if reqs else None)
        if mode == "thinking_only":
            check(checks, "sse thinking_only: note says the reply was consumed by thinking",
                  "Reply was consumed by thinking (532 chars" in got["text"]
                  and got["thinking"] == "[step 1] Fixture reasoning trace."
                  and [m["role"] for m in got["history"]] == [], "note + empty history", got)
        elif mode == "error":
            check(checks, "sse error: error frame renders as an err box, partial reply kept",
                  "fixture upstream error" in got["text"] and "partial reply " in got["text"]
                  and [m["role"] for m in got["history"]] == ["user", "assistant"],
                  "err box + partial assistant history", got)
        elif mode == "empty":
            check(checks, "sse empty: no reply leaves no user turn in history",
                  got["metrics"] == "prompt 12 · completion 7 · ttft 110ms · total 420ms"
                  and [m["role"] for m in got["history"]] == [] and got["roles"] == ["msg user", "msg assistant"],
                  "usage metrics, empty history", got)
        elif mode == "network-abort":
            check(checks, "sse network-abort: a broken chunked transfer renders the catch-path error",
                  "chat request failed" in got["text"] and "msg err" in got["roles"]
                  and [m["role"] for m in got["history"]] == [],
                  "err box + empty history (user turn dropped)", got)
        elif mode == "interrupt":
            check(checks, "sse interrupt: EOF without usage keeps only the partial reply",
                  got["text"].count("Fixture reply part 1. ") == 1
                  and "metrics hidden" in got["metricsHidden"]
                  and [m["role"] for m in got["history"]] == ["user", "assistant"],
                  "partial reply, metrics strip hidden", got)
    control(port, {"chat_mode": "ascii"})


# --- split UTF-8: what the page's decoder really received ------------------------------------------
#
# The fixture holds each piece until this harness has seen the decoder consume the previous one, so
# the bytes after a cut do not exist yet when the read before it returns. Every judgement below reads
# the decoder's recorded input, never the cuts the fixture meant to make.

DECODER_PROBE_JS = """
(() => {
  const realDecode = TextDecoder.prototype.decode;
  const probe = { mutation: %s, calls: [], total: 0 };
  window.__labDecoderProbe = probe;
  TextDecoder.prototype.decode = function (input, options) {
    const out = probe.mutation === "ignore-stream"
      ? realDecode.call(this, input)
      : realDecode.call(this, input, options);
    if (input) {
      const view = new Uint8Array(input.buffer || input, input.byteOffset || 0, input.byteLength);
      probe.calls.push({ bytes: Array.from(view), stream: !!(options && options.stream), out });
      probe.total += view.length;
    }
    return out;
  };
})();
"""

SPLIT_SNAPSHOT_JS = """(()=>{const a=document.querySelector('.msg.assistant'),m=document.getElementById('metrics');
  return JSON.stringify({assistant:a?a.textContent:null,thinking:document.getElementById('thinking').textContent,
    metrics:m.classList.contains('hidden')?null:m.textContent,streaming:STREAMING})})()"""

SPLIT_FINAL_JS = """(()=>JSON.stringify({roles:window.__h.transcriptMsgs(),history:MESSAGES,
  sid:document.getElementById('session-id').textContent,
  calls:window.__labDecoderProbe.calls}))()"""

SPLIT_ATTEMPTS = 5


def split_visible_after(prefix: bytes):
    """What the page must show once it has received ``prefix``: only frames whose separator arrived."""
    shown = {"assistant": "", "thinking": "", "metrics": None}
    for frame in prefix.split(b"\n\n")[:-1]:
        obj = json.loads(frame[len(b"data: "):].decode("utf-8"))
        if obj["type"] == "delta":
            shown["assistant"] += obj["content"]
        elif obj["type"] == "thinking":
            shown["thinking"] += obj["content"]
        elif obj["type"] == "usage":
            shown["metrics"] = (f"prompt {obj['prompt_tokens']} · completion {obj['completion_tokens']} · "
                                f"ttft {obj['ttft_ms']}ms · total {obj['total_ms']}ms")
    return shown


def split_delivery_findings(raw: bytes, cuts, calls):
    """Did the decoder really receive partial codepoints and split frames, in its recorded input?"""
    seen = b"".join(bytes(c["bytes"]) for c in calls)
    boundaries, offset = set(), 0
    for c in calls:
        offset += len(c["bytes"])
        boundaries.add(offset)
    boundaries.discard(len(raw))
    interior = [i for i, b in enumerate(raw) if 0x80 <= b <= 0xBF]
    separators = [m.start() + 1 for m in re.finditer(b"\n\n", raw)]
    pending = 0
    if seen == raw:
        decoder = codecs.getincrementaldecoder("utf-8")()
        for c in calls:
            decoder.decode(bytes(c["bytes"]))
            pending += bool(decoder.getstate()[0])
    out = {"bytes_match": seen == raw,
           "chunks": [len(c["bytes"]) for c in calls],
           "missing_cuts": [c for c in cuts if c not in boundaries],
           "codepoint_splits_missing": [i for i in interior if i not in boundaries],
           "separator_splits_missing": [i for i in separators if i not in boundaries],
           "chunks_ending_mid_codepoint": pending,
           "continuation_bytes": len(interior)}
    out["ok"] = (out["bytes_match"] and bool(interior) and not out["missing_cuts"]
                 and not out["codepoint_splits_missing"] and not out["separator_splits_missing"]
                 and pending == len(interior))
    return out


def split_decoder_findings(raw: bytes, calls):
    """Did the production decoder call stream, and did what it returned add up to the real text?"""
    decoded = "".join(c["out"] for c in calls)
    out = {"all_calls_stream_true": bool(calls) and all(c["stream"] for c in calls),
           "output_matches": decoded == raw.decode("utf-8"),
           "replacement_chars": decoded.count("�")}
    out["ok"] = out["all_calls_stream_true"] and out["output_matches"] and not out["replacement_chars"]
    return out


def split_render_findings(raw: bytes, steps, final):
    """Did the page show only complete frames at each boundary, and the whole reply at the end?"""
    done = split_visible_after(raw)
    wrong_steps = []
    for step in steps:
        want = split_visible_after(raw[:step["end"]])
        got = step.get("snapshot") or {}
        if (step["seen"] != step["end"]
                or any(got.get(k) != v for k, v in want.items())):
            wrong_steps.append({"end": step["end"], "seen": step["seen"], "want": want, "got": got})
    last = final.get("snapshot") or {}
    out = {"final_text_ok": (last.get("assistant") == done["assistant"]
                             and last.get("thinking") == done["thinking"]
                             and last.get("metrics") == done["metrics"]),
           "history_ok": (final.get("history") and [m["role"] for m in final["history"]] == ["user", "assistant"]
                          and final["history"][1]["content"] == done["assistant"]),
           "roles_ok": final.get("roles") == ["msg user", "msg assistant"],
           "session_ok": final.get("sid") == "fixture-session-1",
           "wrong_steps": wrong_steps}
    out["ok"] = bool(out["final_text_ok"] and out["history_ok"] and out["roles_ok"]
                     and out["session_ok"] and not wrong_steps)
    return out


def split_acceptance(raw: bytes, cuts, steps, final):
    """The acceptance verdict for one attempt, from observed bytes and observed page state only."""
    calls = final.get("calls") or []
    delivery = split_delivery_findings(raw, cuts, calls)
    decoder = split_decoder_findings(raw, calls)
    render = split_render_findings(raw, steps, final)
    return {"accepted": delivery["ok"] and decoder["ok"] and render["ok"],
            "delivery": delivery, "decoder": decoder, "render": render}


def split_attempt(cdp, port, label):
    """One real chat through the real page; each piece is released only after the decoder saw the last."""
    wait_value(cdp, "document.getElementById('btn-send').disabled", False, 20)
    seq_before = fixture_chat_raw(port)["seq"]
    posts_before = _chat_count(port)
    cdp.click_real("#btn-new")
    cdp.eval("window.__labDecoderProbe.calls=[];window.__labDecoderProbe.total=0;")
    cdp.type_text("#chat-input", label)
    if not click_proven(cdp, "#btn-send", port, "/api/lab/chat"):
        return {"sent": False}
    deadline = time.time() + 10
    plan = fixture_chat_raw(port)
    while plan["seq"] <= seq_before and time.time() < deadline:
        time.sleep(0.01)
        plan = fixture_chat_raw(port)
    raw, cuts = base64.b64decode(plan["raw_b64"]), plan["cuts"]

    steps = []
    for end in [*cuts, len(raw)]:
        deadline = time.time() + 10
        seen = cdp.eval("window.__labDecoderProbe.total")
        while seen < end and time.time() < deadline:
            time.sleep(0.005)
            seen = cdp.eval("window.__labDecoderProbe.total")
        steps.append({"end": end, "seen": seen, "snapshot": cdp.eval_json(SPLIT_SNAPSHOT_JS)})
        if end < len(raw):
            urllib.request.urlopen(urllib.request.Request(
                f"http://127.0.0.1:{port}/fixture/split_release", data=b"{}", method="POST"),
                timeout=10).read()
    wait_value(cdp, "STREAMING", False, 25)
    final = cdp.eval_json(SPLIT_FINAL_JS)
    final["snapshot"] = cdp.eval_json(SPLIT_SNAPSHOT_JS)
    verdict = split_acceptance(raw, cuts, steps, final)
    posts = [r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/chat"]
    barrier = fixture_chat_raw(port)
    return {"sent": True, "label": label, "raw_b64": plan["raw_b64"], "cuts": cuts, "steps": steps,
            "final": final, "verdict": verdict,
            "post_count": len(posts) - posts_before,
            "last_message": (posts[-1]["body"].get("messages") or [None])[-1] if posts else None,
            "barrier": {k: barrier[k] for k in ("delivery", "pieces_sent", "releases", "barrier_timeout")}}


def split_variant(name, attempts, decoder_mutation=None, lab_js_mutation=None, delivery="barrier"):
    """Run a variant in its own fixture and browser, so a mutation can never reach another variant."""
    fixture, port = start_fixture("sse-matrix", lab_js_mutation)
    chrome, ws_url = start_chrome(1920, 1080)
    cdp = CDP(ws_url)
    try:
        for domain in ("Page", "Runtime", "Log", "Network"):
            cdp.send(f"{domain}.enable")
        cdp.send("Page.addScriptToEvaluateOnNewDocument",
                 {"source": DECODER_PROBE_JS % json.dumps(decoder_mutation)})
        cdp.send("Page.navigate", {"url": f"http://127.0.0.1:{port}/lab"})
        booted = wait_for(cdp, "document.readyState==='complete' && !!window.LabTelemetry && "
                               "typeof readSSE==='function' && !!window.__labDecoderProbe", 30)
        if not booted:
            return {"variant": name, "booted": False, "attempts": [], "errors": cdp.errors()}
        cdp.eval(HELPERS_JS)
        control(port, {"chat_mode": "split-utf8", "split_delivery": delivery})
        rows = [split_attempt(cdp, port, f"split {name} attempt {i + 1}") for i in range(attempts)]
        return {"variant": name, "booted": True, "decoder_mutation": decoder_mutation,
                "lab_js_mutation": lab_js_mutation, "delivery": delivery,
                "read_sse": cdp.eval("readSSE.toString()"), "attempts": rows, "errors": cdp.errors()}
    finally:
        cdp.close()
        chrome.terminate()
        chrome.wait(timeout=10)
        fixture.terminate()
        fixture.wait(timeout=10)


def run_split_utf8_proof(checks, out_dir):
    """Real controller accepted every time; each broken variant rejected every time, for its own reason."""
    real = split_variant("real-controller", SPLIT_ATTEMPTS)
    ignored = split_variant("decoder-ignores-stream", SPLIT_ATTEMPTS, decoder_mutation="ignore-stream")
    removed = split_variant("lab-js-drops-stream", SPLIT_ATTEMPTS, lab_js_mutation="no-stream")
    tail = split_variant("lab-js-drops-frame-tail", SPLIT_ATTEMPTS, lab_js_mutation="drop-frame-tail")
    merged = split_variant("coalesced-with-broken-decoder", SPLIT_ATTEMPTS,
                           decoder_mutation="ignore-stream", delivery="coalesced")
    variants = [real, ignored, removed, tail, merged]
    (out_dir / "split_utf8_proof.json").write_text(json.dumps(variants, indent=1, ensure_ascii=False))

    for v in variants:
        check(checks, f"split {v['variant']}: page booted and all {SPLIT_ATTEMPTS} chats were sent",
              v.get("booted") and len(v["attempts"]) == SPLIT_ATTEMPTS and all(a["sent"] for a in v["attempts"]),
              SPLIT_ATTEMPTS, [a.get("sent") for a in v["attempts"]])
        check(checks, f"split {v['variant']}: no console/page/network errors", not v["errors"], [], v["errors"])
    if not all(v.get("booted") and all(a["sent"] for a in v["attempts"]) for v in variants):
        return

    check(checks, "split real-controller: served readSSE really passes stream:true",
          "{ stream: true }" in real["read_sse"], "{ stream: true }", real["read_sse"])
    check(checks, "split lab-js-drops-stream: served readSSE really lost stream:true",
          "stream" not in removed["read_sse"].split("dec.decode(")[1].split(")")[0],
          "dec.decode(value)", removed["read_sse"])

    for number, a in enumerate(real["attempts"], 1):
        v = a["verdict"]
        n = len(a["cuts"])
        tag = f"split real-controller #{number}"
        check(checks, f"{tag}: one chat request with the production payload",
              a["post_count"] == 1 and a["last_message"] == {"role": "user", "content": a["label"]},
              "one POST ending with the typed turn", (a["post_count"], a["last_message"]))
        check(checks, f"{tag}: the barrier ran piece by piece",
              a["barrier"] == {"delivery": "barrier", "pieces_sent": n + 1, "releases": n, "barrier_timeout": False},
              f"{n + 1} pieces, {n} releases, no timeout", a["barrier"])
        check(checks, f"{tag}: the decoder received every partial codepoint and split separator",
              v["delivery"]["ok"], "all boundaries in the decoder's own input", v["delivery"])
        check(checks, f"{tag}: real decoder, stream:true, no replacement characters",
              v["decoder"]["ok"], "stream:true on every call, exact text", v["decoder"])
        check(checks, f"{tag}: no partial frame shown at any boundary; transcript, thinking, metrics and history whole",
              v["render"]["ok"], "only complete frames at each step", v["render"])

    for variant in (ignored, removed):
        for number, a in enumerate(variant["attempts"], 1):
            v = a["verdict"]
            tag = f"split {variant['variant']} #{number}"
            check(checks, f"{tag}: partial codepoints really reached the broken decoder",
                  v["delivery"]["ok"], "delivery proof holds", v["delivery"])
            check(checks, f"{tag}: the acceptance rejects it because the decoder output is corrupted",
                  not v["accepted"] and not v["decoder"]["ok"] and v["decoder"]["replacement_chars"] > 0
                  and not v["render"]["final_text_ok"],
                  "rejected, U+FFFD in output", {"accepted": v["accepted"], "decoder": v["decoder"],
                                                  "final": a["final"]["snapshot"]})

    check(checks, "split lab-js-drops-frame-tail: served readSSE really discards the buffered tail",
          "buf.slice(sep + 2)" not in tail["read_sse"], "no buf.slice(sep + 2)", tail["read_sse"])
    for number, a in enumerate(tail["attempts"], 1):
        v = a["verdict"]
        tag = f"split lab-js-drops-frame-tail #{number}"
        check(checks, f"{tag}: the frame split really reached the reader and the decoder stayed correct",
              v["delivery"]["ok"] and v["decoder"]["ok"], "delivery and decoder proofs hold",
              {"delivery": v["delivery"], "decoder": v["decoder"]})
        check(checks, f"{tag}: the acceptance rejects it because the next frame's start is lost",
              not v["accepted"] and not v["render"]["final_text_ok"] and not v["render"]["ok"],
              "rejected on rendered frames", {"accepted": v["accepted"], "final": a["final"]["snapshot"]})

    for number, a in enumerate(merged["attempts"], 1):
        v = a["verdict"]
        tag = f"split coalesced-with-broken-decoder #{number}"
        check(checks, f"{tag}: the final text alone would pass (the false pass this proof closes)",
              v["render"]["final_text_ok"] and v["decoder"]["replacement_chars"] == 0,
              "correct text despite a broken decoder", a["final"]["snapshot"])
        check(checks, f"{tag}: the acceptance rejects it because no partial codepoint was delivered",
              not v["accepted"] and not v["delivery"]["ok"] and v["delivery"]["chunks_ending_mid_codepoint"] == 0,
              "rejected on delivery", {"accepted": v["accepted"], "delivery": v["delivery"]})

    print("split-utf8 proof: " + "; ".join(
        f"{v['variant']} accepted {sum(a['verdict']['accepted'] for a in v['attempts'])}/{len(v['attempts'])}"
        for v in variants))


def run_lifecycle_errors(cdp, checks, port):
    """Delayed/error Stop/Switch/Thinking: request payloads, pending state released, THINK_BUSY cleared."""
    control(port, {"stop_delay_ms": 800, "stop_error": "fixture stop refused"})
    stop_before = len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/stop"])
    fired = click_proven(cdp, "#btn-stop", port, "/api/lab/stop")
    time.sleep(0.25)
    pending = cdp.eval_json("(()=>JSON.stringify({disabled:document.getElementById('btn-stop').disabled,"
                            "status:document.getElementById('op-status').textContent}))()")
    check(checks, "lifecycle stop delay: pending state is held while the request is in flight",
          fired and pending["disabled"] is True and pending["status"] == "stopping…",
          ("click reached fixture, disabled, stopping…"), (fired, pending))
    wait_for(cdp, "document.getElementById('op-status').textContent.includes('fixture stop refused')", 20)
    wait_value(cdp, "document.getElementById('btn-stop').disabled", False, 20)
    stop_req = [r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/stop"]
    check(checks, "lifecycle stop error: one request, err status, pending button released",
          len(stop_req) == stop_before + 1 and "err" in cdp.eval("document.getElementById('op-status').className")
          and cdp.eval("document.getElementById('btn-stop').disabled") is False,
          "1 POST, err, button enabled", (len(stop_req), cdp.eval("document.getElementById('btn-stop').disabled")))
    control(port, {"stop_delay_ms": 0, "stop_error": None})
    control(port, {"stop_http_error": 409})
    fired = click_proven(cdp, "#btn-stop", port, "/api/lab/stop")
    wait_for(cdp, "document.getElementById('op-status').textContent.includes('HTTP 409')", 20)
    wait_value(cdp, "document.getElementById('btn-stop').disabled", False, 20)
    http = cdp.eval_json("(()=>JSON.stringify({status:document.getElementById('op-status').textContent,"
                          "cls:document.getElementById('op-status').className}))()")
    check(checks, "lifecycle stop HTTP failure: 409 detail surfaces as err status, button released",
          fired and http["status"] == "fixture stop HTTP failure" and "err" in http["cls"],
          ("fixture stop HTTP failure", "err"), http)
    control(port, {"stop_http_error": None})

    # Switch to the non-fitting candidate fixture-b with a delayed, failing fixture answer
    control(port, {"switch_delay_ms": 800, "switch_error": "fixture switch refused"})
    cdp.click_real("#model-select")
    cdp.key("ArrowDown", "ArrowDown", vk=40)
    time.sleep(0.5)
    switch_before = len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/switch"])
    fired = click_proven(cdp, "#btn-switch", port, "/api/lab/switch")
    wait_for(cdp, "document.getElementById('op-status').textContent.includes('fixture switch refused')", 20)
    wait_value(cdp, "document.getElementById('btn-switch').disabled", False, 20)
    switch_req = [r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/switch"]
    # fixture-b is unavailable, so refreshStatus correctly leaves Switch disabled — pending is
    # released (err shown, no stuck "switching…" pulse); assert the status-derived state.
    switch_state = cdp.eval_json("(()=>JSON.stringify({cls:document.getElementById('op-status').className,"
                                 "disabled:document.getElementById('btn-switch').disabled,"
                                 "pulse:document.getElementById('pulse-label').textContent}))()")
    check(checks, "lifecycle switch error: one request with model_id, err status, status-derived button state",
          fired and len(switch_req) == switch_before + 1 and switch_req[-1]["body"] == {"model_id": "fixture-b"}
          and "err" in switch_state["cls"] and switch_state["disabled"] is True,
          ("{model_id:fixture-b}", "err, disabled (unavailable candidate)"),
          (switch_req[-1]["body"] if switch_req else None, switch_state))
    # Switch is disabled while the selected candidate is unavailable: reselect the available model
    # so the HTTP-failure click can actually fire.
    cdp.click_real("#model-select")
    cdp.key("ArrowUp", "ArrowUp", vk=38)
    cdp.key("Escape", "Escape", vk=27)
    time.sleep(0.4)
    control(port, {"switch_http_error": 503})
    sw_before = len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/switch"])
    fired = click_proven(cdp, "#btn-switch", port, "/api/lab/switch")
    wait_for(cdp, "document.getElementById('op-status').textContent.includes('fixture switch HTTP failure')", 20)
    wait_value(cdp, "document.getElementById('btn-switch').disabled", False, 20)
    sw_http = cdp.eval_json("(()=>JSON.stringify({status:document.getElementById('op-status').textContent,"
                            "cls:document.getElementById('op-status').className}))()")
    check(checks, "lifecycle switch HTTP failure: 503 detail surfaces as err status, button released",
          fired and sw_http["status"] == "fixture switch HTTP failure" and "err" in sw_http["cls"]
          and len([r for r in fixture_requests(port) if r["method"] == "POST"
                   and r["path"] == "/api/lab/switch"]) == sw_before + 1,
          ("fixture switch HTTP failure", "err"), sw_http)
    control(port, {"switch_http_error": None})
    control(port, {"switch_delay_ms": 0, "switch_error": None})

    # Thinking relaunch fails: THINK_BUSY must be cleared in finally, button handed back
    control(port, {"think_delay_ms": 800, "think_error": "fixture thinking relaunch refused"})
    think_before = len([r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/thinking"])
    fired = click_proven(cdp, "#btn-think", port, "/api/lab/thinking")
    wait_for(cdp, "document.getElementById('op-status').textContent.includes('fixture thinking relaunch refused')", 20)
    wait_value(cdp, "document.getElementById('think-state').textContent", "ON", 20)
    wait_value(cdp, "document.getElementById('btn-think').disabled", False, 20)
    think_req = [r for r in fixture_requests(port) if r["method"] == "POST" and r["path"] == "/api/lab/thinking"]
    state = cdp.eval_json("(()=>JSON.stringify({disabled:document.getElementById('btn-think').disabled,"
                          "aria:document.getElementById('btn-think').getAttribute('aria-pressed'),"
                          "label:document.getElementById('think-state').textContent}))()")
    check(checks, "lifecycle thinking error: payload {on:false}, THINK_BUSY cleared, button handed back",
          fired and len(think_req) == think_before + 1 and think_req[-1]["body"] == {"on": False}
          and state["disabled"] is False and state["aria"] == "true" and state["label"] == "ON",
          ("{on:false}", "button enabled, aria true, ON"), (think_req[-1]["body"] if think_req else None, state))
    control(port, {"think_http_error": 500})
    think_http_before = len([r for r in fixture_requests(port)
                            if r["method"] == "POST" and r["path"] == "/api/lab/thinking"])
    fired = click_proven(cdp, "#btn-think", port, "/api/lab/thinking")
    wait_for(cdp, "document.getElementById('op-status').textContent.includes('thinking toggle failed (500)')", 20)
    wait_value(cdp, "document.getElementById('btn-think').disabled", False, 20)
    http_t = cdp.eval_json("(()=>JSON.stringify({status:document.getElementById('op-status').textContent,"
                           "disabled:document.getElementById('btn-think').disabled}))()")
    check(checks, "lifecycle thinking HTTP failure: 500 detail surfaces, THINK_BUSY cleared",
          fired and http_t["status"] == "fixture thinking HTTP failure" and http_t["disabled"] is False
          and len([r for r in fixture_requests(port) if r["method"] == "POST"
                   and r["path"] == "/api/lab/thinking"]) == think_http_before + 1,
          ("fixture thinking HTTP failure, button enabled"), http_t)
    control(port, {"think_http_error": None})
    control(port, {"think_delay_ms": 0, "think_error": None})


def run_geometry(cdp):
    out = {}
    sizes = {"1920x1080": (1920, 1080, False), "1366x768": (1366, 768, False),
             "390x844": (390, 844, True), "2560x1440": (2560, 1440, False)}
    for name, (w, h, mobile) in sizes.items():
        cdp.send("Emulation.setDeviceMetricsOverride", {"width": w, "height": h, "deviceScaleFactor": 1,
                                                        "mobile": mobile})
        time.sleep(0.3)
        probe = cdp.eval_json(
            "(()=>{const h=window.__h;const sb=h.rect(document.querySelector('.sidebar'));"
            "const main=h.rect(document.querySelector('.main'));"
            "const tr=h.rect(document.getElementById('transcript'));"
            "const comp=h.rect(document.getElementById('chat-form'));"
            "const dock=h.rect(document.querySelector('.workbench-dock'));"
            "return JSON.stringify({innerWidth:window.innerWidth,innerHeight:window.innerHeight,"
            "scrollWidth:document.documentElement.scrollWidth,"
            "scrollHeight:document.documentElement.scrollHeight,"
            "stacked:window.innerWidth<860,"
            "sidebar:{left:sb.left,width:sb.width},main:{left:main.left,width:main.width},"
            "transcript:{left:tr.left,width:tr.width,height:tr.height},"
            "composer:{left:comp.left,width:comp.width,bottom:comp.bottom,height:comp.height},"
            "dock:{left:dock.left,width:dock.width}})})()")
        out[name] = probe
    cdp.send("Emulation.clearDeviceMetricsOverride")
    return out


def rnd(x):
    return int(round(x))


def main():
    ap = argparse.ArgumentParser(description="LLM Lab real-browser harness")
    ap.add_argument("--scenario", default="ready",
                    choices=["ready", "offline", "empty-models", "missing-fields", "delayed-models",
                             "status-error", "status-recovery", "held-replay",
                             "sse-matrix", "lifecycle-errors", "models-network-error"])
    ap.add_argument("--out", required=True, help="results dir (checks.json/requests.json/geometry.json/screenshots)")
    args = ap.parse_args()
    if CHROME is None:
        print("no google-chrome/chromium on PATH — harness cannot run")
        return 2
    ok = run(args.scenario, Path(args.out))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
