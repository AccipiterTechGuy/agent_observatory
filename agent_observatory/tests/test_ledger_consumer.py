"""The direct-terminal ledger consumer, proven the way this area learned to prove things.

Two layers, on purpose:

* **End-to-end through the real chain** — ptyd's own FastAPI app under the real
  ``ptyd_client`` (the ``TestClient`` seam from ``test_chat_ingress_real_ptyd.py``), a REAL
  child on a REAL pty, the real ``/sessions/{sid}/input`` handler for direct typing, the
  real send route for the composer, the real durable store. The only thing configured is
  where the app lives, and the only concession is that the "agent" pane is a ``cat`` child
  whose kind is admitted through ``CHAT_HISTORY_ARCHIVE_KINDS`` — the consumer's gate is
  config, and a cat pane exercises the identical code path.
* **Fake-``input_log`` pins** for the shapes a real ptyd never emits: out-of-order batches,
  blank texts, unknown provenance, a recycled session id, and a state file left behind by a
  crash. A fake is the honest way to test a reader against a writer that cannot produce
  them — the alternative is believing the writer is wrong in the right ways.

Acceptance coverage (the card's list, plus the correction's):
  1. re-reading an unchanged ledger -> zero new durable bytes        (test 2)
  2. restart mid-stream -> no loss, no duplication                   (test 3, and EVERY test:
     the consumer holds no in-memory checkpoint, so every tick is a restart)
  3. retention eviction -> gap persisted AND surfaced, survives
     restarts without duplicating                                    (test 4)
  4. a mixed event never becomes a user turn                         (test 5)
  5. out-of-order arrival is written in seq order                    (tests 6, 13)
  6. the card's named fixture still replays                          (pre-existing
     test_chat_ingress_provenance.py — run as a gate, not re-asserted here)
  + restart after the last event was REJECTED (the case a .md floor
    could never advance past)                                        (test 3b)
  + session id reuse / ptyd restart cannot inherit a cursor          (test 11)
  + crash after a quarantine record but before the cursor -> one
    record                                                           (test 12)
  + interleaved sendbox/direct stays globally sequence-ordered       (test 6)
  + the modified-Enter encoding reaches the classifier               (test 9)

SAFETY (same discipline as the sibling harness): ``config.PTYD_BASE`` is pinned dead,
``PTYD_*``/``WEB_*`` env is scrubbed, children spawn into /tmp and are force-killed, no
transcript files are written anywhere, and the suite's store redirect keeps every durable
byte in pytest tmp.
"""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

import chat_history.store as store
from chat_history import ingress
from chat_history import ledger_consumer as consumer
from observatory import config


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    # A cat child is a "shell" pane; admit it so the consumer's kind gate lets it through.
    monkeypatch.setattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ("shell",))
    store._DEDUP_CACHE.clear()
    consumer._instance_memo.clear()
    consumer._error_streaks.clear()
    consumer._error_last.clear()
    yield d
    store._DEDUP_CACHE.clear()
    consumer._instance_memo.clear()
    consumer._error_streaks.clear()
    consumer._error_last.clear()


@pytest.fixture
def real_ptyd(monkeypatch, posix_tty):
    """ptyd's own app, in-process, under the real client. Yields ``(client, spawn)``.

    Copied from test_chat_ingress_real_ptyd.py: the seam is exactly one monkeypatch of
    ``ptyd_client._c`` onto a TestClient over ptyd's ASGI app. Everything else — the input
    handler, the ledger, the session table, the store — is the production object.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pty_terminal"))
    from fastapi.testclient import TestClient

    from ptyd import daemon
    from ptyd import session as ptyd_session

    from observatory import ptyd_client

    monkeypatch.setattr(daemon, "KILL_CHILDREN_ON_EXIT", True)      # never detach a test child
    monkeypatch.setattr(ptyd_session, "DEFAULT_WRITE_DEADLINE", 2.0)  # a stalled child costs 2s
    monkeypatch.setattr(config, "PTYD_BASE", "http://127.0.0.1:1")   # dead: never the live :8032
    for var in ("PTYD_BASE", "PTYD_PORT", "PTYD_HOST", "PTYD_MAX_SESSIONS",
                "OBSERVATORY_PORT", "WEB_PORT", "WEB_URL"):
        monkeypatch.delenv(var, raising=False)
    ptyd_client.reset()
    try:
        with TestClient(daemon.app) as client:
            monkeypatch.setattr(ptyd_client, "_c", lambda: client)   # THE ONLY SEAM
            spawned: list[str] = []

            def spawn(argv, **kw):
                info = ptyd_client.spawn(argv, cwd="/tmp", **kw)
                spawned.append(info["id"])
                return info["id"]

            try:
                yield client, spawn
            finally:
                for sid in spawned:
                    client.delete(f"/sessions/{sid}", params={"force": 1})
    finally:
        # Leave the singleton as we found it (see the sibling harness for why each line).
        daemon.manager.shutdown(kill_children=True)
        daemon.manager._sessions.clear()
        daemon.manager._loop = None
        ptyd_client.reset()
        sys.path.remove(str(Path(__file__).resolve().parents[2] / "pty_terminal"))


# --- helpers -------------------------------------------------------------------

def _type(client, sid, data: bytes, source=ingress.DIRECT):
    """Keystroke writes into the real input handler — the direct-terminal door."""
    return client.post(f"/sessions/{sid}/input", json={
        "data_b64": base64.b64encode(data).decode(), "source": source, "atomic": False})


def _send(sid, payload):
    """The real send route, exactly as the composer calls it."""
    # The submit check's deadline is cut from 5 s to 1 s, here only: a `cat` child never gives
    # it positive evidence, so every send waited the whole deadline out for a verdict these
    # tests never read (they read the status code and the store). 1 s keeps the confirming
    # second read (`_SUBMIT_FIRST_CHECK_S` + `_SUBMIT_CONFIRM_SETTLE_S`); the branch is the same.
    from unittest import mock

    from api.pane_actions import api_pane_send
    from observatory import actions

    with mock.patch.object(actions, "_SUBMIT_DEADLINE_S", 1.0):
        return asyncio.run(api_pane_send(sid, {"pane_id": sid, **payload}))


def _consume():
    """One real consumer tick over the real live-pane list."""
    from observatory import holo_terminal
    return consumer.consume_panes(holo_terminal.list_panes_rich())


def _users(sid):
    rec = store.read_chat(store.lookup_chat_id(store.resolve_pane(sid)))
    return [(t["text"], t.get("source"), t.get("input_seq"))
            for t in (rec or {}).get("turns_detail", []) if t["role"] == "user"]


def _users_for(pane):
    """Durable user turns, resolved through the SAME pane dict the consumer used.

    The fake-level tests have no ptyd behind resolve_pane — resolving by sid would ask the
    LIVE daemon and key a different identity. Always resolve through the consumer's row.
    """
    rec = store.read_chat(store.lookup_chat_id(pane))
    return [(t["text"], t.get("source"), t.get("input_seq"))
            for t in (rec or {}).get("turns_detail", []) if t["role"] == "user"]


def _started_at(client, sid):
    return client.get(f"/sessions/{sid}/input_log").json()["session_started_at"]


def _state(client, sid):
    return json.loads(consumer._state_path(sid, _started_at(client, sid))
                      .read_text(encoding="utf-8"))


def _chat_bytes(sid):
    path = store._find_chat_file(store.lookup_chat_id(store.resolve_pane(sid)))
    return path.read_bytes() if path else b""


# === 1. The door works end to end ==============================================

def test_direct_typed_turns_reach_the_transcript_through_the_whole_chain(chatdir, real_ptyd):
    """Typing into the pane — never touching the composer — lands in the durable chat with
    ptyd's own sequence and provenance, and the same sentence twice stays two turns."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-e2e")

    _type(client, sid, b"hi\r")
    _type(client, sid, b"hi\r")                       # identical repeat: two turns, never one
    _type(client, sid, b"tell me a story\r")

    rep = _consume()
    assert rep["errors"] == 0 and rep["appended"] == 3
    assert _users(sid) == [("hi", ingress.DIRECT, 1), ("hi", ingress.DIRECT, 2),
                           ("tell me a story", ingress.DIRECT, 3)]
    chat_id = store.lookup_chat_id(store.resolve_pane(sid))
    text = Path(store._find_chat_file(chat_id)).read_text(encoding="utf-8")
    assert "- user [direct_terminal#1]" in text and "- user [direct_terminal#3]" in text
    assert store.read_chat(chat_id)["session_started_at"] == str(_started_at(client, sid))
    # …and the durable cursor checkpointed the whole stream
    assert _state(client, sid)["cursor"] == 3


def test_the_consumer_and_the_send_route_write_to_the_same_chat(chatdir, real_ptyd):
    """The identity pin: if the consumer's pane dict keyed differently than resolve_pane's,
    one session would split across two chat files — the defect this card exists to close."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-identity")

    assert _send(sid, {"text": "from the box", "enter": True}).status_code == 200
    _type(client, sid, b"from the keyboard\r")
    assert _consume()["errors"] == 0

    assert _users(sid) == [("from the box", ingress.SENDBOX, 1),
                           ("from the keyboard", ingress.DIRECT, 2)]
    # one chat, one session instance, carrying BOTH doors' sequence numbers
    rec = store.read_chat(store.lookup_chat_id(store.resolve_pane(sid)))
    assert rec["session_started_at"] == str(_started_at(client, sid))


# === 2. Idempotent re-read ======================================================

def test_reconsuming_an_unchanged_ledger_writes_zero_new_durable_bytes(chatdir, real_ptyd):
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-idle")
    _type(client, sid, b"first\r")
    _type(client, sid, b"/model\r")                   # a rejected event, so the state file
    assert _consume()["appended"] == 1                # has something to keep unchanged too

    chat_before = _chat_bytes(sid)
    state_path = consumer._state_path(sid, _started_at(client, sid))
    state_before = state_path.read_bytes()
    mtime_before = state_path.stat().st_mtime_ns

    for _ in range(3):                                # an unchanged ledger, re-read repeatedly
        rep = _consume()
        assert rep["appended"] == 0 and rep["replayed"] == 0 and rep["quarantined"] == 0
    assert _chat_bytes(sid) == chat_before
    assert state_path.read_bytes() == state_before
    assert state_path.stat().st_mtime_ns == mtime_before      # not even rewritten


# === 3. Restart mid-stream; 3b. Restart after a REJECTED tail ==================

def test_a_restart_mid_stream_loses_nothing_and_duplicates_nothing(chatdir, real_ptyd):
    """The restart is real where it matters: the store's whole in-memory dedup cache is
    dropped between ticks, as an observatory restart does. The consumer holds no in-memory
    state of its own — its position comes back from the durable cursor alone."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-restart")
    _type(client, sid, b"one\r")
    _type(client, sid, b"two\r")
    assert _consume()["appended"] == 2

    store._DEDUP_CACHE.clear()                        # the observatory restarts HERE
    _type(client, sid, b"three\r")
    _type(client, sid, b"four\r")
    rep = _consume()
    assert rep["appended"] == 2 and rep["replayed"] == 0      # only the new two were written
    assert _users(sid) == [("one", ingress.DIRECT, 1), ("two", ingress.DIRECT, 2),
                           ("three", ingress.DIRECT, 3), ("four", ingress.DIRECT, 4)]

    store._DEDUP_CACHE.clear()                        # and once more, with nothing new
    before = _chat_bytes(sid)
    assert _consume()["appended"] == 0
    assert _chat_bytes(sid) == before


