"""Response security headers — every observatory response (security audit 2026-11-14, items 1 + 7).

The observatory binds 127.0.0.1 with no login, so the page origin ``http://127.0.0.1:8131`` is the
whole trust boundary: script that runs IN that origin passes ``LoopbackGuard`` (same Host, same
Origin) and can drive every API. Two ways in were open:

  * **Operator/agent files served from the dashboard origin** (item 1). ``/api/fs/image`` served any
    ``.svg`` under ``$HOME`` as ``image/svg+xml`` with no CSP — a downloaded SVG opened as a top-level
    page (a link or a cross-site navigation) ran its ``<script>`` as the dashboard. The same holds for
    every route that hands back a file someone else wrote: ``/head_animator/{path}``, gallery inbox
    content, the closed-session store files. Such a response gets ``inert_file_headers()``: a CSP of
    ``default-src 'none'; style-src 'unsafe-inline'; sandbox`` (a sandboxed document never runs
    script and has an opaque origin, so even a file a browser would render as HTML cannot act as the
    dashboard), ``nosniff`` (the declared type is final), and — for a type a browser renders as an
    active document, e.g. SVG — ``Content-Disposition: attachment`` so a top-level navigation
    downloads it instead of rendering it. An ``<img>`` ignores both CSP and Content-Disposition, so
    the picker/gallery previews keep working. ``api/attachments.py`` was already the model.
  * **No HTML page sent a CSP, framing policy, nosniff or Referrer-Policy** (item 7).
    ``SecurityHeaders`` (pure ASGI) adds what a response does not already carry — a route's own
    stricter header always wins. ``wrap_outermost()`` installs it around the app's WHOLE stack,
    outside Starlette's own ``ServerErrorMiddleware``: installed with ``add_middleware()`` it sat
    inside that layer, so the 500 the framework sends for an unhandled exception (and any answer
    of an ``@app.middleware("http")`` function registered later) left with none of these headers
    (audit rework 2026-11-15). The headers it adds:

      - every response: ``X-Content-Type-Options: nosniff``, ``Referrer-Policy: same-origin`` (no
        dashboard URL — which can name ``$HOME`` paths and pane ids — leaks to an outside link),
        ``X-Frame-Options: SAMEORIGIN``;
      - an HTML document: ``PAGE_CSP`` (below); the legacy bundled avatar page
        (``/head_animator/lumencore_avatar.html`` and its ``versions/<dir>/`` copy):
        ``AVATAR_PAGE_CSP``;
      - anything else (JSON, images, media, JS/CSS, text): ``INERT_CSP`` — opened as a top-level
        document it is sandboxed and can load nothing. CSP on a subresource response (a script, a
        stylesheet, an image, a ``fetch``) is ignored by browsers, so this never affects the pages
        that use them. (No page starts a Worker, whose script response WOULD be governed by it —
        ``tests/test_security_headers.py`` keeps that true.)
      - a ``304 Not Modified`` (2026-11-21): NO CSP from this layer. A 304 has no Content-Type,
        and a cache merges a 304's headers into the stored 200 (RFC 9111 4.3.4): ``INERT_CSP``
        here sandboxed the cached avatar page, so the floating head drew nothing. Without a CSP
        the stored 200 keeps the one it came with. A route that must repair a cached entry, or
        that serves HTML, puts its own CSP on its 304s, the same one as on its 200, and this
        layer passes it on unchanged: ``head_animator_asset`` does (pages and their scripts via
        ``csp_for``, inert head files via ``inert_file_headers``). The ``/static`` mount's 304s
        carry none, which is right only while ``static/`` holds no HTML.

What ``PAGE_CSP`` could NOT tighten, and why (reported, audit item 7):
  * ``script-src 'unsafe-inline'``: every template carries inline ``<script>`` blocks and many
    inline ``on*=`` handlers (crew, settings, gallery, train, closed, recordings …). Nonces would need
    every template and every ``innerHTML`` string with a handler rewritten; injected inline script is
    therefore NOT blocked by the CSP — output escaping (item 3) is the defence there. What the CSP
    does block: script from any other origin, plugins (``object-src 'none'``), a ``<base>`` hijack,
    framing by another origin, and form posts to anywhere but this origin and the Space Hub bridge.
  * ``style-src 'unsafe-inline'``: inline ``style=`` attributes are everywhere.
  * ``connect-src`` allows the loopback hosts on any port: the Gallery page fetches the voice
    sidecar (``window.SUITE_SIDECAR_PORT``, configurable) and the live pages open WebSockets to
    their own host (listed explicitly for engines where ``'self'`` does not cover ``ws:``).
  * The Space Hub page loads Google Fonts (``fonts.googleapis.com`` / ``fonts.gstatic.com``).
  * ``AVATAR_PAGE_CSP``, for the legacy bundled avatar ONLY (``head_animator/lumencore_avatar.html``,
    the retained rollback target, and its ``versions/<dir>/`` copy), adds to ``script-src``:
    ``blob:`` (the page unpacks its bundled three.js, runtime and fonts into ``blob:`` URLs),
    ``'unsafe-eval'`` (its bundled dc runtime compiles the page logic with ``new Function``), and
    by FULL PATH, never the host, the four network scripts it loads (``LEGACY_AVATAR_CDN_SCRIPTS``):
    React and ReactDOM from unpkg (the runtime loads them, with SRI), and GLTFLoader 0.128.0 from
    jsdelivr and unpkg (its ``ensureGLTF()`` fetches it before loading a head; the bundle's three.js
    has none). Its third fallback, ``threejs.org/examples/js/loaders/GLTFLoader.js``, is unversioned
    and answers 404, so it is not listed. Babel is not listed: the runtime loads it only for an
    ``x-import`` of jsx, and the bundle has none. ``tests/test_sec_avatar_csp.py`` reads these out of
    the served pages' own bundles. Every other page under ``/head_animator`` (the live avatar
    ``shell_lab/lumencore_avatar_v2.html``, which vendors three.js) gets ``PAGE_CSP``: no eval, no
    ``blob:`` script. ``/head_animator`` only serves the repository's own pages and asset types
    (see ``api/gcg_gallery.py``), never an uploaded or agent-written HTML file.
"""
from __future__ import annotations

