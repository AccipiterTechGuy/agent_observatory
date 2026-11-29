#!/usr/bin/env python3
"""Deterministic HTTP fixture for the REAL LLM Lab frontend (``/lab``).

Serves the run worktree's own ``llm_lab/frontend/lab.html`` and ``frontend/assets/*`` over an
OS-assigned loopback port and owns every ``/api/lab/*`` answer. It deliberately does NOT import
the observatory app, its startup hooks, or a real model server: chat/status are fixture state.

Usage (from ``agent_observatory/``):

    python3 tests/lab_frontend_v2/fixture_server.py --scenario ready --port 0
    # prints "LISTENING <port>" once bound; Ctrl-C / SIGTERM to stop.

Scenarios: ``ready`` (default), ``offline``, ``empty-models``, ``missing-fields``, ``delayed-models``,
``status-error``, ``status-recovery``, ``held-replay``, ``sse-matrix``, ``lifecycle-errors``,
``models-network-error``.
Fixture-only control (not part of the product API):

    POST /fixture/control  {"chat_hold_ms": 1500, "start_error": "...", "models_delay_ms": 500}
    GET  /fixture/requests -> {"requests": [{method, path, body}, ...]}
    POST /fixture/split_release -> lets a held ``split-utf8`` chat write its next byte piece
    GET  /fixture/chat_raw -> the planned ``split-utf8`` bytes, cuts and barrier counters

A ``split-utf8`` chat writes one piece and then WAITS for ``/fixture/split_release`` (30 s, then it
closes the stream), so a browser driven by hand stalls after the first piece unless something
releases it. ``{"split_delivery": "coalesced"}`` sends the same bytes in one write with no wait.

``--lab-js-mutation no-stream|drop-frame-tail`` serves ``lab.js`` with a known bug, in memory only.
It exists so the harness can prove its split test fails on a broken controller; the file on disk
is never touched and no other mode applies it.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]          # agent_observatory/
FRONTEND = ROOT / "llm_lab" / "frontend"
ASSETS = FRONTEND / "assets"
LOGO = ROOT / "static" / "holo-army.png"

FIXTURE_MODELS = [
    {
        "id": "fixture-a", "name": "Fixture Model A", "params": "8B", "quant": "INT4",
        "vram_mib": 16000, "recommended_ctx": 8192, "recommended_kv_quant": "q8_0",
        "port": 8090, "reasoning_format": "", "notes": "fixture row (deterministic) <script>alert(1)</script> &amp; <b>bold</b>",
        "is_default": True, "available": True, "registry_available": True,
        "active": True, "path_exists": True, "path": "/fixture/a.gguf",
        "engine": "llama.cpp", "supports_tools": True, "supports_vision": False,
    },
    {
        "id": "fixture-b", "name": "Fixture Model B", "params": "27B", "quant": "INT4",
        "vram_mib": 21000, "recommended_ctx": 4096, "recommended_kv_quant": "",
        "port": 8091, "reasoning_format": "deepseek", "notes": "",
        "is_default": False, "available": False, "registry_available": True,
        "active": False, "path_exists": False, "path": "/fixture/missing.gguf",
        "engine": "vllm", "supports_tools": False, "supports_vision": True,
    },
    {
        "id": "fixture-long", "name": "Fixture Long Name — Qwen3.x MoE 128 layers (Q4_K_M) example row",
        "params": "128B MoE", "quant": "Q4_K_M", "vram_mib": 30000, "recommended_ctx": 16384,
        "recommended_kv_quant": "q4_0", "port": 8092, "reasoning_format": "",
        "notes": "long fixture label: the operator must see every name whole",
        "is_default": False, "available": False, "registry_available": False,
        "active": False, "path_exists": False, "path": "/fixture/long.gguf",
        "engine": "llama.cpp", "supports_tools": False, "supports_vision": False,
    },
    {
        # Real registry ids reach 33 characters: the Model spec header must survive this one.
        "id": "fixture-identifier-of-33-chars-xx", "name": "Fixture Identifier Row", "params": "35B",
        "quant": "Q4_K_M", "vram_mib": 20000, "recommended_ctx": 8192, "recommended_kv_quant": "",
        "port": 8093, "reasoning_format": "", "notes": "fixture row whose id is as long as the longest real one",
        "is_default": False, "available": True, "registry_available": True,
        "active": False, "path_exists": True, "path": "/fixture/identifier.gguf",
        "engine": "llama.cpp", "supports_tools": True, "supports_vision": False,
    },
    {
        "id": "fixture-notes", "name": "Fixture Notes Row", "params": "12B", "quant": "Q8_0",
        "vram_mib": 9000, "recommended_ctx": 4096, "recommended_kv_quant": "q8_0", "port": 8094,
        "reasoning_format": "deepseek",
        "notes": ("fixture notes long enough to wrap across many lines of the sidebar: they must stay "
                  "readable in their own box, and when they run past the height cap the box scrolls "
                  "instead of pushing the engine buttons and every card below out of reach. A real "
                  "registry note can run this long when it records the engine flags, the quantization "
                  "history and the reasons a model was kept, so the box has to hold all of it."),
        "is_default": False, "available": True, "registry_available": True,
        "active": False, "path_exists": True, "path": "/fixture/notes.gguf",
        "engine": "vllm", "supports_tools": True, "supports_vision": True,
    },
]

FIXTURE_STATUS_READY = {
    "running": True, "ready": True, "active_model_id": "fixture-a", "pid": 4242,
    "port": 8090, "vram_free_mib": 18000, "vram_total_mib": 24576, "thinking": True,
}
READY_SCENARIOS = ("ready", "status-recovery", "held-replay", "sse-matrix", "lifecycle-errors",
                   "models-network-error")

FIXTURE_STATUS_OFFLINE = {
    "running": False, "ready": False, "active_model_id": None, "pid": None,
    "port": None, "vram_free_mib": 24000, "vram_total_mib": 24576, "thinking": False,
}

FIXTURE_PRESETS = {
    "buckets": [
        {"id": "fixture-core", "name": "Fixture core", "questions": [
            {"id": "q1", "title": "Explain an attention head", "prompt": "Explain how a transformer attention head works."},
            {"id": "q2", "title": "Summarise a log", "prompt": "Summarise this log."},
        ]},
        {"id": "fixture-extra", "name": "Fixture extra", "questions": [
            {"id": "q3", "title": "Compare engines", "prompt": "Compare llama.cpp and vLLM."},
        ]},
    ]
}

FIXTURE_SESSIONS = [
    {"id": "fixture-session-1", "ts": 1700000001.0, "title": "fixture chat 1"},
    {"id": "fixture-session-2", "ts": 1700000002.0, "title": "fixture chat 2"},
]

FIXTURE_EVENTS = [
    {"role": "user", "content": "Explain how a transformer attention head works."},
    {"role": "assistant", "content": "An attention head maps a sequence of query/key/value vectors."},
]

CHAT_DELTAS = ["Fixture reply part 1. ", "Part 2 streams ", "to the transcript."]
CHAT_THINKING = "[step 1] Fixture reasoning trace."
CHAT_USAGE = {"prompt_tokens": 12, "completion_tokens": 7, "ttft_ms": 110, "total_ms": 420}

# split-utf8: 2-, 3- and 4-byte codepoints in both a reasoning frame and a content frame.
SPLIT_UTF8_THINKING = "pensée 🧠"
SPLIT_UTF8_REPLY = "réponse — 🌊 fin"
SPLIT_BARRIER_TIMEOUT_S = 30.0

LAB_JS_MUTATIONS = {
    "no-stream": ("dec.decode(value, { stream: true })", "dec.decode(value)"),
    "drop-frame-tail": ("buf = buf.slice(sep + 2);", 'buf = "";'),
}


def _sse(obj) -> bytes:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode()


def split_utf8_plan():
    """The exact bytes of a ``split-utf8`` reply and every offset it is cut at: before each UTF-8
    continuation byte (so every interior position of every codepoint is a boundary) and between the
    two newlines of each frame separator (so the next piece carries the end of one frame and the
    start of the next)."""
    raw = (_sse({"type": "thinking", "content": SPLIT_UTF8_THINKING})
           + _sse({"type": "delta", "content": SPLIT_UTF8_REPLY})
           + _sse({"type": "usage", **CHAT_USAGE}))
    cuts = {i for i, b in enumerate(raw) if 0x80 <= b <= 0xBF}
    sep = raw.find(b"\n\n")
    while sep >= 0:
        cuts.add(sep + 1)
        sep = raw.find(b"\n\n", sep + 2)
    return raw, sorted(cuts)


class FixtureState:
    def __init__(self, scenario: str):
        self.scenario = scenario
        self.chat_hold_ms = 0
        self.chat_mode = "ascii"
        self.split_delivery = "barrier"                 # barrier | coalesced (negative control)
        self.split_gate = threading.Semaphore(0)
        self.split = {"seq": 0, "raw": b"", "cuts": [], "delivery": None, "pieces_sent": 0,
                      "releases": 0, "barrier_timeout": False}
        self.lab_js_mutation = None
        self.stop_http_error = None
        self.switch_http_error = None
        self.think_http_error = None
        self.start_error = None
        self.stop_error = None
        self.switch_error = None
        self.think_error = None
        self.stop_delay_ms = 0
        self.switch_delay_ms = 0
        self.think_delay_ms = 0
        self.models_delay_ms = 0
        self.models_abort = False
        self.status_override = None
        self.status_error = scenario == "status-error"
        self.requests: list[dict] = []
        self.lock = threading.Lock()

    def record(self, method, path, body):
        with self.lock:
            self.requests.append({"method": method, "path": path, "body": body})


def _models(state: FixtureState):
    if state.models_delay_ms:
        time.sleep(state.models_delay_ms / 1000.0)
    if state.scenario == "empty-models":
        return {"models": [], "active_model_id": None, "default_model_id": None}
    if state.scenario == "missing-fields":
        # registry rows that forgot every optional field: the page must stay usable
        return {"models": [{"id": "fixture-min"}], "active_model_id": None, "default_model_id": None}
    rows = [dict(m) for m in FIXTURE_MODELS]
    active = "fixture-a" if state.scenario in READY_SCENARIOS else None
    for m in rows:
        m["active"] = m["id"] == active
    return {"models": rows, "active_model_id": active, "default_model_id": "fixture-a"}


def _status(state: FixtureState):
    if state.status_error:
        return None
    if state.status_override is not None:
        return dict(state.status_override)
    if state.scenario in READY_SCENARIOS:
        return dict(FIXTURE_STATUS_READY)
    return dict(FIXTURE_STATUS_OFFLINE)


def _json(handler, status, obj, headers=None):
    payload = json.dumps(obj).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(payload)))
    for k, v in (headers or {}):
        handler.send_header(k, v)
    handler.end_headers()
    handler.wfile.write(payload)


def _file(handler, path: Path, mime):
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        _json(handler, 404, {"detail": f"missing {path.name}"})
        return
    handler.send_response(200)
    handler.send_header("Content-Type", mime)
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def _mutated_lab_js(handler, path: Path, mime, mutation):
    """Serve lab.js with a test mutation applied in memory. A mutation whose target has gone is a
    500, so a renamed line fails the negative control loudly instead of serving the real code."""
    old, new = LAB_JS_MUTATIONS[mutation]
    source = path.read_text(encoding="utf-8")
    if old not in source:
        _json(handler, 500, {"detail": f"mutation target not found: {old}"})
        return
    data = source.replace(old, new).encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", mime)
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def _chat(handler, state: FixtureState, body: dict):
    """Deterministic SSE chat. ``chat_mode`` selects the frame matrix the harness must prove:
    ascii (thinking/deltas/usage), split-utf8 (multibyte text cut across byte/frame boundaries, one
    piece per barrier release), thinking_only, error, empty (usage only), interrupt (one delta then
    EOF with no usage)."""
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("X-Session-Id", "fixture-session-1")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Connection", "close")          # SSE ends at EOF: the reader must see done
    if (state.chat_mode or "ascii") == "network-abort":
        handler.send_header("Transfer-Encoding", "chunked")
    handler.end_headers()

    mode = state.chat_mode or "ascii"

    def frame(obj):
        handler.wfile.write(f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode())
        handler.wfile.flush()

    if mode == "split-utf8":
        # A server sleep cannot decide what one browser read returns: the kernel and Chrome merge
        # neighbouring writes. So each piece waits until the harness has seen the page's decoder
        # consume the one before it. The next bytes do not exist yet, so no read can span a cut.
        raw, cuts = split_utf8_plan()
        handler.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        gate = threading.Semaphore(0)
        with state.lock:
            state.split_gate = gate
            state.split = {"seq": state.split["seq"] + 1, "raw": raw, "cuts": cuts,
                           "delivery": state.split_delivery, "pieces_sent": 0, "releases": 0,
                           "barrier_timeout": False}
        run = state.split
        if state.split_delivery == "coalesced":         # negative control: everything in one write
            handler.wfile.write(raw)
            handler.wfile.flush()
            run["pieces_sent"] = 1
        else:
            edges = [0, *cuts, len(raw)]
            for index, (start, end) in enumerate(zip(edges, edges[1:])):
                handler.wfile.write(raw[start:end])
                handler.wfile.flush()
                run["pieces_sent"] = index + 1
                if end == len(raw):
                    break
                if not gate.acquire(timeout=SPLIT_BARRIER_TIMEOUT_S):
                    run["barrier_timeout"] = True
                    break
        handler.close_connection = True
        return

    if mode == "network-abort":
        # A genuine broken framed transfer: chunked encoding announces more bytes than sent, then
        # EOF. Chrome reports a network failure, so the controller's catch path must clean up.
        handler.wfile.write(b"40\r\n")
        handler.wfile.write(b"data: {\"type\":\"delta\",\"content\":\"ab\"}\r\n")
        handler.wfile.flush()
        handler.close_connection = True                 # no final chunk / no usage
        return

    if mode == "thinking_only":
        frame({"type": "thinking", "content": CHAT_THINKING})
        frame({"type": "thinking_only", "thinking_chars": 532, "hit_max_tokens": False})
        handler.close_connection = True
        return

    if mode == "error":
        frame({"type": "delta", "content": "partial reply "})
        frame({"type": "error", "message": "fixture upstream error"})
        handler.close_connection = True
        return

    if mode == "empty":
        frame({"type": "usage", **CHAT_USAGE})
        handler.close_connection = True
        return

    if mode == "interrupt":
        frame({"type": "delta", "content": CHAT_DELTAS[0]})
        handler.close_connection = True                  # EOF with no usage: partial reply only
        return

    frame({"type": "thinking", "content": CHAT_THINKING})
    frame({"type": "delta", "content": CHAT_DELTAS[0]})
    if state.chat_hold_ms:
        time.sleep(state.chat_hold_ms / 1000.0)          # held barrier for session isolation
    frame({"type": "delta", "content": CHAT_DELTAS[1]})
    frame({"type": "delta", "content": CHAT_DELTAS[2]})
    frame({"type": "usage", **CHAT_USAGE})
    handler.close_connection = True                       # EOF ends the stream


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: FixtureState = None

    def log_message(self, *args):                        # quiet: harness owns the console log
        pass

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            return {}

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        state = self.state
        state.record("GET", path, None)
        if path == "/lab":
            _file(self, FRONTEND / "lab.html", "text/html; charset=utf-8")
            return
        if path.startswith("/lab/assets/"):
            rel = path[len("/lab/assets/"):]
            resolved = (ASSETS / rel).resolve()
            if resolved.parent != ASSETS.resolve() or not resolved.is_file():
                _json(self, 404, {"detail": f"asset not found: {rel}"})
                return
            mime = ("text/css; charset=utf-8" if rel.endswith(".css")
                    else "application/javascript; charset=utf-8")
            if rel == "lab.js" and state.lab_js_mutation:
                _mutated_lab_js(self, resolved, mime, state.lab_js_mutation)
                return
            _file(self, resolved, mime)
            return
        if path == "/static/holo-army.png":
            _file(self, LOGO, "image/png")
            return
        if path == "/favicon.ico":
            # Chrome requests the favicon itself; an empty 404 shows up as a console error
            _file(self, ROOT / "static" / "favicon.png", "image/png")
            return
        if path == "/api/lab/models":
            if state.models_abort:                   # no response at all: a network-level failure
                self.close_connection = True
                return
            t0 = time.monotonic()
            out = _models(state)                     # applies models_delay_ms inside the handler
            with state.lock:                             # stamp the models request itself, not the last one
                for row in reversed(state.requests):
                    if row["method"] == "GET" and row["path"] == "/api/lab/models":
                        row["duration_ms"] = int((time.monotonic() - t0) * 1000)
                        break
            _json(self, 200, out)
            return
        if path == "/api/lab/status":
            st = _status(state)
            if st is None:
                _json(self, 500, {"detail": "fixture status error"})
            else:
                _json(self, 200, st)
            return
        if path == "/api/lab/presets":
            _json(self, 200, dict(FIXTURE_PRESETS))
            return
        if path == "/api/lab/runs":
            sessions = [] if state.scenario == "empty-models" else list(FIXTURE_SESSIONS)
            _json(self, 200, {"sessions": sessions})
            return
        if path.startswith("/api/lab/runs/"):
            sid = path[len("/api/lab/runs/"):]
            _json(self, 200, {"events": list(FIXTURE_EVENTS)})
            return
        if path == "/api/lab/ping":
            st = _status(state) or {"running": False, "ready": False}
            _json(self, 200, {"running": st["running"], "ready": st["ready"],
                              "model": st["active_model_id"], "port": st["port"],
                              "thinking": st["thinking"]})
            return
        if path == "/fixture/requests":
            _json(self, 200, {"requests": list(state.requests)})
            return
        if path == "/fixture/chat_raw":
            import base64 as _b64
            run = state.split
            _json(self, 200, {"raw_b64": _b64.b64encode(run["raw"]).decode(),
                              "cuts": run["cuts"],
                              "non_ascii": sum(1 for b in run["raw"] if b > 127),
                              "seq": run["seq"], "delivery": run["delivery"],
                              "pieces_sent": run["pieces_sent"], "releases": run["releases"],
                              "barrier_timeout": run["barrier_timeout"]})
            return
        _json(self, 404, {"detail": f"fixture: unknown GET {path}"})

    def do_POST(self):
        url = urlsplit(self.path)
        path = url.path
        state = self.state
        body = self._body()
        state.record("POST", path, body)
        if path == "/fixture/control":
            state.chat_hold_ms = int(body.get("chat_hold_ms") or 0)
            state.chat_mode = body.get("chat_mode") or "ascii"
            state.split_delivery = body.get("split_delivery") or "barrier"
            state.stop_http_error = body.get("stop_http_error")
            state.switch_http_error = body.get("switch_http_error")
            state.think_http_error = body.get("think_http_error")
            state.start_error = body.get("start_error")
            state.stop_error = body.get("stop_error")
            state.switch_error = body.get("switch_error")
            state.think_error = body.get("think_error")
            state.stop_delay_ms = int(body.get("stop_delay_ms") or 0)
            state.switch_delay_ms = int(body.get("switch_delay_ms") or 0)
            state.think_delay_ms = int(body.get("think_delay_ms") or 0)
            state.models_delay_ms = int(body.get("models_delay_ms") or 0)
            state.models_abort = bool(body.get("models_abort"))
            state.status_override = body.get("status_override")
            state.status_error = bool(body.get("status_error"))
            _json(self, 200, {"ok": True})
            return
        if path == "/fixture/split_release":
            with state.lock:
                state.split["releases"] += 1
                state.split_gate.release()
            _json(self, 200, {"ok": True})
            return
        if path == "/api/lab/chat":
            _chat(self, state, body)
            return
        if path == "/api/lab/start":
            if state.start_error:
                _json(self, 200, {"ok": False, "error": state.start_error})
                return
            _json(self, 200, {"ok": True})
            return
        if path == "/api/lab/stop":
            if state.stop_delay_ms:
                time.sleep(state.stop_delay_ms / 1000.0)
            if state.stop_http_error:
                _json(self, int(state.stop_http_error), {"ok": False, "detail": "fixture stop HTTP failure"})
                return
            if state.stop_error:
                _json(self, 200, {"ok": False, "error": state.stop_error})
                return
            _json(self, 200, {"ok": True, "stopped": True})
            return
        if path == "/api/lab/switch":
            if state.switch_delay_ms:
                time.sleep(state.switch_delay_ms / 1000.0)
            if state.switch_http_error:
                _json(self, int(state.switch_http_error), {"ok": False, "detail": "fixture switch HTTP failure"})
                return
            if state.switch_error:
                _json(self, 200, {"ok": False, "error": state.switch_error})
                return
            _json(self, 200, {"ok": True})
            return
        if path == "/api/lab/thinking":
            if state.think_delay_ms:
                time.sleep(state.think_delay_ms / 1000.0)
            if state.think_http_error:
                _json(self, int(state.think_http_error), {"ok": False, "detail": "fixture thinking HTTP failure"})
                return
            if state.think_error:
                _json(self, 200, {"ok": False, "error": state.think_error})
                return
            on = bool(body.get("on"))
            _json(self, 200, {"ok": True, "thinking": on, "reloaded": True})
            return
        if path == "/api/lab/settings":
            _json(self, 200, {"ok": True})
            return
        if path == "/api/lab/runs/append":
            _json(self, 200, {"ok": True})
            return
        _json(self, 404, {"detail": f"fixture: unknown POST {path}"})

    def do_DELETE(self):
        path = urlsplit(self.path).path
        self.state.record("DELETE", path, None)
        _json(self, 200, {"ok": True, "deleted": path.rsplit("/", 1)[-1]})


def main():
    ap = argparse.ArgumentParser(description="LLM Lab frontend fixture server")
    ap.add_argument("--scenario", default="ready",
                    choices=["ready", "offline", "empty-models", "missing-fields", "delayed-models",
                       "status-error", "status-recovery", "held-replay",
                       "sse-matrix", "lifecycle-errors", "models-network-error"])
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--lab-js-mutation", choices=sorted(LAB_JS_MUTATIONS), default=None)
    args = ap.parse_args()

    Handler.state = FixtureState(args.scenario)
    Handler.state.lab_js_mutation = args.lab_js_mutation
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    port = srv.server_address[1]
    print(f"LISTENING {port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
