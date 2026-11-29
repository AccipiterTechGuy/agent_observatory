"""wavefront panes answer from their OWN transcript (observatory/wavefront_session.py).

Live 2026-10-25 (heads-into-the-observatory rework #1, scratch pair, Lab session): a message the
Station sent was answered but the guarded send said NOT SUBMITTED (the prompt row is
``◆ default › hi``, no echo glyph the check knows, and nothing is printed while the model works),
the pane's status never left idle on either door, and a short "hi" was spoken twice because the
screen parser filed a ``bash refused`` row as a second assistant block. The transcript
wavefront writes (holo_army/wavefront/transcript/store.py) says all three plainly.
"""
import json
import time

import pytest

from observatory import actions, config, holo_terminal, line_mirror, ptyd_client, wavefront_session

PANE = "wf0000000001"


def _ts(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(epoch))


class _Pane:
    """A bound wavefront pane: a sessions root ptyd reports for the session, one transcript in it,
    and the session's input ledger — ptyd's REAL ``InputLedger`` (loaded as line_mirror loads it),
    fed every write a person or a machine makes, so the numbered stream is the authority's own."""

    def __init__(self, root):
        self.root = root
        self.file = root / "abcdef012345" / "transcript.jsonl"
        self.file.parent.mkdir(parents=True)
        self.seq = 0
        self.led = line_mirror._ledger_class()()
        self.old_ptyd = False
        self.event("system", message={"role": "system", "content": "sys"})

    #: an older wavefront wrote only the whole-second ``ts``; the current one adds ``at``
    exact = True

    def event(self, type_, at=None, **fields):
        self.seq += 1
        at = at if at is not None else time.time()
        ev = {"seq": self.seq, "ts": _ts(at), "type": type_, **fields}
        if self.exact:
            ev["at"] = round(at, 3)
        with open(self.file, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev) + "\n")

    def user(self, text, at=None):
        self.event("user", at=at, message={"role": "user", "content": text})

    def assistant(self, text):
        self.event("assistant", message={"role": "assistant", "content": text})

    def write(self, data, source=None, at=None, atomic=False):
        """One write through ptyd's ledger (assemble + commit), its stamp set to ``at``."""
        line_before = self.led.line
        staged = self.led.assemble(data, source, atomic=atomic)
        events = self.led.commit(staged[0], source)
        when = at if at is not None else time.time()
        for ev in events:
            ev["at"] = when
        for m in self.led._machine:
            if m["line"] > line_before:
                m["at"] = when
        return events

    def typed(self, text, source="observatory_sendbox", at=None):
        self.write(f"{text}\r".encode(), source, at, atomic=source == "observatory_sendbox")

    def machine(self, text, at=None):
        self.write(f"{text}\r".encode(), None, at)

    def input_log(self):
        body = {"ok": True, "seq": self.led.seq, "events": self.led.since(0)}
        if not self.old_ptyd:
            body.update(line=self.led.line, machine=self.led.machine_since(0))
        return body


@pytest.fixture
def pane(tmp_path, monkeypatch):
    sessions = tmp_path / "wavefront_sessions"
    monkeypatch.setattr(config, "WAVEFRONT_SESSIONS_DIR", sessions)
    for cache in (wavefront_session._ROOTS, wavefront_session._MISSES, wavefront_session._EVENTS,
                  wavefront_session._ARMED, wavefront_session._JOINED):
        cache.clear()
    p = _Pane(sessions / "spawnroot")
    monkeypatch.setattr(ptyd_client, "list_sessions", lambda: [
        {"id": PANE, "argv": ["wavefront"], "transcript_path": str(p.root)},
        {"id": "claude000001", "argv": ["claude"], "transcript_path": None}])
    monkeypatch.setattr(ptyd_client, "input_log",
                        lambda pid, after=0: p.input_log() if pid == PANE else None)
    yield p
    for cache in (wavefront_session._ROOTS, wavefront_session._MISSES, wavefront_session._EVENTS,
                  wavefront_session._ARMED, wavefront_session._JOINED):
        cache.clear()


