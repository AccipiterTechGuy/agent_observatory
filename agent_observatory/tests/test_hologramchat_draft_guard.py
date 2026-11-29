"""HologramChat draft guard: a Station message is never joined to an unsent terminal draft.

Incident 2026-10-24 (pane 43d0302dd578): the operator had typed "it says error idk why" into the
terminal; Station dictation then sent "Hello?" into the same line, and ptyd recorded ONE event,
``it says error idk whyHello?``, ``mixed=true``. The desktop now sends ``require_empty_composer``;
the route refuses when the line holds someone else's text, the relay holds keystrokes while the
message is placed, and a guard-aware ptyd checks the line under its own lock.

Everything below the PTY write is real: the route, actions, ptyd_client, ptyd's InputLedger (and,
for the guard-aware cases, ptyd's own ``PtySession.deliver_input``).
"""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pty_terminal"))

PANE = "43d0302dd578"
WIDTH = 60
RULE = "─" * WIDTH


def claude_screen(composer_body: str = "") -> str:
    return "\n".join(["● Earlier answer text", "", RULE, f"> {composer_body}".ljust(WIDTH),
                      RULE, "  ? for shortcuts"])


class _Resp:
    def __init__(self, body, status=200):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    """An ISOLATED chat store: nothing here touches the live one."""
    from chat_history import store
    from observatory import config
    d = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    store._DEDUP_CACHE.clear()
    yield d
    store._DEDUP_CACHE.clear()


@pytest.fixture
def pane(monkeypatch, chatdir):
    """A fake ptyd around a REAL PtySession (ledger + line_guard), plus a scripted screen."""
    from ptyd.input_ledger import is_human
    from ptyd.session import PtySession

    from chat_history import store
    from observatory import actions, holo_terminal, line_mirror, ptyd_client

    sess = PtySession.__new__(PtySession)
    from ptyd.input_ledger import InputLedger
    sess._input_ledger = InputLedger()
    sess._input_lock = None
    writes = []

    async def write_async(data, deadline=None):
        writes.append(bytes(data))
        return {"written": len(data), "dropped": 0, "complete": True}
    sess.write_async = write_async
    state = {"guard_aware": False, "screen": claude_screen(""), "after_text": None}

    def deliver(data, source, atomic, guard):
        async def run():
            sess._input_lock = asyncio.Lock()     # one per event loop (asyncio.run)
            return await sess.deliver_input(data, source, atomic=atomic, line_guard=guard)
        return asyncio.run(run())

    class _Client:
        @staticmethod
        def post(url, json=None, timeout=None):
            body = json or {}
            data = base64.b64decode(body.get("data_b64", ""))
            src = str(body.get("source") or "")
            guard = str(body.get("line_guard") or "") if state["guard_aware"] else ""
            res = deliver(data, src if is_human(src) else None, bool(body.get("atomic")), guard)
            if body.get("atomic") and state["after_text"]:
                cb, state["after_text"] = state["after_text"], None
                cb()                                     # keystrokes land mid-send
            out = {"ok": res["complete"], "written": res["written"], "dropped": res["dropped"],
                   "input_seq": res.get("input_seq", 0),
                   "input_events": res.get("input_events", []),
                   "session_started_at": 1718524530.0}
            for k in ("line_guard", "refused", "pending_chars", "pending_sources"):
                if k in res:
                    out[k] = res[k]
            return _Resp(out)

        @staticmethod
        def get(url, params=None):
            after = int((params or {}).get("after") or 0)
            out = {"ok": True, "seq": sess.input_seq(), "first_seq": sess.input_first_seq(),
                   "gap": 0, "session_started_at": 1718524530.0,
                   "events": sess.input_since(after)}
            if state["guard_aware"]:
                out.update(sess.input_pending())
            return _Resp(out)

    monkeypatch.setattr(ptyd_client, "_c", lambda: _Client())
    monkeypatch.setattr(store, "resolve_pane", lambda pid: {"pane_id": pid, "pid": 7,
                                                            "created_at": 100.0})
    rows = [{"pane_id": PANE, "addr": PANE, "command": "claude", "alive": True}]
    monkeypatch.setattr(holo_terminal, "list_panes", lambda: rows)
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: rows)
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: state["screen"])
    # The send funnel's pop-up guard (2026-11-12) reads the screen before every AUTOMATED write
    # through the checked capture (unreadable = refused); this pane's screen is readable.
    monkeypatch.setattr(holo_terminal, "capture_checked", lambda *a, **k: state["screen"])
    monkeypatch.setattr(actions, "_verify_submit",
                        lambda pid, text, source, ledger, cmd="": {"submitted": True})
    monkeypatch.setattr(actions, "_PRE_ENTER_SETTLE_S", 0.01)
    line_mirror.reset(PANE)

    def type_in_terminal(text: bytes):
        """The operator's keyboard, through the /ws relay: ptyd + the relay mirror."""
        deliver(text, "direct_terminal", False, "")
        line_mirror.feed(PANE, text, line_mirror.DIRECT)

    state["deliver"] = deliver
    yield sess, state, writes, type_in_terminal
    line_mirror.reset(PANE)


