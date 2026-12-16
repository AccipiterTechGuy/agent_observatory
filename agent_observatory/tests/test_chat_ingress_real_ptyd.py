"""ONE proof through the WHOLE chain, with nothing standing in for the parts under test.

Every other test of this area replaces something in the middle. ``test_chat_ingress_provenance``
runs ptyd's real ``InputLedger`` but behind a hand-written HTTP client, so the FastAPI handler and
``PtySession.deliver_input`` — the lock, the write, the ``data[:written]`` slice that decides what
was actually delivered — are described rather than executed. The simulator replaces
``ptyd_client.input`` outright. Each of those is a fair unit test of its own layer, and together
they still leave the seam between the layers unproven: a chain can pass every one of them and
carry nothing end to end, which is exactly what happened to the composer path.

So this file wires the real ptyd FastAPI app under the real ``ptyd_client``, spawns a REAL child on
a REAL pty, and drives the REAL send route into the REAL durable store. The only thing configured
rather than faked is where the app lives: ``ptyd_client._c`` returns a ``TestClient`` over ptyd's
own ASGI app instead of an HTTP connection. Everything else — the pane identity gate
(``holo_terminal.list_panes``), ``store.resolve_pane``, the ledger, the transcript — is the
production object.

THESE TESTS ARE THE ONES THAT FAIL UNDER MACHINE LOAD, and it has now been diagnosed from scratch
twice, so it is written here rather than found a third time. Both incidents on this card were on
real-ptyd timing paths and both passed clean on a re-run with nothing changed:

  * 2026-08-07, ``test_a_paste_the_pty_cut_short_stays_in_paste_exactly_as_the_child_does`` failed
    inside a full gate that took 468s against a usual 253s, with load average 5.38 and
    ``WRITE DROPPED 184658/200018 bytes — deadline exceeded after 0.5s (child not reading)``.
    Alone: 2.95s, passes. The 0.5s write deadline is real time, so a loaded box starves the child.
  * 2026-08-06, the ptyd gate was SIGKILLed partway through under load and passed on re-run.

HOW TO TELL IT APART from a real defect, which is the only reason this note is worth its lines:
run the single test alone, check the load average, and check whether the failing file even
references the module you changed. Do not attribute it to a commit on the strength of a green
re-run alone — say what the evidence was.

SAFETY. ``config.PTYD_BASE`` is pinned to a dead address and the inherited ``PTYD_*``/``WEB_*``
variables are removed, so nothing here can reach the live daemon on :8032 even if the seam were
missed. Children are spawned into ``/tmp``, killed on the way out (``force=1``) and again by the
app's own shutdown, and no session is given a ``transcript_path``, so ptyd writes no file anywhere.
"""
from __future__ import annotations

import asyncio
import base64
import sys
import time
from pathlib import Path

import pytest

import chat_history.store as store
from chat_history import ingress
from observatory import config


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    store._DEDUP_CACHE.clear()
    yield d
    store._DEDUP_CACHE.clear()


@pytest.fixture
def real_ptyd(monkeypatch, posix_tty):
    """ptyd's own app, in-process, under the real client. Yields ``(client, spawn)``."""
    # Inside the fixture, not at module scope: pty_terminal contributes top-level `scripts`,
    # `static` and `tests` packages that collide with this suite's own, and a collection-time
    # insert would put them ahead of it for every test in the process.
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
        # LEAVE THE SINGLETON AS WE FOUND IT. `manager` is a module global, and its shutdown
        # clears neither `_loop` nor `_sessions`. A later user of `daemon.app` without the
        # lifespan would then fork a child against a CLOSED loop, fail to register it, and leave
        # it running in no table at all — untrackable by every kill path there is.
        daemon.manager.shutdown(kill_children=True)
        daemon.manager._sessions.clear()
        daemon.manager._loop = None
        ptyd_client.reset()
        sys.path.remove(str(Path(__file__).resolve().parents[2] / "pty_terminal"))