def test_a_restart_after_a_rejected_tail_does_not_reprocess_it(chatdir, real_ptyd):
    """THE case a .md-derived floor could never handle: the stream's tail is events that
    leave no chat turn (a control, a blank-shaped quarantine). The durable cursor is what
    remembers they were processed — not the transcript."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-rejected-tail")
    _type(client, sid, b"a real question\r")
    _type(client, sid, b"/model gpt-5\r")             # quarantined: no chat turn, ever
    assert _consume()["quarantined"] == 1

    state_before = _state(client, sid)
    assert [r["reason"] for r in state_before["quarantine"].values()] == ["control"]

    store._DEDUP_CACHE.clear()                        # restart with the tail still rejected
    chat_before = _chat_bytes(sid)
    rep = _consume()
    assert rep["appended"] == 0 and rep["quarantined"] == 0   # NOT re-quarantined
    assert _chat_bytes(sid) == chat_before
    assert _state(client, sid)["quarantine"] == state_before["quarantine"]   # one record


# === 4. Retention gap: persisted, surfaced, restart-stable =====================

def test_a_retention_gap_is_persisted_and_surfaced_and_never_duplicated(chatdir, real_ptyd,
                                                                        monkeypatch, caplog):
    """Force the ledger's cap to throw away unconsumed events. The consumer must say so —
    in the log, in its report, and in a durable record that a restart neither loses nor
    repeats — because a short answer and a complete one look identical."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pty_terminal"))
    from ptyd import session as ptyd_session
    from ptyd.input_ledger import InputLedger
    monkeypatch.setattr(ptyd_session, "InputLedger", lambda: InputLedger(cap=3))
    try:
        client, spawn = real_ptyd
        sid = spawn(["/bin/cat"], label="consumer-gap")
        for i in range(1, 7):                         # six commits through a cap of three
            _type(client, sid, f"message {i}\r".encode())

        with caplog.at_level("WARNING", logger="agent_observatory"):
            rep = _consume()
        assert rep["gaps"] == 1 and rep["appended"] == 3      # 1-3 lost, 4-6 consumed
        assert any("retention" in r.message and "3" in r.message for r in caplog.records)
        assert _users(sid) == [("message 4", ingress.DIRECT, 4),
                               ("message 5", ingress.DIRECT, 5),
                               ("message 6", ingress.DIRECT, 6)]

        gaps = _state(client, sid)["gaps"]
        assert len(gaps) == 1
        rec = next(iter(gaps.values()))
        assert rec["after"] == 0 and rec["lost"] == 3

        store._DEDUP_CACHE.clear()                    # restart: the record survives …
        assert _consume()["gaps"] == 0                # … and the same gap is not re-reported
        assert _state(client, sid)["gaps"] == gaps    # nor duplicated
    finally:
        sys.path.remove(str(Path(__file__).resolve().parents[2] / "pty_terminal"))


# === 5. mixed is never a user turn =============================================

def test_a_mixed_event_is_quarantined_never_a_user_turn(chatdir, real_ptyd):
    """A machine left bytes in the shared line editor; the operator's Enter submitted the
    concatenation. ptyd numbers it — and the consumer must never put it in the transcript,
    while the CLEAN turn after it still lands."""
    from observatory import actions
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-mixed")
    actions.send_to_pane_by_id(sid, text="/model gpt-5")      # machine bytes, no source
    _type(client, sid, b"what is the weather\r")              # the operator's Enter
    _type(client, sid, b"a clean follow-up\r")

    events = client.get(f"/sessions/{sid}/input_log").json()["events"]
    assert events[0]["mixed"] is True

    rep = _consume()
    assert rep["quarantined"] == 1 and rep["appended"] == 1
    assert _users(sid) == [("a clean follow-up", ingress.DIRECT, 2)]
    quarantine = _state(client, sid)["quarantine"]
    assert len(quarantine) == 1
    rec = next(iter(quarantine.values()))
    assert rec["reason"] == "mixed" and rec["seq"] == 1


# === 6. Global seq order across both doors =====================================

def test_interleaved_sendbox_and_direct_events_are_all_durable_exactly_once(chatdir,
                                                                            real_ptyd):
    """Two writers, real interleave: the route lands the sendbox turns SYNCHRONOUSLY (1
    and 3 are durable before any consumer tick), and the consumer lands the direct ones.
    The durable file's cross-writer order is the documented known limit — the seq in each
    heading keeps the true order recoverable — so what this pins is the part that must
    always hold: every event durable EXACTLY ONCE under its own source#seq, the consumer's
    own writes in seq order between themselves, and a global cursor covering both doors."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-order")
    assert _send(sid, {"text": "first from the box", "enter": True}).status_code == 200
    _type(client, sid, b"second from the keyboard\r")
    assert _send(sid, {"text": "third from the box", "enter": True}).status_code == 200
    _type(client, sid, b"fourth from the keyboard\r")

    rep = _consume()
    assert rep["appended"] == 2 and rep["replayed"] == 2 and rep["errors"] == 0
    users = _users(sid)
    assert sorted(users, key=lambda u: u[2]) == [          # all four, each once, by seq
        ("first from the box", ingress.SENDBOX, 1),
        ("second from the keyboard", ingress.DIRECT, 2),
        ("third from the box", ingress.SENDBOX, 3),
        ("fourth from the keyboard", ingress.DIRECT, 4)]
    assert [u for u in users if u[1] == ingress.DIRECT] == [  # file order, consumer's own
        ("second from the keyboard", ingress.DIRECT, 2),
        ("fourth from the keyboard", ingress.DIRECT, 4)]
    assert _state(client, sid)["cursor"] == 4         # the cursor is GLOBAL, both sources


def test_the_consumer_writes_an_interleaved_batch_in_global_seq_order(chatdir, real_ptyd,
                                                                      monkeypatch):
    """When the consumer IS the writer of both doors' turns — here because the route's
    appends all failed — the durable sections come out in the ledger's global seq order
    across the sources: never grouped by door, never by arrival."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-global-order")
    real_append = store.append_user_message
    monkeypatch.setattr(store, "append_user_message",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    try:
        assert _send(sid, {"text": "first from the box", "enter": True}).status_code == 200
        _type(client, sid, b"second from the keyboard\r")
        assert _send(sid, {"text": "third from the box", "enter": True}).status_code == 200
        _type(client, sid, b"fourth from the keyboard\r")
    finally:
        monkeypatch.setattr(store, "append_user_message", real_append)
    assert _users(sid) == []                          # every route write really failed

    rep = _consume()
    assert rep["appended"] == 4 and rep["errors"] == 0
    assert _users(sid) == [("first from the box", ingress.SENDBOX, 1),
                           ("second from the keyboard", ingress.DIRECT, 2),
                           ("third from the box", ingress.SENDBOX, 3),
                           ("fourth from the keyboard", ingress.DIRECT, 4)]


def test_a_failed_sendbox_write_is_repaired_by_the_consumer(chatdir, real_ptyd, monkeypatch):
    """The route's durable append fails (disk hiccup). ptyd's committed event survives, and
    the consumer — processing SENDBOX events like any other — writes the turn the route
    could not. Also pins that the composer door is NOT re-classified: 'y' from the composer
    is a declared message, whatever the conservative predicate would say about it."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-repair")

    real_append = store.append_user_message
    monkeypatch.setattr(store, "append_user_message",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    try:
        assert _send(sid, {"text": "y", "enter": True}).status_code == 200
    finally:
        monkeypatch.setattr(store, "append_user_message", real_append)
    assert _users(sid) == []                          # the route's write really failed

    rep = _consume()
    assert rep["appended"] == 1 and rep["quarantined"] == 0
    assert _users(sid) == [("y", ingress.SENDBOX, 1)]


# === 7. The crash contract ======================================================

def test_a_failed_append_stops_the_batch_and_retries_in_order(chatdir, real_ptyd, monkeypatch):
    """Seq 2's append raises. The turn after it must NOT be written past it: the batch
    stops, the cursor stays at 1, and the next tick retries 2 before 3 — the durable order
    never diverges from the seq order, and no turn is silently skipped."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-append-failure")
    for word in (b"one\r", b"two\r", b"three\r"):
        _type(client, sid, word)

    real_append = store.append_user_message
    calls = {"n": 0}

    def flaky(pane, text, **kw):
        calls["n"] += 1
        if calls["n"] == 2:                           # seq 2's append, first attempt only
            raise OSError("disk full")
        return real_append(pane, text, **kw)

    monkeypatch.setattr(store, "append_user_message", flaky)
    rep = _consume()
    assert rep["appended"] == 1 and rep["errors"] == 1
    assert _users(sid) == [("one", ingress.DIRECT, 1)]      # 2 and 3 NOT written past it
    assert _state(client, sid)["cursor"] == 1

    monkeypatch.setattr(store, "append_user_message", real_append)
    rep = _consume()
    assert rep["appended"] == 2 and rep["errors"] == 0
    assert _users(sid) == [("one", ingress.DIRECT, 1), ("two", ingress.DIRECT, 2),
                           ("three", ingress.DIRECT, 3)]


# === 8. The default predicate, end to end ======================================

def test_a_slash_command_is_quarantined_and_prose_is_a_turn(chatdir, real_ptyd):
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-classify")
    _type(client, sid, b"/model gpt-5\r")
    _type(client, sid, b"what does this error mean\r")

    rep = _consume()
    assert rep["appended"] == 1 and rep["quarantined"] == 1
    assert _users(sid) == [("what does this error mean", ingress.DIRECT, 2)]
    rec = next(iter(_state(client, sid)["quarantine"].values()))
    assert rec["reason"] == "control" and rec["text"] == "/model gpt-5"