def send(text="Hello?", require=True, ack=None):
    from api.pane_actions import api_pane_send
    payload = {"pane_id": PANE, "guard_approval": True, "text": text, "enter": True}
    if require:
        payload["require_empty_composer"] = True
    if ack is not None:
        payload["composer_ack"] = ack
    resp = asyncio.run(api_pane_send(PANE, payload))
    return resp.status_code, json.loads(resp.body)


def test_unguarded_send_reproduces_the_mixed_incident(pane):
    sess, state, _writes, type_in = pane
    type_in(b"it says error idk why")
    state["screen"] = claude_screen("it says error idk why")
    status, body = send(require=False)
    ev = body["input_events"][0]
    assert ev["text"] == "it says error idk whyHello?" and ev["mixed"] is True


def test_text_draft_refuses_the_station_send_and_leaves_the_draft(pane):
    sess, state, writes, type_in = pane
    type_in(b"it says error idk why")
    state["screen"] = claude_screen("it says error idk why")
    n = len(writes)
    status, body = send()
    assert status == 409 and body["draft_conflict"] is True and body["sent"] is False
    assert "idk why" in body["draft_preview"] and "nothing was sent" in body["error"]
    assert len(writes) == n, "not one byte was written"
    assert sess._input_ledger.pending() == "it says error idk why"
    assert sess._input_ledger.since(0) == []
    # recovery: the operator submits the draft in the terminal, then Station sends cleanly
    type_in(b"\r")
    state["screen"] = claude_screen("")
    status, body = send()
    assert status == 200
    evs = sess._input_ledger.since(0)
    assert [e["text"] for e in evs] == ["it says error idk why", "Hello?"]
    assert not any(e.get("mixed") for e in evs)


def test_image_plus_text_draft_and_image_only_draft_are_refused(pane):
    sess, state, writes, type_in = pane
    type_in(b"look at this")                      # the text half of an image+text draft
    state["screen"] = claude_screen("[Image #1] look at this")
    status, body = send()
    assert status == 409 and body["draft_conflict"]
    from observatory import line_mirror
    line_mirror.reset(PANE)
    type_in(b"\x15")                              # text gone; only the image is attached
    state["screen"] = claude_screen("[Image #1]")
    status, body = send()
    assert status == 409 and body["draft_where"] == "screen_attachment"


def test_ghost_suggestion_needs_confirmation_on_an_old_ptyd_and_passes_on_a_guarded_one(pane):
    """claude paints a dim suggested prompt the capture cannot tell from typing. On a ptyd
    WITHOUT the guard that text is ambiguous (it could be a draft from another door): the
    send is refused until the operator confirms exactly that text. A guard-aware ptyd sees
    every door, so text with nothing pending is a suggestion."""
    sess, state, _w, _type_in = pane
    assert send()[0] == 200                       # empty composer
    state["screen"] = claude_screen("say exactly: charlie three")
    status, body = send()
    assert status == 409 and body["draft_kind"] == "unconfirmed"
    assert body["composer_seen"] == "say exactly: charlie three"
    assert "Send anyway" in body["error"]
    status, body = send(ack="say exactly: charlie three")
    assert status == 200
    state["guard_aware"] = True
    status, body = send()
    assert status == 200
    assert [e["text"] for e in sess._input_ledger.since(0)] == ["Hello?"] * 3


def test_known_empty_mirror_does_not_hide_a_draft_from_another_door(pane):
    """AU rework #2 P1 probe as written: the mirror was once known empty, then a draft
    reached ptyd through a door this server does not mirror (old ptyd, no pending fields)."""
    from observatory import line_mirror
    sess, state, writes, _type_in = pane
    line_mirror.mark_empty(PANE)
    state["deliver"](b"it says error idk why", "direct_terminal", False, "")
    state["screen"] = claude_screen("it says error idk why")
    n = len(writes)
    status, body = send()
    assert status == 409 and body["draft_kind"] == "unconfirmed"
    assert len(writes) == n and sess._input_ledger.since(0) == []
    assert sess._input_ledger.pending() == "it says error idk why"


