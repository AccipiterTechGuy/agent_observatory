"""The voice sidecar's loopback request guard (audit 2026-11-14, item 4).

The sidecar binds 127.0.0.1 with no login and used to answer any ``Host``, so a DNS-rebinding
page (``Host: evil.example:8178``) could drive /transcribe, /speak and /warm_stt as if it were
the observatory. Its CORS allow-list (``ALLOWED_ORIGINS``, default the observatory page origin)
only decides who may READ a response; it never stops a request from running.

The rule comes from the suite's shared file — ``voice/loopback_rule.py`` is a byte-for-byte copy
of ``runtime/loopback_rule.py`` (the sidecar runs on its own venv and never imports the
observatory; ``tests/test_loopback_rule_parity.py`` at the repo root fails on drift):

  * every request: the Host header must name a loopback host (``STT_EXTRA_ALLOWED_HOSTS``,
    comma-separated, is the escape hatch);
  * unsafe methods (POST/PUT/PATCH/DELETE): an Origin, when present, must be one of the CORS
    allow-list origins. A cross-site ``multipart/form-data`` or ``text/plain`` POST needs no
    preflight, so CORS alone let it run. No Origin is fine: the desktop HologramChat's urllib and
    URLSession clients and the observatory's server-side calls send none.

Standard library only, so it is unit-testable where the sidecar's own deps are not installed.
"""
from __future__ import annotations

import logging
import os

import loopback_rule as rule

log = logging.getLogger("holo-stt-sidecar")

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def allowed_hosts() -> frozenset:
    return frozenset(rule.LOOPBACK_HOSTS | rule.IN_PROCESS_TEST_HOSTS
                     | rule.env_names(os.environ.get("STT_EXTRA_ALLOWED_HOSTS")))


def check(scope: dict, allowed_origins, hosts: frozenset | None = None) -> str | None:
    """Return a rejection reason, or None when the request may proceed."""
    hosts = hosts if hosts is not None else allowed_hosts()
    headers = {k.decode("latin-1").lower(): v.decode("latin-1")
               for k, v in scope.get("headers") or []}
    reason = rule.refusal(host_header=headers.get("host"), origin=None, check_origin=False,
                          hosts=hosts, ports=())
    if reason:
        return reason
    origin = headers.get("origin")
    unsafe = scope["type"] == "websocket" or scope.get("method", "GET").upper() in _UNSAFE_METHODS
    if unsafe and origin is not None:
        allowed = {rule.parse_origin(o) for o in allowed_origins} - {None}
        if rule.parse_origin(origin) not in allowed:
            return f"cross-origin request from {origin!r}"
    return None


class SidecarGuard:
    """Pure ASGI middleware. Add it AFTER CORSMiddleware so it runs first (outermost)."""

    def __init__(self, app, allowed_origins=()):
        self.app = app
        self.allowed_origins = tuple(allowed_origins)
        self.hosts = allowed_hosts()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        reason = check(scope, self.allowed_origins, self.hosts)
        if reason is None:
            return await self.app(scope, receive, send)
        log.warning("request guard refused %s %s: %s", scope["type"], scope.get("path"), reason)
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.close", "code": 1008})
            return
        body = b"refused: " + reason.encode("utf-8", "replace")
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


# ---- response headers (audit 2026-11-14, item 7) ---------------------------------------------
# The sidecar serves no page: JSON, audio and its WebSocket. Every response gets nosniff, no
# referrer, no framing and an inert CSP (it is never meant to be opened as a document). No
# Cross-Origin-Resource-Policy: the dashboard on :8131 reads these responses cross-origin.
BASE_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'; sandbox"),
)


class ResponseHeaders:
    """Pure ASGI middleware: add BASE_HEADERS to every http response that lacks them."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                raw = list(message.get("headers") or [])
                have = {k.lower() for k, _v in raw}
                message = dict(message, headers=raw + [(k, v) for k, v in BASE_HEADERS
                                                       if k not in have])
            await send(message)

        await self.app(scope, receive, send_with_headers)


def wrap_outermost(app, middleware, **options) -> None:
    """Make ``middleware`` the OUTERMOST layer of a Starlette/FastAPI ``app``.

    ``app.add_middleware()`` can only place a layer inside ``ServerErrorMiddleware``, which
    Starlette always puts first: the 500 it sends for an unhandled exception goes straight to the
    server, and so does an answer from an ``@app.middleware("http")`` function registered after
    the layer — the sidecar's ``_cap_body`` 413 is one (audit rework 2026-11-15). Wrapping the
    stack Starlette builds (``build_middleware_stack``, called once, on the first request) puts
    ``middleware`` around all of it, so every http response passes through it. The exception
    itself still propagates to the server, which logs it."""
    if getattr(app, "middleware_stack", None) is not None:
        raise RuntimeError("wrap_outermost() must run before the app serves its first request")
    build = app.build_middleware_stack

    def build_middleware_stack():
        return middleware(build(), **options)

    app.build_middleware_stack = build_middleware_stack