def test_the_injected_predicate_decides_and_names_itself(chatdir, real_ptyd):
    """Classification is a seam: a per-CLI predicate plugs in without touching the
    consumer, and its verdict (and name) lands in the durable record."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-injected")

    def allowlist_predicate(event, pane_ctx):
        assert pane_ctx["runtime"] == "shell" and pane_ctx["pane_id"] == sid
        return consumer.CONTROL if event["text"].startswith("approve") else consumer.CHAT

    _type(client, sid, b"approve the plan\r")         # 'chat' by the default, control here
    _type(client, sid, b"/status\r")                  # control by the default, CHAT here
    from observatory import holo_terminal
    rep = consumer.consume_panes(holo_terminal.list_panes_rich(),
                                 classify=allowlist_predicate)
    assert rep["appended"] == 1 and rep["quarantined"] == 1
    assert _users(sid) == [("/status", ingress.DIRECT, 2)]
    rec = next(iter(_state(client, sid)["quarantine"].values()))
    assert rec["reason"] == "control" and rec["classifier"] == "allowlist_predicate"


def test_default_classify_shapes():
    """The shipped conservative default: confident controls are CONTROL, ambiguous bare
    tokens are NOT_CHAT (quarantined on doubt), prose is CHAT."""
    e = lambda text: {"text": text, "seq": 1, "source": ingress.DIRECT}
    assert consumer.default_classify(e("/model"), {}) == consumer.CONTROL
    assert consumer.default_classify(e("!ls -la"), {}) == consumer.CONTROL
    assert consumer.default_classify(e("y"), {}) == consumer.NOT_CHAT
    assert consumer.default_classify(e("No"), {}) == consumer.NOT_CHAT
    assert consumer.default_classify(e("1"), {}) == consumer.NOT_CHAT
    assert consumer.default_classify(e(""), {}) == consumer.NOT_CHAT
    assert consumer.default_classify(e("yes, but use the second variant"), {}) == consumer.CHAT
    assert consumer.default_classify(e("tell me a story"), {}) == consumer.CHAT
    assert consumer.default_classify(e("/tmp is full, why?"), {}) == consumer.CONTROL


# === 9. The modified-Enter encoding reaches the classifier =====================

def test_a_modified_enter_is_one_turn_and_its_encoding_reaches_the_classifier(
        chatdir, real_ptyd):
    """Alt-Enter (ESC CR) then Enter: ONE event whose text holds the newline, with
    ``modified_enters`` marking where it came from. The consumer stores it as ONE turn
    (the default: a newline within the message, never a split), and the classifier sees
    the raw encoding — the seam a per-CLI 'submits on Alt-Enter' exception will use."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-meta-enter")
    _type(client, sid, b"first line\x1b\rsecond line\r")

    events = client.get(f"/sessions/{sid}/input_log").json()["events"]
    assert events[0]["text"] == "first line\nsecond line"
    assert events[0]["modified_enters"] == [len("first line")]     # the field exists …

    seen = []

    def recording_predicate(event, pane_ctx):
        seen.append(dict(event))
        return consumer.CHAT

    from observatory import holo_terminal
    rep = consumer.consume_panes(holo_terminal.list_panes_rich(), classify=recording_predicate)
    assert rep["appended"] == 1
    assert seen and seen[0]["modified_enters"] == [len("first line")]  # … and REACHES it
    assert _users(sid) == [("first line\nsecond line", ingress.DIRECT, 1)]