def test_the_spawn_gives_each_pane_its_own_root_and_tells_ptyd(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WAVEFRONT_SESSIONS_DIR", tmp_path / "wf")
    seen = {}

    def _spawn(argv, cwd, env=None, label=None, **kw):
        seen.update(env=env, kw=kw)
        return {"id": "s1"}

    monkeypatch.setattr(actions.ptyd_client, "spawn", _spawn)
    assert actions.spawn_wavefront_pane("default", cwd=str(tmp_path))["ok"]
    root = seen["env"]["WAVEFRONT_SESSIONS_ROOT"]
    assert seen["kw"]["transcript_path"] == root
    assert (tmp_path / "wf") in __import__("pathlib").Path(root).parents
    first = root
    actions.spawn_wavefront_pane("default", cwd=str(tmp_path))
    assert seen["env"]["WAVEFRONT_SESSIONS_ROOT"] != first, "one root per spawn"


def test_only_a_wavefront_session_with_an_observatory_root_is_bound(pane, monkeypatch):
    assert wavefront_session.bound(PANE)
    assert not wavefront_session.bound("claude000001")
    wavefront_session._ROOTS.clear()
    wavefront_session._MISSES.clear()
    monkeypatch.setattr(ptyd_client, "list_sessions", lambda: [
        {"id": PANE, "argv": ["wavefront"], "transcript_path": "/home/someone/elsewhere"}])
    assert not wavefront_session.bound(PANE), "a root outside WAVEFRONT_SESSIONS_DIR is not ours"


def test_a_taken_message_is_a_new_user_event_with_exactly_its_text(pane):
    pane.user("hi")
    pane.event("finish", reason="no_action", text="hello")
    wavefront_session.arm(PANE)
    assert wavefront_session.took_message(PANE, "hi") is None, \
        "the previous identical goal is not this send's"
    pane.user("hi")
    assert wavefront_session.took_message(PANE, "hi") is True
    assert wavefront_session.took_message(PANE, "hello there") is None


def test_the_submit_check_takes_the_transcript_where_the_screen_has_no_echo(pane, monkeypatch):
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: "◆ default › hi\n")
    wavefront_session.arm(PANE)
    assert not actions._session_shows_message(PANE, "hi", "wavefront", None)
    pane.user("hi")
    assert actions._session_shows_message(PANE, "hi", "wavefront", None) is True


def test_an_open_turn_has_no_reply_and_a_closed_one_has_exactly_one(pane):
    pane.typed("tell me a story")
    pane.user("tell me a story")
    pane.assistant("Once upon a time.\n```tool\nfinish\nmessage: The end.\n```")
    r = wavefront_session.reply(PANE)
    assert r["complete"] is False and r["role"] == "none" and r["text"] == ""
    assert r["progress"] == "Once upon a time."
    assert wavefront_session.turn_open(PANE)
    pane.event("tool_call", name="bash", arguments={"cmd": "echo"})
    pane.event("tool_result", name="bash", ok=False,
               message={"role": "tool", "content": "error: bash execution is refused"})
    pane.event("finish", reason="finish", finish_message="The end.")
    r = wavefront_session.reply(PANE)
    assert r["complete"] is True and r["final"] is True and r["role"] == "assistant"
    assert r["text"] == "Once upon a time.\n\nThe end.", "tool rows are not reply blocks"
    assert r["turn"] == f"wavefront:{pane.seq - 4}" and r["input_seq"] == 1
    assert not wavefront_session.turn_open(PANE)


def test_the_no_action_close_and_the_finish_placeholder_add_nothing(pane):
    pane.user("hi")
    pane.assistant("Hello! How can I help?")
    pane.event("finish", reason="no_action", text="Hello! How can I help?")
    assert wavefront_session.reply(PANE)["text"] == "Hello! How can I help?"
    pane.user("thanks")
    pane.assistant("You're welcome.")
    pane.event("finish", reason="finish", finish_message="done")
    assert wavefront_session.reply(PANE)["text"] == "You're welcome."


