"""ptyd's loopback request guard — Host + Origin, for http AND websocket scopes.

ptyd spawns any argv (``POST /sessions``) and streams a live shell over ``/attach/{sid}``, with no
login: binding 127.0.0.1 is its only boundary, and a web page the operator visits can cross it
through the browser (audit 2026-11-14, item 2 — confirmed live: ``Host: evil.example:8132`` +
``Origin: http://evil.example:8132`` reached the spawn handler, and a WebSocket upgrade with
``Origin: http://evil.example`` was accepted with 101):

  * DNS rebinding — the page's own name re-resolved to 127.0.0.1 makes its requests same-origin,
    but they carry ``Host: evil.example:8132``;
  * cross-site POSTs (form / ``text/plain``, no preflight) and WebSockets (which ignore CORS).

The rule is the observatory's (``agent_observatory/runtime/request_guard.py``), from the SAME
file: ``ptyd/loopback_rule.py`` is a byte-for-byte copy of the observatory's
``runtime/loopback_rule.py`` (ptyd must not import the observatory package — the packages stay
independent, see the pyte pin comment in agent_observatory/requirements.txt). The repo-root test
``tests/test_loopback_rule_parity.py`` fails on any drift between the copies.

  1. Host must name a loopback host (127.0.0.1 / localhost / ::1, ``PTYD_HOST``, the in-process
     test names) — ``PTYD_EXTRA_ALLOWED_HOSTS`` (comma-separated) is the escape hatch.
  2. ANY request (every method, and every WebSocket) that carries an ``Origin`` must carry an
     allowed one: http(s) + an allowed host + ptyd's own port (``PTYD_PORT`` and the port the
     request arrived on), or a port in ``PTYD_EXTRA_ALLOWED_ORIGIN_PORTS``. ptyd serves no page
     and no browser page calls it — the observatory and the pty_terminal webapp relay to it
     server-side — so in practice every browser request is refused.

Requests with NO ``Origin`` pass: the observatory's httpx client and its ``websockets`` relay,
the pty_terminal webapp's relay, the CLIs and curl. None of them sends one, and no web page can
send a cross-site request without one.
"""
from __future__ import annotations

import logging
import os

from . import loopback_rule as rule

log = logging.getLogger("ptyd.request_guard")


def allowed_hosts() -> frozenset:
    hosts = set(rule.LOOPBACK_HOSTS | rule.IN_PROCESS_TEST_HOSTS)
    bind = os.environ.get("PTYD_HOST", "").strip().lower()
    if bind:
        hosts.add(bind)
    hosts |= rule.env_names(os.environ.get("PTYD_EXTRA_ALLOWED_HOSTS"))
    return frozenset(hosts)


def allowed_origin_ports(own_port_env: str = "PTYD_PORT") -> frozenset:
    """The service's own port (from ``own_port_env``) + ``PTYD_EXTRA_ALLOWED_ORIGIN_PORTS``."""
    ports = rule.env_ports(os.environ.get(own_port_env))
    ports |= rule.env_ports(os.environ.get("PTYD_EXTRA_ALLOWED_ORIGIN_PORTS"))
    return frozenset(ports)


def check(scope: dict, hosts: frozenset | None = None,
          ports: frozenset | None = None) -> str | None:
    """Return a rejection reason, or None when the request may proceed."""
    hosts = hosts if hosts is not None else allowed_hosts()
    ports = set(ports if ports is not None else allowed_origin_ports())
    server = scope.get("server")
    try:
        if server and server[1] is not None:
            ports.add(int(server[1]))
    except (TypeError, ValueError, IndexError):
        pass
    headers = {k.decode("latin-1").lower(): v.decode("latin-1")
               for k, v in scope.get("headers") or []}
    return rule.refusal(host_header=headers.get("host"), origin=headers.get("origin"),
                        check_origin=True, hosts=hosts, ports=ports)


