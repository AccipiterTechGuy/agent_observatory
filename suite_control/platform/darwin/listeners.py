"""Unprivileged macOS listener ownership. Changed 2026-11-10.

Global psutil enumeration may fail on unrelated root processes. Use Apple's
lsof for visible owners; an empty listing alone never proves a port is free.
"""
import errno
import socket
import subprocess

import psutil

from ..base import tcp_listener_pids as psutil_listener_pids


def tcp_listener_pids(port: int) -> set[int]:
    try:
        return psutil_listener_pids(port)
    except (psutil.AccessDenied, PermissionError):
        pass
    result = subprocess.run(
        ["/usr/sbin/lsof", "-nP", f"-iTCP:{int(port)}", "-sTCP:LISTEN", "-Fp"],
        capture_output=True, text=True, timeout=5, check=False,
    )
    if result.returncode not in (0, 1):
        raise psutil.AccessDenied(msg=f"lsof listener probe failed: {result.stderr.strip()}")
    pids = {int(line[1:]) for line in result.stdout.splitlines()
            if line.startswith("p") and line[1:].isdigit()}
    if pids:
        return pids
    # Do not infer free from lsof's incomplete view. REUSEADDR permits a
    # recently stopped service's TIME_WAIT sockets, while bind + listen (and
    # NO REUSEPORT) still refuses a busy invisible listener on BSD/macOS.
    # Changed 2026-11-11: with REUSEADDR, BSD only refuses the EXACT address a
    # listener holds (a 127.0.0.1 listener does not block a 0.0.0.0 probe — the
    # old single wildcard probe called the suite's own loopback ports free).
    # Probe every address a local service can hold; any refusal means busy.
    for family, address in _PROBE_ADDRESSES:
        try:
            probe = socket.socket(family, socket.SOCK_STREAM)
        except OSError:
            continue  # IPv6 disabled on this host: nothing can listen there
        with probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6:
                probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            try:
                probe.bind((address, port))
                probe.listen(1)
            except OSError as exc:
                if family == socket.AF_INET6 and exc.errno == errno.EADDRNOTAVAIL:
                    continue
                raise psutil.AccessDenied(
                    msg=f"listener not visible to this user; port {port} is busy on {address}") from exc
    return set()


_PROBE_ADDRESSES = ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET, "0.0.0.0"),
                    (socket.AF_INET6, "::1"), (socket.AF_INET6, "::"))
