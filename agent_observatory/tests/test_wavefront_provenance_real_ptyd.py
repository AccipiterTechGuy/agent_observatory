"""Who wrote a wavefront goal, proven through the REAL chain (AU re-audit rework #4).

The real ptyd FastAPI app runs in-process under the real ``ptyd_client`` (the seam is
``ptyd_client._c``, as in test_chat_ingress_real_ptyd.py), the pane's child is a real process on
a real pty, writes go through ptyd's real ``/input`` route — directly, as a writer outside the
Observatory would, and through the Observatory's own funnel ``actions._send_bytes`` — and
``wavefront_session`` reads ptyd's real ``input_log``. Only wavefront's reading of its stdin is
written by hand (its transcript rows), since the child is ``cat`` named ``wavefront``.

Both audit repros: a machine "hi" and the operator's "hi", both committed before either is read.
Before ptyd numbered every submitted line, the machine's goal took the operator's seq and was
spoken, and the operator's own turn was held.

SAFETY: as test_chat_ingress_real_ptyd.py — PTYD_BASE pinned dead, children in /tmp killed on the
way out; the session's transcript_path is a tmp sessions root (ptyd writes nothing there).
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from observatory import actions, config, wavefront_session


@pytest.fixture
def real_ptyd(monkeypatch, tmp_path, posix_tty):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pty_terminal"))
    from fastapi.testclient import TestClient

    from ptyd import daemon
    from ptyd import session as ptyd_session

    from observatory import ptyd_client

    monkeypatch.setattr(daemon, "KILL_CHILDREN_ON_EXIT", True)
    monkeypatch.setattr(ptyd_session, "DEFAULT_WRITE_DEADLINE", 2.0)
    monkeypatch.setattr(config, "PTYD_BASE", "http://127.0.0.1:1")   # never the live daemon
    monkeypatch.setattr(config, "WAVEFRONT_SESSIONS_DIR", tmp_path / "wavefront_sessions")
    for var in ("PTYD_BASE", "PTYD_PORT", "PTYD_HOST", "PTYD_MAX_SESSIONS",
                "OBSERVATORY_PORT", "WEB_PORT", "WEB_URL"):
        monkeypatch.delenv(var, raising=False)
    for cache in (wavefront_session._ROOTS, wavefront_session._MISSES, wavefront_session._EVENTS,
                  wavefront_session._ARMED, wavefront_session._JOINED):
        cache.clear()
    exe = tmp_path / "bin" / "wavefront"                 # a child named like the real one
    exe.parent.mkdir()
    os.symlink("/bin/cat", exe)
    reader = tmp_path / "reader" / "wavefront"           # one that READS like the real one
    reader.parent.mkdir()
    reader.write_text(_READER, encoding="utf-8")
    reader.chmod(0o755)
    ptyd_client.reset()
    try:
        with TestClient(daemon.app) as client:
            monkeypatch.setattr(ptyd_client, "_c", lambda: client)
            spawned: list[str] = []

            def spawn(reads=False):
                """A pane bound to a fresh sessions root; ``reads`` = the stdin-reading child."""
                root = wavefront_session.spawn_root()
                info = ptyd_client.spawn([str(reader if reads else exe)], cwd="/tmp",
                                         transcript_path=root,
                                         env={"WAVEFRONT_SESSIONS_ROOT": root})
                spawned.append(info["id"])
                if reads:
                    # Wait until the reader is AT its stdin loop. A line sent earlier queues in
                    # the tty and is read the moment the interpreter gets there — on macOS, whose
                    # /usr/bin/python3 is a slow-starting shim, 0.8 s after a commit stamp the
                    # timing tests need it to precede.
                    ready = Path(root) / ".reader-ready"
                    deadline = time.time() + 30
                    while not ready.exists():
                        assert time.time() < deadline, "the stdin-reading child never started"
                        time.sleep(0.02)
                return info["id"], Path(root)

            try:
                yield client, spawn
            finally:
                for sid in spawned:
                    client.delete(f"/sessions/{sid}", params={"force": 1})
    finally:
        daemon.manager.shutdown(kill_children=True)
        daemon.manager._sessions.clear()
        daemon.manager._loop = None
        ptyd_client.reset()
        sys.path.remove(str(Path(__file__).resolve().parents[2] / "pty_terminal"))
        for cache in (wavefront_session._ROOTS, wavefront_session._MISSES,
                      wavefront_session._EVENTS, wavefront_session._ARMED,
                      wavefront_session._JOINED):
            cache.clear()


#: A child that reads its stdin as wavefront's REPL does (``for line in sys.stdin``, strip, skip
#: blanks and its ``/help`` builtin) and writes each goal to its transcript the moment it reads it, as its store does
#: (exact ``at``), then a closing ``finish``. The reply names which goal it was.
_READER = """#!/usr/bin/python3
import json, os, sys, time
from pathlib import Path
path = Path(os.environ["WAVEFRONT_SESSIONS_ROOT"]) / "abcdef012345" / "transcript.jsonl"
path.parent.mkdir(parents=True, exist_ok=True)
(path.parent.parent / ".reader-ready").touch()          # next stop: blocked reading stdin
seq = 0
def ev(kind, **fields):
    global seq
    seq += 1
    now = time.time()
    with path.open("a") as fh:
        fh.write(json.dumps({"seq": seq, "ts": time.strftime("%Y-%m-%dT%H:%M:%S",
                             time.localtime(now)), "at": round(now, 3), "type": kind,
                             **fields}) + "\\n")
