"""Phase 5 item 3's rescue half — declined last pass on a premise that was wrong.

I argued a queue written for a shell pane would never be reaped, because ``consume_panes`` is gated
to ``CHAT_HISTORY_ARCHIVE_KINDS``. That gate is real. The conclusion was not: the drain that matters
is ``_housekeeping``, which iterates SIDECAR FILES rather than panes and has no kind gate at all.
A shell pane has a chat, ``lookup_chat_id`` resolves it, and the turn IS recovered.
"""
import time

import pytest

from chat_history import ledger_consumer as consumer
from chat_history import store
from observatory import config


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ("claude",))   # NOT shell
    store._DEDUP_CACHE.clear()
    consumer.reset_process_state()
    yield d
    store._DEDUP_CACHE.clear()
    consumer.reset_process_state()


#: A REAL pane row shape. `list_panes_rich` carries `created_at` and `pid`, and `store`'s identity
#: key is built from exactly those — a fixture without them is a different session from any live
#: pane, which is the convention trap this card has now paid for four times.
STARTED = 1786100000.5
SHELL = {"pane_id": "shellpane01", "addr": "shellpane01", "agent_kind": "shell",
         "cwd": "/tmp", "command": "bash", "created_at": STARTED, "pid": 4242}


def _refused(seq, text, at):
    return {"seq": seq, "source": "observatory_sendbox", "text": text, "at": at}


def test_a_refused_turn_for_an_UNSERVED_kind_is_queued_and_recovered(chatdir, monkeypatch):
    """The whole item, end to end: a pane the consumer never ticks still gets its turn back."""
    started = STARTED
    # SHELL directly, not `resolve_pane(pane_id)`: with ptyd unreachable that degrades to a
    # `{pane_id, addr}` key — which is Phase 5 ITEM 2, and it bit this test while it was
    # testing item 3. The identity the chat is registered under must be the identity the
    # rescue stores, or the drain looks up a chat that does not exist.
    store.append_user_message(SHELL, "a shell turn before the cap", source="observatory_sendbox",
                              input_seq=1, session_started_at=started)
    # `started_at` is DELIBERATELY not the pane's stamp. With them equal, deriving the path from
    # either one looks identical and the revert probe passed with the fix removed.
    assert consumer.queue_refused_turn(SHELL, _refused(2, "the turn the cap refused", started),
                                       started + 999.0) is True
    sidecar = consumer._overflow_path(SHELL["pane_id"], started)
    assert sidecar.exists(), "the refusal is durable before anything drains it"

    # the kind gate IS real — this is the half of my premise that was correct
    report = consumer.consume_panes([SHELL])
    assert report["panes"] == 0 and report["drained"] == 0

    monkeypatch.setattr(consumer, "_last_prune_at", 0.0)
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked", lambda: [])  # session gone
    consumer._housekeeping()
    body = (chatdir / f"{store.lookup_chat_id(SHELL)}.md").read_text(encoding="utf-8")
    assert "the turn the cap refused" in body, "recovered — my premise for declining was wrong"
    assert not sidecar.exists(), "and the file does not leak"


def test_the_queue_drains_while_the_pane_is_STILL_LIVE_when_no_tick_serves_it(chatdir, monkeypatch):
    """The supervisor's caveat, which is the useful half of the finding.

    The orphan loop skipped any file whose session was live, on the assumption that "the live tick
    drains it". For a kind ``consume_panes`` does not serve there IS no live tick, so the turn was
    invisible from the moment it was refused until the pane closed AND the hourly housekeeping came
    round — days, for a shell pane somebody leaves open. Not lost; absent, which for a transcript
    is most of the damage."""
    started = STARTED
    store.append_user_message(SHELL, "first", source="observatory_sendbox", input_seq=1,
                              session_started_at=started)
    consumer.queue_refused_turn(SHELL, _refused(2, "refused while the pane is open", started),
                                started)
    monkeypatch.setattr(consumer, "_last_prune_at", 0.0)
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": SHELL["pane_id"]}])          # STILL LIVE
    consumer._housekeeping()
    body = (chatdir / f"{store.lookup_chat_id(SHELL)}.md").read_text(encoding="utf-8")
    assert "refused while the pane is open" in body


def test_a_kind_the_live_tick_DOES_serve_is_still_left_to_that_tick(chatdir, monkeypatch):
    """The other direction, so the fix does not become "housekeeping drains everything". A served
    kind's live queue is the live tick's job, and draining it from two places is how a turn gets
    written twice."""
    monkeypatch.setattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ("shell",))   # now it IS served
    started = STARTED
    store.append_user_message(SHELL, "first", source="observatory_sendbox", input_seq=1,
                              session_started_at=started)
    consumer.queue_refused_turn(SHELL, _refused(2, "left for the live tick", started), started)
    sidecar = consumer._overflow_path(SHELL["pane_id"], started)
    monkeypatch.setattr(consumer, "_last_prune_at", 0.0)
    monkeypatch.setattr(consumer.ptyd_client, "list_sessions_checked",
                        lambda: [{"id": SHELL["pane_id"]}])
    consumer._housekeeping()
    assert sidecar.exists(), "housekeeping must not race the tick that owns this queue"


def test_queue_refused_turn_never_raises_into_the_send_it_is_rescuing():
    """A rescue that breaks the send it exists to answer is worse than the refusal."""
    assert consumer.queue_refused_turn({}, {"seq": 1, "text": "x"}, 1.0) is False
    assert consumer.queue_refused_turn({"pane_id": "p"}, None, 1.0) is False


def test_the_send_route_actually_calls_the_rescue(drive_send):
    """The wiring, not the helper — the gap that let three of my tests pass on reverted code.

    NOW DRIVEN, NOT PARSED. The AST version required the assignment's VALUE to be the call, which
    does reject `rescued = False and queue_refused_turn(...)`; it still cannot see whether the
    branch runs, and it dies quietly the day the route binds the answer differently. Running the
    route says both: the rescue was called, and it was called with the REAL pane row.

    That last part is the defect the helper's own tests could never catch. `store._identity_key`
    keys on `pid` and `created_at`, so a hand-built `{"pane_id": ...}` resolves to a different
    session identity and the queued turn is refused at drain time as belonging to a chat that does
    not exist — the rescue would run, report success, and rescue nothing."""
    body, calls = drive_send(logged={"ok": True, "appended": False, "skipped": "size_cap"})
    assert len(calls) == 1, "the rescue must be called, not merely mentioned in the function"
    pane, turn, started = calls[0]
    assert pane.get("pid") == 7 and pane.get("created_at") == 100.0, (
        f"the rescue got a hand-built row, not the enriched one: {pane}")
    assert turn["seq"] == 5 and turn["text"] == "the turn that is refused"
    assert started == 101.0, "and the session instance those seqs belong to"
    assert body["chat_history_skipped"][0]["queued"] is True
