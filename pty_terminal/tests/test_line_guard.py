"""line_guard — a write that is conditional on the SHARED line editor, checked under the lock.

HologramChat incident 2026-10-24: a draft typed in the terminal ("it says error idk why") and a
Station message ("Hello?") were submitted as ONE line, ``mixed=true``. The Station door now asks
ptyd to place its message only into an EMPTY line (``line_guard="empty"``) and to submit only a
line it wrote alone (``line_guard="own"``). Both are decided inside ``deliver_input``'s lock, the
one every writer takes, so no precheck race can reintroduce the collision.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ptyd.input_ledger import DIRECT, SENDBOX, InputLedger  # noqa: E402


class _FakeWrite:
    def __init__(self):
        self.writes = []

    async def write_async(self, data, deadline=None):
        self.writes.append(bytes(data))
        return {"written": len(data), "dropped": 0, "complete": True}


def _session():
    from ptyd.session import PtySession
    sess = PtySession.__new__(PtySession)
    sess._input_ledger = InputLedger()
    sess._input_lock = asyncio.Lock()
    fake = _FakeWrite()
    sess.write_async = fake.write_async
    return sess, fake


def test_unguarded_write_still_joins_a_draft_into_a_mixed_line():
    """The incident shape, reproduced at the ledger: no guard -> one mixed event."""
    sess, _ = _session()
    asyncio.run(sess.deliver_input(b"it says error idk why", DIRECT))
    asyncio.run(sess.deliver_input(b"Hello?", SENDBOX, atomic=True))
    out = asyncio.run(sess.deliver_input(b"\r", SENDBOX))
    ev = out["input_events"][0]
    assert ev["text"] == "it says error idk whyHello?" and ev.get("mixed")


def test_empty_guard_refuses_into_a_draft_and_writes_nothing():
    sess, fake = _session()
    asyncio.run(sess.deliver_input(b"it says error idk why", DIRECT))
    before = list(fake.writes)
    out = asyncio.run(sess.deliver_input(b"Hello?", SENDBOX, atomic=True,
                                         line_guard="empty"))
    assert out["refused"] == "pending_line" and out["written"] == 0
    assert out["pending_sources"] == [DIRECT] and out["pending_chars"] == 21
    assert fake.writes == before, "not one byte reached the pane"
    assert sess._input_ledger.pending() == "it says error idk why", "the draft is untouched"
    assert sess._input_ledger.since(0) == []


def test_empty_guard_allows_a_clean_line_and_own_guard_submits_it():
    sess, fake = _session()
    out = asyncio.run(sess.deliver_input(b"Hello?", SENDBOX, atomic=True, line_guard="empty"))
    assert out["line_guard"] == "empty" and "refused" not in out
    out = asyncio.run(sess.deliver_input(b"\r", SENDBOX, line_guard="own"))
    assert [e["text"] for e in out["input_events"]] == ["Hello?"]
    assert not out["input_events"][0].get("mixed")


def test_own_guard_refuses_the_enter_when_keystrokes_arrived_in_between():
    """The precheck race: the line was empty, the message landed, then the operator typed."""
    sess, fake = _session()
    asyncio.run(sess.deliver_input(b"Hello?", SENDBOX, atomic=True, line_guard="empty"))
    asyncio.run(sess.deliver_input(b" and", DIRECT))
    out = asyncio.run(sess.deliver_input(b"\r", SENDBOX, line_guard="own"))
    assert out["refused"] == "pending_line" and out["input_events"] == []
    assert fake.writes[-1] != b"\r", "nothing was submitted"
    assert set(out["pending_sources"]) == {SENDBOX, DIRECT}


def test_blank_padding_is_not_a_draft():
    sess, _ = _session()
    asyncio.run(sess.deliver_input(b"   ", DIRECT))
    out = asyncio.run(sess.deliver_input(b"Hi", SENDBOX, atomic=True, line_guard="empty"))
    assert "refused" not in out


def test_pending_view_names_writers_without_recording_a_turn():
    sess, _ = _session()
    import hashlib
    asyncio.run(sess.deliver_input(b"draft text", DIRECT))
    view = sess.input_pending()
    assert {k: view[k] for k in ("pending_chars", "pending_sources")} == {
        "pending_chars": 10, "pending_sources": [DIRECT]}
    # card send-gate-finish-the-train-s-own-send: the EXACT line as a digest (never the text)
    # and the guards this ptyd applies
    assert view["pending_digest"] == hashlib.sha256(b"draft text").hexdigest()
    assert view["line_guards"] == ["empty", "own", "exact"]
    asyncio.run(sess.deliver_input(b"\x15", DIRECT))           # Ctrl-U clears the line
    view = sess.input_pending()
    assert {k: view[k] for k in ("pending_chars", "pending_sources")} == {
        "pending_chars": 0, "pending_sources": []}
    assert view["pending_digest"] == hashlib.sha256(b"").hexdigest()
    assert sess._input_ledger.since(0) == []
