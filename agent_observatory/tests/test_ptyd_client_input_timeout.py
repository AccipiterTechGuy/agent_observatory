"""The /input timeout seam: the client must outlast ptyd's write DEADLINE.

ptyd no longer answers POST /input instantly. It DRAINS the write into the PTY, waiting on
a child that isn't reading, for up to PTYD_WRITE_DEADLINE (10s) before it gives up and
reports the drop. That is the whole point of the drain fix — but it moved the load onto the
client, and ptyd_client's default httpx timeout is 5s.

With a 5s client timeout and a 10s server deadline, a pane wedged for >5s produces the worst
outcome of all: the client's read times out FIRST, so the caller never sees the honest
{written, dropped} verdict — it just sees a transport error and has to guess — while ptyd
carries on placing those bytes into the pane. The caller believes nothing was sent, retries,
and the pane gets the message TWICE.

So the client's /input timeout must exceed the daemon's deadline. This test pins that with a
ptyd that answers SLOWLY (6s — longer than the 5s default, shorter than the deadline): the
verdict must come back intact. It fails on a 5s timeout.
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from observatory import config, ptyd_client as pc  # noqa: E402

SLOW_SECONDS = 6.0          # > httpx's 5s default, < the 10s write deadline


class _SlowPtyd(BaseHTTPRequestHandler):
    """A ptyd whose PTY is backed up: it drains for SLOW_SECONDS, then answers honestly."""

    def do_POST(self):                                   # noqa: N802 (stdlib casing)
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        time.sleep(SLOW_SECONDS)                         # the drain wait
        body = json.dumps({"ok": True, "written": 22349, "dropped": 0}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):                           # keep the test output clean
        pass


@pytest.fixture()
def slow_ptyd(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), _SlowPtyd)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(config, "PTYD_BASE", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setattr(pc, "_client", None)             # rebuild against the fake
    yield srv
    srv.shutdown()
    pc._client = None


def test_input_waits_out_a_slow_drain_instead_of_timing_out(slow_ptyd):
    """A pane that takes 6s to accept the write still yields an honest verdict."""
    t0 = time.time()
    res = pc.input("sid-1", b"a 21KB briefing into a wedged pane")
    waited = time.time() - t0

    assert waited >= SLOW_SECONDS, "the client did not actually wait for the drain"
    # The verdict survived the wait — this is what a 5s client timeout destroys.
    assert res["ok"] is True
    assert res["written"] == 22349
    assert res["dropped"] == 0
    assert "error" not in res


def test_input_timeout_outlasts_the_daemons_write_deadline():
    """The invariant, stated directly: client timeout > ptyd's write deadline.

    Both sides read PTYD_WRITE_DEADLINE, so tuning the deadline up must not silently
    re-introduce the 5s cliff.
    """
    deadline = float(os.environ.get("PTYD_WRITE_DEADLINE", "10"))
    assert pc._INPUT_TIMEOUT > deadline, (
        f"client gives up at {pc._INPUT_TIMEOUT}s but ptyd drains for up to {deadline}s — "
        "the honest {written, dropped} verdict can never reach the caller"
    )
    assert pc._INPUT_TIMEOUT > pc._DEFAULT_TIMEOUT
