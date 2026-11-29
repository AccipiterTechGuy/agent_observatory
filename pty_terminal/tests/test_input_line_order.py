"""Every submitted line is numbered in the order the child received it (ptyd input ledger).

The ledger records only HUMAN lines, so to every reader a machine goal and a person's identical
goal were the same thing: a wavefront pane (agent_observatory/observatory/wavefront_session.py)
that read a machine "hi" queued ahead of the operator's "hi" spoke the machine's answer as the
operator's (AU re-audits, 2026-10-26). The authority on the order is HERE, where every write is
serialised under one lock: each line gets ``line``, human events carry it, and the machine-only
ones are kept as a fingerprint — never their text, never a ``seq``.
"""
from __future__ import annotations

import base64
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ptyd.input_ledger import DIRECT, SENDBOX, InputLedger, line_digest  # noqa: E402


def _delivered(led, raw, source=DIRECT, atomic=False):
    staged = led.assemble(raw, source, atomic=atomic)
    return led.commit(staged[0], source)


def test_machine_and_human_lines_share_one_order_and_machines_spend_no_seq():
    led = InputLedger()
    _delivered(led, b"hi\r", None)                        # a crew briefing, queued first
    h = _delivered(led, b"hi\r", DIRECT)                  # the operator's identical line
    _delivered(led, b"status\r", None)
    s = _delivered(led, b"go\r", SENDBOX, atomic=True)
    assert [(e["seq"], e["line"]) for e in h + s] == [(1, 2), (2, 4)]
    assert led.line == 4 and led.seq == 2
    machine = led.machine_since(0)
    assert [(m["line"], m["digest"], m["chars"]) for m in machine] == [
        (1, line_digest("hi"), 2), (3, line_digest("status"), 6)]
    assert all("text" not in m for m in machine), "a machine's words are never recorded"
    assert [m["line"] for m in led.machine_since(1)] == [3]


def test_a_mixed_line_is_a_human_event_with_its_line_and_blank_submits_are_not_lines():
    led = InputLedger()
    _delivered(led, b"\r", None)                          # nothing pending: no line
    _delivered(led, b"it says ", DIRECT)
    out = _delivered(led, b"error\r", None)               # a machine finished a person's line
    assert out[0]["mixed"] and out[0]["line"] == 1 and led.machine_since(0) == []


def test_the_digest_is_whitespace_collapsed_sha1():
    import hashlib
    assert line_digest("  tell   me\ta story ") == hashlib.sha1(b"tell me a story").hexdigest()[:16]


def test_retention_keeps_the_machine_fingerprints_bounded():
    led = InputLedger(cap=3)
    for i in range(5):
        _delivered(led, f"m{i}\r".encode(), None)
    assert [m["line"] for m in led.machine_since(0)] == [3, 4, 5] and led.line == 5


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from ptyd import daemon
    prior = daemon.KILL_CHILDREN_ON_EXIT
    daemon.KILL_CHILDREN_ON_EXIT = True
    spawned: list[str] = []
    try:
        with TestClient(daemon.app) as c:
            c.spawned = spawned
            try:
                yield c
            finally:
                for sid in spawned:
                    c.delete(f"/sessions/{sid}", params={"force": 1})
    finally:
        daemon.manager.shutdown(kill_children=True)
        daemon.manager._sessions.clear()
        daemon.manager._loop = None
        daemon.KILL_CHILDREN_ON_EXIT = prior


def test_input_log_reports_the_whole_stream_over_http(client):
    r = client.post("/sessions", json={"argv": ["/bin/cat"], "label": "line-order", "cwd": "/tmp"})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    client.spawned.append(sid)

    def send(data, source=None):
        body = {"data_b64": base64.b64encode(data).decode()}
        if source:
            body["source"] = source
        assert client.post(f"/sessions/{sid}/input", json=body).json()["ok"]

    send(b"hi\r")
    send(b"hi\r", DIRECT)
    with client.websocket_connect(f"/attach/{sid}?replay=0") as ws:
        ws.send_text("raw fallback\r")                   # not JSON: the raw text door
        time.sleep(0.3)
    body = client.get(f"/sessions/{sid}/input_log").json()
    assert body["line"] == 3
    assert [(e["seq"], e["line"]) for e in body["events"]] == [(1, 2)]
    assert [(m["line"], m["digest"]) for m in body["machine"]] == [
        (1, line_digest("hi")), (3, line_digest("raw fallback"))]
    later = client.get(f"/sessions/{sid}/input_log", params={"after": 1}).json()
    assert [m["line"] for m in later["machine"]] == [3], "machine lines after the reader's seq"


def test_a_multi_line_machine_line_keeps_a_fingerprint_per_physical_line():
    """An atomic machine write keeps its newlines in ONE line here, but the child's tty hands the
    physical lines over one by one, and a CLI may take the first as a command and the next as a
    turn. ``parts`` fingerprints each — never its words."""
    from ptyd.input_ledger import physical_parts
    led = InputLedger()
    _delivered(led, b"/help\n\n  hi there", None, atomic=True)
    _delivered(led, b"\r", None)
    (m,) = led.machine_since(0)
    assert m["parts"] == [{"digest": line_digest("/help"), "chars": 5, "command": True},
                          {"digest": line_digest("hi there"), "chars": 10, "command": False}]
    assert physical_parts("one\r\ntwo\rthree") == [
        {"digest": line_digest(x), "chars": len(x), "command": False} for x in ("one", "two", "three")]
    assert all("text" not in p for p in m["parts"])