def test_the_ledger_join_never_takes_a_line_typed_after_the_turn_began(pane):
    t0 = time.time() - 30
    pane.typed("hi", at=t0)
    pane.user("hi", at=t0)
    pane.event("finish", reason="no_action", text="hello")
    pane.typed("hi", source="direct_terminal", at=t0 + 10)    # waiting in the tty, not read yet
    assert wavefront_session.reply(PANE)["input_seq"] == 1
    pane.user("hi", at=t0 + 12)                                # wavefront reads it
    pane.event("finish", reason="no_action", text="hello again")
    r = wavefront_session.reply(PANE)
    assert (r["input_seq"], r["input_source"]) == (2, "direct_terminal")


def test_a_torn_last_line_is_not_read(pane):
    pane.user("hi")
    with open(pane.file, "a", encoding="utf-8") as fh:
        fh.write('{"seq": 99, "type": "finish", "reason": "no_act')
    assert wavefront_session.turn_open(PANE)


def test_status_is_processing_while_the_turn_is_open_and_finishes_on_its_close(pane, monkeypatch):
    """Door 2: a goal typed in the terminal. The screen is byte-identical while the model works."""
    screen = {"text": "◆ default ›"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    monkeypatch.setattr(config, "PROCESSING_THINKING_GRACE_S", 10.0)
    ps = holo_terminal.PaneState()
    ps.update(PANE, time.time(), kind="wavefront")
    now = time.time()
    pane.typed("write a haiku", source="direct_terminal", at=now)
    pane.user("write a haiku", at=now)
    screen["text"] = "◆ default › write a haiku"
    ps.update(PANE, now + 1, kind="wavefront")
    assert ps._panes[PANE]["state"] == "PROCESSING"
    assert ps.visual_state(PANE) in ("thinking", "working")
    ps.update(PANE, now + 60, kind="wavefront")      # past every screen timeout: still working
    assert ps._panes[PANE]["state"] == "PROCESSING" and ps.visual_state(PANE) == "working"
    pane.assistant("Autumn moonlight.")
    pane.event("finish", reason="no_action", text="Autumn moonlight.")
    screen["text"] = "◆ default › write a haiku\nAutumn moonlight.\n◆ default ›"
    ps.update(PANE, now + 61, kind="wavefront")
    assert ps.visual_state(PANE) == "finished"
    assert ps.visual_reason(PANE) == "provider_turn_recorded"


def test_an_unbound_wavefront_pane_keeps_the_screen_path(pane, monkeypatch):
    monkeypatch.setattr(ptyd_client, "list_sessions", lambda: [])
    wavefront_session._ROOTS.clear()
    assert wavefront_session.reply(PANE) is None
    assert wavefront_session.status_observation(PANE) is None
    wavefront_session.arm(PANE)
    assert wavefront_session.took_message(PANE, "hi") is None


def _who(r):
    return (r["attribution"], r["input_seq"], r["unattributed"])


def test_queued_identical_goals_take_their_own_ledger_events_in_order(pane):
    """AU re-audit 2026-10-26: the newest same-text ledger event inside the window was taken, so
    the first "hi" was reported as the queued second one, the second reused it, and a later
    machine "hi" reused it again. In ptyd's line order, one-to-one."""
    t0 = int(time.time()) - 120
    pane.typed("hi", at=t0 + .1)
    pane.user("hi", at=t0 + .2)
    pane.typed("hi", source="direct_terminal", at=t0 + .8)   # queued while the first runs
    pane.event("finish", reason="no_action", text="Answer to first hi.")
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)
    pane.user("hi", at=t0 + 30)
    pane.event("finish", reason="no_action", text="Answer to second hi.")
    r = wavefront_session.reply(PANE)
    assert (r["input_seq"], r["input_source"]) == (2, "direct_terminal")
    pane.machine("hi", at=t0 + 89.9)                          # a machine send
    pane.user("hi", at=t0 + 90)
    pane.event("finish", reason="no_action", text="Machine hi.")
    assert _who(wavefront_session.reply(PANE)) == ("machine", None, True)
    assert wavefront_session.status_observation(PANE) == {"recorded_turn": None}
    pane.user("hi", at=t0 + 100)                              # a goal with no line at all
    pane.event("finish", reason="no_action", text="?")
    assert _who(wavefront_session.reply(PANE)) == ("unknown", None, True)
    expected = {2: {"attribution": "operator", "input_seq": 1, "input_source": "observatory_sendbox"},
                4: {"attribution": "operator", "input_seq": 2, "input_source": "direct_terminal"},
                6: {"attribution": "machine"}, 8: {"attribution": "unknown"}}
    assert wavefront_session._joins(PANE, wavefront_session._pane_events(PANE)) == expected
    for cache in (wavefront_session._JOINED, wavefront_session._EVENTS, wavefront_session._ROOTS):
        cache.clear()                                         # an Observatory restart
    assert wavefront_session._joins(PANE, wavefront_session._pane_events(PANE)) == expected


