"""Hold parking and provider-pane retirement lifecycle regressions."""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

import closed_session_history as csh
import pytest

from chat_history import ledger_consumer
from chat_history import pane_lifecycle
from chat_history import provider_coordinator as pc
from chat_history import provider_session_registry as psr
from chat_history import store
from observatory import actions, config, holo_terminal
from recorder import store as recorder_store
from runtime import loops


PANE = "a1b2c3d4e5f6"
SESSION = "11111111-2222-4333-8444-555555555555"
START = 1000.0


@pytest.fixture(autouse=True)
def _reset_provider_process_state():
    pc._STATE_MEMO.clear()
    pc._FD_REVERIFIED.clear()
    store._DEDUP_CACHE.clear()
    recorder_store._reset_state()
    yield
    pc._STATE_MEMO.clear()
    pc._FD_REVERIFIED.clear()
    store._DEDUP_CACHE.clear()
    recorder_store._reset_state()


def _row(pane_id=PANE, *, dead=False):
    return {"pane_id": pane_id, "addr": pane_id, "pid": 4242,
            "created_at": START, "process_start_time": START,
            "agent_kind": "claude", "runtime": "claude", "command": "claude",
            "cwd": "/tmp/provider-lifecycle", "dead": dead}


def _rec(rtype, uuid, *, parent=None, body=None, blocks=None):
    rec = {"type": rtype, "uuid": uuid, "parentUuid": parent, "sessionId": SESSION,
           "isSidechain": False, "timestamp": "2026-08-17T08:00:00.000Z"}
    rec["message"] = {"content": body if body is not None else blocks}
    return rec


def _records(*turns):
    rows = []
    parent = None
    serial = 1
    for prompt, reply in turns:
        user_uuid = f"00000000-0000-4000-8000-{serial:012d}"
        serial += 1
        reply_uuid = f"00000000-0000-4000-8000-{serial:012d}"
        serial += 1
        user = _rec("user", user_uuid, parent=parent, body=prompt)
        assistant = _rec("assistant", reply_uuid, parent=user_uuid,
                         blocks=[{"type": "text", "text": reply}])
        rows.extend((user, assistant))
        parent = reply_uuid
    return rows


