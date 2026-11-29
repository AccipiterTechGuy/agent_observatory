"""
A client-requested close must stay distinguishable from a crash after the row is gone.

``DELETE /sessions/{id}?force=1`` drops the session from the table at once, so a poller that
only sees ``GET /sessions`` used to find nothing but an absence — the same thing a crash
leaves. The observatory's pane recorder sealed every such pane CRASHED (2026-11-15: all
twelve panes of a Gamecraft Foundry run that its own auto-closer ended through ptyd).
``GET /sessions`` now also lists ``closed_on_request``, and a still-listed row carries
``close_requested_at``.
"""
import asyncio
import os
import signal
import sys
import time

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ptyd import daemon, manager as manager_mod  # noqa: E402
from ptyd.manager import SessionManager  # noqa: E402


def _manager():
    loop = asyncio.new_event_loop()
    m = SessionManager(max_sessions=8)
    m.bind_loop(loop)
    return m, loop


def _ids(m):
    return [row["id"] for row in m.closed_on_request()]


def test_force_remove_on_request_is_remembered_after_the_row_drops():
    m, loop = _manager()
    s = m.spawn(["/bin/sleep", "30"], os.getcwd())
    assert m.remove(s.id, close_request=True)
    assert m.get(s.id) is None, "a force remove still drops the row"
    rows = m.closed_on_request()
    assert [r["id"] for r in rows] == [s.id]
    assert isinstance(rows[0]["requested_at"], float)
    loop.close()


def test_a_remove_nobody_asked_for_is_not_a_close_request():
    m, loop = _manager()
    s = m.spawn(["/bin/sleep", "30"], os.getcwd())
    m.remove(s.id)
    assert _ids(m) == []
    loop.close()


def test_sigterm_on_request_marks_the_dead_row_it_leaves():
    m, loop = _manager()
    s = m.spawn(["/bin/sleep", "30"], os.getcwd())
    assert s.info()["close_requested_at"] is None
    assert m.kill(s.id, signal.SIGTERM, close_request=True)
    time.sleep(0.15)
    m._sweep()
    row = next(r for r in m.list() if r["id"] == s.id)
    assert row["alive"] is False
    assert row["close_requested_at"] is not None, "the retained dead row must say it was asked to end"
    assert _ids(m) == [s.id]
    m.remove(s.id)
    loop.close()


def test_a_process_that_dies_on_its_own_carries_no_close_request():
    m, loop = _manager()
    s = m.spawn(["/bin/sleep", "30"], os.getcwd())
    s.kill(signal.SIGKILL)                       # nobody asked through the manager
    time.sleep(0.15)
    m._sweep()
    row = next(r for r in m.list() if r["id"] == s.id)
    assert row["alive"] is False and row["close_requested_at"] is None
    assert _ids(m) == []
    m.remove(s.id)
    loop.close()


def test_unknown_session_is_not_recorded():
    m, loop = _manager()
    assert m.remove("nope", close_request=True) is False
    assert m.kill("nope", close_request=True) is False
    assert _ids(m) == []
    loop.close()


def test_the_list_is_bounded_oldest_first(monkeypatch):
    monkeypatch.setattr(manager_mod, "CLOSED_ON_REQUEST_KEEP", 2)
    m, loop = _manager()
    made = [m.spawn(["/bin/sleep", "30"], os.getcwd()) for _ in range(3)]
    for s in made:
        m.remove(s.id, close_request=True)
    assert _ids(m) == [made[1].id, made[2].id]
    loop.close()


# --- the HTTP door -------------------------------------------------------------------

@pytest.fixture
def client():
    prior = daemon.KILL_CHILDREN_ON_EXIT
    daemon.KILL_CHILDREN_ON_EXIT = True
    try:
        with TestClient(daemon.app) as c:
            yield c
    finally:
        daemon.manager.shutdown(kill_children=True)
        daemon.manager._sessions.clear()
        daemon.manager._loop = None
        daemon.KILL_CHILDREN_ON_EXIT = prior


def _spawn(client):
    r = client.post("/sessions", json={"argv": ["/bin/sleep", "30"], "cwd": "/tmp"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_force_delete_is_listed_by_get_sessions(client):
    sid = _spawn(client)
    assert client.delete(f"/sessions/{sid}", params={"force": 1}).status_code == 200
    body = client.get("/sessions").json()
    assert all(row["id"] != sid for row in body["sessions"])
    assert sid in [row["id"] for row in body["closed_on_request"]]


def test_plain_delete_marks_the_row_and_the_list(client):
    sid = _spawn(client)
    assert client.delete(f"/sessions/{sid}").status_code == 200
    body = client.get("/sessions").json()
    assert sid in [row["id"] for row in body["closed_on_request"]]
    row = next((r for r in body["sessions"] if r["id"] == sid), None)
    if row is not None:                          # retained for DEAD_RETAIN after the SIGTERM
        assert row["close_requested_at"] is not None
    client.delete(f"/sessions/{sid}", params={"force": 1})


def test_delete_of_an_unknown_id_is_404_and_not_listed(client):
    assert client.delete("/sessions/deadbeef0000", params={"force": 1}).status_code == 404
    body = client.get("/sessions").json()
    assert "deadbeef0000" not in [row["id"] for row in body["closed_on_request"]]