@pytest.mark.parametrize("exact", [True, False], ids=["exact-at", "whole-second-ts"])
def test_both_lines_queued_before_either_read_each_take_their_own(pane, exact):
    """AU re-audit rework #4, repro A: a machine "hi" written straight to ptyd (no Observatory
    door saw it) and a person's "hi" committed 0.8 s later, both queued behind a busy turn, read
    at T+30 and T+60. The machine's turn took the person's seq and was spoken; the person's was
    held. ptyd numbers both lines, so each goal takes its own — before and after a restart."""
    pane.exact = exact
    t0 = int(time.time()) - 120
    pane.machine("hi", at=t0 + .05)
    pane.typed("hi", source="direct_terminal", at=t0 + .8)
    pane.user("hi", at=t0 + 30)
    pane.event("finish", reason="no_action", text="MACHINE FIRST ANSWER")
    assert _who(wavefront_session.reply(PANE)) == ("machine", None, True)
    pane.user("hi", at=t0 + 60)
    pane.event("finish", reason="no_action", text="HUMAN ANSWER")
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)
    for cache in (wavefront_session._JOINED, wavefront_session._EVENTS, wavefront_session._ROOTS):
        cache.clear()
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)
    joins = wavefront_session._joins(PANE, wavefront_session._pane_events(PANE))
    assert [j["attribution"] for j in joins.values()] == ["machine", "operator"]


def test_a_machine_goal_read_first_never_takes_the_persons_queued_identical_line(pane):
    t0 = int(time.time()) - 120
    pane.machine("hi", at=t0 + .05)
    pane.user("hi", at=t0 + .1)
    pane.typed("hi", source="direct_terminal", at=t0 + .8)
    pane.event("finish", reason="no_action", text="MACHINE FIRST ANSWER")
    assert _who(wavefront_session.reply(PANE)) == ("machine", None, True)
    pane.user("hi", at=t0 + 30)
    pane.event("finish", reason="no_action", text="HUMAN ANSWER")
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)


def test_an_older_ptyd_that_does_not_number_lines_attributes_nothing(pane):
    """Until ptyd restarts on this code, its input_log carries no ``line``: the stream is not
    known to be complete, so every goal is unknown and held — the human one too."""
    pane.old_ptyd = True
    t0 = int(time.time()) - 120
    pane.typed("hi", source="direct_terminal", at=t0 + .1)
    pane.user("hi", at=t0 + .2)
    pane.event("finish", reason="no_action", text="Hello.")
    assert _who(wavefront_session.reply(PANE)) == ("unknown", None, True)
    pane.old_ptyd = False                                     # ptyd restarted on this code
    wavefront_session._JOINED.clear()
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)


