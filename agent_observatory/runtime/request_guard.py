"""Loopback request guard — the observatory's only defence against the browser as a proxy.

The service binds 127.0.0.1 and has no auth, but binding loopback does NOT stop a web page the
operator happens to visit from talking to it:

  * DNS rebinding — a page on evil.example re-resolves its own name to 127.0.0.1, after which
    its requests reach this server same-origin (Host: evil.example:8131).
  * CSRF — any page can fire a cross-site form / text/plain POST (no preflight) at
    http://127.0.0.1:8131/api/..., or open a WebSocket to /ws/<sid> (WebSockets ignore CORS).
  * Script on ANOTHER loopback port (vtt :8177, Space Hub :8787, any dev server) — its Origin
    has a loopback hostname, so a hostname-only check let it through (audit 2026-11-14, item 4).

Both were reproduced against /api/settings (agent spawn command), /api/pane/*, /ws/<sid>,
/api/train/*, /api/research/*, /api/gallery*, /space-hub/start (observatory_bug_report).

The rule (``runtime/loopback_rule.py``, shared byte-for-byte with ptyd, vtt and the voice
sidecar), applied to http AND websocket scopes before any route runs:
  1. Host must name an allowed host (127.0.0.1 / localhost / ::1 / config.HOST), any port.
  2. State-changing requests (POST/PUT/PATCH/DELETE) and every WebSocket handshake that carry an
     Origin must come from an ALLOWED ORIGIN: http(s) + an allowed host + a port on the list
     below. No Origin at all is allowed — that is curl, the CLIs (crewctl/trainctl/hubctl/
     suitectl) and server-to-server calls, which no web page can forge.

The Origin port allow-list (audit 2026-11-14, item 4):
  * the observatory's own port — ``config.PORT`` (``OBSERVATORY_PORT``, 8131) and the port the
    request actually arrived on (ASGI ``scope["server"]``, so a copy started on another port
    without the env var still accepts its own pages);
  * no other suite port. Every other page-serving port was checked for a browser call into the
    observatory and none makes one: the Space Hub HUD (:8787) fetches only its own bridge and
    its own files, the pty_terminal webapp (:8121) only its own /ws relay, the vtt page (:8177)
    only its own /health and /transcribe. The voice sidecar (:8178) serves no page — the
    observatory's pages call IT. The native HologramChat app loads its pages from :8131 itself
    (same origin) and calls the API through URLSession (no Origin).
  * ``OBSERVATORY_EXTRA_ALLOWED_ORIGIN_PORTS`` (comma-separated port numbers) is the escape hatch
    for a page on another port that must POST here. GETs are not Origin-checked, so links and
    plain reads from any page keep working without it.

``OBSERVATORY_EXTRA_ALLOWED_HOSTS`` (comma-separated hostnames) is the escape hatch for an
unusual Host setup. "testserver" / "test" (Starlette TestClient and httpx ASGITransport base URLs)
are allowed so the in-process test clients keep working; neither is a name a DNS-rebinding page
can own.
"""
from __future__ import annotations

import logging
import os

from runtime import loopback_rule as rule

log = logging.getLogger("agent_observatory")

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _allowed_hosts() -> frozenset:
    hosts = set(rule.LOOPBACK_HOSTS | rule.IN_PROCESS_TEST_HOSTS)
    try:
        from observatory import config
        if getattr(config, "HOST", ""):
            hosts.add(str(config.HOST).strip().lower())
    except Exception:  # noqa: BLE001
        pass
    hosts |= rule.env_names(os.environ.get("OBSERVATORY_EXTRA_ALLOWED_HOSTS"))
    return frozenset(hosts)


def _allowed_origin_ports() -> frozenset:
    ports = set()
    try:
        from observatory import config
        ports.add(int(config.PORT))
    except Exception:  # noqa: BLE001
        ports.add(8131)
    ports |= rule.env_ports(os.environ.get("OBSERVATORY_EXTRA_ALLOWED_ORIGIN_PORTS"))
    return frozenset(ports)


def _server_port(scope: dict) -> int | None:
    server = scope.get("server")
    try:
        return int(server[1]) if server and server[1] is not None else None
    except (TypeError, ValueError, IndexError):
        return None


def check(scope: dict, allowed: frozenset | None = None,
          ports: frozenset | None = None) -> str | None:
    """Return a rejection reason, or None when the request may proceed."""
    allowed = allowed if allowed is not None else _allowed_hosts()
    ports = set(ports if ports is not None else _allowed_origin_ports())
    own = _server_port(scope)
    if own is not None:
        ports.add(own)
    headers = {k.decode("latin-1").lower(): v.decode("latin-1")
               for k, v in scope.get("headers") or []}
    unsafe = scope["type"] == "websocket" or scope.get("method", "GET").upper() in _UNSAFE_METHODS
    return rule.refusal(host_header=headers.get("host"), origin=headers.get("origin"),
                        check_origin=unsafe, hosts=allowed, ports=ports)


class LoopbackGuard:
    """Pure ASGI middleware (covers WebSockets, which @app.middleware('http') never sees)."""

    def __init__(self, app):
        self.app = app
        self.allowed = _allowed_hosts()
        self.ports = _allowed_origin_ports()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        reason = check(scope, self.allowed, self.ports)
        if reason is None:
            return await self.app(scope, receive, send)
        log.warning("request guard refused %s %s: %s", scope["type"], scope.get("path"), reason)
        if scope["type"] == "websocket":
            await receive()                          # websocket.connect
            await send({"type": "websocket.close", "code": 1008})
            return
        body = b"refused: " + reason.encode("utf-8", "replace")
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