def test_a_stale_confirmation_is_refused_when_the_box_changed(pane):
    sess, state, writes, _type_in = pane
    state["screen"] = claude_screen("say exactly: charlie three")
    state["deliver"](b"real draft", "direct_terminal", False, "")
    state["screen"] = claude_screen("say exactly: charlie threereal draft")
    status, body = send(ack="say exactly: charlie three")
    assert status == 409 and body["draft_kind"] == "unconfirmed"
    assert sess._input_ledger.since(0) == []


def test_unseen_draft_on_an_old_ptyd_is_refused_not_mixed(pane):
    """AU rework #1 P1: old ptyd (no pending fields), and the draft reached ptyd through a door
    this server did not mirror (or before it restarted). Visible composer text with no line
    model used to pass as a 'ghost' and reproduced it says error idk whyHello?."""
    sess, state, writes, _type_in = pane
    state["deliver"](b"it says error idk why", "direct_terminal", False, "")
    state["screen"] = claude_screen("it says error idk why")
    n = len(writes)
    status, body = send()
    assert status == 409 and body["draft_kind"] == "unconfirmed"
    assert "it says error idk why" in body["error"]
    assert len(writes) == n and sess._input_ledger.since(0) == []
    assert sess._input_ledger.pending() == "it says error idk why", "the draft is untouched"


def test_unreadable_composer_with_no_line_model_is_refused(pane, monkeypatch):
    sess, state, writes, _type_in = pane
    state["screen"] = "no composer border here, a plain shell-like screen"
    status, body = send()
    assert status == 409 and body["draft_kind"] == "unconfirmed"
    assert body["composer_seen"] is None and "cannot be read" in body["error"]
    assert send(ack="")[0] == 200, "the operator checked the terminal and confirmed"


def test_stale_line_is_refused_and_never_cleared_by_the_server(pane):
    """AU rework #1 P1: the server used to send Ctrl-U from an unlocked empty-screen snapshot,
    which could erase text typed after that snapshot. Now it refuses and the operator clears
    the line in the terminal."""
    sess, state, writes, type_in = pane
    type_in(b"abandoned draft")
    state["screen"] = claude_screen("")           # the CLI cleared its own box (Esc Esc)
    type_in(b" NEW OPERATOR DRAFT")               # ...and the operator starts typing again
    n = len(writes)
    status, body = send()
    assert status == 409 and body["draft_kind"] == "stale"
    assert "Ctrl-U" in body["error"] and "never clears" in body["error"]
    assert len(writes) == n and b"\x15" not in b"".join(writes)
    assert sess._input_ledger.pending().endswith("NEW OPERATOR DRAFT"), "nothing erased"
    type_in(b"\x15")                              # the operator's deliberate resolution
    status, body = send()
    assert status == 200
    evs = sess._input_ledger.since(0)
    assert [e["text"] for e in evs] == ["Hello?"] and not evs[0].get("mixed")


def test_relay_keystroke_during_the_precheck_waits_until_after_the_enter(pane, monkeypatch):
    """The precheck-to-hold interval: the hold is taken BEFORE the precheck, so a key typed
    through the relay while the line is being checked is delivered after the submit."""
    from api import pane_actions
    from observatory import input_hold, line_mirror
    sess, state, writes, _type_in = pane
    done = {}

    def relay_key():                              # what /ws does for one keystroke
        input_hold.begin_key(PANE)
        try:
            line_mirror.feed(PANE, b"x", line_mirror.DIRECT)
            state["deliver"](b"x", "direct_terminal", False, "")
            done["at"] = len(writes)
        finally:
            input_hold.end_key(PANE)

    real = pane_actions._composer_draft

    def precheck(pid, ack=None):
        th = threading.Thread(target=relay_key)
        th.start()
        time.sleep(0.15)
        done["blocked"] = "at" not in done
        state["thread"] = th
        return real(pid, ack)
    monkeypatch.setattr(pane_actions, "_composer_draft", precheck)
    status, body = send()
    state["thread"].join(3)
    assert done["blocked"], "the keystroke waited while the line was checked"
    assert status == 200
    evs = sess._input_ledger.since(0)
    assert [e["text"] for e in evs] == ["Hello?"] and not evs[0].get("mixed")
    assert writes[done["at"] - 1] == b"x" and writes.index(b"\r") < done["at"] - 1
    assert sess._input_ledger.pending() == "x", "the keystroke arrived, after the submit"