def test_a_whole_second_transcript_is_paired_by_order_alone(pane):
    """No clock is consulted: an older wavefront that writes only ``ts`` pairs exactly as well."""
    pane.exact = False
    t0 = int(time.time()) - 120
    pane.typed("hi", source="direct_terminal", at=t0 + .1)
    pane.user("hi", at=t0 + .2)
    pane.event("finish", reason="no_action", text="Hello.")
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)
    pane.machine("hi", at=t0 + .3)
    pane.user("hi", at=t0 + .4)
    pane.event("finish", reason="no_action", text="Machine.")
    assert _who(wavefront_session.reply(PANE)) == ("machine", None, True)


def test_a_passed_over_line_or_a_retention_gap_leaves_the_goal_unknown(pane):
    t0 = int(time.time()) - 120
    pane.typed("/help", source="direct_terminal", at=t0 + .1)  # a command is not a goal
    pane.machine("/model x", at=t0 + .15)                       # nor a machine's command
    pane.typed("first", source="direct_terminal", at=t0 + .2)
    pane.typed("second", source="direct_terminal", at=t0 + .3)
    pane.user("second", at=t0 + .4)                            # "first" was never a goal
    pane.event("finish", reason="no_action", text="?")
    assert _who(wavefront_session.reply(PANE))[0] == "unknown"
    pane.typed("third", source="direct_terminal", at=t0 + 10)
    pane.user("third", at=t0 + 11)
    pane.event("finish", reason="no_action", text="Third.")
    assert _who(wavefront_session.reply(PANE))[0] == "unknown", \
        "once the pairing is lost no later goal is guessed"


def test_lines_retention_dropped_are_never_bridged(pane):
    pane.led = line_mirror._ledger_class()(cap=1)
    t0 = int(time.time()) - 120
    pane.typed("old goal", source="direct_terminal", at=t0 + .1)
    pane.user("old goal", at=t0 + .2)
    pane.event("finish", reason="no_action", text="Old.")
    pane.machine("briefing", at=t0 + 5)
    pane.machine("status", at=t0 + 6)                          # "briefing" falls out of retention
    pane.typed("new goal", source="direct_terminal", at=t0 + 10)
    pane.user("briefing", at=t0 + 5.5)
    pane.user("status", at=t0 + 6.5)
    pane.user("new goal", at=t0 + 11)
    pane.event("finish", reason="no_action", text="New.")
    joins = wavefront_session._joins(PANE, wavefront_session._pane_events(PANE))
    assert [j["attribution"] for j in joins.values()] == ["unknown"] * 4, \
        "a retention gap loses the pairing for good"


def test_a_settled_join_needs_no_ledger_read_and_keeps_its_identity(pane, monkeypatch):
    t0 = int(time.time()) - 60
    pane.typed("hello", at=t0 + .3)
    pane.user("hello", at=t0 + .4)
    pane.event("finish", reason="no_action", text="Hi!")
    assert wavefront_session.reply(PANE)["input_seq"] == 1

    def _down(*a, **k):
        raise AssertionError("a settled join must not read the ledger again")

    monkeypatch.setattr(ptyd_client, "input_log", _down)
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)


def test_a_join_inside_its_window_is_decided_again_when_the_commit_lands(pane):
    """ptyd stamps a commit just after its pty write returns: a fast read can be in the
    transcript before its ledger event is. Not settled, so the next read joins it."""
    now = time.time()
    pane.user("quick", at=now)
    pane.event("finish", reason="no_action", text="Done quick.")
    assert wavefront_session.reply(PANE)["unattributed"] is True
    pane.typed("quick", source="direct_terminal", at=now + .01)
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)


