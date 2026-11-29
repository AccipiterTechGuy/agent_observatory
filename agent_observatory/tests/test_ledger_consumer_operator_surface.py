"""Operator surface for the direct-terminal ledger consumer.

Read-only report + GET /api/chat_history/consumer_state. Pins:

  * per-pane cursor / ledger head / behind flag
  * gap count + lost total, quarantine depth, overflow queue depth
  * last error text + consecutive-failure streak
  * aggregate totals
  * degraded cases: ptyd unreachable, missing state, unparseable state,
    .corrupt.bak present, overflow unreadable, chat history disabled
  * the endpoint never drives a consumer tick and never writes state

Every behaviour is proven against the real state/overflow path helpers (no alternate
writer) with ptyd_client seams mocked where the live daemon is not under test.
"""
from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import chat_history.store as store
from chat_history import ledger_consumer as consumer
from observatory import config


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ("claude", "codex", "shell"))
    store._DEDUP_CACHE.clear()
    consumer._instance_memo.clear()
    consumer._error_streaks.clear()
    consumer._error_last.clear()
    yield d
    store._DEDUP_CACHE.clear()
    consumer._instance_memo.clear()
    consumer._error_streaks.clear()
    consumer._error_last.clear()


def _write_state(sid, started_at, *, cursor=0, gaps=None, quarantine=None):
    path = consumer._state_path(sid, started_at)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "session_id": sid,
        "session_started_at": str(started_at),
        "cursor": cursor,
        "gaps": gaps or {},
        "quarantine": quarantine or {},
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _write_overflow(sid, started_at, entries):
    """entries: list of (seq, source, text)."""
    path = consumer._overflow_path(sid, started_at)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"op": "pane", "pane": {"pane_id": sid}})]
    for seq, source, text in entries:
        lines.append(json.dumps({
            "op": "queue", "seq": seq, "source": source, "text": text,
            "submitted_at": "2026-08-03T12:00:00+00:00",
        }))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _pane(sid="p1", kind="claude", created_at="1000.0"):
    return {"pane_id": sid, "addr": sid, "agent_kind": kind, "created_at": created_at}


def _ledger(seq, *, first_seq=1, gap=0, started_at="1000.0", events=None):
    return {
        "ok": True,
        "seq": seq,
        "first_seq": first_seq,
        "gap": gap,
        "session_started_at": started_at,
        "events": events if events is not None else [],
    }


# --------------------------------------------------------------------------- healthy


def test_report_healthy_pane_not_flagged(chatdir, monkeypatch):
    _write_state("p1", "1000.0", cursor=7)
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log",
                        lambda sid, after=0: _ledger(7, started_at="1000.0"))

    rep = consumer.report_consumer_state(panes=[_pane()])
    assert rep["ok"] is True
    assert rep["condition"] is None
    assert len(rep["panes"]) == 1
    row = rep["panes"][0]
    assert row["pane_id"] == "p1"
    assert row["agent_kind"] == "claude"
    assert row["session_started_at"] == "1000.0"
    assert row["cursor"] == 7
    assert row["ledger_head_seq"] == 7
    assert row["cursor_behind"] is False
    assert row["overflow_depth"] == 0
    assert row["quarantine_depth"] == 0
    assert row["gap_count"] == 0
    assert row["error_streak"] == 0
    assert row["last_error"] is None
    assert row["flagged"] is False
    assert rep["totals"]["panes"] == 1
    assert rep["totals"]["flagged"] == 0


def test_report_skips_non_archive_kinds(chatdir, monkeypatch):
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "s1"}, {"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log",
                        lambda sid, after=0: _ledger(0, started_at="1"))
    panes = [_pane("s1", kind="bash"), _pane("p1", kind="claude", created_at="1")]
    _write_state("p1", "1", cursor=0)
    rep = consumer.report_consumer_state(panes=panes)
    assert [r["pane_id"] for r in rep["panes"]] == ["p1"]


# --------------------------------------------------------------------------- behind / overflow / gaps / quarantine / streak


def test_report_cursor_behind_is_flagged(chatdir, monkeypatch):
    _write_state("p1", "1000.0", cursor=3)
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log",
                        lambda sid, after=0: _ledger(9, started_at="1000.0"))

    rep = consumer.report_consumer_state(panes=[_pane()])
    row = rep["panes"][0]
    assert row["cursor"] == 3
    assert row["ledger_head_seq"] == 9
    assert row["cursor_behind"] is True
    assert row["flagged"] is True
    assert rep["totals"]["behind"] == 1
    assert rep["totals"]["flagged"] == 1