def _write(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")


def _bind(tmp_path, pane_id=PANE, *, minted_epoch=0.0):
    path = tmp_path / f"{pane_id}-{SESSION}.jsonl"
    psr.record_spawn(pane_id, {
        "cli": "claude", "session_uuid": SESSION, "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "cwd": "/tmp/provider-lifecycle",
        "transcript_path": str(path), "minted_at": "2026-08-16T00:00:00+03:00",
        "minted_epoch": minted_epoch, "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": False,
    }, session_started_at=START)
    return path


def _ledger_user(text, seq=1, pane_id=PANE):
    result = store.append_user_message(
        _row(pane_id), text, source="observatory_sendbox", input_seq=seq,
        session_started_at=START)
    assert result.get("appended"), result


def _seed_parkable_hold(tmp_path):
    path = _bind(tmp_path)
    _ledger_user("owned sentinel")
    _write(path, _records(("say yeehaa", "WITHHELD OLD REPLY"),
                          ("owned sentinel", "owned sentinel reply")))
    return path


def _complete(digest="stable", seq=1):
    return {"complete": True, "seq": seq, "digest": digest}


def _write_consumer_cursor(cursor=1):
    state = ledger_consumer._fresh_state(PANE, START)
    state["cursor"] = cursor
    store._atomic_write_json(ledger_consumer._state_path(PANE, START), state)


def _ledger_body(*, seq=1, first_seq=1, gap=0, started_at=START):
    events = [] if seq == 0 else [{
        "seq": 1, "source": "observatory_sendbox", "data": "owned sentinel\r",
        "at": START + 1,
    }]
    if seq > 1:
        events.append({
            "seq": 2, "source": "direct_terminal", "data": "unrelated later\r",
            "at": START + 2,
        })
    return {"ok": True, "seq": seq, "first_seq": first_seq, "gap": gap,
            "session_started_at": started_at, "events": events}


def _state():
    return pc._load_state(PANE, SESSION)


def _chat_text():
    files = list(Path(config.CHAT_HISTORY_DIR).glob("*.md"))
    return files[0].read_text(encoding="utf-8") if files else ""


def test_no_ledger_hold_parks_after_four_complete_unchanged_sweeps(tmp_path, monkeypatch):
    _seed_parkable_hold(tmp_path)
    monkeypatch.setattr(pc, "_complete_ledger_snapshot",
                        lambda *a, **k: _complete())
    reports = [pc.tick([_row()], ledger_swept=True)[PANE] for _ in range(4)]
    assert reports[-1]["parked"] == 1
    hold = next(iter(_state()["holds"].values()))
    assert hold["state"] == "parked" and hold["unchanged_ticks"] == 4
    assert "reply_parked:1" in psr.lookup(PANE)["hold_reason"]
    assert "WITHHELD OLD REPLY" not in _chat_text()


def test_incomplete_ledger_hold_stays_pending_and_fail_closed(tmp_path, monkeypatch):
    _seed_parkable_hold(tmp_path)
    monkeypatch.setattr(pc, "_complete_ledger_snapshot",
                        lambda *a, **k: {"complete": False, "seq": -1, "digest": ""})
    for _ in range(12):
        report = pc.tick([_row()], ledger_swept=True)[PANE]
    hold = next(iter(_state()["holds"].values()))
    assert hold["state"] == "pending" and hold["unchanged_ticks"] == 0
    assert report["parked"] == 0 and "WITHHELD OLD REPLY" not in _chat_text()


def test_provider_hold_snapshot_requires_consumer_from_zero_identity_cursor_and_no_overflow(
        tmp_path, monkeypatch):
    """Exercise the production proof seam itself; every uncertainty fails closed."""
    _seed_parkable_hold(tmp_path)
    _write_consumer_cursor(1)
    body = _ledger_body()
    monkeypatch.setattr(ledger_consumer.ptyd_client, "input_log",
                        lambda pane_id, after=0: dict(body))
    turns = pc._ledger_user_turns(_row())

    assert not ledger_consumer.provider_hold_snapshot(
        _row(), turns, consumer_ran=False)["complete"]
    complete = ledger_consumer.provider_hold_snapshot(_row(), turns, consumer_ran=True)
    assert complete["complete"] and complete["seq"] == 1 and complete["digest"]

    for update in ({"gap": 1}, {"gap": 0, "first_seq": 2},
                   {"first_seq": 1, "session_started_at": START + 1}):
        body.update(update)
        assert not ledger_consumer.provider_hold_snapshot(
            _row(), turns, consumer_ran=True)["complete"]
    body["session_started_at"] = START
    _write_consumer_cursor(0)
    assert not ledger_consumer.provider_hold_snapshot(
        _row(), turns, consumer_ran=True)["complete"]

    _write_consumer_cursor(1)
    sidecar = ledger_consumer._overflow_path(PANE, START)
    ledger_consumer._overflow_append(sidecar, {
        "op": "queue", "seq": 2, "source": "direct_terminal", "text": "recoverable"})
    assert not ledger_consumer.provider_hold_snapshot(
        _row(), turns, consumer_ran=True)["complete"]


def test_coordinator_production_proof_stays_pending_resets_on_change_then_parks(
        tmp_path, monkeypatch):
    """No mocked `_complete_ledger_snapshot`: coordinator consumes the real proof contract."""
    _seed_parkable_hold(tmp_path)
    _write_consumer_cursor(1)
    body = _ledger_body()
    monkeypatch.setattr(ledger_consumer.ptyd_client, "input_log",
                        lambda pane_id, after=0: dict(body))

    pc.tick([_row()], ledger_swept=False)
    assert next(iter(_state()["holds"].values()))["unchanged_ticks"] == 0
    body["gap"] = 1
    pc.tick([_row()], ledger_swept=True)
    assert next(iter(_state()["holds"].values()))["unchanged_ticks"] == 0
    body["gap"] = 0
    sidecar = ledger_consumer._overflow_path(PANE, START)
    ledger_consumer._overflow_append(sidecar, {
        "op": "queue", "seq": 2, "source": "direct_terminal", "text": "recoverable"})
    pc.tick([_row()], ledger_swept=True)
    assert next(iter(_state()["holds"].values()))["unchanged_ticks"] == 0
    sidecar.unlink()

    for _ in range(3):
        pc.tick([_row()], ledger_swept=True)
    assert next(iter(_state()["holds"].values()))["unchanged_ticks"] == 3

    # A new, durably consumed but unrelated ledger turn changes the proof digest.  It cannot
    # authorize the held provider prompt, and it restarts the four-observation count at one.
    _ledger_user("unrelated later", seq=2)
    _write_consumer_cursor(2)
    body.update(_ledger_body(seq=2))
    pc.tick([_row()], ledger_swept=True)
    assert next(iter(_state()["holds"].values()))["unchanged_ticks"] == 1
    for _ in range(3):
        pc.tick([_row()], ledger_swept=True)
    hold = next(iter(_state()["holds"].values()))
    assert hold["state"] == "parked" and hold["unchanged_ticks"] == 4
    assert "WITHHELD OLD REPLY" not in _chat_text()


def test_pending_hold_counter_resets_when_ledger_or_provider_group_changes(tmp_path, monkeypatch):
    path = _seed_parkable_hold(tmp_path)
    snapshot = {"value": _complete("ledger-a", 1)}
    monkeypatch.setattr(pc, "_complete_ledger_snapshot", lambda *a, **k: snapshot["value"])
    for _ in range(3):
        pc.tick([_row()], ledger_swept=True)
    assert next(iter(_state()["holds"].values()))["unchanged_ticks"] == 3
    snapshot["value"] = _complete("ledger-b", 2)
    pc.tick([_row()], ledger_swept=True)
    assert next(iter(_state()["holds"].values()))["unchanged_ticks"] == 1
    changed = _records(("say yeehaa", "WITHHELD OLD REPLY"),
                       ("owned sentinel", "owned sentinel reply"))
    # Append-only late membership in the first group (a tool/reply continuation), not a source
    # rewrite: the consumed prefix remains byte-identical while the provider identity changes.
    changed.append(_rec(
        "assistant", "00000000-0000-4000-8000-000000000099",
        parent=changed[1]["uuid"], blocks=[{"type": "text", "text": "late fragment"}]))
    _write(path, changed)
    pc.tick([_row()], ledger_swept=True)
    assert next(iter(_state()["holds"].values()))["unchanged_ticks"] == 1
    assert not psr.lookup(PANE)["health"]["stopped"]


def test_parked_hold_never_aligns_to_a_later_repeated_prompt(tmp_path, monkeypatch):
    # The historical damage shape from the card: four ledger-owned turns already exist, while
    # provider turn 3 is an extra ``say yeehaa`` with no ledger identity of its own.  The fourth
    # ledger turn is deliberately unrelated, so text/position guessing cannot authorize it.
    path = _bind(tmp_path)
    for seq, prompt in enumerate(
            ("owned zero", "owned one", "owned two", "unrelated fourth"), start=1):
        _ledger_user(prompt, seq=seq)
    initial = _records(
        ("owned zero", "reply zero"),
        ("owned one", "reply one"),
        ("owned two", "reply two"),
        ("say yeehaa", "WITHHELD OLD REPLY"),
    )
    _write(path, initial)
    monkeypatch.setattr(pc, "_complete_ledger_snapshot", lambda *a, **k: _complete())
    # The first pass establishes the tail-size baseline; the next four are the complete,
    # unchanged settled observations that earn parking.
    for _ in range(5):
        pc.tick([_row()], ledger_swept=True)
    hold = next(iter(_state()["holds"].values()))
    assert hold["state"] == "parked" and hold["seq"] == 3

    # A future submission of the same text owns only the new provider group.  The parked old
    # group is skipped before alignment, so it cannot consume this new seq=5 authorization slot.
    _ledger_user("say yeehaa", seq=5)
    _write(path, _records(
        ("owned zero", "reply zero"),
        ("owned one", "reply one"),
        ("owned two", "reply two"),
        ("say yeehaa", "WITHHELD OLD REPLY"),
        ("say yeehaa", "AUTHORIZED NEW REPLY"),
    ))
    pc.tick([_row()], ledger_swept=True)
    pc.tick([_row()], ledger_swept=True)
    text = _chat_text()
    assert "WITHHELD OLD REPLY" not in text
    assert text.count("AUTHORIZED NEW REPLY") == 1
    assert next(iter(_state()["holds"].values()))["state"] == "parked"


def test_parked_reply_stays_withheld_and_visible_after_restart(tmp_path, monkeypatch):
    _seed_parkable_hold(tmp_path)
    monkeypatch.setattr(pc, "_complete_ledger_snapshot", lambda *a, **k: _complete())
    for _ in range(4):
        pc.tick([_row()], ledger_swept=True)
    pc._STATE_MEMO.clear()
    store._DEDUP_CACHE.clear()
    report = pc.tick([_row()], ledger_swept=True)[PANE]
    assert report["parked"] == 1 and report["hold_reason"].startswith("reply_parked:1")
    assert "WITHHELD OLD REPLY" not in _chat_text()


def test_store_refused_hold_is_not_parked_while_live_and_recoverable(tmp_path, monkeypatch):
    path = _bind(tmp_path)
    _ledger_user("owned prompt")
    _write(path, _records(("owned prompt", "reply after store recovers")))
    monkeypatch.setattr(pc, "_complete_ledger_snapshot", lambda *a, **k: _complete())
    real_append = store.append_provider_assistant_message
    monkeypatch.setattr(store, "append_provider_assistant_message",
                        lambda *a, **k: {"ok": True, "appended": False, "skipped": "size_cap"})
    for _ in range(10):
        report = pc.tick([_row()], ledger_swept=True)[PANE]
    hold = next(iter(_state()["holds"].values()))
    assert hold["reason"] == "store_refused:size_cap" and hold["state"] == "pending"
    assert report["parked"] == 0
    monkeypatch.setattr(store, "append_provider_assistant_message", real_append)
    pc.tick([_row()], ledger_swept=True)
    assert "reply after store recovers" in _chat_text()
    assert _state()["holds"] == {} and psr.lookup(PANE).get("hold_reason") is None


def test_hold_log_first_transition_and_every_128th_tick_only(tmp_path, monkeypatch, caplog):
    _seed_parkable_hold(tmp_path)
    monkeypatch.setattr(pc, "_complete_ledger_snapshot",
                        lambda *a, **k: {"complete": False, "seq": -1, "digest": ""})
    with caplog.at_level(logging.INFO):
        for _ in range(130):
            pc.tick([_row()], ledger_swept=True)
    pending = [m for m in caplog.messages if "settled reply HOLD pending" in m]
    parked = [m for m in caplog.messages if "settled reply PARKED" in m]
    assert len(pending) == 2 and "observations=128" in pending[-1]
    assert parked == []


def test_close_drains_ledger_before_kill_and_ticks_provider_before_retire(tmp_path, monkeypatch):
    _bind(tmp_path)
    calls = []
    monkeypatch.setattr(actions.holo_terminal, "list_panes", lambda: [_row()])
    monkeypatch.setattr(actions.holo_terminal, "list_panes_rich", lambda: [_row()])
    monkeypatch.setattr(ledger_consumer, "consume_pane",
                        lambda row: calls.append("consume") or {"error": None, "gap": 0})
    monkeypatch.setattr(pc, "tick_pane",
                        lambda row, **kw: calls.append(f"tick:{bool(kw.get('final'))}") or {})
    monkeypatch.setattr(actions.ptyd_client, "kill",
                        lambda pane_id, force=False: calls.append("kill") or {"ok": True})
    result = actions.close_pane(PANE)
    assert calls == ["consume", "tick:False", "kill", "tick:True"]
    assert result["ok"] and result["archive_finalized"] and result["provider_retired"]
    assert psr.lookup(PANE)["retire_reason"] == "observatory_close"
    assert recorder_store.list_recordings()[0]["state"] == "closed"


def test_close_parks_final_holds_without_writing_reply(tmp_path):
    _seed_parkable_hold(tmp_path)
    result = pane_lifecycle.after_close(_row(dead=True))
    assert result["provider_retired"]
    assert "WITHHELD OLD REPLY" not in _chat_text()
    hold = next(iter(_state()["holds"].values()))
    assert hold["state"] == "parked" and "reply_parked:1" in psr.lookup(PANE)["hold_reason"]


def test_concurrent_close_waits_for_archive_tick_and_retirement_remains_terminal(
        tmp_path, monkeypatch):
    """Pin the auditor's stale hold-save vs close-retirement interleaving deterministically."""
    _seed_parkable_hold(tmp_path)
    monkeypatch.setattr(pc, "_complete_ledger_snapshot", lambda *a, **k: _complete())
    original_save = psr._save
    hold_save_entered = threading.Event()
    release_hold_save = threading.Event()
    close_done = threading.Event()
    outcomes = {}

    def delayed_save(data):
        panes = data.get("panes") if isinstance(data, dict) else {}
        carries_hold = any(isinstance(v, dict) and v.get("hold_reason")
                           for v in (panes or {}).values())
        if threading.current_thread().name == "archive-tick" and carries_hold \
                and not hold_save_entered.is_set():
            hold_save_entered.set()
            assert release_hold_save.wait(2)
        original_save(data)

    def archive_tick():
        outcomes["tick"] = pc.tick([_row()], ledger_swept=True)

    def close():
        outcomes["close"] = pane_lifecycle.after_close(_row(dead=True))
        close_done.set()

    monkeypatch.setattr(psr, "_save", delayed_save)
    tick_thread = threading.Thread(target=archive_tick, name="archive-tick")
    tick_thread.start()
    assert hold_save_entered.wait(2)
    close_thread = threading.Thread(target=close, name="destructive-close")
    close_thread.start()
    assert not close_done.wait(0.05), "close must serialize behind the active cursor transaction"
    release_hold_save.set()
    tick_thread.join(2)
    close_thread.join(2)
    assert not tick_thread.is_alive() and not close_thread.is_alive()
    assert outcomes["close"]["provider_retired"]
    assert psr.lookup(PANE)["retired_at"]
    assert PANE not in psr.provider_panes()
    # A late generic registry writer is explicitly terminal-safe as well.
    before = psr.lookup(PANE)
    psr.mark_reply_hold(PANE, "stale late writer")
    assert psr.lookup(PANE) == before


def test_close_retains_markdown_provider_metadata_and_closed_viewer(tmp_path):
    path = _bind(tmp_path)
    _ledger_user("owned prompt")
    _write(path, _records(("owned prompt", "durable provider reply")))
    pc.tick([_row()]); pc.tick([_row()])
    before = _chat_text()
    assert "durable provider reply" in before
    pane_lifecycle.after_close(_row(dead=True))
    record = psr.lookup(PANE)
    assert _chat_text() == before
    assert record["effective_source"] == "provider" and record["transcript_path"] == str(path)
    assert record["session_uuid"] == SESSION and record["retired_at"]
    meta = csh.session_meta(PANE)
    assert meta["has_history"] and "chat" in meta["kinds"]


def test_provider_panes_excludes_retired_but_pane_records_keeps_it(tmp_path):
    _bind(tmp_path)
    assert PANE in psr.provider_panes()
    psr.mark_retired(PANE, "test")
    assert PANE not in psr.provider_panes()
    assert psr.pane_records()[PANE]["effective_source"] == "provider"


def test_gc_requires_two_successful_missing_sweeps_and_record_age(tmp_path):
    _bind(tmp_path, minted_epoch=900.0)
    first = pane_lifecycle.reconcile_live_panes([], now_epoch=1000.0)
    assert first["retired"] == [] and psr.lookup(PANE)["gc_missing_sweeps"] == 1
    second = pane_lifecycle.reconcile_live_panes([], now_epoch=1001.0)
    assert second["retired"] == [PANE]
    assert psr.lookup(PANE)["retire_reason"] == "gc_missing_pane"


def test_dead_provider_retires_immediately_without_postmortem_binding_verdict(
        tmp_path, monkeypatch):
    _bind(tmp_path, minted_epoch=900.0)

    def forbidden_tick(*_args, **_kwargs):
        raise AssertionError("a dead pane must not run a provider binding/fallback tick")

    monkeypatch.setattr(pc, "tick_pane", forbidden_tick)
    first = pane_lifecycle.reconcile_live_panes([_row(dead=True)], now_epoch=1000.0)
    second = pane_lifecycle.reconcile_live_panes([_row(dead=True)], now_epoch=1001.0)

    record = psr.lookup(PANE)
    assert first["crashed"] == [PANE] and first["retired"] == [PANE]
    assert second["crashed"] == [] and second["retired"] == []
    assert record["retire_reason"] == "pane_crashed" and record["retired_at"]
    assert record["effective_source"] == "provider"
    assert record["fallback_reason"] == ""


def test_gc_does_not_retire_on_list_failure_or_spawn_propagation_race(tmp_path, monkeypatch):
    _bind(tmp_path, minted_epoch=1000.0)
    failed = holo_terminal._PaneRows([], enumeration_ok=False)
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich", lambda: failed)
    loops._archive_chat_history_once()
    assert psr.lookup(PANE).get("gc_missing_sweeps") is None
    pane_lifecycle.reconcile_live_panes([], now_epoch=1010.0)
    pane_lifecycle.reconcile_live_panes([], now_epoch=1011.0)
    assert psr.lookup(PANE).get("retired_at") is None, "the 30-second birth race gate holds"
    pane_lifecycle.reconcile_live_panes([_row()], now_epoch=1012.0)
    assert psr.lookup(PANE).get("gc_missing_sweeps") is None, "reappearance clears candidate"


def test_malformed_200_idless_session_is_untrusted_through_holo_and_gc(
        tmp_path, monkeypatch):
    """A successful status code cannot turn an unusable session row into proof of absence."""
    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"sessions": [{}]}

    class Client:
        @staticmethod
        def get(path, **kwargs):
            return Response()

    monkeypatch.setattr(holo_terminal.ptyd_client, "_c", lambda: Client())
    rows = holo_terminal.list_panes_rich()
    assert rows == [] and rows.enumeration_ok is False

    pane_id = "live12345678"
    _bind(tmp_path, pane_id=pane_id, minted_epoch=900.0)
    first = pane_lifecycle.reconcile_live_panes(rows, now_epoch=1000.0)
    second = pane_lifecycle.reconcile_live_panes(rows, now_epoch=1001.0)
    assert first["skipped"] == second["skipped"] == "untrusted_enumeration"
    assert first["retired"] == second["retired"] == []
    assert psr.lookup(pane_id).get("gc_missing_sweeps") is None
    assert psr.lookup(pane_id).get("retired_at") is None

    # The production archive entry point consumes the same client and mapping.  Repeating it
    # cannot create even the first durable missing-sweep candidate.
    loops._archive_chat_history_once()
    loops._archive_chat_history_once()
    assert psr.lookup(pane_id).get("gc_missing_sweeps") is None
    assert psr.lookup(pane_id).get("retired_at") is None


