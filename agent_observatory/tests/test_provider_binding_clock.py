"""Option-B binding clock: accepted traffic/provider birth, across every provider lane."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from api import pane_actions
from chat_history import provider_coordinator as pc
from chat_history import provider_session_registry as psr
from chat_history import store, vendor_ingest
from observatory import actions, ptyd_client


PANE = "clock1234abcd"
SESSION = "11111111-2222-4333-8444-555555555555"
NOW = datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc)


def _pane(cli="claude"):
    return {"pane_id": PANE, "addr": PANE, "pid": 4242, "command": cli,
            "runtime": cli, "cwd": "/tmp/clock", "created_at": NOW.timestamp() - 600}


def _record(cli, *, path="", current=True, minted=None):
    rec = {
        "cli": cli, "session_uuid": SESSION if path else "",
        "requested_source": "provider", "effective_source": "provider",
        "fallback_reason": "", "binding": "minted" if path else "pending",
        "cwd": "/tmp/clock", "transcript_path": str(path),
        "minted_at": (minted or NOW - timedelta(minutes=10)).isoformat(),
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": False,
    }
    if current:
        rec["binding_clock_version"] = 1
    psr.record_spawn(PANE, rec)
    return rec


def _log(*events, gap=0, first_seq=None):
    rows = [dict(e) for e in events]
    return {"ok": True, "seq": max((e.get("seq", 0) for e in rows), default=0),
            "first_seq": ((rows[0].get("seq", 0) if rows else 0)
                          if first_seq is None else first_seq),
            "gap": gap, "session_started_at": NOW.timestamp() - 600, "events": rows}


def _event(*, source="direct_terminal", at=None, seq=1, text="hi"):
    return {"seq": seq, "source": source, "at": NOW.timestamp() if at is None else at,
            "text": text}


def _discovery(monkeypatch, cli, calls, *, birth=None):
    original = pc._ADAPTERS[cli]

    def discover(pane, record, *, age_s, timeout_s):
        calls.append((age_s, record.get("_binding_window_opened")))
        if birth is not None:
            return {"bind": {"transcript_path": str(birth), "session_uuid": SESSION,
                             "via": "test_birth"}}
        if age_s >= timeout_s:
            return {"fallback": "test_bind_timeout"}
        return {"wait": "test_evidence_pending"}

    monkeypatch.setitem(pc._ADAPTERS, cli,
                        replace(original, discover=discover, open_transcripts=None))


@pytest.mark.parametrize("cli", ["codex", "kimi", "qwen", "grok", "opencode", "hermes"])
def test_all_discovery_lanes_idle_past_spawn_timeout_wait_then_start_from_first_prompt(
        monkeypatch, cli):
    """Spawn age is irrelevant; each discovery lane gets 120 s after its first direct turn."""
    _record(cli)
    calls = []
    _discovery(monkeypatch, cli, calls)
    monkeypatch.setattr(ptyd_client, "input_log", lambda pane_id, after=0: _log())

    report = pc.tick([_pane(cli)], now=NOW)
    assert report[PANE] == {"waiting": "test_evidence_pending"}
    rec = psr.lookup(PANE)
    assert rec["effective_source"] == "provider" and "bind_started_at" not in rec
    assert rec["binding_pending_reason"].startswith("binding_pending:")
    assert calls[-1] == (0.0, False), f"{cli} still received pane age"

    monkeypatch.setattr(ptyd_client, "input_log",
                        lambda pane_id, after=0: _log(_event()))
    pc.tick([_pane(cli)], now=NOW + timedelta(seconds=10))
    rec = psr.lookup(PANE)
    assert rec["bind_anchor"] == "direct_terminal_ledger"
    assert rec["bind_input_seq"] == 1
    assert calls[-1] == (10.0, True)

    report = pc.tick([_pane(cli)], now=NOW + timedelta(seconds=121))
    assert report[PANE] == {"failed": "test_bind_timeout"}
    assert psr.lookup(PANE)["fallback_reason"] == "test_bind_timeout"


def test_claude_idle_past_spawn_timeout_stays_provider_pending_without_traffic(
        tmp_path, monkeypatch):
    path = tmp_path / f"{SESSION}.jsonl"
    _record("claude", path=path)
    monkeypatch.setattr(ptyd_client, "input_log", lambda pane_id, after=0: _log())
    report = pc.tick([_pane()], now=NOW)
    assert report[PANE] == {"waiting": "transcript_awaiting_first_accepted_turn"}
    rec = psr.lookup(PANE)
    assert rec["effective_source"] == "provider" and "bind_started_at" not in rec
    assert rec["binding_pending_reason"] == \
        "binding_pending:transcript_awaiting_first_accepted_turn"


def test_claude_first_accepted_send_opens_binding_window_at_event_time(
        tmp_path, monkeypatch):
    path = tmp_path / f"{SESSION}.jsonl"
    _record("claude", path=path)
    event = _event(source="observatory_sendbox", seq=7)
    monkeypatch.setattr(actions, "send_to_pane_by_id", lambda pane_id, **kwargs: {
        "ok": True, "sent": True, "submitted": True,
        "session_started_at": NOW.timestamp() - 600, "input_events": [event]})
    monkeypatch.setattr(store, "resolve_pane", lambda pane_id: _pane())
    monkeypatch.setattr(store, "append_user_message",
                        lambda pane, text, **kwargs: {"ok": True, "appended": True})
    response = asyncio.run(pane_actions.api_pane_send(
        PANE, {"pane_id": PANE, "text": "hi", "enter": True}))
    assert response.status_code == 200
    rec = psr.lookup(PANE)
    assert rec["bind_anchor"] == "accepted_submit" and rec["bind_input_seq"] == 7
    assert datetime.fromisoformat(rec["bind_started_at"]).timestamp() == event["at"]


def test_claude_direct_terminal_first_event_opens_window_when_complete(
        tmp_path, monkeypatch):
    path = tmp_path / f"{SESSION}.jsonl"
    _record("claude", path=path)
    monkeypatch.setattr(ptyd_client, "input_log",
                        lambda pane_id, after=0: _log(_event(seq=1)))
    pc.tick([_pane()], now=NOW + timedelta(seconds=5))
    rec = psr.lookup(PANE)
    assert rec["bind_anchor"] == "direct_terminal_ledger" and rec["bind_input_seq"] == 1
    assert datetime.fromisoformat(rec["bind_started_at"]).timestamp() == NOW.timestamp()


def _claude_row(session=SESSION, *, rtype="user", text="hi"):
    return {"type": rtype, "uuid": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "parentUuid": None, "sessionId": session, "isSidechain": False,
            "timestamp": NOW.isoformat(), "message": {"content": text}}


def test_claude_exact_minted_file_born_after_long_idle_binds(tmp_path, monkeypatch):
    path = tmp_path / f"{SESSION}.jsonl"
    _record("claude", path=path)
    monkeypatch.setattr(ptyd_client, "input_log", lambda pane_id, after=0: _log())
    pc.tick([_pane()], now=NOW)
    user = _claude_row()
    assistant = _claude_row(rtype="assistant", text="late file reply")
    assistant.update({"uuid": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                      "parentUuid": user["uuid"],
                      "message": {"content": [{"type": "text", "text": "late file reply"}]}})
    store.append_user_message(_pane(), "hi", source="direct_terminal", input_seq=1)
    path.write_text("".join(json.dumps(row) + "\n" for row in (user, assistant)),
                    encoding="utf-8")
    for offset in range(1, 7):
        pc.tick([_pane()], now=NOW + timedelta(seconds=offset))
    rec = psr.lookup(PANE)
    assert rec["effective_source"] == "provider" and rec["fallback_reason"] == ""
    assert rec["bind_anchor"] == "provider_birth"
    assert "binding_pending_reason" not in rec
    markdown = next(psr.registry_path().parent.glob("chat_*.md")).read_text(encoding="utf-8")
    assert markdown.count("late file reply") == 1 and markdown.count("- assistant") == 1


def test_claude_missing_file_falls_back_120s_after_accepted_turn(tmp_path, monkeypatch):
    path = tmp_path / f"{SESSION}.jsonl"
    _record("claude", path=path, minted=NOW - timedelta(days=1))
    psr.mark_binding_started(PANE, started_at=NOW.isoformat(),
                             anchor="accepted_submit", input_seq=4)
    report = pc.tick([_pane()], now=NOW + timedelta(seconds=121))
    assert report[PANE] == {"failed": "transcript_never_appeared"}
    assert psr.lookup(PANE)["fallback_reason"] == "transcript_never_appeared"


def test_claude_minted_file_with_wrong_session_id_fails_closed(tmp_path):
    path = tmp_path / f"{SESSION}.jsonl"
    _record("claude", path=path)
    wrong = "99999999-2222-4333-8444-555555555555"
    path.write_text(json.dumps(_claude_row(wrong)) + "\n", encoding="utf-8")
    report = pc.tick([_pane()], now=NOW)
    assert report[PANE]["failed"].startswith("session_id_mismatch:")
    assert psr.lookup(PANE)["effective_source"] == "screen"


def test_antigravity_failed_sendbox_delivery_does_not_open_window(monkeypatch):
    _record("antigravity")
    calls = []
    _discovery(monkeypatch, "antigravity", calls)
    failed = _event(source="observatory_sendbox", seq=1)
    monkeypatch.setattr(ptyd_client, "input_log",
                        lambda pane_id, after=0: _log(failed))
    report = pc.tick([_pane("antigravity")], now=NOW + timedelta(minutes=10))
    assert report[PANE] == {"waiting": "test_evidence_pending"}
    assert calls[-1] == (0.0, False)
    assert "bind_started_at" not in psr.lookup(PANE)


def test_antigravity_later_valid_hook_binds_after_failed_attempt(tmp_path, monkeypatch):
    _record("antigravity")
    failed = _event(source="observatory_sendbox", seq=1)
    monkeypatch.setattr(ptyd_client, "input_log",
                        lambda pane_id, after=0: _log(failed))
    calls = []
    birth = tmp_path / "transcript_full.jsonl"
    birth.write_text("{}\n", encoding="utf-8")
    _discovery(monkeypatch, "antigravity", calls, birth=birth)
    report = pc.tick([_pane("antigravity")], now=NOW + timedelta(minutes=10))
    assert report[PANE] == {"bound": "test_birth"}
    rec = psr.lookup(PANE)
    assert rec["binding"] == "test_birth" and rec["bind_anchor"] == "provider_birth"


def test_antigravity_accepted_send_still_times_out_after_120s_of_hook_silence(monkeypatch):
    _record("antigravity")
    psr.mark_binding_started(PANE, started_at=NOW.isoformat(),
                             anchor="accepted_submit", input_seq=1)
    calls = []
    _discovery(monkeypatch, "antigravity", calls)
    report = pc.tick([_pane("antigravity")], now=NOW + timedelta(seconds=121))
    assert report[PANE] == {"failed": "test_bind_timeout"}


def test_antigravity_direct_terminal_complete_ledger_keeps_conservative_anchor(monkeypatch):
    _record("antigravity")
    calls = []
    _discovery(monkeypatch, "antigravity", calls)
    failed = _event(source="observatory_sendbox", seq=1, at=NOW.timestamp() - 30)
    monkeypatch.setattr(ptyd_client, "input_log",
                        lambda pane_id, after=0: _log(failed, _event(seq=2)))
    pc.tick([_pane("antigravity")], now=NOW + timedelta(seconds=12))
    rec = psr.lookup(PANE)
    assert rec["bind_anchor"] == "direct_terminal_ledger" and rec["bind_input_seq"] == 2
    assert calls[-1] == (12.0, True)


@pytest.mark.parametrize("raw", [None, _log(_event(), gap=2, first_seq=3),
                                  _log({**_event(), "at": "missing"})])
def test_incomplete_ledger_and_missing_timestamp_keep_existing_fail_direction(monkeypatch, raw):
    _record("qwen", minted=NOW - timedelta(minutes=10))
    calls = []
    _discovery(monkeypatch, "qwen", calls)
    monkeypatch.setattr(ptyd_client, "input_log", lambda pane_id, after=0: raw)
    report = pc.tick([_pane("qwen")], now=NOW)
    assert report[PANE] == {"failed": "test_bind_timeout"}
    assert "bind_started_at" not in psr.lookup(PANE)


def test_old_pending_registry_record_migrates_without_per_tick_rewrite(monkeypatch):
    _record("qwen", current=False)
    calls = []
    _discovery(monkeypatch, "qwen", calls)
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(), complete=True))
    saves = []
    original_save = psr._save
    monkeypatch.setattr(psr, "_save", lambda data: (saves.append(1), original_save(data))[1])
    pc.tick([_pane("qwen")], now=NOW)
    assert len(saves) == 1, "the first visible-pending reason is the one migration write"
    pc.tick([_pane("qwen")], now=NOW + timedelta(seconds=10))
    assert len(saves) == 1, "a quiet old row rewrote provider_sessions.json"
    assert psr.lookup(PANE)["effective_source"] == "provider"


def test_already_fallen_back_record_is_not_silently_promoted(tmp_path):
    path = tmp_path / f"{SESSION}.jsonl"
    _record("claude", path=path)
    psr.mark_fallback(PANE, "historical_spawn_timeout")
    path.write_text(json.dumps(_claude_row()) + "\n", encoding="utf-8")
    assert pc.tick([_pane()], now=NOW) == {}
    rec = psr.lookup(PANE)
    assert rec["effective_source"] == "screen"
    assert rec["fallback_reason"] == "historical_spawn_timeout"
    assert "bind_started_at" not in rec
