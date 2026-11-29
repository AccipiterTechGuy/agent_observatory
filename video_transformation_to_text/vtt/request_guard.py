"""The lab server's loopback request guard (audit 2026-11-14, item 4). Standard library only.

Binding 127.0.0.1 does not stop a web page the operator visits from reaching vtt/server.py
through the browser: a cross-site ``text/plain`` POST to /transcribe needs no preflight, and a
DNS-rebinding page reaches it with ``Host: evil.example:8177`` (both confirmed live). The rule is
the suite's shared one — ``vtt/loopback_rule.py`` is a byte-for-byte copy of the observatory's
``runtime/loopback_rule.py`` (this package stays independent of it; the repo-root test
``tests/test_loopback_rule_parity.py`` fails on any drift and runs one behaviour table against
this adapter and the other services' adapters):

  * every request: the Host header must name a loopback host (``VTT_EXTRA_ALLOWED_HOSTS``,
    comma-separated, is the escape hatch);
  * unsafe methods (POST): an Origin, when present, must be http(s) + loopback + this server's
    own port (its own page) or a port in ``VTT_EXTRA_ALLOWED_ORIGIN_PORTS``. No Origin is fine:
    the voice sidecar's urllib client and curl send none. No other suite page calls vtt from a
    browser (the observatory reaches it only through the sidecar, server-side);
  * the server also requires ``Content-Type: application/json`` on POST (vtt/server.py): a
    browser can send that cross-origin only after a CORS preflight, which the server never
    answers (it has no do_OPTIONS).
"""
from __future__ import annotations

import os

from . import loopback_rule as rule

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def allowed_hosts() -> frozenset:
    return frozenset(rule.LOOPBACK_HOSTS | rule.IN_PROCESS_TEST_HOSTS
                     | rule.env_names(os.environ.get("VTT_EXTRA_ALLOWED_HOSTS")))


def allowed_origin_ports(own_port: int | None) -> frozenset:
    ports = rule.env_ports(os.environ.get("VTT_EXTRA_ALLOWED_ORIGIN_PORTS"))
    if own_port:
        ports.add(int(own_port))
    return frozenset(ports)


def request_refusal(method: str, headers, own_port: int | None, *,
                    hosts: frozenset | None = None, ports: frozenset | None = None) -> str | None:
    """Why a request must be refused (None = proceed). ``headers`` is any mapping with .get()."""
    hosts = hosts if hosts is not None else allowed_hosts()
    ports = set(ports) if ports is not None else set()
    ports |= allowed_origin_ports(own_port)
    return rule.refusal(host_header=headers.get("Host"), origin=headers.get("Origin"),
                        check_origin=method.upper() in _UNSAFE_METHODS, hosts=hosts, ports=ports)