from urllib.parse import quote

from runtime.space_hub import SPACE_HUB_URL

#: The model from api/attachments.py, as the audit asked: nothing loads, nothing runs; inline style
#: stays allowed so an SVG/HTML opened by accident still renders its own presentation.
INERT_FILE_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
#: Non-HTML responses that set no CSP of their own (JSON, JS, CSS, images, media …).
INERT_CSP = INERT_FILE_CSP

_LOOPBACK_CONNECT = ("http://127.0.0.1:* http://localhost:* "
                     "ws://127.0.0.1:* ws://localhost:* wss://127.0.0.1:* wss://localhost:*")

PAGE_CSP = "; ".join((
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' data: https://fonts.gstatic.com",
    "img-src 'self' data: blob:",
    "media-src 'self' data: blob:",
    f"connect-src 'self' data: blob: {_LOOPBACK_CONNECT}",
    "worker-src 'none'",
    "object-src 'none'",
    "base-uri 'self'",
    # /space-hub/start answers a form POST with a redirect to the Space Hub bridge
    f"form-action 'self' {SPACE_HUB_URL}",
    "frame-ancestors 'self'",
))

#: What the legacy bundled avatar loads from the network, by full path (see the module docstring).
LEGACY_AVATAR_CDN_SCRIPTS = (
    "https://unpkg.com/react@18.3.1/umd/react.production.min.js",
    "https://unpkg.com/react-dom@18.3.1/umd/react-dom.production.min.js",
    "https://cdn.jsdelivr.net/npm/three@0.128.0/examples/js/loaders/GLTFLoader.js",
    "https://unpkg.com/three@0.128.0/examples/js/loaders/GLTFLoader.js",
)

AVATAR_PAGE_CSP = "; ".join((
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline' 'unsafe-eval' blob: " + " ".join(LEGACY_AVATAR_CDN_SCRIPTS),
    "style-src 'self' 'unsafe-inline' blob: https://fonts.googleapis.com",
    "font-src 'self' data: blob: https://fonts.gstatic.com",
    "img-src 'self' data: blob:",
    "media-src 'self' data: blob:",
    f"connect-src 'self' data: blob: {_LOOPBACK_CONNECT}",
    "worker-src 'none'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'none'",
    "frame-ancestors 'self'",
))