def test_a_mixed_line_is_taken_but_never_attributed(pane):
    t0 = int(time.time()) - 60
    pane.write(b"h", "direct_terminal", t0 + .05)
    pane.write(b"i\r", None, t0 + .1)                         # a machine finished a person's line
    pane.user("hi", at=t0 + .2)
    pane.event("finish", reason="no_action", text="Hello.")
    assert _who(wavefront_session.reply(PANE)) == ("machine", None, True)
    pane.typed("hi", source="direct_terminal", at=t0 + 10)
    pane.user("hi", at=t0 + 11)
    pane.event("finish", reason="no_action", text="Hello again.")
    assert wavefront_session.reply(PANE)["input_seq"] == 2, "the mixed line took no clean event"


def test_an_unreadable_ledger_holds_until_the_turn_is_attributed(pane, monkeypatch):
    """AU re-audit (rework #3): with the ledger unreadable the text/time fallback spoke a
    same-text machine answer. Unknown is held, never spoken."""
    up = {"on": False}
    monkeypatch.setattr(ptyd_client, "input_log",
                        lambda pid, after=0: pane.input_log() if up["on"] else None)
    pane.typed("what time is it")
    pane.user("what time is it")
    pane.event("finish", reason="no_action", text="Noon.")
    assert _who(wavefront_session.reply(PANE)) == ("unknown", None, True)
    assert wavefront_session.status_observation(PANE) == {"recorded_turn": None}
    up["on"] = True
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)


def test_the_digest_is_ptyds_own():
    mod = line_mirror._ledger_class().__module__
    import sys
    assert wavefront_session._digest("  a  b\tc ") == sys.modules[mod].line_digest("a b c")


def test_a_goal_read_before_its_commit_lands_waits_and_never_lends_its_line(pane):
    """AU re-audit rework #5: ptyd stamps a commit only after its pty write returns, so the child
    can read and write its goal first. With a 0.1 s window the operator's goal went unknown and
    a LATER identical machine goal took the operator's line and was spoken. Order alone pairs
    them: the operator's goal waits for its line; the machine's can only follow it."""
    t0 = int(time.time()) - 120
    pane.user("hi", at=t0 + .03)                           # read; ptyd has not committed yet
    pane.event("finish", reason="no_action", text="HUMAN ANSWER")
    assert _who(wavefront_session.reply(PANE)) == ("unknown", None, True)
    assert not wavefront_session._JOINED.get(PANE, {}).get("done"), "a pending goal is not settled"
    pane.typed("hi", source="direct_terminal", at=t0 + .37)  # the commit lands 340 ms later
    pane.machine("hi", at=t0 + .73)                          # the next write waits for the lock
    pane.user("hi", at=t0 + .38)
    pane.event("finish", reason="no_action", text="MACHINE ANSWER")
    assert _who(wavefront_session.reply(PANE)) == ("machine", None, True)
    joins = wavefront_session._joins(PANE, wavefront_session._pane_events(PANE))
    assert joins[2] == {"attribution": "operator", "input_seq": 1, "input_source": "direct_terminal"}
    for cache in (wavefront_session._JOINED, wavefront_session._EVENTS, wavefront_session._ROOTS):
        cache.clear()
    assert wavefront_session._joins(PANE, wavefront_session._pane_events(PANE)) == joins


def test_while_a_goal_waits_for_its_line_no_later_goal_is_decided(pane):
    t0 = int(time.time()) - 120
    pane.user("first", at=t0 + .1)                         # its line not numbered yet
    pane.user("second", at=t0 + .2)
    pane.event("finish", reason="no_action", text="2")
    joins = wavefront_session._joins(PANE, wavefront_session._pane_events(PANE))
    assert list(joins.values()) == [{"attribution": "unknown"}] * 2
    pane.typed("first", source="direct_terminal", at=t0 + .5)
    pane.typed("second", source="direct_terminal", at=t0 + .6)
    joins = wavefront_session._joins(PANE, wavefront_session._pane_events(PANE))
    assert [j["input_seq"] for j in joins.values()] == [1, 2]