def test_report_overflow_depth_is_flagged(chatdir, monkeypatch):
    _write_state("p1", "1000.0", cursor=5)
    _write_overflow("p1", "1000.0", [
        (1, "direct_terminal", "held one"),
        (2, "direct_terminal", "held two"),
        (3, "direct_terminal", "held three"),
    ])
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log",
                        lambda sid, after=0: _ledger(5, started_at="1000.0"))

    rep = consumer.report_consumer_state(panes=[_pane()])
    row = rep["panes"][0]
    assert row["overflow_depth"] == 3
    assert row["flagged"] is True
    assert rep["totals"]["overflow_depth"] == 3


def test_report_gap_and_quarantine_depths(chatdir, monkeypatch):
    gaps = {
        "after:1": {"after": 1, "lost": 4, "evicted_upto": 5},
        "after:10": {"after": 10, "lost": 2, "evicted_upto": 12},
    }
    quarantine = {
        "direct_terminal#3": {"seq": 3, "reason": "not_chat", "text": "y"},
        "direct_terminal#4": {"seq": 4, "reason": "control", "text": "/model"},
        "direct_terminal#8": {"seq": 8, "reason": "mixed", "text": "x"},
    }
    _write_state("p1", "1000.0", cursor=12, gaps=gaps, quarantine=quarantine)
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log",
                        lambda sid, after=0: _ledger(12, started_at="1000.0"))

    row = consumer.report_consumer_state(panes=[_pane()])["panes"][0]
    assert row["gap_count"] == 2
    assert row["gap_lost"] == 6
    assert row["quarantine_depth"] == 3
    assert row["flagged"] is False  # gaps/quarantine alone do not flag the UI chip


def test_report_error_streak_and_last_error(chatdir, monkeypatch):
    _write_state("p1", "1000.0", cursor=1)
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log",
                        lambda sid, after=0: _ledger(1, started_at="1000.0"))
    consumer._note_error("p1", "input_log returned None")
    consumer._note_error("p1", "input_log returned None again")

    row = consumer.report_consumer_state(panes=[_pane()])["panes"][0]
    assert row["error_streak"] == 2
    assert row["last_error"] == "input_log returned None again"
    assert row["flagged"] is True
    assert consumer.report_consumer_state(panes=[_pane()])["totals"]["error_streaks"] == 1


def test_note_ok_clears_error_surface(chatdir, monkeypatch):
    consumer._note_error("p1", "boom")
    assert consumer._error_streaks["p1"] == 1
    assert consumer._error_last["p1"] == "boom"
    consumer._note_ok("p1")
    assert "p1" not in consumer._error_streaks
    assert "p1" not in consumer._error_last


# --------------------------------------------------------------------------- degraded cases


def test_report_ptyd_unreachable(chatdir, monkeypatch):
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked", lambda: None)
    # If the surface silently returned empty panes, this would look healthy.
    called = {"n": 0}

    def _boom(*a, **k):
        called["n"] += 1
        raise AssertionError("must not list panes when ptyd is unreachable")

    monkeypatch.setattr(consumer.ptyd_client, "input_log", _boom)
    rep = consumer.report_consumer_state(panes=[_pane()])
    assert rep["ok"] is False
    assert rep["condition"] == "ptyd_unreachable"
    assert rep["panes"] == []
    assert rep["totals"]["panes"] == 0
    assert called["n"] == 0


def test_report_missing_state_file(chatdir, monkeypatch):
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log",
                        lambda sid, after=0: _ledger(4, started_at="1000.0"))
    # no state file written
    row = consumer.report_consumer_state(panes=[_pane()])["panes"][0]
    assert "missing_state" in row["conditions"]
    assert row["cursor"] == 0
    assert row["ledger_head_seq"] == 4
    assert row["cursor_behind"] is True  # never consumed, ledger has events
    assert row["flagged"] is True


def test_report_unparseable_state(chatdir, monkeypatch):
    path = consumer._state_path("p1", "1000.0")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not-json", encoding="utf-8")
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log",
                        lambda sid, after=0: _ledger(0, started_at="1000.0"))

    row = consumer.report_consumer_state(panes=[_pane()])["panes"][0]
    assert "state_unreadable" in row["conditions"]
    assert row["cursor"] is None
    # not a silent empty healthy row
    assert row["conditions"]


def test_report_corrupt_bak_present(chatdir, monkeypatch):
    path = _write_state("p1", "1000.0", cursor=2)
    bak = path.with_name(path.name + ".corrupt.bak")
    bak.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log",
                        lambda sid, after=0: _ledger(2, started_at="1000.0"))

    row = consumer.report_consumer_state(panes=[_pane()])["panes"][0]
    assert "corrupt_bak" in row["conditions"]
    assert row["cursor"] == 2  # the live state still reads


