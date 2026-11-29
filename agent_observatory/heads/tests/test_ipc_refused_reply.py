"""send_request must return a server's reply even when the server hung up before reading.

Both control servers (heads.ipc.ControlServer and the Mac bridge's MacControlServer) answer a
refused peer with one JSON line and close without reading its request. When that close
lands before the client's sendall, the client used to raise BrokenPipeError instead of
returning the refusal. Found on a cloud Apple Silicon Mac (2026-11-27) as a rare failure of
test_mac_socket_checks_same_uid_and_rejects_unallowlisted_commands under `-n 4`; a direct
loop reproduced it on Intel macOS too (54 in 3000 requests).

The test forces the losing order: the client's connect waits until the server has written
its refusal and closed.
"""
import os
import socket
import sys
import tempfile
import threading

import pytest

from heads import ipc

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="AF_UNIX control socket")

REFUSAL = b'{"ok": false, "error": "peer refused"}\n'


def test_reply_is_read_when_the_server_closed_before_the_request_was_sent(monkeypatch):
    root = tempfile.mkdtemp(prefix="hc-ipc-", dir="/tmp")   # a short socket path
    path = os.path.join(root, "c.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen(1)
    server_closed = threading.Event()

    def refuse_and_hang_up():
        conn, _ = listener.accept()
        conn.sendall(REFUSAL)
        conn.close()
        server_closed.set()

    server = threading.Thread(target=refuse_and_hang_up, daemon=True)
    server.start()

    real_socket = socket.socket

    class LateSender(real_socket):
        def connect(self, address):
            super().connect(address)
            assert server_closed.wait(5), "server never answered"

    monkeypatch.setattr(ipc.socket, "socket", LateSender)
    try:
        reply = ipc.send_request(path, {"cmd": "station"})
    finally:
        monkeypatch.undo()
        server.join(5)
        listener.close()
        os.unlink(path)
        os.rmdir(root)
    assert reply == {"ok": False, "error": "peer refused"}


def test_nobody_listening_still_raises(tmp_path):
    root = tempfile.mkdtemp(prefix="hc-ipc-", dir="/tmp")
    try:
        with pytest.raises(OSError):
            ipc.send_request(os.path.join(root, "absent.sock"), {"cmd": "station"})
    finally:
        os.rmdir(root)