#: Sent on every response (a route's own value wins).
BASE_HEADERS = (
    ("x-content-type-options", "nosniff"),
    ("referrer-policy", "same-origin"),
    ("x-frame-options", "SAMEORIGIN"),
)

#: Types a browser renders as an ACTIVE document on a top-level navigation (script can run in
#: them). A file of one of these types is served as a download, never inline.
ACTIVE_DOCUMENT_TYPES = frozenset({
    "image/svg+xml", "text/html", "application/xhtml+xml", "text/xml", "application/xml",
    "application/pdf",
})


def inert_file_headers(media_type: str = "", filename: str = "") -> dict:
    """Headers for a response that hands back an operator/agent FILE (see the module docstring).

    ``media_type`` decides whether the file is forced to download (an active document type);
    ``filename`` (optional) names the download."""
    headers = {
        "Content-Security-Policy": INERT_FILE_CSP,
        "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Resource-Policy": "same-origin",
    }
    base = (media_type or "").split(";", 1)[0].strip().lower()
    if base in ACTIVE_DOCUMENT_TYPES:
        disp = "attachment"
        if filename:
            disp += "; filename*=UTF-8''" + quote(filename, safe="")
        headers["Content-Disposition"] = disp
    return headers


def is_legacy_avatar_page(path: str) -> bool:
    """The legacy bundled avatar: ``/head_animator/lumencore_avatar.html`` or a ``versions/<dir>/``
    copy of it. Nothing else gets ``AVATAR_PAGE_CSP``."""
    parts = path.split("/")
    if parts[:2] != ["", "head_animator"] or parts[-1] != "lumencore_avatar.html":
        return False
    rest = parts[2:-1]
    return rest == [] or (len(rest) == 2 and rest[0] == "versions" and rest[1] not in ("", ".", ".."))


def csp_for(path: str, content_type: str) -> str:
    """The CSP this layer gives a 200 at ``path`` with this Content-Type. A route that answers
    304s puts this same CSP on its 200 and its 304 (see the module docstring)."""
    base = content_type.split(";", 1)[0].strip().lower()
    if base in ("text/html", "application/xhtml+xml"):
        return AVATAR_PAGE_CSP if is_legacy_avatar_page(path) else PAGE_CSP
    return INERT_CSP


class SecurityHeaders:
    """Pure ASGI middleware: add the headers above to every http response that lacks them."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path") or ""

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                raw = list(message.get("headers") or [])
                have = {k.decode("latin-1").lower() for k, _v in raw}
                ctype = ""
                for k, v in raw:
                    if k.decode("latin-1").lower() == "content-type":
                        ctype = v.decode("latin-1")
                        break
                extra = [(name, value) for name, value in BASE_HEADERS if name not in have]
                if "content-security-policy" not in have and message.get("status") != 304:
                    extra.append(("content-security-policy", csp_for(path, ctype)))
                if extra:
                    message = dict(message)
                    message["headers"] = raw + [(k.encode("latin-1"), v.encode("latin-1"))
                                                for k, v in extra]
            await send(message)

        await self.app(scope, receive, send_with_headers)


def wrap_outermost(app, middleware, **options) -> None:
    """Make ``middleware`` the OUTERMOST layer of a Starlette/FastAPI ``app``.

    ``app.add_middleware()`` can only place a layer inside ``ServerErrorMiddleware``, which
    Starlette always puts first: the 500 it sends for an unhandled exception goes straight to the
    server, and so does an answer from an ``@app.middleware("http")`` function registered after
    the layer. Wrapping the stack Starlette builds (``build_middleware_stack``, called once, on the
    first request) puts ``middleware`` around all of it, so every http response passes through
    it. The exception itself still propagates to the server, which logs it."""
    if getattr(app, "middleware_stack", None) is not None:
        raise RuntimeError("wrap_outermost() must run before the app serves its first request")
    build = app.build_middleware_stack

    def build_middleware_stack():
        return middleware(build(), **options)

    app.build_middleware_stack = build_middleware_stack
