"""A pane closed through ptyd directly reads CLOSED on Closed Sessions, not CRASHED.

Operator report 2026-11-15: every pane of Gamecraft Foundry run 2026-11-15_0001 showed CRASHED
("session missing between polls"). The Foundry's auto-closer imports nothing of the observatory
and ends panes with ptyd's ``DELETE /sessions/{id}?force=1``; the row vanished, and a vanished
row was all the recorder could see. ptyd now lists the ids a client asked it to close
(``closed_on_request``) and marks a retained dead row (``close_requested_at``).

The end-to-end cases wire ptyd's real FastAPI app (in-process, a real child on a real pty) under
the real ``ptyd_client`` -> ``holo_terminal.list_panes_rich`` -> ``recorder.store.sync`` chain, so
the field names are checked across all three layers, not assumed by each.
"""
from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path

import httpx
import pytest

from observatory import config
from observatory import holo_terminal
from observatory import ptyd_client as pc
from recorder import store


# --- the client parses the new list without letting it taint the enumeration ---------

class _Resp:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _Client:
    def __init__(self, payload):
        self._payload = payload

    def get(self, path, **kw):
        return _Resp(self._payload)


def test_client_reads_closed_on_request(monkeypatch):
    monkeypatch.setattr(pc, "_c", lambda: _Client({
        "sessions": [{"id": "live1"}],
        "closed_on_request": [{"id": "gone1", "requested_at": 12.5}],
    }))
    rows = pc.list_sessions()
    assert rows.trusted is True and [r["id"] for r in rows] == ["live1"]
    assert rows.closed_on_request == {"gone1": 12.5}


def test_client_skips_malformed_entries_and_keeps_trust(monkeypatch):
    monkeypatch.setattr(pc, "_c", lambda: _Client({
        "sessions": [{"id": "live1"}],
        "closed_on_request": [{"id": "ok", "requested_at": 1}, {"id": ""}, "junk",
                              {"id": "nots", "requested_at": "x"},
                              {"id": "bool", "requested_at": True}],
    }))
    rows = pc.list_sessions()
    assert rows.trusted is True
    assert rows.closed_on_request == {"ok": 1.0}


def test_an_older_ptyd_without_the_list_reads_as_empty(monkeypatch):
    monkeypatch.setattr(pc, "_c", lambda: _Client({"sessions": []}))
    rows = pc.list_sessions()
    assert rows.trusted is True and rows.closed_on_request == {}
    monkeypatch.setattr(pc, "_c", lambda: _Client({"sessions": [], "closed_on_request": "x"}))
    assert pc.list_sessions().closed_on_request == {}


def test_pane_rows_carry_the_list_and_a_closed_lifecycle(monkeypatch):
    monkeypatch.setattr(pc, "_c", lambda: _Client({
        "sessions": [
            {"id": "asked", "alive": False, "exit_code": -15, "close_requested_at": 3.0},
            {"id": "died", "alive": False, "exit_code": 1, "close_requested_at": None},
            {"id": "up", "alive": True},
        ],
        "closed_on_request": [{"id": "asked", "requested_at": 3.0}],
    }))
    panes = holo_terminal.list_panes_rich()
    assert panes.enumeration_ok is True and panes.closed_on_request == {"asked": 3.0}
    states = {p["pane_id"]: p["lifecycle_state"] for p in panes}
    assert states == {"asked": "closed", "died": "crashed", "up": "open"}


def test_unreachable_ptyd_carries_no_list(monkeypatch):
    class _Down:
        def get(self, path, **kw):
            raise httpx.ConnectError("refused")

    monkeypatch.setattr(pc, "_c", lambda: _Down())
    panes = holo_terminal.list_panes_rich()
    assert panes.enumeration_ok is False and panes.closed_on_request == {}


# --- end to end: real ptyd app, real client, real recorder ----------------------------

@pytest.fixture
def recdir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / "pane_logs")
    monkeypatch.setattr(config, "RECORDER_ENABLED", True)
    store._reset_state()
    yield tmp_path / "pane_logs"
    store._reset_state()


@pytest.fixture
def real_ptyd(monkeypatch, posix_tty):
    """ptyd's own app, in-process, behind the real client. Yields a spawn helper."""
    root = str(Path(__file__).resolve().parents[2] / "pty_terminal")
    sys.path.insert(0, root)
    from fastapi.testclient import TestClient

    from ptyd import daemon

    monkeypatch.setattr(daemon, "KILL_CHILDREN_ON_EXIT", True)
    monkeypatch.setattr(config, "PTYD_BASE", "http://127.0.0.1:1")   # dead: never the live ptyd
    for var in ("PTYD_BASE", "PTYD_PORT", "PTYD_HOST", "OBSERVATORY_PORT"):
        monkeypatch.delenv(var, raising=False)
    pc.reset()
    try:
        with TestClient(daemon.app) as client:
            monkeypatch.setattr(pc, "_c", lambda: client)
            spawned: list[str] = []

            def spawn():
                info = pc.spawn(["/bin/sleep", "60"], cwd="/tmp", label="close-test")
                spawned.append(info["id"])
                return info

            try:
                yield spawn
            finally:
                for sid in spawned:
                    client.delete(f"/sessions/{sid}", params={"force": 1})
    finally:
        daemon.manager.shutdown(kill_children=True)
        daemon.manager._sessions.clear()
        daemon.manager._loop = None
        pc.reset()
        sys.path.remove(root)


def _poll(now):
    panes = holo_terminal.list_panes_rich()
    store.sync(panes, {p["pane_id"]: "agent output" for p in panes}, now=now)
    return panes


def _state(sid):
    rows = [r for r in store.list_recordings() if r.get("sid") == sid]
    return [r.get("state") for r in rows]


def test_a_force_delete_through_ptyd_seals_closed(recdir, real_ptyd):
    sid = real_ptyd()["id"]
    _poll(1.0)
    assert (recdir / "open" / f"{sid}.meta.json").exists()
    # The Foundry's way: straight to ptyd, no word to the observatory.
    assert pc.kill(sid, force=True).get("ok")
    _poll(2.0)
    assert _state(sid) == ["closed"]
    _poll(3.0)
    assert _state(sid) == ["closed"], "one row, one transition"


def test_a_plain_delete_through_ptyd_seals_closed(recdir, real_ptyd):
    sid = real_ptyd()["id"]
    _poll(1.0)
    assert pc.kill(sid, force=False).get("ok")
    deadline = time.time() + 5
    while time.time() < deadline:                    # the SIGTERM'd child is reaped by the pruner
        row = next((p for p in holo_terminal.list_panes_rich() if p["pane_id"] == sid), None)
        if row is None or row["dead"]:
            break
        time.sleep(0.2)
    _poll(2.0)
    assert _state(sid) == ["closed"]


def test_a_process_that_dies_by_itself_still_reads_crashed(recdir, real_ptyd):
    info = real_ptyd()
    sid = info["id"]
    _poll(1.0)
    os.kill(info["pid"], signal.SIGKILL)             # nobody asked ptyd
    deadline = time.time() + 5
    while time.time() < deadline:
        row = next((p for p in holo_terminal.list_panes_rich() if p["pane_id"] == sid), None)
        if row is not None and row["dead"]:
            break
        time.sleep(0.2)
    _poll(2.0)
    assert _state(sid) == ["crashed"]
