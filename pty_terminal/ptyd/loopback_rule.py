"""The loopback request rule — ONE file, copied byte-for-byte into every suite service.

Copies (keep them identical; ``tests/test_loopback_rule_parity.py`` at the repo root fails on
any drift and runs one behaviour table against every service's adapter):

  agent_observatory/runtime/loopback_rule.py     observatory :8131 (runtime/request_guard.py)
  pty_terminal/ptyd/loopback_rule.py             ptyd        :8132 (ptyd/request_guard.py)
  video_transformation_to_text/vtt/loopback_rule.py  vtt     :8177 (vtt/server.py)
  agent_observatory/voice/loopback_rule.py       sidecar     :8178 (voice/stt_sidecar.py)

It is a copy and not an import because the packages stay independent: ptyd, vtt and the
sidecar each run on their own venv and must not import the observatory (see the pyte pin
comment in agent_observatory/requirements.txt). Standard library only, for the same reason.

The threat: every service binds 127.0.0.1 with no login, so a web page the operator visits can
use the browser as a proxy — DNS rebinding (its own name re-resolved to 127.0.0.1, so its
requests carry ``Host: evil.example:<port>``), cross-site form / ``text/plain`` POSTs, and
WebSockets (which ignore CORS). Script running on ANOTHER loopback port (a dev server, another
suite page) is the same threat with a loopback hostname.

The rule:
  1. A ``Host`` header must name an allowed host (loopback, the in-process test names, plus the
     service's own escape hatch). A request with no ``Host`` (HTTP/1.0) is not refused here.
  2. When the adapter asks for the Origin check (always for WebSockets and unsafe methods), a
     request that CARRIES an ``Origin`` must carry an allowed one: scheme ``http``/``https`` +
     an allowed host + a port from the service's explicit port allow-list. ``null`` and any
     unparsable value are refused. A request with NO ``Origin`` passes: that is curl, the CLIs
     and server-to-server clients (httpx, urllib, the ``websockets`` client), and no web page
     can send a cross-site request without one.
"""
from __future__ import annotations

from urllib.parse import urlsplit

#: Hostnames that always mean "this machine".
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
#: Base-URL hosts of the in-process test clients (Starlette ``TestClient`` uses ``testserver``,
#: httpx ``ASGITransport`` setups use ``test``). Neither is a name a rebinding page can own.
IN_PROCESS_TEST_HOSTS = frozenset({"testserver", "test"})

_DEFAULT_PORTS = {"http": 80, "https": 443}


def env_names(value: str | None) -> set[str]:
    """Comma-separated hostnames from an escape-hatch variable, lower-cased, blanks dropped."""
    return {part.strip().lower() for part in (value or "").split(",") if part.strip()}


def env_ports(value: str | None) -> set[int]:
    """Comma-separated port numbers from an escape-hatch variable; anything else is ignored."""
    ports: set[int] = set()
    for part in (value or "").split(","):
        part = part.strip()
        if part.isdigit() and 0 < int(part) < 65536:
            ports.add(int(part))
    return ports


def hostname_of_host_header(value: str) -> str:
    """The hostname part of a ``Host`` header: ``[::1]:8131`` -> ``::1``, ``a:1`` -> ``a``."""
    value = value.strip().lower()
    if value.startswith("["):                       # [::1]:8131
        return value[1:value.find("]")] if "]" in value else value
    if value.count(":") == 1:                        # host:port
        return value.split(":", 1)[0]
    return value                                     # bare host (or bare IPv6)


def parse_origin(origin: str | None) -> tuple[str, str, int] | None:
    """``(scheme, host, port)`` of a serialized Origin, or None when it is not one we accept.

    A browser's Origin is exactly ``scheme://host[:port]``; userinfo, a query, a fragment or a
    path other than ``/`` means it is not a real origin and it is refused."""
    if origin is None:
        return None
    origin = origin.strip()
    if not origin or origin.lower() == "null":
        return None
    try:
        parts = urlsplit(origin)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:                               # bad port, bad IPv6 literal
        return None
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.query or parts.fragment or parts.path not in ("", "/"):
        return None
    return scheme, host, port if port is not None else _DEFAULT_PORTS[scheme]


def origin_allowed(origin: str | None, hosts, ports) -> bool:
    """True when ``origin`` is http(s) + a host in ``hosts`` + a port in ``ports``."""
    parsed = parse_origin(origin)
    if parsed is None:
        return False
    _scheme, host, port = parsed
    return host in hosts and port in ports


def refusal(*, host_header: str | None, origin: str | None, check_origin: bool,
            hosts, ports) -> str | None:
    """Why this request must be refused, or None when it may proceed (see the module rule)."""
    if host_header is not None and hostname_of_host_header(host_header) not in hosts:
        return f"foreign Host header {host_header!r}"
    if check_origin and origin is not None and not origin_allowed(origin, hosts, ports):
        return f"cross-origin request from {origin!r}"
    return None
