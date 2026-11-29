# Security

Back to the [README](README.md).

Everything binds **`127.0.0.1` only**. The WebSocket lets the browser run commands in a real
PTY — that is an **RCE surface if ever exposed**. Keep it on loopback (or behind your own
authenticated proxy). Spawn/close/stop go through a single audited write surface.

There is no login, so binding loopback is not the whole boundary: a web page you visit can use
your browser as a proxy (cross-site requests, DNS rebinding, script on another loopback port).
Every service therefore applies one request rule (`loopback_rule.py`, the same file in each
service — `tests/test_loopback_rule_parity.py` keeps the copies identical):

- the `Host` header must name a loopback host, or the request is refused (403);
- a request that carries an `Origin` must carry an **allowed** one — `http(s)` + a loopback host
  + a port on that service's list. The observatory (:8131), vtt (:8177) and the voice sidecar
  (:8178) check it on POST/PUT/PATCH/DELETE and WebSockets; ptyd (:8132) checks it on every
  request, because no browser page calls ptyd. A request with no `Origin` (curl, the CLIs, the
  observatory's own calls to ptyd) passes.

| Service | Allowed Origin ports | Escape hatches (comma-separated) |
|---|---|---|
| observatory | its own port (`OBSERVATORY_PORT`, and the port the request arrived on) | `OBSERVATORY_EXTRA_ALLOWED_ORIGIN_PORTS`, `OBSERVATORY_EXTRA_ALLOWED_HOSTS` |
| ptyd / pty_terminal webapp | own port (`PTYD_PORT` / `WEB_PORT`) | `PTYD_EXTRA_ALLOWED_ORIGIN_PORTS`, `PTYD_EXTRA_ALLOWED_HOSTS` |
| vtt | its own page's port | `VTT_EXTRA_ALLOWED_ORIGIN_PORTS`, `VTT_EXTRA_ALLOWED_HOSTS` |
| voice sidecar | its CORS list (`ALLOWED_ORIGINS`, default the dashboard's origin) | `STT_EXTRA_ALLOWED_HOSTS` |
| Space Hub bridge (:8787, the optional add-on in `agent_observatory/space_hub`) | its own port | `SPACE_HUB_EXTRA_ALLOWED_ORIGIN_PORTS`, `SPACE_HUB_EXTRA_ALLOWED_HOSTS` |

No other suite page calls the observatory from a browser (Space Hub's HUD talks only to its own
bridge; the pty_terminal webapp and vtt only to themselves), so the observatory allows no other
port by default. vtt also requires `Content-Type: application/json` on POST. The Space Hub
bridge is its own repository and implements the same rule in its own code (no shared file: it is
a separately licensed work); it checks the Origin on POST and CORS preflights, and its CORS
answers name an allowed Origin, never `*`.

Every observatory response, error answers included, carries `X-Content-Type-Options: nosniff`,
`Referrer-Policy: same-origin`, `X-Frame-Options: SAMEORIGIN` and a Content-Security-Policy
(`frame-ancestors 'self'`, `object-src 'none'`, scripts only from this origin); ptyd, vtt and the
voice sidecar send their own, stricter set (no framing at all). The Space Hub bridge sends its
own set on every answer (its HUD page needs `'unsafe-eval'` and React from unpkg.com: see the
add-on's own documentation). Files someone else wrote — the
picker's images from `$HOME`, gallery uploads, head meshes, session transcripts — are served
inert (`default-src 'none'; sandbox`), and an SVG only as a download. The pages still need
`'unsafe-inline'` for their inline scripts; see `runtime/security_headers.py` for what the CSP
could not tighten.