def test_a_newline_inside_a_paste_is_content_and_carries_no_marker(chatdir, real_ptyd):
    """The control that keeps the encoding honest: the SAME newline through a bracketed
    paste is the paste's own text — one turn, and no modified_enters anywhere."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-paste-newline")
    _type(client, sid, b"\x1b[200~first line\nsecond line\x1b[201~\r")

    events = client.get(f"/sessions/{sid}/input_log").json()["events"]
    assert events[0]["text"] == "first line\nsecond line"
    assert "modified_enters" not in events[0]

    def recording_predicate(event, pane_ctx):
        assert "modified_enters" not in event
        return consumer.CHAT

    from observatory import holo_terminal
    rep = consumer.consume_panes(holo_terminal.list_panes_rich(), classify=recording_predicate)
    assert rep["appended"] == 1
    assert _users(sid) == [("first line\nsecond line", ingress.DIRECT, 1)]


# === 10. The archiver hook (runtime/loops.py) ==================================

def test_the_archiver_tick_consumes_the_ledger_before_the_screen_sweep(
        chatdir, real_ptyd, monkeypatch):
    """The hook is load-bearing in ORDER, not just in presence: the consumer must land the
    ledger turn BEFORE the sweep parses the screen, so the sweep's ordinal reconciliation
    aligns the on-screen echo onto it instead of minting a seq-less section."""
    from observatory import holo_terminal
    from runtime import loops
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-hook")
    _type(client, sid, b"typed before the sweep\r")
    loops._archive_watch.clear()

    calls = []
    real_consume, real_capture = consumer.consume_panes, holo_terminal.capture
    monkeypatch.setattr(consumer, "consume_panes",
                        lambda panes, **kw: (calls.append("consumer"),
                                             real_consume(panes, **kw))[1])
    monkeypatch.setattr(holo_terminal, "capture",
                        lambda *a, **kw: (calls.append("capture"), real_capture(*a, **kw))[1])

    loops._archive_chat_history_once()
    assert calls and calls[0] == "consumer"           # ledger first, captures after
    assert _users(sid) == [("typed before the sweep", ingress.DIRECT, 1)]


# === 11-13. Fake-input_log pins: shapes a real ptyd never emits ================

@pytest.fixture
def fake_log(monkeypatch):
    """Replace ptyd_client.input_log with a scripted answer; records the ``after`` reads.
    ``scripted["body"]`` may be a dict or a callable ``(sid, after) -> dict``."""
    from observatory import ptyd_client
    scripted = {"body": None, "reads": []}

    def fake(sid, after=0):
        scripted["reads"].append(after)
        body = scripted["body"]
        return body(sid, after) if callable(body) else body

    monkeypatch.setattr(ptyd_client, "input_log", fake)
    return scripted


def _row(sid="fakepane01", started=1000.0):
    return {"pane_id": sid, "addr": sid, "agent_kind": "claude", "pid": 4242,
            "created_at": started, "command": "claude", "cwd": "/tmp"}


def test_main_path_stamps_both_doors_at_the_committed_submit_time(chatdir, fake_log):
    """The ordinary (non-overflow) path preserves ptyd's clock for both ingress doors.

    The consumer runs later; the section heading must still name the ledger event's ``at``.
    """
    submitted = [1_786_035_050.125, 1_786_035_075.875]
    fake_log["body"] = {
        "ok": True, "seq": 2, "first_seq": 1, "gap": 0,
        "session_started_at": 1000.0,
        "events": [
            {"seq": 1, "source": ingress.DIRECT, "at": submitted[0], "text": "terminal hi"},
            {"seq": 2, "source": ingress.SENDBOX, "at": submitted[1], "text": "page follow-up"},
        ],
    }
    pane = _row("submitclock1")
    rep = consumer.consume_pane(pane, classify=lambda event, ctx: consumer.CHAT)
    assert rep["error"] is None and rep["appended"] == 2
    rec = store.read_chat(store.lookup_chat_id(pane))
    users = [turn for turn in rec["turns_detail"] if turn["role"] == "user"]
    assert [(turn["source"], turn["input_seq"]) for turn in users] == [
        (ingress.DIRECT, 1), (ingress.SENDBOX, 2)]
    expected = [store.timekeeper.now_local_label(
        datetime.fromtimestamp(value).astimezone()) for value in submitted]
    assert [turn["when"] for turn in users] == expected


def test_main_path_bad_submit_times_keep_the_write_time_fallback(chatdir, fake_log,
                                                                 monkeypatch):
    """Missing/unparseable ledger clocks pass ``now=None`` and never raise or stall the batch."""
    fake_log["body"] = {
        "ok": True, "seq": 2, "first_seq": 1, "gap": 0,
        "session_started_at": 1000.0,
        "events": [
            {"seq": 1, "source": ingress.DIRECT, "at": "not-an-epoch", "text": "one"},
            {"seq": 2, "source": ingress.SENDBOX, "text": "two"},
        ],
    }
    passed_now = []
    real_append = store.append_user_message

    def recording_append(pane, text, **kwargs):
        passed_now.append(kwargs.get("now"))
        return real_append(pane, text, **kwargs)

    monkeypatch.setattr(store, "append_user_message", recording_append)
    rep = consumer.consume_pane(_row("badsubmitclock"),
                                classify=lambda event, ctx: consumer.CHAT)
    assert rep["error"] is None and rep["appended"] == 2
    assert passed_now == [None, None]


@pytest.mark.parametrize("bad_at", [1e20, float("inf"), -1e20])
def test_out_of_range_submit_time_must_not_raise(chatdir, fake_log, bad_at):
    """An epoch ``fromtimestamp`` cannot represent raises ``OverflowError`` — NOT one of the
    malformed-value errors. It must fall back to the write-time stamp exactly like a missing
    ``at``: an uncaught raise here means ``rep["error"]``, no append, and a cursor that never
    advances, so the pane re-raises on the same event on every later tick forever.
    (``json.loads`` accepts a bare ``Infinity``, so a non-finite epoch is a real input.)"""
    fake_log["body"] = {"ok": True, "seq": 1, "first_seq": 1, "gap": 0,
                        "session_started_at": 1000.0,
                        "events": [{"seq": 1, "source": ingress.DIRECT, "at": bad_at,
                                    "text": "one"}]}
    rep = consumer.consume_pane(_row("overflowclock"), classify=lambda e, c: consumer.CHAT)
    assert rep["error"] is None and rep["appended"] == 1


def test_a_recycled_session_id_never_inherits_the_old_cursor(chatdir, fake_log):
    """Same sid, new session_started_at: the old instance's cursor would skip the new
    instance's early turns, so the consumer discards the hint read and starts the new
    instance from its own (empty) checkpoint. The old file is left untouched."""
    sid = "abc123def456"
    old_path = consumer._state_path(sid, 111.0)
    store._atomic_write_json(old_path, {
        "session_id": sid, "session_started_at": "111.0", "cursor": 50,
        "gaps": {}, "quarantine": {}})
    consumer._instance_memo[sid] = 111.0              # the process remembers instance 111
    fake_log["body"] = {"ok": True, "seq": 2, "first_seq": 1, "gap": 0,
                        "session_started_at": 222.0,
                        "events": [{"seq": 1, "source": ingress.DIRECT, "at": 1.0,
                                    "text": "new instance one"},
                                   {"seq": 2, "source": ingress.DIRECT, "at": 2.0,
                                    "text": "new instance two"}]}

    rep = consumer.consume_pane(_row(sid, started=222.0))
    assert fake_log["reads"] == [50, 0]               # hint read, then the honest re-read
    assert rep["appended"] == 2 and rep["error"] is None
    new_state = json.loads(consumer._state_path(sid, 222.0).read_text(encoding="utf-8"))
    assert new_state["cursor"] == 2
    assert json.loads(old_path.read_text(encoding="utf-8"))["cursor"] == 50   # untouched


def test_a_crash_between_the_quarantine_and_the_cursor_leaves_one_record(chatdir, fake_log):
    """The state file has the quarantine record for seq 2 but a cursor of 1 — exactly what
    a crash between the two durable writes leaves. Reprocessing seq 2 must rewrite the SAME
    record, never add a second one."""
    sid = "crashpane01"
    path = consumer._state_path(sid, 1000.0)
    store._atomic_write_json(path, {
        "session_id": sid, "session_started_at": "1000.0", "cursor": 1, "gaps": {},
        "quarantine": {"direct_terminal#2": {"seq": 2, "source": ingress.DIRECT,
                                             "reason": "control", "text": "/model",
                                             "classifier": "default_classify",
                                             "when": "2026-08-03T10:00:00+03:00"}}})
    fake_log["body"] = {"ok": True, "seq": 3, "first_seq": 1, "gap": 0,
                        "session_started_at": 1000.0,
                        "events": [{"seq": 2, "source": ingress.DIRECT, "at": 2.0,
                                    "text": "/model"},
                                   {"seq": 3, "source": ingress.DIRECT, "at": 3.0,
                                    "text": "a real question"}]}

    rep = consumer.consume_pane(_row(sid))
    assert rep["appended"] == 1
    state = json.loads(path.read_text(encoding="utf-8"))
    assert list(state["quarantine"]) == ["direct_terminal#2"]   # ONE record, rewritten
    assert state["cursor"] == 3
    assert _users_for(_row(sid)) == [("a real question", ingress.DIRECT, 3)]


def test_an_out_of_order_batch_is_written_in_seq_order(chatdir, fake_log):
    """A hostile/buggy peer hands the consumer events out of order, plus the two shapes a
    real ledger never emits (a blank text, an unknown source). Durable sections come out in
    ascending seq; the blank costs only the cursor; the unknown source is quarantined."""
    sid = "scrambled01"
    fake_log["body"] = {"ok": True, "seq": 5, "first_seq": 1, "gap": 0,
                        "session_started_at": 1000.0,
                        "events": [{"seq": 3, "source": ingress.DIRECT, "at": 3.0,
                                    "text": "third"},
                                   {"seq": 1, "source": ingress.DIRECT, "at": 1.0,
                                    "text": "first"},
                                   {"seq": 2, "source": ingress.DIRECT, "at": 2.0,
                                    "text": "   "},
                                   {"seq": 5, "source": "crew_briefing", "at": 5.0,
                                    "text": "a machine wrote this"},
                                   {"seq": 4, "source": ingress.DIRECT, "at": 4.0,
                                    "text": "fourth"}]}

    rep = consumer.consume_pane(_row(sid))
    assert rep["error"] is None
    assert rep["appended"] == 3 and rep["dropped"] == 1 and rep["quarantined"] == 1
    assert _users_for(_row(sid)) == [("first", ingress.DIRECT, 1),
                                     ("third", ingress.DIRECT, 3),
                                     ("fourth", ingress.DIRECT, 4)]
    state = json.loads(consumer._state_path(sid, 1000.0).read_text(encoding="utf-8"))
    assert state["cursor"] == 5                        # blanks and quarantines advance it
    rec = next(iter(state["quarantine"].values()))
    assert rec["reason"] == "unknown_source" and rec["seq"] == 5


def test_a_state_persist_failure_replays_idempotently(chatdir, fake_log, monkeypatch):
    """Outcome durable, cursor write fails: the next tick replays the batch and every
    outcome is a no-op — the store's source#seq gate for the chat turn, the keyed record
    for the quarantine. Never two turns, never two records."""
    sid = "tornwrite01"
    fake_log["body"] = {"ok": True, "seq": 2, "first_seq": 1, "gap": 0,
                        "session_started_at": 1000.0,
                        "events": [{"seq": 1, "source": ingress.DIRECT, "at": 1.0,
                                    "text": "durable before the crash"},
                                   {"seq": 2, "source": ingress.DIRECT, "at": 2.0,
                                    "text": "/compact"}]}

    real_write = store._atomic_write_json

    def torn(path, data):
        # Fail ONLY the consumer's state persist — the chat append (the durable outcome)
        # and the store's own registry writes must land, or this tests a different crash.
        if "_ledger_consumer" in str(path):
            raise OSError("ENOSPC")
        return real_write(path, data)

    monkeypatch.setattr(store, "_atomic_write_json", torn)
    rep = consumer.consume_pane(_row(sid))
    assert rep["error"] is not None                   # the failed persist is surfaced
    assert _users_for(_row(sid)) == [("durable before the crash", ingress.DIRECT, 1)]
    monkeypatch.setattr(store, "_atomic_write_json", real_write)

    rep = consumer.consume_pane(_row(sid))            # the replay tick
    assert rep["replayed"] == 1 and rep["appended"] == 0 and rep["error"] is None
    assert _users_for(_row(sid)) == [("durable before the crash", ingress.DIRECT, 1)]
    state = json.loads(consumer._state_path(sid, 1000.0).read_text(encoding="utf-8"))
    assert state["cursor"] == 2
    assert list(state["quarantine"]) == ["direct_terminal#2"]   # one record, not two


# === ptyd_client.input_log's own checked contract ==============================

def test_input_log_reads_through_the_real_client(chatdir, real_ptyd):
    """The client is the consumer's only window on the ledger: after-filtering, the gap
    counters, the session stamp, and the modified_enters passthrough, all over the real
    wire shape."""
    from observatory import ptyd_client
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="client-input-log")
    _type(client, sid, b"one\r")
    _type(client, sid, b"two\x1b\rthree\r")           # seq 2, with a modified Enter

    body = ptyd_client.input_log(sid, after=0)
    assert body["ok"] is True and body["gap"] == 0 and body["first_seq"] == 1
    assert body["session_started_at"] == _started_at(client, sid)
    assert [(e["seq"], e["text"]) for e in body["events"]] == [(1, "one"), (2, "two\nthree")]
    assert body["events"][1]["modified_enters"] == [len("two")]    # unreduced passthrough

    body = ptyd_client.input_log(sid, after=1)
    assert [e["seq"] for e in body["events"]] == [2]
    assert ptyd_client.input_log(sid, after=2)["events"] == []     # a real empty answer
    assert ptyd_client.input_log("nosuchsession0") is None         # 404 -> None, never []


def test_input_log_returns_none_on_an_untrusted_answer(chatdir, real_ptyd, monkeypatch):
    """The CHECKED half: a reader that treated a transport failure or a half-parsable body
    as 'no new input' would silently skip real turns, so every untrusted shape is None."""
    from observatory import ptyd_client

    class _Resp:
        def __init__(self, status, body):
            self.status_code, self._body = status, body

        def json(self):
            return self._body

    class _C:
        def __init__(self, resp=None, exc=None):
            self._resp, self._exc = resp, exc

        def get(self, *a, **kw):
            if self._exc:
                raise self._exc
            return self._resp

    good = {"ok": True, "seq": 1, "first_seq": 1, "gap": 0, "session_started_at": 1.0,
            "events": [{"seq": 1, "source": "direct_terminal", "at": 1.0, "text": "hi"}]}
    cases = [
        _C(exc=__import__("httpx").ConnectError("down")),          # unreachable
        _C(_Resp(500, {})),                                        # non-200
        _C(_Resp(200, {"events": []})),                            # no ok/counters
        _C(_Resp(200, {**good, "events": None})),                  # events not a list
        _C(_Resp(200, {**good, "gap": " lots"})),                  # counter not an int
        _C(_Resp(200, {**good, "session_started_at": None})),      # no session stamp
        _C(_Resp(200, {**good, "events": [{"seq": "soon", "text": "hi",
                                           "source": "direct_terminal"}]})),  # bad event
        _C(_Resp(200, {**good, "events": [{"seq": 1, "text": "hi"}]})),       # no source
    ]
    for i, bad in enumerate(cases):
        monkeypatch.setattr(ptyd_client, "_c", lambda: bad)
        assert ptyd_client.input_log("somesession") is None, f"case {i} must be untrusted"
    monkeypatch.setattr(ptyd_client, "_c", lambda: _C(_Resp(200, good)))
    assert ptyd_client.input_log("somesession")["events"][0]["text"] == "hi"


# === F1. the size cap is a queue, not a dead end ================================

def test_a_full_chat_overflows_full_text_and_drains_on_rotation(chatdir, real_ptyd,
                                                                monkeypatch):
    """The blocker probe, re-run against the sidecar design: a chat at its cap refuses
    the append, and the turn must survive ANYWAY — full text, in its own append-only
    file, with its original timestamp — while later events are neither blocked nor
    lost. When the chat can hold turns again (the operator rotated the full file), the
    queue inserts oldest-first, stamped when each turn was SAID (never the drain time),
    exactly once — and the emptied sidecar is compacted away."""
    from chat_history import timekeeper
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-overflow")
    big = ("a long turn the transcript must not lose " * 400).strip()   # ~18 KB, uncapped
    _type(client, sid, b"one\r")
    _type(client, sid, big.encode() + b"\r")
    _type(client, sid, b"three\r")
    events = client.get(f"/sessions/{sid}/input_log").json()["events"]
    at_two = events[1]["at"]

    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 1)   # the chat's own header is over it
    rep = _consume()
    assert rep["errors"] == 0 and rep["overflowed"] == 3 and rep["appended"] == 0
    assert _users(sid) == []                            # nothing in the transcript YET …
    state = json.loads(consumer._state_path(sid, _started_at(client, sid))
                       .read_text(encoding="utf-8"))
    assert state["cursor"] == 3                         # … the cursor claims them …
    assert "overflow" not in state                      # … but the queue is NOT in here
    sidecar = consumer._overflow_path(sid, _started_at(client, sid))
    live = consumer._overflow_live(consumer._overflow_load(sidecar))
    assert [r["seq"] for r in live] == [1, 2, 3]        # … it is HERE, full text
    assert live[1]["text"] == big and live[1]["submitted_at"] == at_two

    store._DEDUP_CACHE.clear()                    # restart with the cap still on
    rep = _consume()
    assert rep["overflowed"] == 0 and rep["drained"] == 0 and rep["errors"] == 0
    assert len(consumer._overflow_live(consumer._overflow_load(sidecar))) == 3

    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 8 * 1024 * 1024)   # the chat is rotated
    rep = _consume()
    assert rep["drained"] == 3 and rep["errors"] == 0
    assert _users(sid) == [("one", ingress.DIRECT, 1), (big, ingress.DIRECT, 2),
                           ("three", ingress.DIRECT, 3)]
    assert not sidecar.exists()                         # emptied: compacted away
    # the drained heading is stamped when the turn was SAID — never the drain time
    text = Path(store._find_chat_file(store.lookup_chat_id(store.resolve_pane(sid))))
    text = text.read_text(encoding="utf-8")
    said = timekeeper.now_local_label(datetime.fromtimestamp(at_two).astimezone())
    assert f"## {said} - user [direct_terminal#2]" in text

    store._DEDUP_CACHE.clear()                    # and once more, proving it sticks
    rep = _consume()
    assert rep["appended"] == 0 and rep["drained"] == 0 and rep["errors"] == 0
    assert _users(sid) == [("one", ingress.DIRECT, 1), (big, ingress.DIRECT, 2),
                           ("three", ingress.DIRECT, 3)]


def test_an_overflowed_turn_survives_a_lost_state_file_via_the_sidecar(chatdir, real_ptyd,
                                                                       monkeypatch):
    """Exactly-once across checkpoint loss (acceptance item 2), in its sidecar form: the
    queue has its OWN file, so losing the cursor's state file no longer loses the queue
    — and the ledger replay that a zeroed cursor triggers re-queues nothing twice
    (duplicate sidecar lines dedupe at load). Losing BOTH files still rebuilds the
    queue from the ledger. Either way the transcript ends with each turn exactly once.
    """
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-overflow-loss")
    _type(client, sid, b"one\r")
    _type(client, sid, b"two\r")

    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 1)
    assert _consume()["overflowed"] == 2
    sidecar = consumer._overflow_path(sid, _started_at(client, sid))
    consumer._state_path(sid, _started_at(client, sid)).unlink()   # the checkpoint dies

    store._DEDUP_CACHE.clear()
    rep = _consume()                                  # cursor 0: a full replay …
    assert rep["overflowed"] == 2 and rep["errors"] == 0
    assert len(consumer._overflow_live(consumer._overflow_load(sidecar))) == 2
                                                        # … and still ONE queue entry each

    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 8 * 1024 * 1024)
    rep = _consume()
    assert rep["drained"] == 2 and rep["errors"] == 0
    assert _users(sid) == [("one", ingress.DIRECT, 1), ("two", ingress.DIRECT, 2)]
    assert not sidecar.exists()
    store._DEDUP_CACHE.clear()
    assert _consume()["drained"] == 0                 # never a second insertion
    assert _users(sid) == [("one", ingress.DIRECT, 1), ("two", ingress.DIRECT, 2)]


def test_a_sendbox_turn_overflows_and_drains_like_any_other(chatdir, real_ptyd,
                                                            monkeypatch):
    """The route's synchronous append hits the same full chat (and the route ignores the
    return), so the consumer's overflow is that turn's only capture — and the drain its
    only insertion. The composer door is still not re-classified."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-overflow-sendbox")
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 1)
    assert _send(sid, {"text": "y", "enter": True}).status_code == 200
    assert _users(sid) == []                          # the route's write hit the cap …

    rep = _consume()
    assert rep["overflowed"] == 1 and rep["quarantined"] == 0 and rep["errors"] == 0
    assert _users(sid) == []

    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 8 * 1024 * 1024)
    rep = _consume()
    assert rep["drained"] == 1 and rep["errors"] == 0
    assert _users(sid) == [("y", ingress.SENDBOX, 1)]