def test_direct_ptyd_close_is_gc_retired_and_stays_retired_after_restart(tmp_path):
    _bind(tmp_path, minted_epoch=900.0)
    pane_lifecycle.reconcile_live_panes([], now_epoch=1000.0)
    pane_lifecycle.reconcile_live_panes([], now_epoch=1001.0)
    pc._STATE_MEMO.clear()
    pc._FD_REVERIFIED.clear()
    assert PANE not in pc.provider_pane_ids()
    assert pc.tick([]) == {}
    assert psr.lookup(PANE)["retired_at"]


def test_archive_kind_refused_queue_drains_before_retirement(tmp_path, monkeypatch):
    _bind(tmp_path)
    row = _row()
    pane = ledger_consumer._pane_from_row(row)
    sidecar = ledger_consumer._overflow_path(PANE, START)
    ledger_consumer._overflow_append(sidecar, {"op": "pane", "pane": pane})
    ledger_consumer._overflow_append(sidecar, {
        "op": "queue", "seq": 1, "source": "direct_terminal",
        "text": "queued immediately before close", "submitted_at": 1.0})
    monkeypatch.setattr(ledger_consumer.ptyd_client, "input_log", lambda sid, after=0: {
        "ok": True, "seq": 0, "first_seq": 0, "gap": 0,
        "session_started_at": START, "events": []})
    before = pane_lifecycle.before_close(row)
    assert before["archive_finalized"] and not sidecar.exists()
    pane_lifecycle.after_close(row)
    assert _chat_text().count("queued immediately before close") == 1
    assert psr.lookup(PANE)["retired_at"]