def test_a_cursor_key_left_in_the_goal_does_not_break_the_pairing(pane):
    """A tty in canonical mode keeps an arrow key's escape bytes in the line; ptyd's line model
    drops them. The goal is compared without them, so the session stays aligned."""
    t0 = int(time.time()) - 120
    pane.typed("hi there", source="direct_terminal", at=t0 + .1)
    pane.user("hi\x1b[D\x1b[C there", at=t0 + .2)
    pane.event("finish", reason="no_action", text="Hello.")
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)
    pane.typed("next", source="direct_terminal", at=t0 + 10)
    pane.user("next", at=t0 + 11)
    pane.event("finish", reason="no_action", text="Next.")
    assert _who(wavefront_session.reply(PANE)) == ("operator", 2, False)


def test_a_multi_line_message_is_one_goal_per_line_and_the_next_message_stays_attributed(pane):
    """AU re-audit rework #6: ptyd keeps an atomic message's embedded newlines as ONE event, but
    wavefront reads one goal per physical line. The first unmatched goal lost the pairing for
    good, so every later valid message was held — also after a restart."""
    t0 = int(time.time()) - 120
    pane.write(b"first\nsecond", "direct_terminal", t0 + .1, atomic=True)
    pane.write(b"\r", "direct_terminal", t0 + .25)
    pane.user("first", at=t0 + .3)
    pane.event("finish", reason="no_action", text="ANSWER 1")
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)
    pane.user("second", at=t0 + .5)
    pane.event("finish", reason="no_action", text="ANSWER 2")
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)
    pane.typed("next", source="direct_terminal", at=t0 + 10)
    pane.user("next", at=t0 + 11)
    pane.event("finish", reason="no_action", text="ANSWER 3")
    assert _who(wavefront_session.reply(PANE)) == ("operator", 2, False)
    pane.machine("next", at=t0 + 20)
    pane.user("next", at=t0 + 21)
    pane.event("finish", reason="no_action", text="MACHINE")
    assert _who(wavefront_session.reply(PANE)) == ("machine", None, True)
    expected = wavefront_session._joins(PANE, wavefront_session._pane_events(PANE))
    for cache in (wavefront_session._JOINED, wavefront_session._EVENTS, wavefront_session._ROOTS):
        cache.clear()
    assert wavefront_session._joins(PANE, wavefront_session._pane_events(PANE)) == expected


def test_blank_lines_and_a_command_inside_a_message_are_not_goals(pane):
    t0 = int(time.time()) - 120
    pane.write(b"one\n\n   \n/help\ntwo", "observatory_sendbox", t0 + .1, atomic=True)
    pane.write(b"\r", "observatory_sendbox", t0 + .2)
    pane.user("one", at=t0 + .3)
    pane.user("two", at=t0 + .4)                            # /help shown, not a goal
    pane.event("finish", reason="no_action", text="2")
    joins = wavefront_session._joins(PANE, wavefront_session._pane_events(PANE))
    assert [j["input_seq"] for j in joins.values()] == [1, 1]


def test_a_multi_line_machine_line_is_one_machine_goal_per_physical_line(pane):
    """A machine line is only a fingerprint — ptyd keeps one per physical line (``parts``), so a
    multi-line one pairs line by line, like a human one, with nothing to wait for."""
    t0 = int(time.time()) - 120
    pane.write(b"brief one\nbrief two", None, t0 + .1, atomic=True)
    pane.write(b"\r", None, t0 + .2)
    pane.typed("mine", source="direct_terminal", at=t0 + .3)  # queued behind it
    pane.user("brief one", at=t0 + .4)
    pane.event("finish", reason="no_action", text="1")
    assert _who(wavefront_session.reply(PANE)) == ("machine", None, True)
    pane.user("brief two", at=t0 + 5)
    pane.event("finish", reason="no_action", text="2")
    pane.user("mine", at=t0 + 9)
    pane.event("finish", reason="no_action", text="3")
    joins = wavefront_session._joins(PANE, wavefront_session._pane_events(PANE))
    assert [j["attribution"] for j in joins.values()] == ["machine", "machine", "operator"]
    assert list(joins.values())[2]["input_seq"] == 1