def test_guard_aware_ptyd_refuses_from_its_own_line_even_without_the_mirror(pane):
    sess, state, writes, _type_in = pane
    state["guard_aware"] = True
    # a draft the mirror never saw (another door), visible on screen
    state["deliver"](b"typed elsewhere", "direct_terminal", False, "")
    state["screen"] = claude_screen("typed elsewhere")
    status, body = send()
    assert status == 409 and body["draft_where"] == "ptyd_line"


def test_keystrokes_during_the_send_cannot_be_submitted_with_it(pane):
    """The precheck race: the line was empty, then the operator typed before the Enter."""
    sess, state, writes, type_in = pane
    state["guard_aware"] = True
    state["after_text"] = lambda: type_in(b" and more")
    status, body = send()
    assert status == 409 and body["draft_conflict"] and body["sent"] is True
    assert "nothing was submitted" in body["error"]
    assert sess._input_ledger.since(0) == [], "no line was submitted at all"


def test_relay_hold_queues_keystrokes_and_releases_them_in_order():
    from observatory import input_hold
    input_hold.begin_key("p1")                    # a key already in flight ...
    t0 = time.monotonic()
    holder = []
    th0 = threading.Thread(target=lambda: holder.append(input_hold.hold("p1")))
    th0.start()
    time.sleep(0.1)
    assert th0.is_alive(), "... is finished before the hold (and the precheck) begins"
    input_hold.end_key("p1")
    th0.join(2)
    input_hold.release("p1", holder[0])
    ev = input_hold.hold("p1")
    assert input_hold.is_held("p1")
    got = []
    th = threading.Thread(target=lambda: got.append(input_hold.wait_released("p1", 2.0)))
    th.start()
    time.sleep(0.1)
    assert th.is_alive(), "a keystroke waits while the message is being placed"
    input_hold.release("p1", ev)
    th.join(1)
    assert got == [True] and not input_hold.is_held("p1")
    ev2 = input_hold.hold("p2")
    t0 = time.monotonic()
    assert input_hold.wait_released("p2", 0.2) is False
    assert time.monotonic() - t0 < 0.5, "bounded: a stuck send never freezes a terminal"
    input_hold.release("p2", ev2)


def test_line_mirror_tracks_the_unsent_line_from_ptyds_own_ledger_code():
    from observatory import line_mirror
    line_mirror.reset("m1")
    assert line_mirror.pending("m1") is None, "never seen = unknown, not empty"
    line_mirror.feed("m1", b"draft", line_mirror.DIRECT)
    assert line_mirror.pending("m1")["pending_chars"] == 5
    line_mirror.feed("m1", b"\r", line_mirror.DIRECT)
    assert line_mirror.pending("m1")["pending_chars"] == 0
    line_mirror.feed("m1", b"/model x", None)     # a machine leaves a half command
    assert line_mirror.pending("m1")["pending_sources"] == [""]
    line_mirror.reset("m1")


def test_input_log_route_returns_ledger_events_and_pending(pane):
    from api.pane_live import api_pane_input_log
    sess, state, _w, type_in = pane
    type_in(b"first\r")
    state["guard_aware"] = True
    type_in(b"half")
    resp = asyncio.run(api_pane_input_log(PANE, after=0))
    body = json.loads(resp.body)
    assert body["ok"] and [e["text"] for e in body["events"]] == ["first"]
    assert body["events"][0]["source"] == "direct_terminal"
    assert body["pending_chars"] == 4