def _send(sid, payload):
    """The real route, exactly as the composer calls it."""
    # The submit check's deadline is cut from 5 s to 1 s, here only: a `cat` child never gives
    # it positive evidence, so every send waited the whole deadline out for a verdict these
    # tests never read (they read the status code and the store). 1 s keeps the confirming
    # second read (`_SUBMIT_FIRST_CHECK_S` + `_SUBMIT_CONFIRM_SETTLE_S`); the branch is the same.
    from unittest import mock

    from api.pane_actions import api_pane_send
    from observatory import actions

    with mock.patch.object(actions, "_SUBMIT_DEADLINE_S", 1.0):
        return asyncio.run(api_pane_send(sid, {"pane_id": sid, **payload}))


def _users(sid):
    rec = store.read_chat(store.lookup_chat_id(store.resolve_pane(sid)))
    return [(t["text"], t.get("source"), t.get("input_seq"))
            for t in (rec or {}).get("turns_detail", []) if t["role"] == "user"]


def _events(client, sid, after=0):
    return client.get(f"/sessions/{sid}/input_log", params={"after": after}).json()


def _wait_for_echo(client, sid, needle, timeout=5.0):
    """Poll the output ring for `needle`.

    The input POST returns when the bytes are in the PTY, not when the child has echoed them — the
    daemon's reader callback appends to the ring on its own schedule. Reading once loses that race
    roughly 1 run in 300, with a message that blames the PTY for what is really scheduling.
    """
    deadline = time.monotonic() + timeout
    while True:
        snap = client.get(f"/sessions/{sid}/snapshot", params={"encoding": "b64"}).json()
        seen = base64.b64decode(snap["bytes"])
        if needle in seen or time.monotonic() > deadline:
            return seen
        time.sleep(0.02)


def test_the_two_call_composer_through_the_whole_real_chain(chatdir, real_ptyd):
    """The path the operator actually clicks, with nothing described and everything executed."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="e2e-real-chain")

    assert _send(sid, {"text": "hello from the box"}).status_code == 200
    assert _events(client, sid)["events"] == []            # typed, not yet submitted: no turn
    assert store.lookup_chat_id(store.resolve_pane(sid)) is None or _users(sid) == []

    assert _send(sid, {"key": "enter"}).status_code == 200  # …this is the submit
    log = _events(client, sid)
    assert [(e["seq"], e["source"], e["text"]) for e in log["events"]] == [
        (1, ingress.SENDBOX, "hello from the box")]

    # the durable turn carries ptyd's OWN sequence and session instance, not the store's idea of it
    assert _users(sid) == [("hello from the box", ingress.SENDBOX, 1)]
    chat_id = store.lookup_chat_id(store.resolve_pane(sid))
    assert store.read_chat(chat_id)["session_started_at"] == str(log["session_started_at"])
    assert "- user [observatory_sendbox#1]" in Path(
        store._find_chat_file(chat_id)).read_text(encoding="utf-8")

    # …and the bytes really crossed the pty: the child read them and echoed them back
    assert b"hello from the box" in _wait_for_echo(client, sid, b"hello from the box")


def test_two_identical_sends_stay_two_turns_through_the_real_chain(chatdir, real_ptyd):
    """Card requirement 4 where it counts: identity is ptyd's sequence, never the sentence."""
    _client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="e2e-identity")
    for _ in range(2):
        _send(sid, {"text": "hi"})
        _send(sid, {"key": "enter"})
    assert _users(sid) == [("hi", ingress.SENDBOX, 1), ("hi", ingress.SENDBOX, 2)]