# === F2. the session instance is indivisible ===================================

def test_a_session_change_between_the_two_reads_aborts_with_zero_writes(chatdir, fake_log,
                                                                        monkeypatch):
    """The hint says (sid, 1000.0, cursor 9); the first answer belongs to instance 2000.0;
    the corrective answer to a THIRD instance. Anything but an abort would append
    instance-3000's events under instance-2000's identity and cursor."""
    sid = "racyrecycle01"
    old_path = consumer._state_path(sid, 1000.0)
    store._atomic_write_json(old_path, {"session_id": sid, "session_started_at": "1000.0",
                                        "cursor": 9, "gaps": {}, "quarantine": {}})
    consumer._instance_memo[sid] = 1000.0
    bodies = iter([
        {"ok": True, "seq": 10, "first_seq": 10, "gap": 0, "session_started_at": 2000.0,
         "events": [{"seq": 10, "source": ingress.DIRECT, "at": 1.0, "text": "from 2000"}]},
        {"ok": True, "seq": 1, "first_seq": 1, "gap": 0, "session_started_at": 3000.0,
         "events": [{"seq": 1, "source": ingress.DIRECT, "at": 1.0, "text": "from 3000"}]},
    ])
    fake_log["body"] = lambda _sid, after=0: next(bodies)
    writes = {"n": 0}
    real_append, real_write = store.append_user_message, store._atomic_write_json
    monkeypatch.setattr(store, "append_user_message",
                        lambda *a, **kw: (writes.__setitem__("n", writes["n"] + 1),
                                          real_append(*a, **kw))[1])
    monkeypatch.setattr(store, "_atomic_write_json",
                        lambda *a, **kw: (writes.__setitem__("n", writes["n"] + 1),
                                          real_write(*a, **kw))[1])

    rep = consumer.consume_pane(_row(sid, started=2000.0))
    assert rep["error"] is not None and "mid-tick" in rep["error"]
    assert rep["appended"] == 0 and rep["quarantined"] == 0
    assert fake_log["reads"] == [9, 0]                       # hint read, corrective read
    assert writes["n"] == 0                                  # ZERO writes, not "no net effect"
    assert _users_for(_row(sid, started=2000.0)) == []
    assert _users_for(_row(sid, started=3000.0)) == []
    assert not consumer._state_path(sid, 2000.0).exists()    # no state minted for either
    assert not consumer._state_path(sid, 3000.0).exists()
    assert json.loads(old_path.read_text(encoding="utf-8"))["cursor"] == 9   # untouched


def test_a_stale_pane_row_aborts_and_the_fresh_row_heals(chatdir, fake_log, monkeypatch):
    """The row was fetched before a recycle. Writing with its created_at would mint or
    join the OLD instance's chat, so the tick aborts with zero writes; the next sweep's
    fresh row lands the turn in the session the ledger actually reports."""
    sid = "stalerow01"
    fake_log["body"] = {"ok": True, "seq": 1, "first_seq": 1, "gap": 0,
                        "session_started_at": 3000.0,
                        "events": [{"seq": 1, "source": ingress.DIRECT, "at": 1.0,
                                    "text": "session three thousand says hi"}]}
    appends = []
    real_append = store.append_user_message
    monkeypatch.setattr(store, "append_user_message",
                        lambda *a, **kw: (appends.append(1), real_append(*a, **kw))[1])

    rep = consumer.consume_pane(_row(sid, started=2000.0))       # the stale row
    assert rep["error"] is not None and "stale pane row" in rep["error"]
    assert rep["appended"] == 0 and rep["quarantined"] == 0
    assert appends == []                                         # zero writes
    assert _users_for(_row(sid, started=2000.0)) == []           # no old-instance chat
    assert _users_for(_row(sid, started=3000.0)) == []
    assert not consumer._state_path(sid, 3000.0).exists()

    rep = consumer.consume_pane(_row(sid, started=3000.0))       # the fresh row
    assert rep["error"] is None and rep["appended"] == 1
    assert _users_for(_row(sid, started=3000.0)) == [("session three thousand says hi",
                                                      ingress.DIRECT, 1)]
    assert json.loads(consumer._state_path(sid, 3000.0)
                      .read_text(encoding="utf-8"))["cursor"] == 1


def test_continuous_session_churn_always_aborts_and_never_crosses_boundaries(chatdir,
                                                                             fake_log,
                                                                             monkeypatch):
    """Every answer carries a new instance stamp. Every tick must surface the SPECIFIC
    mid-tick abort, and no chat and no state file may ever be written for any churned
    instance."""
    sid = "churnpane01"
    old_path = consumer._state_path(sid, 900.0)
    store._atomic_write_json(old_path, {"session_id": sid, "session_started_at": "900.0",
                                        "cursor": 9, "gaps": {}, "quarantine": {}})
    consumer._instance_memo[sid] = 900.0
    stamps = iter(1000.0 + n for n in range(1, 20))

    def churning(_sid, after=0):
        stamp = next(stamps)
        return {"ok": True, "seq": 1, "first_seq": 1, "gap": 0, "session_started_at": stamp,
                "events": [{"seq": 1, "source": ingress.DIRECT, "at": 1.0,
                            "text": f"from instance {stamp}"}]}

    fake_log["body"] = churning
    writes = []
    real_append = store.append_user_message
    monkeypatch.setattr(store, "append_user_message",
                        lambda *a, **kw: (writes.append(1), real_append(*a, **kw))[1])
    for _ in range(3):
        rep = consumer.consume_pane(_row(sid, started=1000.0))
        assert rep["error"] is not None and "mid-tick" in rep["error"]
        assert rep["appended"] == 0 and rep["quarantined"] == 0
    assert writes == []
    assert _users_for(_row(sid, started=1000.0)) == []
    assert json.loads(old_path.read_text(encoding="utf-8"))["cursor"] == 9
    state_files = [p.name for p in store._safe(consumer._STATE_DIR).glob(f"{sid}__*.json")]
    assert state_files == [old_path.name]                        # nothing else was minted


# === wiring: the consumer outlives the screen archiver =========================

def test_the_consumer_runs_when_the_screen_archiver_is_disabled(chatdir, real_ptyd,
                                                                monkeypatch):
    """The consumer is the lane that must survive the screen archiver's retirement: with
    CHAT_HISTORY_ARCHIVE_ENABLED off, a typed turn still reaches the transcript, and no
    screen capture happens at all."""
    from observatory import holo_terminal
    from runtime import loops
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-independent")
    monkeypatch.setattr(config, "CHAT_HISTORY_ARCHIVE_ENABLED", False)
    _type(client, sid, b"still heard when the sweep is off\r")
    captured = []
    monkeypatch.setattr(holo_terminal, "capture",
                        lambda *a, **kw: captured.append(a) or "")
    loops._archive_watch.clear()
    loops._archive_chat_history_once()
    assert _users(sid) == [("still heard when the sweep is off", ingress.DIRECT, 1)]
    assert captured == []                                 # the sweep itself never ran