# ---- hold OWNERSHIP (AU rework #2)
def test_slow_precheck_that_outlives_the_hold_sends_nothing(pane, monkeypatch):
    """AU rework #2 P1 probe as written: the screen read takes longer than MAX_HOLD_S, a relay
    key that was waiting lands meanwhile — the guarded send must not proceed."""
    from observatory import holo_terminal, input_hold, line_mirror
    sess, state, writes, _type_in = pane
    monkeypatch.setattr(input_hold, "MAX_HOLD_S", 0.4)
    line_mirror.mark_empty(PANE)

    def relay_key():
        input_hold.begin_key(PANE)
        try:
            line_mirror.feed(PANE, b"it says error idk why", line_mirror.DIRECT)
            state["deliver"](b"it says error idk why", "direct_terminal", False, "")
        finally:
            input_hold.end_key(PANE)

    calls = {"n": 0}

    def slow_capture(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            th = threading.Thread(target=relay_key)
            th.start()
            th.join(3)                            # the key waits out the (short) hold
            return claude_screen("")              # the snapshot taken before it landed
        return state["screen"]
    monkeypatch.setattr(holo_terminal, "capture", slow_capture)
    status, body = send()
    assert status == 409 and body["draft_kind"] == "hold_lost", body
    assert "nothing was sent" in body["error"]
    assert b"Hello?" not in b"".join(writes)
    assert sess._input_ledger.since(0) == [] and sess._input_ledger.pending() == \
        "it says error idk why"


def test_hold_lost_before_the_enter_withholds_the_submit(pane, monkeypatch):
    from observatory import actions, input_hold
    sess, state, writes, _type_in = pane
    monkeypatch.setattr(actions, "_PRE_ENTER_SETTLE_S", 0.6)
    monkeypatch.setattr(input_hold, "MAX_HOLD_S", 0.3)
    status, body = send()
    assert status == 409 and body["draft_kind"] == "hold_lost" and body["sent"] is True
    assert "NOT submitted" in body["error"]
    assert b"\r" not in writes and sess._input_ledger.since(0) == []


def test_in_flight_key_that_does_not_finish_invalidates_the_hold(monkeypatch):
    from observatory import input_hold
    monkeypatch.setattr(input_hold, "INFLIGHT_WAIT_S", 0.1)
    input_hold.begin_key("pf")                    # a keystroke stuck mid-forward
    try:
        h = input_hold.hold("pf")
        assert not h.valid and "still being written" in h.reason
        assert not input_hold.owns("pf", h) and not input_hold.is_held("pf")
    finally:
        input_hold.end_key("pf")


def test_a_second_send_cannot_take_over_a_held_pane(monkeypatch):
    from observatory import input_hold
    monkeypatch.setattr(input_hold, "MAX_HOLD_S", 0.3)
    first = input_hold.hold("pc")
    assert first.valid and input_hold.owns("pc", first)
    second_box = []
    th = threading.Thread(target=lambda: second_box.append(input_hold.hold("pc")))
    th.start()
    th.join(2)
    second = second_box[0]
    # the first hold expired while the second waited: the second now owns the pane and the
    # first has lost it (so the first send must not write)
    assert not input_hold.owns("pc", first)
    assert second.valid and input_hold.owns("pc", second)
    input_hold.release("pc", second)
    input_hold.release("pc", first)


# ---- every writer THROUGH this server waits for a guarded message (AU rework #3)
def test_a_machine_write_during_the_station_send_waits_until_after_its_enter(pane):
    """Crew briefings, conveyor and loop-engine commands, another send: every write this
    server makes goes through actions._send_bytes. While a Station message is between its text
    and its Enter on an OLD ptyd (no line_guard), such a write waits, so it cannot join it."""
    from observatory import actions
    sess, state, writes, _type_in = pane
    assert state["guard_aware"] is False
    done = {}

    def machine_write():
        done["result"] = actions.send_to_pane_by_id(PANE, text="/model x")   # no source
        done["at"] = len(writes)

    def after_text():
        th = threading.Thread(target=machine_write)
        th.start()
        state["machine"] = th
        time.sleep(0.15)
        done["blocked"] = "at" not in done
    state["after_text"] = after_text
    status, body = send()
    state["machine"].join(4)
    assert done["blocked"], "the machine write waited while the message was in the line"
    assert status == 200 and body["line_ownership"] == "observatory_doors"
    evs = sess._input_ledger.since(0)
    assert [e["text"] for e in evs] == ["Hello?"] and not evs[0].get("mixed")
    assert writes.index(b"\r") < writes.index(b"/model x")


def test_line_ownership_is_reported_for_a_guarded_daemon(pane):
    sess, state, _w, _type_in = pane
    state["guard_aware"] = True
    status, body = send()
    assert status == 200 and body["line_ownership"] == "ptyd_line_guard"


def test_a_writer_outside_this_server_on_an_old_ptyd_is_the_stated_capability_gate(pane):
    """KNOWN, STATED LIMIT (not a pass): a process writing to ptyd DIRECTLY — not through this
    server — between the message and its Enter cannot be stopped on a ptyd without line_guard;
    the line is submitted mixed, then quarantined (never quoted as the operator's turn), and
    the response says the line was only owned through this server's doors. Measured
    2026-10-24: this server is the only process connected to the suite's ptyd."""
    sess, state, _w, _type_in = pane
    state["after_text"] = lambda: state["deliver"](b" and more", "direct_terminal", False, "")
    status, body = send()
    assert body["line_ownership"] == "observatory_doors"
    assert sess._input_ledger.since(0)[0].get("mixed") is True
    state["guard_aware"] = True                    # with the guard-aware daemon it is refused
    state["after_text"] = lambda: state["deliver"](b" and more", "direct_terminal", False, "")
    status, body = send()
    assert status == 409 and body["draft_conflict"]


def test_strict_mode_refuses_on_an_old_ptyd_and_passes_on_a_guarded_one(pane, monkeypatch):
    from observatory import config
    sess, state, writes, _type_in = pane
    monkeypatch.setattr(config, "TALK_REQUIRE_PTYD_LINE_GUARD", True)
    status, body = send()
    assert status == 409 and body["draft_kind"] == "unguarded" and writes == []
    state["guard_aware"] = True
    assert send()[0] == 200


# ---- a write ADMITTED before the hold is drained by it (AU rework #4)
def _pause_machine_input(monkeypatch, release: threading.Event, entered: threading.Event):
    """Pause ONE Observatory write (b'MACHINE') right before ptyd delivery; every other call
    goes straight through to the original client."""
    from observatory import ptyd_client
    real = ptyd_client.input

    def paused(sid, data, *a, **k):
        if data == b"MACHINE":
            entered.set()
            assert release.wait(5)
        return real(sid, data, *a, **k)
    monkeypatch.setattr(ptyd_client, "input", paused)


def test_a_write_admitted_before_the_hold_is_drained_not_joined(pane, monkeypatch):
    """AU rework #4 probe: a machine write passed admission while no hold existed and paused
    before delivery; the Station send then started. The hold must wait for it, so it can never
    land between the Station text and its Enter."""
    from observatory import actions
    sess, state, writes, _type_in = pane
    release, entered = threading.Event(), threading.Event()
    _pause_machine_input(monkeypatch, release, entered)
    th = threading.Thread(target=lambda: actions._send_bytes(PANE, b"MACHINE"))
    th.start()
    assert entered.wait(3)
    threading.Timer(0.3, release.set).start()     # delivered while the hold drains it
    status, body = send()
    th.join(3)
    assert b"Hello?" not in b"".join(writes) or writes.index(b"MACHINE") < writes.index(b"Hello?")
    assert not any(e.get("mixed") for e in sess._input_ledger.since(0))
    # MACHINE (no Enter) is a draft the precheck now sees: the Station send is refused
    assert status == 409 and body["draft_kind"] in ("draft", "stale"), body
    assert sess._input_ledger.since(0) == [] and sess._input_ledger.pending() == "MACHINE"


def test_an_admitted_write_that_does_not_drain_in_time_refuses_the_send(pane, monkeypatch):
    from observatory import actions, input_hold
    sess, state, writes, _type_in = pane
    monkeypatch.setattr(input_hold, "INFLIGHT_WAIT_S", 0.2)
    release, entered = threading.Event(), threading.Event()
    _pause_machine_input(monkeypatch, release, entered)
    th = threading.Thread(target=lambda: actions._send_bytes(PANE, b"MACHINE"))
    th.start()
    assert entered.wait(3)
    status, body = send()
    release.set()
    th.join(3)
    assert status == 409 and body["draft_kind"] == "hold_lost"
    assert "still being written" in body["error"]
    assert writes == [b"MACHINE"], "no Station byte was written"
    assert not input_hold.is_held(PANE)


def test_a_failed_observatory_write_does_not_leave_the_pane_blocked(pane, monkeypatch):
    from observatory import actions, input_hold, ptyd_client
    sess, state, writes, _type_in = pane
    real = ptyd_client.input

    def boom(sid, data, *a, **k):
        if data == b"MACHINE":
            raise RuntimeError("ptyd went away")
        return real(sid, data, *a, **k)
    monkeypatch.setattr(ptyd_client, "input", boom)
    with pytest.raises(RuntimeError):
        actions._send_bytes(PANE, b"MACHINE")
    assert input_hold._inflight.get(PANE, 0) == 0, "in-flight count released on failure"
    status, body = send()
    assert status == 200 and [e["text"] for e in sess._input_ledger.since(0)] == ["Hello?"]