def test_an_escape_before_the_first_send_keeps_the_first_letter(chatdir, real_ptyd):
    """Esc to dismiss a start-up dialog, then the message, then Enter: three writes. ptyd held the
    lone ESC as a possibly-split sequence and rejoined it with the ``W`` of the next write, so
    ``ESC W`` was dropped as an escape and the turn was stored as ``e are…``. The child got
    ``We are…``, and the transcript has to say the same."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="e2e-escape-first")
    _send(sid, {"key": "Escape"})
    _send(sid, {"text": "We are recording a product demo."})
    _send(sid, {"key": "enter"})
    assert [e["text"] for e in _events(client, sid)["events"]] == [
        "We are recording a product demo."]
    assert _users(sid) == [("We are recording a product demo.", ingress.SENDBOX, 1)]


def test_a_long_message_goes_in_pieces_and_is_one_exact_turn(chatdir, real_ptyd):
    """24 KB once outlived ptyd's 10 s write budget on a slow reader. The composer now writes it
    in pieces; ptyd's real ledger must still close ONE turn holding every character."""
    from observatory import actions
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="e2e-long-message")
    text = "\n".join(f"{i:04d} memory ladder — procedures, notes and tables in order."
                      for i in range(400)) + "\nWhat is the ladder for?"
    assert len(text.encode()) > 4 * actions._MESSAGE_CHUNK_BYTES
    assert _send(sid, {"text": text, "enter": True}).status_code in (200, 409)
    assert [e["text"] for e in _events(client, sid)["events"]] == [text]
    assert _users(sid) == [(text, ingress.SENDBOX, 1)]


def test_whitespace_a_machine_left_does_not_cost_the_operator_the_turn(chatdir, real_ptyd):
    """A machine wrote into the shared line and left only spaces behind. The operator's message is
    theirs alone, so it must reach the transcript — a false ``mixed`` is dropped by the send route
    with nothing but a log line, and the turn simply never existed."""
    from observatory import actions
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="e2e-whitespace")
    actions.send_to_pane_by_id(sid, text="  ")             # machine: no declared source, no submit
    _send(sid, {"text": "the words are mine"})
    _send(sid, {"key": "enter"})
    assert "mixed" not in _events(client, sid)["events"][0]
    assert _users(sid) == [("the words are mine", ingress.SENDBOX, 1)]


def test_a_line_a_machine_really_helped_write_stays_out_of_the_transcript(chatdir, real_ptyd):
    """The control that keeps the rule honest. Here the machine's characters ARE in what was
    submitted, so the line is real input but nobody's sentence — ptyd numbers it, and the store
    refuses to put it in the operator's mouth."""
    from observatory import actions
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="e2e-mixed")
    actions.send_to_pane_by_id(sid, text="/model gpt-5")   # machine bytes, no Enter
    _send(sid, {"text": "what is the weather", "enter": True})
    event = _events(client, sid)["events"][0]
    assert event["text"] == "/model gpt-5what is the weather" and event["mixed"] is True
    assert store.lookup_chat_id(store.resolve_pane(sid)) is None or _users(sid) == []