class LoopbackGuard:
    """Pure ASGI middleware (``@app.middleware('http')`` never sees WebSockets).

    ``own_port_env`` names the variable that holds the service's own port: ``PTYD_PORT`` for
    ptyd, ``WEB_PORT`` for the standalone pty_terminal webapp (webapp/server.py), whose page
    calls its own /api and /ws relay same-origin."""

    def __init__(self, app, own_port_env: str = "PTYD_PORT"):
        self.app = app
        self.hosts = allowed_hosts()
        self.ports = allowed_origin_ports(own_port_env)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        reason = check(scope, self.hosts, self.ports)
        if reason is None:
            return await self.app(scope, receive, send)
        log.warning("request guard refused %s %s: %s", scope["type"], scope.get("path"), reason)
        if scope["type"] == "websocket":
            await receive()                          # websocket.connect
            await send({"type": "websocket.close", "code": 1008})   # handshake answered 403
            return
        body = b"refused: " + reason.encode("utf-8", "replace")
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


# ---- response headers (audit 2026-11-14, item 7) ---------------------------------------------
# ptyd answers only JSON and its WebSocket; the standalone webapp serves ONE page (static/
# index.html: its own scripts and stylesheet, no inline script, one inline <style>, xterm.js adds
# style elements at run time) plus its /api and /ws relay. Every response gets nosniff, no
# referrer and no framing; the webapp page gets a CSP that allows only its own files and its own
# WebSocket; anything else is inert if it is ever opened as a document.
# A 304 Not Modified gets NO CSP from this layer (2026-11-22): it has no Content-Type, and a
# browser cache merges a 304's headers into the stored 200 (RFC 9111 4.3.4), so INERT_CSP on the
# webapp page's 304 sandboxed the cached page and blocked its scripts. Whatever serves 304s puts
# its own CSP on them, by ``csp_for`` (the webapp's static mount does); this layer passes it on.
BASE_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
)
INERT_CSP = b"default-src 'none'; frame-ancestors 'none'; sandbox"
WEBAPP_PAGE_CSP = (b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                   b"img-src 'self' data:; font-src 'self' data:; "
                   b"connect-src 'self' ws://127.0.0.1:* ws://localhost:*; worker-src 'none'; "
                   b"object-src 'none'; base-uri 'none'; form-action 'none'; "
                   b"frame-ancestors 'none'")


def csp_for(content_type: bytes, page_csp: bytes = INERT_CSP) -> bytes:
    """The CSP this layer gives a response (any status but 304) with this Content-Type:
    ``page_csp`` for an HTML page, ``INERT_CSP`` for anything else. Whatever answers 304s puts
    the CSP of the matching 200 on them by this same rule."""
    is_page = content_type.split(b";", 1)[0].strip().lower() == b"text/html"
    return page_csp if is_page else INERT_CSP


class ResponseHeaders:
    """Pure ASGI middleware: add the headers above to every http response that lacks them,
    except the CSP on a 304 (see the comment above ``BASE_HEADERS``)."""

    def __init__(self, app, page_csp: bytes = INERT_CSP):
        self.app = app
        self.page_csp = page_csp

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                raw = list(message.get("headers") or [])
                have = {k.lower() for k, _v in raw}
                ctype = next((v for k, v in raw if k.lower() == b"content-type"), b"")
                extra = [(k, v) for k, v in BASE_HEADERS if k not in have]
                if b"content-security-policy" not in have and message.get("status") != 304:
                    extra.append((b"content-security-policy", csp_for(ctype, self.page_csp)))
                message = dict(message, headers=raw + extra)
            await send(message)

        await self.app(scope, receive, send_with_headers)


def wrap_outermost(app, middleware, **options) -> None:
    """Make ``middleware`` the OUTERMOST layer of a Starlette/FastAPI ``app``.

    ``app.add_middleware()`` can only place a layer inside ``ServerErrorMiddleware``, which
    Starlette always puts first: the 500 it sends for an unhandled exception goes straight to the
    server (audit rework 2026-11-15: ``POST /sessions`` with ``"cols": "bad"`` answered 500 with
    none of the headers above), and so does an answer from an ``@app.middleware("http")`` function
    registered after the layer. Wrapping the stack Starlette builds (``build_middleware_stack``,
    called once, on the first request) puts ``middleware`` around all of it, so every http
    response passes through it. The exception itself still propagates to the server, which logs
    it."""
    if getattr(app, "middleware_stack", None) is not None:
        raise RuntimeError("wrap_outermost() must run before the app serves its first request")
    build = app.build_middleware_stack

    def build_middleware_stack():
        return middleware(build(), **options)

    app.build_middleware_stack = build_middleware_stack