def test_the_submit_check_takes_a_multi_line_message_by_its_first_line(pane):
    wavefront_session.arm(PANE)
    assert wavefront_session.took_message(PANE, "\n  first line\nsecond line") is None
    pane.user("first line")
    assert wavefront_session.took_message(PANE, "\n  first line\nsecond line") is True


def test_a_machine_command_is_skipped_like_a_typed_one_and_a_machine_slash_goal_is_machine(pane):
    """A machine ``/help`` wavefront handled itself writes no goal; the short ``hi`` after it is
    the operator's at once (it never waits to "fill" the command). A machine ``/x`` that is not a
    builtin becomes a goal of its own and is the machine's."""
    t0 = int(time.time()) - 120
    pane.machine("/help", at=t0 + .1)
    pane.typed("hi", source="direct_terminal", at=t0 + .2)
    pane.user("hi", at=t0 + .3)
    pane.event("finish", reason="no_action", text="Hello.")
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)
    pane.machine("/deploy now", at=t0 + 5)
    pane.user("/deploy now", at=t0 + 5.1)
    pane.event("finish", reason="no_action", text="Deploying.")
    assert _who(wavefront_session.reply(PANE)) == ("machine", None, True)
    pane.machine("/help", at=t0 + 9)                      # a command after it, then a
    pane.write(b"one\ntwo", None, t0 + 9.1, atomic=True)  # multi-line machine line
    pane.write(b"\r", None, t0 + 9.2)
    pane.typed("mine", source="direct_terminal", at=t0 + 9.3)
    pane.user("one", at=t0 + 10)
    pane.event("finish", reason="no_action", text="1")
    assert _who(wavefront_session.reply(PANE))[0] == "machine", "decided per physical line"
    pane.user("two", at=t0 + 11)
    pane.user("mine", at=t0 + 12)
    pane.event("finish", reason="no_action", text="3")
    joins = wavefront_session._joins(PANE, wavefront_session._pane_events(PANE))
    assert [j["attribution"] for j in joins.values()] == [
        "operator", "machine", "machine", "machine", "operator"]


def test_a_machine_batch_of_a_command_and_a_goal_never_lends_the_next_human_line(pane):
    """AU re-audit rework #8: an atomic machine ``/help\\nhi`` is ONE ptyd line whose text starts
    with ``/``; skipping it whole as a command let its real ``hi`` goal take the operator's
    queued ``hi`` (seq 1) and be spoken, and the operator's own turn was held. Per physical line:
    ``/help`` is a command wavefront handled, ``hi`` is the machine's goal."""
    t0 = int(time.time()) - 120
    pane.write(b"/help\nhi", None, t0 + .1, atomic=True)
    pane.write(b"\r", None, t0 + .2)
    pane.typed("hi", source="direct_terminal", at=t0 + .3)   # queued behind it
    pane.user("hi", at=t0 + .4)                              # the machine's hi
    pane.event("finish", reason="no_action", text="MACHINE FIRST ANSWER")
    assert _who(wavefront_session.reply(PANE)) == ("machine", None, True)
    pane.user("hi", at=t0 + 2)                               # the operator's
    pane.event("finish", reason="no_action", text="HUMAN ANSWER")
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)
    for cache in (wavefront_session._JOINED, wavefront_session._EVENTS, wavefront_session._ROOTS):
        cache.clear()
    assert _who(wavefront_session.reply(PANE)) == ("operator", 1, False)


def test_a_machine_line_without_per_part_fingerprints_is_unknown(pane, monkeypatch):
    pane.machine("hi")
    pane.user("hi")
    pane.event("finish", reason="no_action", text="?")
    body = pane.input_log()
    for m in body["machine"]:
        m.pop("parts")
    monkeypatch.setattr(ptyd_client, "input_log", lambda pid, after=0: body)
    assert _who(wavefront_session.reply(PANE)) == ("unknown", None, True)