def test_report_overflow_unreadable(chatdir, monkeypatch):
    _write_state("p1", "1000.0", cursor=1)
    opath = consumer._overflow_path("p1", "1000.0")
    opath.parent.mkdir(parents=True, exist_ok=True)
    # Make the file exist but unreadable by the load path: patch _overflow_load.
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log",
                        lambda sid, after=0: _ledger(1, started_at="1000.0"))
    opath.write_text('{"op":"queue"}\n', encoding="utf-8")
    monkeypatch.setattr(consumer, "_overflow_load", lambda path: None)

    row = consumer.report_consumer_state(panes=[_pane()])["panes"][0]
    assert "overflow_unreadable" in row["conditions"]


def test_report_chat_history_disabled(chatdir, monkeypatch):
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", False)
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: (_ for _ in ()).throw(AssertionError("no ptyd call")))
    rep = consumer.report_consumer_state(panes=[_pane()])
    assert rep["ok"] is True
    assert rep["condition"] == "chat_history_disabled"
    assert rep["panes"] == []


def test_report_ledger_unreachable(chatdir, monkeypatch):
    _write_state("p1", "1000.0", cursor=5)
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log", lambda sid, after=0: None)

    row = consumer.report_consumer_state(panes=[_pane()])["panes"][0]
    assert "ledger_unreachable" in row["conditions"]
    assert row["ledger_head_seq"] is None
    assert row["cursor"] == 5
    assert row["cursor_behind"] is False  # cannot claim behind without a head


# --------------------------------------------------------------------------- no side effects


def test_report_never_writes_or_ticks(chatdir, monkeypatch):
    path = _write_state("p1", "1000.0", cursor=2)
    before = path.read_text(encoding="utf-8")
    mtime = path.stat().st_mtime_ns
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log",
                        lambda sid, after=0: _ledger(4, started_at="1000.0"))

    ticks = {"n": 0}
    monkeypatch.setattr(consumer, "consume_pane",
                        lambda *a, **k: ticks.__setitem__("n", ticks["n"] + 1))
    monkeypatch.setattr(consumer, "consume_panes",
                        lambda *a, **k: ticks.__setitem__("n", ticks["n"] + 1))

    rep = consumer.report_consumer_state(panes=[_pane()])
    assert rep["panes"][0]["cursor_behind"] is True
    assert ticks["n"] == 0
    assert path.read_text(encoding="utf-8") == before
    assert path.stat().st_mtime_ns == mtime


# --------------------------------------------------------------------------- API route


def _api_client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api import chat_history as ch_api
    app = FastAPI()
    app.include_router(ch_api.chat_history_router)
    return TestClient(app)


def test_api_consumer_state_ok(chatdir, monkeypatch):
    _write_state("p1", "1000.0", cursor=3)
    _write_overflow("p1", "1000.0", [(1, "direct_terminal", "queued")])
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "p1"}])
    monkeypatch.setattr(consumer.ptyd_client, "input_log",
                        lambda sid, after=0: _ledger(3, started_at="1000.0"))
    # Force report to use our pane list (skip holo_terminal).
    real = consumer.report_consumer_state

    def _fixed():
        return real(panes=[_pane()])

    monkeypatch.setattr(consumer, "report_consumer_state", _fixed)

    c = _api_client(monkeypatch)
    r = c.get("/api/chat_history/consumer_state")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["totals"]["overflow_depth"] == 1
    assert body["panes"][0]["flagged"] is True
    assert body["panes"][0]["overflow_depth"] == 1


def test_api_consumer_state_ptyd_unreachable(chatdir, monkeypatch):
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked", lambda: None)
    c = _api_client(monkeypatch)
    r = c.get("/api/chat_history/consumer_state")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["condition"] == "ptyd_unreachable"
    assert body["panes"] == []


def test_api_consumer_state_not_captured_as_chat_id(chatdir, monkeypatch):
    """Literal path must win over /{chat_id} — otherwise we 404 as unknown chat."""
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked", lambda: [])
    c = _api_client(monkeypatch)
    r = c.get("/api/chat_history/consumer_state")
    assert r.status_code == 200
    assert "condition" in r.json() or "totals" in r.json()
    # A real unknown chat id still 404s.
    r2 = c.get("/api/chat_history/chat_20260803_000000_deadbeef")
    assert r2.status_code == 404


def test_frontend_wires_consumer_state_poll():
    """The Live History panel must fetch and render the operator surface."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    js = open(os.path.join(root, "static", "app.js"), encoding="utf-8").read()
    html = open(os.path.join(root, "templates", "live.html"), encoding="utf-8").read()
    css = open(os.path.join(root, "static", "app.css"), encoding="utf-8").read()
    assert "/api/chat_history/consumer_state" in js
    assert "refreshConsumerState" in js
    assert "consumerByPane" in js
    assert "ch-consumer" in js and 'id="ch-consumer"' in html
    assert ".ch-consumer" in css and ".ch-flag" in css
    assert "ch-flag" in js