n = 0
for line in sys.stdin:
    goal = line.strip()
    if not goal or goal == "/help":                     # wavefront shows help, no goal
        continue
    n += 1
    ev("user", message={"role": "user", "content": goal})
    ev("finish", reason="no_action", text=f"ANSWER {n}")
"""


class _Reads:
    """wavefront's side: the goals it read, as its transcript store writes them."""

    def __init__(self, root: Path, exact: bool):
        self.file = root / "abcdef012345" / "transcript.jsonl"
        self.file.parent.mkdir(parents=True)
        self.seq, self.exact = 0, exact

    def _row(self, type_, at, **fields):
        self.seq += 1
        row = {"seq": self.seq, "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(at)),
               "type": type_, **fields}
        if self.exact:
            row["at"] = round(at, 3)
        with open(self.file, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    def goal(self, text, answer, at):
        self._row("user", at, message={"role": "user", "content": text})
        self._row("assistant", at, message={"role": "assistant", "content": answer})
        self._row("finish", at, reason="no_action", text=answer)


def _post(client, sid, data, source=None):
    import base64
    body = {"data_b64": base64.b64encode(data).decode()}
    if source:
        body["source"] = source
    r = client.post(f"/sessions/{sid}/input", json=body)
    assert r.status_code == 200 and r.json()["ok"], r.text


def _who(sid):
    r = wavefront_session.reply(sid)
    return (r["text"], r["attribution"], r["input_seq"])


@pytest.mark.parametrize("exact", [True, False], ids=["exact-at", "whole-second-ts"])
@pytest.mark.parametrize("door", ["outside-writer", "observatory-funnel"])
def test_a_machine_hi_queued_ahead_of_the_operators_hi_never_takes_their_turn(real_ptyd, door,
                                                                             exact):
    client, spawn = real_ptyd
    sid, root = spawn()
    reads = _Reads(root, exact)
    if door == "outside-writer":
        _post(client, sid, b"hi\r")                          # straight to ptyd, no Observatory
    else:
        assert actions._send_bytes(sid, b"hi\r")             # the Observatory's own write funnel
    _post(client, sid, b"hi\r", "direct_terminal")           # the operator's identical line
    # both are queued behind a busy turn; wavefront reads them later, in order
    later = time.time() + (0 if exact else 2.0)
    reads.goal("hi", "MACHINE FIRST ANSWER", later + 0.5)
    assert _who(sid) == ("MACHINE FIRST ANSWER", "machine", None)
    reads.goal("hi", "HUMAN ANSWER", later + 1.0)
    assert _who(sid) == ("HUMAN ANSWER", "operator", 1)
    for cache in (wavefront_session._JOINED, wavefront_session._EVENTS, wavefront_session._ROOTS):
        cache.clear()                                        # an Observatory restart
    assert _who(sid) == ("HUMAN ANSWER", "operator", 1)
    log = client.get(f"/sessions/{sid}/input_log").json()
    assert log["line"] == 2 and [e["line"] for e in log["events"]] == [2]
    assert [m["line"] for m in log["machine"]] == [1] and "text" not in log["machine"][0]


def test_the_operators_own_line_read_at_once_is_theirs(real_ptyd):
    client, spawn = real_ptyd
    sid, root = spawn()
    reads = _Reads(root, True)
    _post(client, sid, b"tell me a story\r", "observatory_sendbox")
    reads.goal("tell me a story", "Once upon a time.", time.time())
    assert _who(sid) == ("Once upon a time.", "operator", 1)


def test_a_commit_stamped_after_the_child_read_never_lends_the_line_to_a_later_machine_goal(
        real_ptyd, monkeypatch):
    """AU re-audit rework #5, on the real boundary: ptyd stamps a commit only after its pty write
    returns. With 350 ms between the bytes reaching the child and the commit, the child read the
    operator's "hi" and wrote its goal first; under a 0.1 s window that goal went unknown and the
    machine's identical "hi" right after took the operator's line and was spoken. Order alone
    pairs them, before and after a restart."""
    import asyncio

    from ptyd import session as ptyd_session

    original = ptyd_session.PtySession.write_async

    async def late_commit(self, data, *a, **kw):
        res = await original(self, data, *a, **kw)
        await asyncio.sleep(0.35)                       # the bytes are in; the stamp is not
        return res

    monkeypatch.setattr(ptyd_session.PtySession, "write_async", late_commit)
    client, spawn = real_ptyd
    sid, root = spawn(reads=True)
    _post(client, sid, b"hi\r", "direct_terminal")
    _post(client, sid, b"hi\r")                         # a machine's identical line
    deadline = time.time() + 10
    while time.time() < deadline:
        rows = [json.loads(x) for x in (root / "abcdef012345" / "transcript.jsonl").read_text(encoding="utf-8")
                .splitlines()] if (root / "abcdef012345" / "transcript.jsonl").exists() else []
        if sum(r["type"] == "finish" for r in rows) == 2:
            break
        time.sleep(0.05)
    users = [r for r in rows if r["type"] == "user"]
    log = client.get(f"/sessions/{sid}/input_log").json()
    human = log["events"][0]
    assert users[0]["at"] < human["at"] - 0.2, "the child really read before the commit stamp"
    joins = wavefront_session._joins(sid, wavefront_session._pane_events(sid))
    assert [joins[u["seq"]] for u in users] == [
        {"attribution": "operator", "input_seq": 1, "input_source": "direct_terminal"},
        {"attribution": "machine"}]
    assert _who(sid) == ("ANSWER 2", "machine", None)
    for cache in (wavefront_session._JOINED, wavefront_session._EVENTS, wavefront_session._ROOTS):
        cache.clear()
    assert wavefront_session._joins(sid, wavefront_session._pane_events(sid)) == joins


def _transcript_rows(root, finishes, timeout=15.0):
    path = root / "abcdef012345" / "transcript.jsonl"
    deadline = time.time() + timeout
    rows = []
    while time.time() < deadline:
        rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
        if sum(r["type"] == "finish" for r in rows) >= finishes:
            break
        time.sleep(0.05)
    return rows


def test_a_multi_line_message_never_costs_the_next_messages_their_identity(real_ptyd):
    """AU re-audit rework #6, on the real boundary: an atomic ``first\\nsecond`` + Enter (the
    two-call shape) is one ptyd event but two goals in the child; the pairing was lost for good
    and the following ordinary ``next`` was never attributed. Each line is a goal of its own."""
    client, spawn = real_ptyd
    sid, root = spawn(reads=True)
    import base64
    for body in ({"data_b64": base64.b64encode(b"first\nsecond").decode(),
                  "source": "direct_terminal", "atomic": True},
                 {"data_b64": base64.b64encode(b"\r").decode(), "source": "direct_terminal"}):
        assert client.post(f"/sessions/{sid}/input", json=body).json()["ok"]
    _transcript_rows(root, 2)
    _post(client, sid, b"next\r", "direct_terminal")
    _post(client, sid, b"next\r")                           # a machine's identical line
    rows = _transcript_rows(root, 4)
    users = [r for r in rows if r["type"] == "user"]
    assert [u["message"]["content"] for u in users] == ["first", "second", "next", "next"]
    joins = wavefront_session._joins(sid, wavefront_session._pane_events(sid))
    assert [(joins[u["seq"]]["attribution"], joins[u["seq"]].get("input_seq")) for u in users] \
        == [("operator", 1), ("operator", 1), ("operator", 2), ("machine", None)]
    for cache in (wavefront_session._JOINED, wavefront_session._EVENTS, wavefront_session._ROOTS):
        cache.clear()
    assert wavefront_session._joins(sid, wavefront_session._pane_events(sid)) == joins


def test_a_multi_line_send_through_the_heads_route_is_submitted_and_stays_aligned(real_ptyd):
    """The heads' own send route (POST /api/heads/sessions/<id>/send = the guarded composer send,
    text atomic + its Enter): submitted (its first line is the proof), each line the operator's,
    and the next single-line message from the terminal still the operator's."""
    import asyncio

    from api.heads import api_heads_send

    client, spawn = real_ptyd
    sid, root = spawn(reads=True)
    time.sleep(0.5)                                       # the child is at its read
    res = asyncio.run(api_heads_send(sid, {"pane_id": sid, "guard_approval": True,
                                           "text": "first line\nsecond line", "enter": True}))
    body = json.loads(res.body)
    assert body.get("ok") and body.get("submitted") is not False, body
    _transcript_rows(root, 2)
    _post(client, sid, b"after\r", "direct_terminal")
    rows = _transcript_rows(root, 3)
    users = [r for r in rows if r["type"] == "user"]
    assert [u["message"]["content"] for u in users] == ["first line", "second line", "after"]
    joins = wavefront_session._joins(sid, wavefront_session._pane_events(sid))
    assert [(joins[u["seq"]]["attribution"], joins[u["seq"]].get("input_source"))
            for u in users] == [("operator", "observatory_sendbox")] * 2 + [
        ("operator", "direct_terminal")]


def test_a_machine_command_wavefront_handled_never_stalls_the_next_short_message(real_ptyd):
    """AU re-audit rework #7: a machine ``/help`` (wavefront shows help, writes no goal) was
    taken as a multi-goal machine line waiting for more goals, because the short ``hi`` after it
    could not yet fill its 5 characters; the operator's complete answer was held for good. A
    machine command is skipped exactly as a typed one."""
    client, spawn = real_ptyd
    sid, root = spawn(reads=True)
    _post(client, sid, b"/help\r")                        # machine, a builtin command
    _post(client, sid, b"hi\r", "direct_terminal")
    rows = _transcript_rows(root, 1)
    users = [r for r in rows if r["type"] == "user"]
    assert [u["message"]["content"] for u in users] == ["hi"]
    log = client.get(f"/sessions/{sid}/input_log").json()
    assert log["machine"][0]["command"] is True
    assert _who(sid) == ("ANSWER 1", "operator", 1)
    assert _who(sid) == ("ANSWER 1", "operator", 1), "every read"
    for cache in (wavefront_session._JOINED, wavefront_session._EVENTS, wavefront_session._ROOTS):
        cache.clear()
    assert _who(sid) == ("ANSWER 1", "operator", 1)
    _post(client, sid, b"hi\r")                            # a machine "hi" after it
    _transcript_rows(root, 2)
    assert _who(sid) == ("ANSWER 2", "machine", None)


def test_a_machine_command_and_goal_batch_never_takes_the_queued_human_line(real_ptyd):
    """AU re-audit rework #8, on the real boundary: an atomic machine ``/help\\nhi`` + Enter is
    one ptyd line starting with ``/``; the child shows help, then takes the machine's ``hi`` as a
    goal, while the operator's ``hi`` waits in the tty. ptyd's per-physical-line fingerprints
    pair them: machine's goal machine, the operator's seq 1 — also after a restart."""
    import base64
    client, spawn = real_ptyd
    sid, root = spawn(reads=True)
    for body in ({"data_b64": base64.b64encode(b"/help\nhi").decode(), "atomic": True},
                 {"data_b64": base64.b64encode(b"\r").decode()}):
        assert client.post(f"/sessions/{sid}/input", json=body).json()["ok"]
    _post(client, sid, b"hi\r", "direct_terminal")
    rows = _transcript_rows(root, 2)
    users = [r for r in rows if r["type"] == "user"]
    assert [u["message"]["content"] for u in users] == ["hi", "hi"]
    log = client.get(f"/sessions/{sid}/input_log").json()
    assert [p["command"] for p in log["machine"][0]["parts"]] == [True, False]
    joins = wavefront_session._joins(sid, wavefront_session._pane_events(sid))
    assert [joins[u["seq"]] for u in users] == [
        {"attribution": "machine"},
        {"attribution": "operator", "input_seq": 1, "input_source": "direct_terminal"}]
    for cache in (wavefront_session._JOINED, wavefront_session._EVENTS, wavefront_session._ROOTS):
        cache.clear()
    assert wavefront_session._joins(sid, wavefront_session._pane_events(sid)) == joins
