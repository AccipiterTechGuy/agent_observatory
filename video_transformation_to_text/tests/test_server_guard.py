"""The lab server's loopback guard, JSON-only POST and safe error rendering — audit 2026-11-14.

Before: a cross-site ``text/plain`` POST to /transcribe (no preflight) and a request with any
``Host`` (DNS rebinding) both reached the handler, and the page put ``j.error`` and the exception
text into ``innerHTML``. A real server on an ephemeral port is driven with http.client so the
exact headers a browser would send are on the wire.
"""
import http.client
import json
import socket
import threading
from http.server import ThreadingHTTPServer

import pytest

from vtt import server


@pytest.fixture()
def live(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_warm", lambda req: calls.append(("warm", req)) or {"ok": True})
    monkeypatch.setattr(server, "_transcribe",
                        lambda req: calls.append(("transcribe", req)) or {"ok": True})
    monkeypatch.setattr(server, "_lab_llm", lambda: None)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield httpd.server_address[1], calls
    finally:
        httpd.shutdown()
        httpd.server_close()


def _req(port, method, path, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in (headers or {}).items():
            c.putheader(k, v)
        data = body.encode() if isinstance(body, str) else body
        if data is not None:
            c.putheader("Content-Length", str(len(data)))
        c.endheaders(data)
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read().decode()
    finally:
        c.close()


def test_cross_site_text_plain_post_is_refused(live):
    port, calls = live
    status, _h, _b = _req(port, "POST", "/transcribe",
                          {"Host": f"127.0.0.1:{port}", "Origin": "https://evil.example",
                           "Content-Type": "text/plain"}, '{"url": "/etc/passwd"}')
    assert status == 403 and calls == []


def test_text_plain_post_without_origin_is_refused_too(live):
    port, calls = live
    status, _h, body = _req(port, "POST", "/warm",
                            {"Host": f"127.0.0.1:{port}", "Content-Type": "text/plain"}, "{}")
    assert status == 415 and "application/json" in body and calls == []


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8177", "0.0.0.0:8177"])
def test_foreign_host_is_refused(live, host):
    port, calls = live
    assert _req(port, "GET", "/", {"Host": host})[0] == 403
    assert _req(port, "GET", "/health", {"Host": host})[0] == 403
    assert _req(port, "POST", "/warm", {"Host": host, "Content-Type": "application/json"},
                "{}")[0] == 403
    assert calls == []


@pytest.mark.parametrize("origin", ["http://127.0.0.1:8131", "http://localhost:8787", "null",
                                    "http://evil.example"])
def test_other_origin_json_post_is_refused(live, origin):
    port, calls = live
    status = _req(port, "POST", "/warm", {"Host": f"127.0.0.1:{port}", "Origin": origin,
                                          "Content-Type": "application/json"}, "{}")[0]
    assert status == 403 and calls == []


def test_own_page_and_originless_clients_still_work(live):
    port, calls = live
    for host in (f"127.0.0.1:{port}", f"localhost:{port}"):
        status, headers, page = _req(port, "GET", "/", {"Host": host})
        assert status == 200 and "<title>vtt lab</title>" in page
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    # the page's own fetch (same origin) and the sidecar's urllib client (no Origin)
    same = {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}",
            "Content-Type": "application/json; charset=utf-8"}
    assert _req(port, "POST", "/transcribe", same, '{"url": "x"}')[0] == 200
    bare = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"}
    assert _req(port, "POST", "/warm", bare, "{}")[0] == 200
    assert [c[0] for c in calls] == ["transcribe", "warm"]


def test_extra_origin_ports_escape_hatch(live, monkeypatch):
    port, calls = live
    hdr = {"Host": f"127.0.0.1:{port}", "Origin": "http://127.0.0.1:8131",
           "Content-Type": "application/json"}
    assert _req(port, "POST", "/warm", hdr, "{}")[0] == 403
    monkeypatch.setenv("VTT_EXTRA_ALLOWED_ORIGIN_PORTS", "8131")
    assert _req(port, "POST", "/warm", hdr, "{}")[0] == 200


def test_page_never_puts_server_or_exception_text_into_innerHTML():
    page = server.PAGE
    assert "innerHTML" not in page.replace("never into innerHTML", "")
    assert "showError(st, 'Error: ' + (j.error || 'unknown'))" in page
    assert "showError(st, 'Request failed: ' + e)" in page
    assert "span.textContent = text" in page


# --- item 7, audit rework 2026-11-15: the stdlib's own error pages carry the headers too ---------
# BaseHTTPRequestHandler.send_error() answers an unsupported method (OPTIONS, HEAD: 501), a bad
# request line (400) or too many header lines (431) with its own text/html page — never through
# Handler._send(). Before the fix OPTIONS / came back with no CSP, nosniff, framing or
# Referrer-Policy (the auditor's curl repro on a second vtt at :8277).

def _raw(port, data: bytes):
    """Send raw bytes; return (status, [(name, value), ...] in wire order, body)."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(data)
        chunks = []
        while chunk := s.recv(65536):
            chunks.append(chunk)
    head, _sep, body = b"".join(chunks).partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = [tuple(part.strip() for part in line.split(":", 1)) for line in lines[1:]]
    return int(lines[0].split()[1]), headers, body


def _assert_headers_once(headers, csp):
    names = [n.lower() for n, _v in headers]
    got = {n.lower(): v for n, v in headers}
    for name in ("x-content-type-options", "x-frame-options", "referrer-policy",
                 "content-security-policy"):
        assert names.count(name) == 1, (name, headers)
    assert got["x-content-type-options"] == "nosniff"
    assert got["x-frame-options"] == "DENY"
    assert got["referrer-policy"] == "no-referrer"
    assert got["content-security-policy"] == csp


@pytest.mark.parametrize("request_bytes,status", [
    (b"OPTIONS / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n", 501),       # the auditor's repro
    (b"HEAD / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n", 501),
    (b"DELETE /transcribe HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n", 501),
    (b"GET / extra HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n", 400),     # bad request syntax
    # 101 header lines and no blank line: the server reads all of them, then refuses
    (b"GET / HTTP/1.1\r\n" + b"".join(b"X-%d: y\r\n" % i for i in range(101)), 431),
])
def test_stdlib_error_pages_carry_the_headers(live, request_bytes, status):
    port, calls = live
    got, headers, _body = _raw(port, request_bytes)
    assert got == status
    # the error page is never a page of ours: the inert CSP, not the page's own
    _assert_headers_once(headers, server._DATA_CSP)
    assert calls == []


def test_every_normal_answer_carries_each_header_once(live):
    port, _calls = live
    host = f"Host: 127.0.0.1:{port}\r\n".encode()
    for request_bytes, status, csp in (
            (b"GET / HTTP/1.1\r\n" + host + b"\r\n", 200, server._PAGE_CSP),
            (b"GET /health HTTP/1.1\r\n" + host + b"\r\n", 200, server._DATA_CSP),
            (b"GET /nope HTTP/1.1\r\n" + host + b"\r\n", 404, server._DATA_CSP),
            (b"GET / HTTP/1.1\r\nHost: evil.example\r\n\r\n", 403, server._DATA_CSP),
            (b"POST /warm HTTP/1.1\r\n" + host + b"Content-Type: text/plain\r\n"
             b"Content-Length: 2\r\n\r\n{}", 415, server._DATA_CSP)):
        got, headers, _body = _raw(port, request_bytes)
        assert got == status, request_bytes
        _assert_headers_once(headers, csp)
