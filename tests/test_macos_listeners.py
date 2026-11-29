"""macOS fallback ownership checks run in children to preserve import isolation."""
import subprocess
import sys

import pytest


@pytest.mark.parametrize("scenario", ["free", "busy-invisible", "busy-invisible-loopback",
                                      "busy-invisible-v6", "visible-owner", "tool-error", "linux-denied"])
def test_unprivileged_listener_probe_never_treats_invisible_busy_port_as_free(scenario):
    code = f"""
import socket, subprocess, psutil
from types import SimpleNamespace
from unittest.mock import patch
from suite_control import platform as seam
from suite_control.process import listener_processes, ListenerProbeError

scenario = {scenario!r}
seam.current_os = lambda: 'linux' if scenario == 'linux-denied' else 'darwin'
# Changed 2026-11-11: the suite binds 127.0.0.1; a loopback (or IPv6) listener must also
# read as busy, not only a wildcard one.
family, address = {{'busy-invisible-loopback': (socket.AF_INET, '127.0.0.1'),
                   'busy-invisible-v6': (socket.AF_INET6, '::1')}}.get(scenario, (socket.AF_INET, '0.0.0.0'))
held = socket.socket(family)
held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
if family == socket.AF_INET6:
    held.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
held.bind((address, 0))
port = held.getsockname()[1]
if scenario.startswith('busy-invisible'):
    held.listen(1)
else:
    held.close()

with patch.object(psutil, 'net_connections', side_effect=PermissionError('unrelated root process')):
    output = 'p12345\\n' if scenario == 'visible-owner' else ''
    rc = 2 if scenario == 'tool-error' else (0 if output else 1)
    with patch.object(subprocess, 'run', return_value=SimpleNamespace(returncode=rc, stdout=output, stderr='')):
        if scenario.startswith('busy-invisible') or scenario in ('tool-error', 'linux-denied'):
            try:
                listener_processes(port)
            except ListenerProbeError:
                pass
            else:
                raise AssertionError('must retain typed unknown')
        else:
            pids = seam.tcp_listener_pids(port)
            assert pids == ({{12345}} if scenario == 'visible-owner' else set()), pids
held.close()
"""
    subprocess.run([sys.executable, "-c", code], check=True)