@pytest.mark.parametrize("erase", [b"\x7f", b"\x17"], ids=["backspace", "ctrl-w"])
def test_bytes_the_operator_erased_do_not_taint_the_turn_on_a_real_pty(real_ptyd, erase):
    """The direct door, over the real handler and a real line editor. The machine's character is
    erased before the operator's sentence is sent, so what arrives is theirs — remembering every
    writer that ever touched the line quarantined a genuine turn."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="e2e-erased")

    def post(data, source=None):
        return client.post(f"/sessions/{sid}/input", json={
            "data_b64": base64.b64encode(data).decode(), "source": source, "atomic": False})

    post(b"x")                                             # machine: no declared source
    post(erase, ingress.DIRECT)                            # the operator wipes it
    body = post(b"hello\r", ingress.DIRECT).json()
    assert [(e["source"], e["text"]) for e in body["input_events"]] == [(ingress.DIRECT, "hello")]
    assert "mixed" not in body["input_events"][0]


def test_a_genuinely_partial_real_write_commits_only_the_prefix_that_landed(real_ptyd):
    """A child that never reads its stdin: the kernel takes a prefix and the rest is dropped for
    real. Only ``deliver_input`` can be wrong about this, and only a real pty can prove it right —
    the ledger sees ``data[:written]``, so the submitted line that LANDED is recorded and the
    unplaceable tail is not."""
    client, spawn = real_ptyd
    sid = spawn(["/bin/sleep", "60"], label="e2e-stalled")
    data = b"landed\r" + b"X" * 200_000
    body = client.post(f"/sessions/{sid}/input", json={          # no timeout= : TestClient ignores
        "data_b64": base64.b64encode(data).decode(),             # it, and the 2s write deadline
        "source": ingress.SENDBOX, "atomic": False}).json()      # already bounds this
    assert body["ok"] is False
    assert 0 < body["written"] < len(data)                 # a REAL short write, not a simulated one
    assert [(e["seq"], e["text"]) for e in body["input_events"]] == [(1, "landed")]


# A child that really implements bracketed paste, which is the whole point of it existing.
#
# ``cat`` has NO paste state: it submits on every newline regardless, so it agrees with any ledger
# and can prove nothing about paste at all. That is not a hypothetical — the truncated-paste test
# below used ``cat``, and it was the ONE test in this file that still passed against the commit it
# was written to indict. A test that cannot fail is not evidence.
#
# So: raw mode (every byte, as a real TUI reads it), a paste-mode flag, and a SUBMIT: line printed
# only when the child genuinely accepts a line. What it prints is the child's own answer to "did
# you submit?", and the ledger has to match it.
#
# It also HOLDS a marker cut by the read boundary, because that is the behaviour under test and a
# child that dropped the fragment would agree with the broken ledger. Written from the terminal
# side rather than copied from `input_ledger`, so agreement between them means something.
_PASTE_CHILD = r'''
import os, sys, tty
tty.setraw(0)
out = sys.stdout.buffer
out.write(b"READY\n")          # raw mode is on and stdin is being read: safe to type at me now
out.flush()
START, END = b"\x1b[200~", b"\x1b[201~"
buf, in_paste, data = b"", False, b""
while True:
    chunk = os.read(0, 4096)
    if not chunk:
        break
    data += chunk
    i = 0
    while i < len(data):
        rest = data[i:]
        if len(rest) < len(START) and (START.startswith(rest) or END.startswith(rest)):
            break                              # a marker the read boundary cut: wait for the rest
        if rest.startswith(START):
            in_paste, i = True, i + len(START)
            continue
        if rest.startswith(END):
            in_paste, i = False, i + len(END)
            continue
        c = data[i:i + 1]
        i += 1
        if c == b"\x03":                       # Ctrl-C abandons the line AND the paste
            buf, in_paste = b"", False
        elif c in (b"\r", b"\n") and not in_paste:
            out.write(b"SUBMIT:" + buf + b"\n")
            out.flush()
            buf = b""
        else:
            buf += c
    data = data[i:]
'''


@pytest.fixture
def paste_child(tmp_path):
    p = tmp_path / "paste_child.py"
    p.write_text(_PASTE_CHILD, encoding="utf-8")
    return [sys.executable, str(p)]


def _await_ready(client, sid):
    """Block until the child has raw mode on and is reading.

    Without this the first write lands while the pty is still in CANONICAL mode, where the line
    discipline eats the control bytes the test is about — the paste markers never reach the child
    and it agrees with the ledger for entirely the wrong reason.
    """
    assert b"READY" in _wait_for_echo(client, sid, b"READY", timeout=10.0), "child never started"


def _child_submits(client, sid, timeout=5.0):
    """What the CHILD says it accepted, read back off its own pty.

    Split on a bare ``\\n``: raw mode turns OFF the ONLCR translation, so the child's own output
    carries no ``\\r``. (It also turns off ECHO, so nothing here can mistake the operator's
    keystrokes for the child's answer.)
    """
    seen = _wait_for_echo(client, sid, b"SUBMIT:", timeout=timeout)
    return [ln[len("SUBMIT:"):].decode("utf-8", "replace")
            for ln in seen.replace(b"\r\n", b"\n").split(b"\n") if ln.startswith(b"SUBMIT:")]


def test_a_paste_terminator_split_across_writes_tracks_the_real_child(real_ptyd, paste_child):
    """A PTY write is not framed, so ``\\x1b[201~`` gets cut in half routinely — and the ledger has
    to hold the fragment exactly as the child's parser does. Dropping the orphaned ESC left us in
    paste mode with ``1~`` glued into the message while the child had closed the paste and moved
    on. Here the child reports what IT accepted, and the ledger must agree."""
    client, spawn = real_ptyd
    sid = spawn(paste_child, label="e2e-split-terminator")
    _await_ready(client, sid)

    def post(data):
        return client.post(f"/sessions/{sid}/input", json={
            "data_b64": base64.b64encode(data).decode(),
            "source": ingress.DIRECT, "atomic": False}).json()

    post(b"\x1b[200~pasted body")
    post(b"\x1b[20")                                   # the terminator, cut HERE
    events = post(b"1~ and typed\r")["input_events"]

    assert [e["text"] for e in events] == ["pasted body and typed"]
    assert _child_submits(client, sid) == ["pasted body and typed"]


def test_a_lost_paste_terminator_never_invents_a_turn_the_child_did_not_submit(real_ptyd,
                                                                               paste_child):
    """The terminator is genuinely gone. The child stays in paste mode and submits NOTHING — so
    the ledger must record nothing either, and Ctrl-C is what frees them both.

    An earlier cut of ``assemble`` left paste mode on a truncated write, reasoning that a stranded
    ledger would eat every later Enter. It paid for that with the worse bug: an event committed for
    a message the child never accepted. A durable user turn that did not happen is not a lesser
    evil than a missing one — it is the failure this whole file exists to prevent."""
    client, spawn = real_ptyd
    sid = spawn(paste_child, label="e2e-lost-terminator")
    _await_ready(client, sid)

    def post(data):
        return client.post(f"/sessions/{sid}/input", json={
            "data_b64": base64.b64encode(data).decode(),
            "source": ingress.DIRECT, "atomic": False}).json()

    post(b"\x1b[200~pasted body")                      # opened, and never closed
    assert post(b"\r")["input_events"] == []
    assert post(b"who is on call\r")["input_events"] == []
    assert _child_submits(client, sid, timeout=1.0) == [], "the child accepted nothing either"

    post(b"\x03")                                      # the operator gives up on the paste
    assert [e["text"] for e in post(b"back to normal\r")["input_events"]] == ["back to normal"]
    assert _child_submits(client, sid) == ["back to normal"]


def test_a_truncated_write_that_cut_an_escape_still_completes_it_later(real_ptyd, paste_child):
    """The seam a truncated write and a bracketed-paste child share, which nothing covered before.

    A write is cut mid-``\\x1b[201~``. The bytes that DID land — fragment included — reached the
    child, so the child holds it and completes the marker the moment the rest arrives. An earlier
    cut of ``assemble`` threw the fragment away whenever ``truncated=True``, reasoning that its
    continuation had been refused and was never coming. It is coming: the caller retries the tail,
    or the operator finishes the paste. The child then closed the paste and submitted while the
    ledger, holding half a marker it had discarded, recorded NOTHING and kept ``pasted body1~`` in
    the line for the rest of the session.

    A partial write is just a shorter write. What landed is what the child has.

    The ledger's ``truncated`` flag is computed inside ``deliver_input`` from ``written <
    len(data)`` and cannot be asserted through this route, so the flag's own behaviour is pinned at
    the unit level (``test_input_ledger.py``) and by the real short write below. What THIS test
    adds is the half neither of those can reach: a child that really implements bracketed paste,
    agreeing with the ledger across the boundary."""
    client, spawn = real_ptyd
    sid = spawn(paste_child, label="e2e-truncated-escape")
    _await_ready(client, sid)

    def post(data):
        return client.post(f"/sessions/{sid}/input", json={
            "data_b64": base64.b64encode(data).decode(),
            "source": ingress.DIRECT, "atomic": False}).json()

    post(b"\x1b[200~pasted body")
    post(b"\x1b[20")                                   # the write ended HERE, mid-terminator
    events = post(b"1~ and typed\r")["input_events"]   # …and the rest arrives after all

    assert [e["text"] for e in events] == ["pasted body and typed"]
    assert _child_submits(client, sid) == ["pasted body and typed"]


def test_a_paste_the_pty_cut_short_stays_in_paste_exactly_as_the_child_does(real_ptyd,
                                                                            monkeypatch):
    """The same property under a REAL short write, which is the only way to prove
    ``deliver_input`` computes ``truncated=`` from a genuine partial write rather than being told.

    ``cat`` is the child here on purpose: this test is about what the LEDGER does with a write the
    kernel refused, and the paste-aware child above already settled what the child does."""
    from ptyd import session as ptyd_session
    client, spawn = real_ptyd
    _REAL_WRITE_DEADLINE = ptyd_session.DEFAULT_WRITE_DEADLINE
    monkeypatch.setattr(ptyd_session, "DEFAULT_WRITE_DEADLINE", 0.5)
    # `trap '' INT` BECAUSE `\x03` BELOW IS DATA TO THE LEDGER AND A SIGNAL TO THE TTY. The test
    # sends Ctrl-C to cancel the PASTE, which is a ledger-level property; on a real pty the same
    # byte also SIGINTs the foreground group and kills `cat`. Whether it wins that race against the
    # still-draining 200 KB backlog is a coin flip, and a dead child can never accept the recovery
    # line — measured on a failing run: `alive=False`, `{'ok': False, 'written': 0, 'dropped': 11}`.
    # An ignored disposition survives exec, so `cat` inherits it and the byte reaches the ledger as
    # data without killing anything. This removes a tty race the test was never about.
    sid = spawn(["/bin/sh", "-c", "trap '' INT; sleep 2; exec cat"], label="e2e-torn-paste")

    def post(data):
        return client.post(f"/sessions/{sid}/input", json={
            "data_b64": base64.b64encode(data).decode(),
            "source": ingress.DIRECT, "atomic": False}).json()

    # The newline is what makes the tty input queue back up while the child is asleep: with no
    # line terminator, canonical mode DISCARDS past its limit and every write "succeeds" instead.
    paste = b"\x1b[200~pasted body\n" + b"X" * 200_000        # its terminator never lands
    torn = post(paste)
    assert torn["ok"] is False and 0 < torn["written"] < len(paste)

    assert post(b"\r")["input_events"] == []
    assert post(b"who is on call\r")["input_events"] == []
    # THE 0.5 s DEADLINE BELONGS TO THE TORN PASTE, NOT THE RECOVERY. It is patched above so the
    # 200 KB write is refused part-way — the point of this test — and it then applied to every
    # later write too: the ^C that cancels the paste got 0.5 s to land while `cat` still slept on
    # a full queue. macOS refused it (its pty takes no input while a whole line waits unread), the
    # ledger rightly stayed in the paste, and "free again" was paste body — on the child too.
    monkeypatch.setattr(ptyd_session, "DEFAULT_WRITE_DEADLINE", _REAL_WRITE_DEADLINE)
    cancel = post(b"\x03")
    assert cancel["ok"], (
        f"the ^C that cancels the paste never landed: {cancel} — a precondition of the "
        "assertions below, not a ledger defect")
    final = post(b"free again\r")
    # STATE THE PRECONDITION. An input event cannot exist for a line the kernel refused, so
    # asserting the event alone reported a ledger defect whenever the write had not landed.
    assert final["ok"], (
        f"the recovery line was never submitted: {final} — a precondition of the assertion "
        "below, not a ledger defect")
    assert [e["text"] for e in final["input_events"]] == ["free again"]