# === F2 fail-open: a row without created_at ====================================

def test_a_row_without_created_at_adopts_the_ledger_stamp(chatdir, fake_log):
    """The absent branch of the identity check used to degrade the pane identity to a
    bare pane_id — and a recycled sid's genuine seq 1 then died silently against the
    previous instance's replay gate (replayed: 1, error: None, turn on no disk). The
    verified ledger stamp fills the field instead, which is exactly what resolve_pane
    would have fetched, so the new instance gets its own chat and its turn."""
    sid = "nostamp01"
    # The OLD instance's chat, keyed the degraded way, holding ITS seq 1.
    old_pane = {"pane_id": sid, "addr": sid, "pid": 4242,
                "created_at": 111.0, "process_start_time": 111.0,
                "runtime": "claude", "command": "claude", "cwd": "/tmp"}
    assert store.append_user_message(old_pane, "the old instance's first turn",
                                     source=ingress.DIRECT, input_seq=1,
                                     session_started_at=111.0)["appended"]
    # The sid is recycled: the ledger now reports instance 222.0, and the row carries
    # NO created_at at all (the fail-open branch the audit named).
    row = {"pane_id": sid, "addr": sid, "agent_kind": "claude", "pid": 5555,
           "command": "claude", "cwd": "/tmp"}
    fake_log["body"] = {"ok": True, "seq": 1, "first_seq": 1, "gap": 0,
                        "session_started_at": 222.0,
                        "events": [{"seq": 1, "source": ingress.DIRECT, "at": 2.0,
                                    "text": "the new instance's first turn"}]}

    rep = consumer.consume_pane(row)
    assert rep["appended"] == 1 and rep["replayed"] == 0 and rep["error"] is None
    assert _users_for(old_pane) == [("the old instance's first turn", ingress.DIRECT, 1)]
    new_pane = {**old_pane, "pid": 5555, "created_at": 222.0, "process_start_time": 222.0}
    assert _users_for(new_pane) == [("the new instance's first turn", ingress.DIRECT, 1)]


# === the gap record tracks a growing loss ======================================

def test_a_gap_record_grows_with_the_loss_instead_of_freezing(chatdir, fake_log):
    """A stalled cursor keeps the same `after` while retention eats further ahead; a
    record written at the first sighting and never updated would understate the loss.
    The record for that position tracks the largest loss seen."""
    sid = "gapgrow01"
    fake_log["body"] = {"ok": True, "seq": 10, "first_seq": 4, "gap": 2,
                        "session_started_at": 1000.0, "events": []}
    assert consumer.consume_pane(_row(sid))["gap"] == 2
    fake_log["body"] = {"ok": True, "seq": 10, "first_seq": 8, "gap": 5,
                        "session_started_at": 1000.0, "events": []}
    assert consumer.consume_pane(_row(sid))["gap"] == 5
    state = json.loads(consumer._state_path(sid, 1000.0).read_text(encoding="utf-8"))
    assert len(state["gaps"]) == 1                            # one position, one record
    assert next(iter(state["gaps"].values()))["lost"] == 5    # … tracking the growth


# === the kill switch ===========================================================

def test_the_consumer_kill_switch_leaves_the_archiver_alone(chatdir, real_ptyd,
                                                            monkeypatch):
    """CHAT_HISTORY_LEDGER_CONSUMER_ENABLED=0 disables ONLY the consumer: no input_log
    read, no durable turn — and the screen sweep still runs beside it."""
    from observatory import holo_terminal
    from runtime import loops
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="consumer-kill-switch")
    monkeypatch.setattr(config, "CHAT_HISTORY_LEDGER_CONSUMER_ENABLED", False)
    _type(client, sid, b"nobody is listening\r")
    calls = []
    real_capture = holo_terminal.capture
    monkeypatch.setattr(holo_terminal, "capture",
                        lambda *a, **kw: (calls.append("capture"),
                                          real_capture(*a, **kw))[1])
    monkeypatch.setattr(consumer, "consume_panes",
                        lambda *a, **kw: (calls.append("consumer"), {"errors": 0})[1])
    loops._archive_watch.clear()
    loops._archive_chat_history_once()
    assert "consumer" not in calls                    # the kill switch held
    assert "capture" in calls                         # … while the sweep ran beside it
    assert _users(sid) == []


# === the stall surface =========================================================

def test_a_failing_pane_is_named_counted_and_rate_limited(chatdir, fake_log, caplog):
    """A racy tick and six silent hours must not print the same line: the first failure
    names the pane and the reason, repeats are throttled to a running count, and
    recovery says how long it lasted."""
    row = _row("stallpane01")
    fake_log["body"] = None                                   # the unreadable ledger
    with caplog.at_level("INFO", logger="agent_observatory"):
        assert consumer.consume_pane(row)["error"] == "input_log unreadable"
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1 and "stallpane01" in warnings[0].message \
            and "input_log unreadable" in warnings[0].message
        caplog.clear()
        for _ in range(5):                                    # streaks 2-6: throttled
            consumer.consume_pane(row)
        assert [r for r in caplog.records if r.levelname == "WARNING"] == []

        fake_log["body"] = {"ok": True, "seq": 1, "first_seq": 1, "gap": 0,
                            "session_started_at": 1000.0,
                            "events": [{"seq": 1, "source": ingress.DIRECT, "at": 1.0,
                                        "text": "back from the dead"}]}
        caplog.clear()
        assert consumer.consume_pane(row)["appended"] == 1
        infos = [r for r in caplog.records if r.levelname == "INFO"]
        assert any("stallpane01" in r.message and "6" in r.message for r in infos)


# === state-dir pruning ==========================================================

def test_state_pruning_ages_out_only_dead_empty_old_files(chatdir, monkeypatch):
    """The directory is bounded by AGE, never by correctness: a file is pruned only when
    its session is ABSENT FROM THE CHECKED LIVE LIST, it is readable, no sidecar stands
    beside it, and it is old. A queued turn keeps its file (and its sidecar) alive;
    a live session's file is never touched."""
    import os
    from observatory import ptyd_client
    old = time.time() - (consumer._STATE_PRUNE_AFTER_S + 3600)
    paths = {}
    for name, started, sidecar in (
            ("deadsession01", 100.0, False),      # dead, no sidecar, old -> PRUNED
            ("deadsession02", 100.0, True),       # dead, HAS A SIDECAR, old -> kept
            ("deadsession03", 100.0, False),      # dead, YOUNG -> kept
            ("livepane04", 100.0, False)):        # LIVE per the checked list -> kept
        p = consumer._state_path(name, started)
        store._atomic_write_json(p, {"session_id": name, "session_started_at": str(started),
                                     "cursor": 3, "gaps": {}, "quarantine": {}})
        if sidecar:
            consumer._overflow_append(
                consumer._overflow_path(name, started),
                {"op": "queue", "seq": 1, "source": ingress.DIRECT, "text": "held",
                 "submitted_at": 1.0})
        paths[name] = p
    now = time.time()
    os.utime(paths["deadsession01"], (old, old))
    os.utime(paths["deadsession02"], (old, old))
    os.utime(paths["deadsession03"], (now, now))
    os.utime(paths["livepane04"], (old, old))

    monkeypatch.setattr(ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "livepane04"}])
    monkeypatch.setattr(consumer, "_last_prune_at", 0.0)
    consumer._housekeeping()
    assert not paths["deadsession01"].exists()          # pruned
    assert paths["deadsession02"].exists()              # its queue lives beside it
    assert consumer._overflow_path("deadsession02", 100.0).exists()
    assert paths["deadsession03"].exists()              # too young
    assert paths["livepane04"].exists()                 # still live


def test_the_prune_does_nothing_without_positive_live_evidence(chatdir, monkeypatch):
    """The blocker: an unreachable ptyd folds to [] through the unchecked list and reads
    as "nothing alive" — the audit deleted a live pane's deep checkpoint through exactly
    that path. list_sessions_checked returns None on any failure, and None means the
    housekeeping touches NOTHING: no prune, no orphan drain, no deletions at all."""
    import os
    from observatory import ptyd_client
    old = time.time() - (consumer._STATE_PRUNE_AFTER_S + 3600)
    p = consumer._state_path("livebutunreachable", 100.0)
    store._atomic_write_json(p, {"session_id": "livebutunreachable",
                                 "session_started_at": "100.0",
                                 "cursor": 4171, "gaps": {}, "quarantine": {}})
    os.utime(p, (old, old))
    monkeypatch.setattr(ptyd_client, "list_sessions_checked", lambda: None)
    monkeypatch.setattr(consumer, "_last_prune_at", 0.0)   # fires on the first sweep
    consumer._housekeeping()
    assert p.exists() and json.loads(p.read_text(encoding="utf-8"))["cursor"] == 4171


def test_an_unreadable_state_file_is_never_pruned(chatdir, monkeypatch):
    """A state file that cannot be parsed may still hold everything that matters. Old,
    dead, and unreadable: kept, always."""
    import os
    from observatory import ptyd_client
    old = time.time() - (consumer._STATE_PRUNE_AFTER_S + 3600)
    p = consumer._state_path("corruptdead01", 100.0)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x00\x01 not json at all {{{")
    os.utime(p, (old, old))
    monkeypatch.setattr(ptyd_client, "list_sessions_checked", lambda: [])
    monkeypatch.setattr(consumer, "_last_prune_at", 0.0)
    consumer._housekeeping()
    assert p.exists()


def test_the_prune_timer_is_armed_at_boot_not_at_zero(chatdir):
    """A 0.0 initialiser fired housekeeping on the FIRST sweep of every fresh process —
    exactly when ptyd is least reachable. It is armed at import time instead."""
    assert consumer._last_prune_at > 0.0
    assert abs(time.time() - consumer._last_prune_at) < 7200


# === D1. a crash-replayed drain retires on disk ================================

def test_a_crash_replayed_drain_retires_the_entry_on_disk(chatdir, fake_log):
    """The turn IS in the transcript (inserted before a crash that ate the tombstone),
    and the sidecar still queues it. The drain's replayed_seq answer retires the entry —
    a tombstone line, fsynced, and once the live queue is empty the sidecar itself is
    compacted away — or every later tick re-drains a turn the transcript already holds."""
    sid = "replaydrain01"
    pane = _row(sid)
    assert store.append_user_message(pane, "held", source=ingress.DIRECT, input_seq=1,
                                     session_started_at=1000.0)["appended"]
    sidecar = consumer._overflow_path(sid, 1000.0)
    consumer._overflow_append(sidecar, {"op": "pane", "pane": pane})
    consumer._overflow_append(sidecar, {"op": "queue", "seq": 1, "source": ingress.DIRECT,
                                        "text": "held", "submitted_at": 1.0})
    fake_log["body"] = {"ok": True, "seq": 1, "first_seq": 1, "gap": 0,
                        "session_started_at": 1000.0, "events": []}

    rep = consumer.consume_pane(pane)
    assert rep["error"] is None and rep["drained"] == 0       # nothing NEW was written
    assert rep["overflow_retired"] == 1                       # … but it WAS retired …
    assert not sidecar.exists()                               # … and the file compacted


# === D2. a failed drain halts the batch =========================================

def test_a_failed_drain_halts_the_batch_so_nothing_overtakes_it(chatdir, fake_log,
                                                                monkeypatch):
    """The oldest queued turn fails to insert; the ledger has a newer event ready. The
    newer one must NOT be written past it — the durable order follows the sequence, so
    the batch stops, the queue entry SURVIVES the refusal (a hard refusal is not a
    retirement), and both retry, in order, next tick."""
    sid = "overtake01"
    sidecar = consumer._overflow_path(sid, 1000.0)
    pane = _row(sid)
    consumer._overflow_append(sidecar, {"op": "pane", "pane": pane})
    consumer._overflow_append(sidecar, {"op": "queue", "seq": 1, "source": ingress.DIRECT,
                                        "text": "queued first", "submitted_at": 1.0})
    fake_log["body"] = {"ok": True, "seq": 2, "first_seq": 1, "gap": 0,
                        "session_started_at": 1000.0,
                        "events": [{"seq": 2, "source": ingress.DIRECT, "at": 2.0,
                                    "text": "arrived second"}]}
    calls = []
    real_append = store.append_user_message

    def flaky(pane, text, **kw):
        calls.append(kw.get("input_seq"))
        if len(calls) == 1:
            raise OSError("disk hiccup")
        return real_append(pane, text, **kw)

    monkeypatch.setattr(store, "append_user_message", flaky)
    rep = consumer.consume_pane(pane)
    assert rep["error"] is not None and rep["appended"] == 0 and rep["drained"] == 0
    assert _users_for(pane) == []                         # seq 2 was NOT written past it
    assert len(consumer._overflow_live(consumer._overflow_load(sidecar))) == 1
                                                        # the queue entry SURVIVED
    rep = consumer.consume_pane(pane)              # flaky only fails the first call
    assert rep["error"] is None and rep["drained"] == 1 and rep["appended"] == 1
    assert calls == [1, 1, 2]                                 # retry, then the newcomer
    assert _users_for(pane) == [("queued first", ingress.DIRECT, 1),
                                ("arrived second", ingress.DIRECT, 2)]


# === D3. the master switch gates the polling itself =============================

def test_master_history_disable_never_polls_ptyd(chatdir, monkeypatch):
    """CHAT_HISTORY_ENABLED=False must be a complete no-op — including the pane-list
    poll. A disabled recorder does not interrogate the thing it records."""
    from observatory import holo_terminal
    from runtime import loops
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", False)
    monkeypatch.setattr(config, "CHAT_HISTORY_ARCHIVE_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_HISTORY_LEDGER_CONSUMER_ENABLED", True)
    calls = []
    monkeypatch.setattr(holo_terminal, "list_panes_rich",
                        lambda: (calls.append("list"), [])[1])
    monkeypatch.setattr(holo_terminal, "capture",
                        lambda *a, **kw: (calls.append("capture"), "")[1])
    monkeypatch.setattr(consumer, "consume_panes",
                        lambda *a, **kw: (calls.append("consumer"), {})[1])
    loops._archive_watch.clear()
    loops._archive_chat_history_once()
    assert calls == []


# === D4. the prune's live set is every ptyd pane ================================

def test_the_prune_never_touches_a_live_session_even_when_filtered_out(chatdir,
                                                                       monkeypatch):
    """A pane the kind filter excludes from CONSUMPTION is still a live session. The
    prune used to build its live set from the filtered rows — deleting a live Codex
    pane's checkpoint by configuration; the live evidence now comes from
    list_sessions_checked, which knows nothing of the kind filter."""
    import os
    from observatory import ptyd_client
    old = time.time() - (consumer._STATE_PRUNE_AFTER_S + 3600)
    live_path = consumer._state_path("livefiltered01", 100.0)
    dead_path = consumer._state_path("deadpane99", 100.0)
    for p in (live_path, dead_path):
        store._atomic_write_json(p, {"session_id": "x", "session_started_at": "100.0",
                                     "cursor": 3, "gaps": {}, "quarantine": {}})
        os.utime(p, (old, old))
    monkeypatch.setattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ("claude",))
    monkeypatch.setattr(ptyd_client, "list_sessions_checked",
                        lambda: [{"id": "livefiltered01"}])   # a SHELL pane: unkind, alive
    monkeypatch.setattr(consumer, "_last_prune_at", 0.0)
    consumer._housekeeping()
    assert live_path.exists()                        # filtered out of consumption, alive
    assert not dead_path.exists()                    # the genuinely dead one goes


# === the sidecar's own durability ==============================================

def test_a_sidecar_with_corrupt_and_torn_lines_still_loads_its_queue(chatdir):
    """Line-level durability is the shape's point: a disk-rotted middle line and the
    torn tail a crash leaves cost nothing but themselves. The rest of the queue loads."""
    path = consumer._overflow_path("tornpane01", 100.0)
    path.parent.mkdir(parents=True, exist_ok=True)
    good1 = json.dumps({"op": "queue", "seq": 1, "source": ingress.DIRECT,
                        "text": "first good", "submitted_at": 1.0})
    good2 = json.dumps({"op": "queue", "seq": 2, "source": ingress.DIRECT,
                        "text": "second good", "submitted_at": 2.0})
    path.write_text(
        json.dumps({"op": "pane", "pane": {"pane_id": "tornpane01"}}) + "\n"
        + good1 + "\n"
        + "\x00\x01 definitely not json\n"
        + good2 + "\n"
        + good2[:40],                      # the torn tail: a partial final line, no \n
        encoding="utf-8", errors="replace")
    live = consumer._overflow_live(consumer._overflow_load(path))
    assert [r["text"] for r in live] == ["first good", "second good"]


def test_duplicate_sidecar_lines_from_a_crash_replay_dedupe_at_load(chatdir):
    """A crash between the queue append and the cursor persist replays the event, so the
    append happens twice. Two lines, one queued turn — last-wins at load."""
    path = consumer._overflow_path("duppane01", 100.0)
    for _ in range(2):
        consumer._overflow_append(path, {"op": "queue", "seq": 7, "source": ingress.DIRECT,
                                         "text": "said once", "submitted_at": 7.0})
    live = consumer._overflow_live(consumer._overflow_load(path))
    assert [r["text"] for r in live] == ["said once"]


# === the orphaned queue ==========================================================

def test_an_orphaned_queue_drains_into_its_rotated_chat_after_the_session_ends(
        chatdir, monkeypatch):
    """Issue 4: the pane is dead, the full chat was rotated away, and two turns sit in
    the sidecar. Housekeeping drains them into the recreated chat — the registry entry
    survives rotation, so the chat exists to be found — each exactly once, in order,
    and the emptied sidecar is compacted away."""
    import os
    from observatory import ptyd_client
    pane = {"pane_id": "deadpane02", "addr": "deadpane02", "pid": 42,
            "created_at": 100.0, "process_start_time": 100.0,
            "runtime": "claude", "command": "claude", "cwd": "/tmp"}
    assert store.append_user_message(pane, "durable before the cap",
                                     source=ingress.DIRECT, input_seq=1,
                                     session_started_at=100.0)["appended"]
    chat_id = store.lookup_chat_id(pane)
    chat_file = Path(store._find_chat_file(chat_id))
    rotated = chat_file.with_name("full_conversation.md")     # the operator rotates it
    os.rename(chat_file, rotated)

    sidecar = consumer._overflow_path("deadpane02", 100.0)
    consumer._overflow_append(sidecar, {"op": "pane", "pane": pane})
    consumer._overflow_append(sidecar, {"op": "queue", "seq": 2, "source": ingress.DIRECT,
                                        "text": "queued while full one",
                                        "submitted_at": 2.0})
    consumer._overflow_append(sidecar, {"op": "queue", "seq": 3, "source": ingress.DIRECT,
                                        "text": "queued while full two",
                                        "submitted_at": 3.0})

    monkeypatch.setattr(ptyd_client, "list_sessions_checked", lambda: [])   # dead session
    monkeypatch.setattr(consumer, "_last_prune_at", 0.0)
    consumer._housekeeping()

    rec = store.read_chat(store.lookup_chat_id(pane))
    users = [(t["text"], t.get("input_seq")) for t in rec["turns_detail"]
             if t["role"] == "user"]
    assert users == [("queued while full one", 2), ("queued while full two", 3)]
    assert not sidecar.exists()                           # drained and compacted


def test_an_orphaned_queue_is_kept_when_its_chat_was_deleted(chatdir, monkeypatch):
    """The other half of the orphan rule: a chat the operator DELETED is never
    resurrected by the drain. The queue outlives the file instead — kept, whole,
    discoverable, never silently dropped and never silently restored."""
    from observatory import ptyd_client
    pane = {"pane_id": "deadpane03", "addr": "deadpane03", "pid": 42,
            "created_at": 100.0, "process_start_time": 100.0,
            "runtime": "claude", "command": "claude", "cwd": "/tmp"}
    sidecar = consumer._overflow_path("deadpane03", 100.0)
    consumer._overflow_append(sidecar, {"op": "pane", "pane": pane})
    consumer._overflow_append(sidecar, {"op": "queue", "seq": 2, "source": ingress.DIRECT,
                                        "text": "nobody's home", "submitted_at": 2.0})
    monkeypatch.setattr(ptyd_client, "list_sessions_checked", lambda: [])
    monkeypatch.setattr(consumer, "_last_prune_at", 0.0)
    consumer._housekeeping()
    assert store.lookup_chat_id(pane) is None
    assert sidecar.exists()                               # kept, NOT drained
    assert len(consumer._overflow_live(consumer._overflow_load(sidecar))) == 1


# === migration from the single-file shape ========================================

def test_a_pre_sidecar_state_file_migrates_its_queue_and_drains(chatdir, fake_log,
                                                                monkeypatch):
    """The state file shape that shipped first held the queue inline. On first touch it
    migrates to the sidecar (the dict cleared only after every entry is across), the
    state file keeps its cursor, and the queue drains exactly like a native one."""
    sid = "migrant01"
    pane = _row(sid)
    state_path = consumer._state_path(sid, 1000.0)
    store._atomic_write_json(state_path, {
        "session_id": sid, "session_started_at": "1000.0", "cursor": 2, "gaps": {},
        "quarantine": {},
        "overflow": {"direct_terminal#1": {"seq": 1, "source": ingress.DIRECT,
                                           "text": "inline one", "submitted_at": 1.0},
                     "direct_terminal#2": {"seq": 2, "source": ingress.DIRECT,
                                           "text": "inline two", "submitted_at": 2.0}}})
    fake_log["body"] = {"ok": True, "seq": 2, "first_seq": 1, "gap": 0,
                        "session_started_at": 1000.0, "events": []}
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 1)

    rep = consumer.consume_pane(pane)
    assert rep["error"] is None
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["cursor"] == 2 and state["overflow"] == {}
    sidecar = consumer._overflow_path(sid, 1000.0)
    live = consumer._overflow_live(consumer._overflow_load(sidecar))
    assert [r["text"] for r in live] == ["inline one", "inline two"]

    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 8 * 1024 * 1024)
    rep = consumer.consume_pane(pane)
    assert rep["drained"] == 2
    assert _users_for(pane) == [("inline one", ingress.DIRECT, 1),
                                ("inline two", ingress.DIRECT, 2)]
    assert not sidecar.exists()


# === a sidecar that will not write is not an acknowledgement ======================

def test_a_sidecar_append_failure_stops_the_batch_without_the_cursor(chatdir, fake_log,
                                                                     monkeypatch):
    """The chat is full AND the sidecar write fails: the turn is on no disk anywhere,
    so it is not overflowed, the cursor does not move, and the batch stops for an
    in-order retry."""
    sid = "sidecarfail01"
    fake_log["body"] = {"ok": True, "seq": 1, "first_seq": 1, "gap": 0,
                        "session_started_at": 1000.0,
                        "events": [{"seq": 1, "source": ingress.DIRECT, "at": 1.0,
                                    "text": "nowhere to go"}]}
    monkeypatch.setattr(store, "_APPEND_SIZE_CAP", 1)
    monkeypatch.setattr(consumer, "_overflow_append",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    rep = consumer.consume_pane(_row(sid))
    assert rep["error"] is not None and rep["overflowed"] == 0 and rep["appended"] == 0
    assert _users_for(_row(sid)) == []
    assert not consumer._state_path(sid, 1000.0).exists()


# === the store's half: a reused chat id may not out-warm its file ==================

def test_a_rotated_chat_does_not_refuse_replays_the_fresh_file_lacks(chatdir):
    """Q5: the chat is rotated away while its registry entry (and the warm dedup cache)
    survives. Re-appending seq 1 must NOT come back replayed_seq from the stale cache —
    the turn would live in NEITHER file. The cache is invalidated with the file and
    reseeds from the one that exists."""
    pane = _row("rotateme01")
    assert store.append_user_message(pane, "the first file's turn",
                                     source=ingress.DIRECT, input_seq=1,
                                     session_started_at=1000.0)["appended"]
    chat_id = store.lookup_chat_id(pane)
    chat_file = Path(store._find_chat_file(chat_id))
    chat_file.rename(chat_file.with_name("archived_away.md"))     # the rotation

    res = store.append_user_message(pane, "the first file's turn",
                                    source=ingress.DIRECT, input_seq=1,
                                    session_started_at=1000.0)
    assert res.get("appended") is True                      # NOT replayed_seq
    rec = store.read_chat(store.lookup_chat_id(pane))
    users = [(t["text"], t.get("input_seq")) for t in rec["turns_detail"]
             if t["role"] == "user"]
    assert users == [("the first file's turn", 1)]          # in the CURRENT file, once

    res = store.append_user_message(pane, "the first file's turn",
                                    source=ingress.DIRECT, input_seq=1,
                                    session_started_at=1000.0)
    assert res.get("skipped") == "replayed_seq"             # … and idempotent after that


def test_a_drain_into_a_rotated_chat_lands_the_turn_not_the_skip(chatdir, fake_log,
                                                                 monkeypatch):
    """Issue 5, end to end: the turn was inserted (the cache is warm with its key), the
    crash left its queue entry behind, and the chat file was then rotated away. Without
    the reseed fix the drain's append comes back replayed_seq from the STALE cache and
    the entry retires into nothing — the turn ends up in neither file. With it, the
    recreate evicts the cache and the drain appends for real."""
    sid = "drainrotate01"
    pane = _row(sid)
    assert store.append_user_message(pane, "inserted before the crash",
                                     source=ingress.DIRECT, input_seq=1,
                                     session_started_at=1000.0)["appended"]
    sidecar = consumer._overflow_path(sid, 1000.0)      # the crash's leftover queue entry
    consumer._overflow_append(sidecar, {"op": "pane", "pane": pane})
    consumer._overflow_append(sidecar, {"op": "queue", "seq": 1, "source": ingress.DIRECT,
                                        "text": "inserted before the crash",
                                        "submitted_at": 1.0})
    chat_file = Path(store._find_chat_file(store.lookup_chat_id(pane)))
    chat_file.rename(chat_file.with_name("the_full_one.md"))   # the operator rotates it
    fake_log["body"] = {"ok": True, "seq": 1, "first_seq": 1, "gap": 0,
                        "session_started_at": 1000.0, "events": []}

    rep = consumer.consume_pane(pane)
    assert rep["drained"] == 1 and rep["error"] is None   # appended for REAL …
    assert _users_for(pane) == [("inserted before the crash", ingress.DIRECT, 1)]
    assert not sidecar.exists()                           # … and retired after landing


# === the state file's own corruption handling ====================================

def test_a_salvaged_cursor_replays_but_never_discards_the_records(chatdir, fake_log):
    """B2: junk in the cursor field must not cost the records beside it. The cursor
    falls back to 0 — a replay, idempotent by the source#seq gate — and the quarantine
    trail and (via migration) any inline overflow survive intact."""
    sid = "salvage01"
    pane = _row(sid)
    assert store.append_user_message(pane, "already durable", source=ingress.DIRECT,
                                     input_seq=1, session_started_at=1000.0)["appended"]
    state_path = consumer._state_path(sid, 1000.0)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({
        "session_id": sid, "session_started_at": "1000.0",
        "cursor": "{{{not a number",
        "gaps": {}, "quarantine": {"direct_terminal#2": {
            "seq": 2, "source": ingress.DIRECT, "reason": "control", "text": "/model",
            "classifier": "default_classify", "when": "2026-08-03T10:00:00+03:00"}},
        "overflow": {}}), encoding="utf-8")
    fake_log["body"] = {"ok": True, "seq": 1, "first_seq": 1, "gap": 0,
                        "session_started_at": 1000.0,
                        "events": [{"seq": 1, "source": ingress.DIRECT, "at": 1.0,
                                    "text": "already durable"}]}

    rep = consumer.consume_pane(pane)
    assert rep["replayed"] == 1 and rep["appended"] == 0 and rep["error"] is None
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["cursor"] == 1                                 # replayed past the junk
    assert state["quarantine"]["direct_terminal#2"]["text"] == "/model"   # records kept


def test_an_unreadable_state_file_is_preserved_as_corrupt_bak(chatdir, fake_log):
    """The other half of B2: a wholly unparseable state file is never overwritten
    blindly. The fresh checkpoint is written beside it and the original is preserved
    as <name>.corrupt.bak for a human to rescue."""
    sid = "corruptbak01"
    state_path = consumer._state_path(sid, 1000.0)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_bytes(b"\x00\x01 still not json {{{")
    fake_log["body"] = {"ok": True, "seq": 1, "first_seq": 1, "gap": 0,
                        "session_started_at": 1000.0,
                        "events": [{"seq": 1, "source": ingress.DIRECT, "at": 1.0,
                                    "text": "a real question"}]}

    rep = consumer.consume_pane(_row(sid))
    assert rep["appended"] == 1 and rep["error"] is None
    bak = state_path.with_name(state_path.name + ".corrupt.bak")
    assert bak.read_bytes() == b"\x00\x01 still not json {{{"     # preserved, untouched
    assert json.loads(state_path.read_text(encoding="utf-8"))["cursor"] == 1


def test_a_partial_drain_tombstones_the_retired_entry_on_disk(chatdir, fake_log,
                                                              monkeypatch):
    """The retirement mechanism, isolated: one entry already in the transcript (its
    tombstone is what a crash replay writes), a second whose insertion FAILS. The drain
    must tombstone the first ON DISK before stopping at the second — skipping the
    tombstone (the audit's mutation (c)) leaves the replayed entry live forever and
    re-drains it every tick."""
    sid = "partialtomb01"
    pane = _row(sid)
    assert store.append_user_message(pane, "already in", source=ingress.DIRECT,
                                     input_seq=1, session_started_at=1000.0)["appended"]
    sidecar = consumer._overflow_path(sid, 1000.0)
    consumer._overflow_append(sidecar, {"op": "pane", "pane": pane})
    consumer._overflow_append(sidecar, {"op": "queue", "seq": 1, "source": ingress.DIRECT,
                                        "text": "already in", "submitted_at": 1.0})
    consumer._overflow_append(sidecar, {"op": "queue", "seq": 2, "source": ingress.DIRECT,
                                        "text": "still blocked", "submitted_at": 2.0})
    fake_log["body"] = {"ok": True, "seq": 2, "first_seq": 1, "gap": 0,
                        "session_started_at": 1000.0, "events": []}
    calls = []
    real_append = store.append_user_message

    def flaky(p, text, **kw):                     # seq 1 replays for real; seq 2 fails
        calls.append(kw.get("input_seq"))
        if kw.get("input_seq") == 2:
            raise OSError("disk hiccup")
        return real_append(p, text, **kw)

    monkeypatch.setattr(store, "append_user_message", flaky)
    rep = consumer.consume_pane(pane)
    assert rep["drained"] == 0 and rep["overflow_retired"] == 1 and rep["error"] is not None
    live = consumer._overflow_live(consumer._overflow_load(sidecar))
    assert [r["text"] for r in live] == ["still blocked"]   # seq 1 tombstoned ON DISK
    assert sidecar.exists()                                 # the queue is not empty yet

    monkeypatch.setattr(store, "append_user_message", real_append)
    rep = consumer.consume_pane(pane)                       # heals, then …
    assert rep["drained"] == 1 and rep["overflow_retired"] == 1
    assert [r["text"] for r in consumer._overflow_live(consumer._overflow_load(sidecar))] \
        == ["still blocked"] or not sidecar.exists()        # seq 1 never re-drained
    assert _users_for(pane) == [("already in", ingress.DIRECT, 1),
                                ("still blocked", ingress.DIRECT, 2)]