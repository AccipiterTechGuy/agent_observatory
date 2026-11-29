"""Selected-conversation speech across send routes, and terminal-draft collisions (card A2/A3/C).

Station typing, dictation and direct-terminal messages must each speak their OWN completed reply
exactly once; machine prompts, mixed lines, old replies, hidden/muted lanes, changed sessions and
duplicate polls must never produce surprise speech.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from heads import voice_loop                      # noqa: E402
from heads.session import SendResult, TalkClient  # noqa: E402
from heads.voice_loop import ReplyPoller, VoiceFlow  # noqa: E402


class Ledger:
    """ptyd input ledger as the Observatory route returns it."""

    def __init__(self):
        self.events = []

    @property
    def seq(self):
        return max([e["seq"] for e in self.events] or [0])

    def add(self, text, source="direct_terminal", mixed=False, sources=None):
        ev = {"seq": self.seq + 1, "source": source, "at": time.time(), "text": text}
        if mixed:
            ev["mixed"] = True
            ev["sources"] = sources or ["direct_terminal", "observatory_sendbox"]
        self.events.append(ev)
        return ev

    def read(self, pid, after=0):
        return {"ok": True, "seq": self.seq,
                "events": [e for e in self.events if e["seq"] > after]}


class Client:
    def __init__(self, ledger):
        self.ledger = ledger
        self.reply = {}

    def input_log(self, pid, after=0):
        return self.ledger.read(pid, after)

    def latest_reply(self, pid):
        return dict(self.reply)


class Ctrl:
    def __init__(self):
        self.lanes = {"cli": SimpleNamespace(pane_id="pane-A", chat_session="", voice="",
                                             channel_on=False, voice_state="idle")}
        self.cfg = SimpleNamespace(lane=lambda _l: {"visible": True})
        self._epoch = 0
        self.events, self.lines, self.said, self.not_spoken, self.statuses = [], [], [], [], []
        self.muted = False

    def epoch(self, _l): return self._epoch
    def invalidate_lane(self, _l, reason=""):
        self._epoch += 1
        return self._epoch
    def session_for(self, _l): return self.lanes["cli"].pane_id
    def note_context(self, *a, **k): pass
    def note_event(self, name, **kw): self.events.append((name, kw))
    def current_rt(self, _l): return "rt"
    def open_round_trip(self, _l, rt_id="", condition=""): return f"rt-{condition or 'x'}"
    def note_spoken(self, *a): pass
    def note_station_line(self, lane, text, kind="system"): self.lines.append(text)
    def note_you_said(self, lane, text): self.said.append(text)
    def note_not_spoken(self, lane, turn, why): self.not_spoken.append((turn, why))
    def set_status(self, lane, text): self.statuses.append(text)
    def is_muted(self): return self.muted
    def note_reply_from(self, *a): pass


def make(follow=True):
    ledger = Ledger()
    ctrl = Ctrl()
    flow = VoiceFlow.__new__(VoiceFlow)
    flow.ctrl, flow.client = ctrl, Client(ledger)
    flow.cfg = {"audio": {"follow_terminal": follow}}
    flow._send_inflight = {}
    flow.audio = SimpleNamespace(cancel_speak=lambda *a: None, _speaking={},
                                 segment_active=lambda l: False)
    spoke = []
    flow.speak_lane_text = lambda lid, text, meta=None: spoke.append((text, dict(meta or {})))
    p = ReplyPoller("cli", flow)
    flow.pollers = {"cli": p}
    return flow, p, ledger, ctrl, spoke


@pytest.fixture(autouse=True)
def run_idle_now(monkeypatch):
    monkeypatch.setattr(voice_loop.GLib, "idle_add", lambda cb, *a: cb(*a))


def reply(seq, text, turn=None, final=True):
    return {"ok": True, "text": text, "complete": True, "final": final, "role": "assistant",
            "turn": turn or f"stamp#{seq}", "input_seq": seq, "hash": f"h{seq}{len(text)}",
            "covered": True, "source": "claude"}


def poll(p, n=1):
    for _ in range(n):
        p._ledger_at = 0.0
        p.poll_once()


def test_direct_terminal_turn_used_to_be_consumed_silently_and_now_speaks_once():
    """Incident shape: a prompt typed straight into the terminal never armed the
    poller, so its fresh reply was consumed without speech and without a word."""
    flow, p, ledger, ctrl, spoke = make()
    ledger.add("an older terminal message")           # history before selection
    flow.client.reply = reply(1, "old answer")
    p.baseline()
    assert p.ledger_floor == 1
    poll(p, 3)
    assert spoke == [], "the baseline reply and earlier history are never spoken"
    ledger.add("so check all issues on chat")         # the operator types in the terminal
    poll(p)
    assert p.armed and p.arm_for["seq"] == 2 and p.arm_for["origin"] == "direct_terminal"
    assert any("typed in the terminal" in s for s in ctrl.said)
    flow.client.reply = reply(2, "All six issues are listed below.")
    poll(p, 4)                                         # duplicate polls of the same final
    assert [t for t, _m in spoke] == ["All six issues are listed below."]
    meta = spoke[0][1]
    assert meta["turn"] == "stamp#2" and meta["origin"] == "direct_terminal"
    assert meta["pane"] == "pane-A"


def test_machine_prompt_reply_is_not_spoken_and_says_why():
    flow, p, ledger, ctrl, spoke = make()
    p.baseline()
    # a crew/machine prompt never enters the human ledger; only its reply appears
    flow.client.reply = reply(0, "Crew briefing acknowledged.", turn="stamp#machine")
    poll(p, 3)
    assert spoke == []
    assert ctrl.not_spoken and ctrl.not_spoken[0][0] == "stamp#machine"
    assert "not typed by you" in ctrl.not_spoken[0][1]
    poll(p, 3)
    assert len(ctrl.not_spoken) == 1, "explained once per turn, not per poll"


def test_mixed_line_is_never_followed_and_is_explained():
    flow, p, ledger, ctrl, spoke = make()
    p.baseline()
    ledger.add("it says error idk whyHello?", source="direct_terminal", mixed=True)
    poll(p)
    assert not p.armed
    assert any("more than one writer" in line for line in ctrl.lines)
    flow.client.reply = reply(1, "Which error?")
    poll(p, 3)
    assert spoke == [] and ctrl.not_spoken
    assert "mixed text" in ctrl.not_spoken[0][1]


def test_follow_off_reports_the_setting_instead_of_silence():
    flow, p, ledger, ctrl, spoke = make(follow=False)
    p.baseline()
    ledger.add("hello from the terminal")
    poll(p)
    assert not p.armed
    flow.client.reply = reply(1, "Hello.")
    poll(p, 2)
    assert spoke == [] and "Settings" in ctrl.not_spoken[0][1]


def test_station_send_is_armed_by_its_own_commit_not_double_followed():
    flow, p, ledger, ctrl, spoke = make()
    p.baseline()
    ev = ledger.add("typed in Station", source="observatory_sendbox")
    p.arm({"seq": ev["seq"], "text": ev["text"], "at": ev["at"], "rt_id": "rt-s"})
    poll(p)
    assert p.arm_for["seq"] == ev["seq"] and p.arm_for["origin"] == "station"
    flow.client.reply = reply(ev["seq"], "Station answer.")
    poll(p, 3)
    assert [t for t, _m in spoke] == ["Station answer."]
    assert not ctrl.said, "a Station send is not re-announced as a terminal turn"


def test_rapid_successive_turns_speak_only_the_newest_reply():
    flow, p, ledger, ctrl, spoke = make()
    cancels = []
    flow.audio.cancel_speak = lambda lane, reason="": cancels.append(reason)
    p.baseline()
    ledger.add("first question")
    poll(p)
    ledger.add("actually, second question")
    poll(p)
    assert p.arm_for["seq"] == 2 and "new terminal turn" in cancels
    flow.client.reply = reply(1, "Answer to the first.")     # reply to the older own turn
    poll(p, 3)
    # claude folds a turn typed mid-reply into the running one, bound to the FIRST
    # seq: that reply answers both, so an own unanswered seq is still the operator's
    assert [t for t, _m in spoke] == ["Answer to the first."]
    flow.client.reply = reply(2, "Answer to the second.")
    poll(p, 3)
    assert [t for t, _m in spoke] == ["Answer to the first.", "Answer to the second."]


def test_turn_folded_into_a_running_reply_is_spoken():
    """Live 2026-10-25: Station "Hello" (#2) while busy, then "okey first hello worked"
    typed in the terminal (#3); claude answered both in ONE turn bound to #2 and the
    follow armed for #3 never matched it — shown, never spoken."""
    flow, p, ledger, ctrl, spoke = make()
    p.baseline()
    ledger.add("Hello", source="observatory_sendbox")
    p.arm({"seq": 1, "text": "Hello", "at": time.time()})   # Station send arms itself
    ledger.add("okey first hello worked")
    poll(p)
    assert p.arm_for["seq"] == 2
    flow.client.reply = reply(1, "Good, the Hello reached me.")
    poll(p, 3)
    assert [t for t, _m in spoke] == ["Good, the Hello reached me."]
    assert not ctrl.not_spoken


def test_a_machine_turn_never_joins_the_open_own_turns():
    flow, p, ledger, ctrl, spoke = make()
    p.baseline()
    ledger.add("crew prompt", source="observatory_crew")
    ledger.add("my question")
    poll(p)
    flow.client.reply = reply(1, "Answer to the crew.")
    poll(p, 3)
    assert spoke == []


def test_refused_send_resumes_the_wait_for_the_earlier_reply():
    """Live 2026-10-25: a voice send refused by the box check bumped the epoch and
    disarmed the poller, so the reply to the operator's earlier turn was never spoken."""
    flow, p, ledger, ctrl, spoke = make()
    p.baseline()
    ledger.add("some issues did not send message")
    poll(p)
    assert p.armed and p.arm_for["seq"] == 1
    flow.pane_for = lambda _l: "pane-A"
    flow.set_status = lambda *a: None
    flow.audio._err = lambda *a: None
    flow.client.send_turn = lambda pid, text: SendResult(
        False, error="the terminal's input box shows a suggestion",
        conflict={"draft_kind": "unconfirmed", "composer_seen": "a suggestion"})
    flow._send_cli("cli", "Next.", {"t": 1})
    deadline = time.monotonic() + 2
    while flow._send_inflight and time.monotonic() < deadline:
        time.sleep(0.01)
    assert p.armed and p.arm_for["seq"] == 1
    flow.client.reply = reply(1, "Here is what I found.")
    poll(p, 3)
    assert [t for t, _m in spoke] == ["Here is what I found."]


def test_session_switch_hidden_and_muted_lanes_never_speak():
    flow, p, ledger, ctrl, spoke = make()
    p.baseline()
    ledger.add("question")
    poll(p)
    flow.client.reply = reply(1, "Answer.")
    ctrl.muted = True
    poll(p, 3)
    assert spoke == [] and not p.armed, "muted: consumed + disarmed"
    ctrl.muted = False
    poll(p, 3)
    assert spoke == [], "un-muting never replays it"
    # pane switch: the old pane's ledger floor must not carry over
    ledger.add("new question")
    ctrl.lanes["cli"].pane_id = "pane-B"
    poll(p)
    assert p.ledger_pane == "pane-B" and not p.armed, "first read of a new pane = baseline"


def test_commentary_partial_and_unsettled_replies_are_not_spoken():
    flow, p, ledger, ctrl, spoke = make()
    p.baseline()
    ledger.add("question")
    poll(p)
    flow.client.reply = dict(reply(1, "Thinking about it"), complete=False, final=False)
    poll(p, 3)
    assert spoke == []
    flow.client.reply = dict(reply(1, "Final answer."), final=False)
    poll(p)                                           # one read: not settled yet
    assert spoke == []
    poll(p)
    assert [t for t, _m in spoke] == ["Final answer."]


# ------------------------------------------------------------- send / draft
def client_reply(status, body):
    c = TalkClient({"observatory_base": "http://obs"})
    calls = []
    c._req = lambda *a, **k: (calls.append((a, k)), (status, body))[1]
    return c, calls


def test_send_requests_an_empty_composer_and_maps_a_draft_conflict():
    c, calls = client_reply(409, {
        "ok": False, "sent": False, "draft_conflict": True, "draft_where": "relay_mirror",
        "draft_preview": "it says error idk why",
        "error": "the terminal already has an unsent draft (“it says error idk why”) typed "
                 "by the terminal — nothing was sent"})
    r = c.send_turn("pane-A", "Hello?")
    assert calls[0][0][2]["require_empty_composer"] is True
    assert not r.ok and not r.delivered and r.conflict
    assert "unsent draft" in r.error and "idk why" in r.error


def test_refused_send_keeps_the_words_and_never_arms_or_resends():
    arms, kept, errors = [], [], []
    flow = VoiceFlow.__new__(VoiceFlow)
    flow._send_inflight = {}
    ctrl = Ctrl()
    ctrl.composer_result = lambda lane, text, sent, why="", ack=None: kept.append((text, sent, why))
    flow.ctrl = ctrl
    flow.audio = SimpleNamespace(cancel_speak=lambda *a: None,
                                 _err=lambda lane, code, msg: errors.append(code))
    flow.pollers = {"cli": SimpleNamespace(arm=lambda c: arms.append(c))}
    flow.pane_for = lambda _l: "pane-A"
    flow.set_status = lambda *a: None
    sends = []
    flow.client = SimpleNamespace(send_turn=lambda pid, text: (sends.append(text), SendResult(
        False, error="the terminal already has an unsent draft", conflict={"x": 1}))[1])
    flow._send_cli("cli", "Hello?", {"typed": True})
    deadline = time.monotonic() + 2
    while flow._send_inflight and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sends == ["Hello?"], "sent once, never retried behind the operator's back"
    assert not arms and errors == ["draft-conflict"]
    assert kept and kept[0][0] == "Hello?" and kept[0][1] is False


def test_station_composer_keeps_text_until_accepted_and_blocks_double_send():
    from heads.station_lane import LanePanel

    class Entry:
        def __init__(self): self.text, self.sensitive, self.tip = "", True, None
        def get_text(self): return self.text
        def set_text(self, t): self.text = t
        def set_sensitive(self, v): self.sensitive = v
        def set_tooltip_text(self, t): self.tip = t
        def grab_focus(self): pass

    panel = LanePanel.__new__(LanePanel)
    panel.lane_id = "cli"
    panel.entry, panel.send_btn = Entry(), Entry()
    sent = []
    panel.st = SimpleNamespace(send_typed=lambda lane, text: sent.append(text))
    panel.entry.text = "Hello?"
    panel.on_typed_send()
    panel.on_typed_send()                       # a second Enter while in flight
    assert sent == ["Hello?"] and panel.entry.text == "Hello?"
    panel.composer_result("Hello?", False, "kept here — send again")
    assert panel.entry.text == "Hello?" and panel.entry.sensitive and panel.entry.tip
    panel.on_typed_send()                       # retry after the draft is resolved
    panel.composer_result("Hello?", True)
    assert sent == ["Hello?", "Hello?"] and panel.entry.text == ""
    # a refused DICTATION comes back into an empty box
    panel.composer_result("spoken words", False, "kept")
    assert panel.entry.text == "spoken words"


def test_unreadable_ledger_is_named_as_the_reason_not_a_machine_prompt():
    """An Observatory without the input_log route (not yet restarted) cannot be followed:
    the 'not spoken' line must say that, not blame a machine prompt."""
    flow, p, ledger, ctrl, spoke = make()
    flow.client.input_log = lambda pid, after=0: {"error": "http 404"}
    p.baseline()
    flow.client.reply = reply(5, "An answer to something typed in the terminal.")
    poll(p, 3)
    assert spoke == [] and ctrl.not_spoken
    assert "message log" in ctrl.not_spoken[0][1]


# ------------------------------------------------------------- per-reply Listen (AU P2)
def _listen_setup():
    """Real ReplyPoller/VoiceFlow + the real LanePanel Listen callback over the real
    LaneTranscript; only the audio engine is a recorder."""
    from heads.station_lane import LanePanel
    from heads.transcript import LaneTranscript
    flow, p, ledger, ctrl, _spoke = make()
    del flow.speak_lane_text                      # use the production method
    ctrl.cfg = SimpleNamespace(lane=lambda _l: {"visible": True})
    ctrl.tts_active_engine = "kokoro"
    ctrl.lanes["cli"].voice = ""
    ctrl.events = []
    model = LaneTranscript("cli")
    ctrl.note_reply_from = lambda lane, d: model.note_reply("pane-A", d)
    flow.show_reply = lambda lane, d: ctrl.note_reply_from(lane, d)
    spoken = []
    flow.audio.speak = lambda lane, text, voice="", engine="", meta=None: spoken.append(
        (text, dict(meta or {})))
    panel = LanePanel.__new__(LanePanel)
    panel.lane_id = "cli"
    panel.st = SimpleNamespace(ctrl=SimpleNamespace(flow=flow))
    panel._rendered_entries = model.visible_entries(None)
    return flow, p, ledger, ctrl, model, panel, spoken


def test_ineligible_reply_plays_manually_with_its_own_identity():
    flow, p, ledger, ctrl, model, panel, spoken = _listen_setup()
    p.baseline()
    flow.client.reply = reply(7, "A crew prompt's answer.", turn="stamp#7")
    poll(p, 3)
    assert spoken == [] and ctrl.not_spoken, "not eligible automatically, and said so"
    panel._rendered_entries = model.visible_entries(None)
    idx = next(i for i, e in enumerate(panel._rendered_entries) if e.kind == "reply")
    panel._listen_entry(idx)
    assert len(spoken) == 1
    text, meta = spoken[0]
    assert text == "A crew prompt's answer."
    assert meta["source"] == "listen" and meta["turn"] == "stamp#7"
    assert meta["pane"] == "pane-A" and meta["session"] == "pane-A"
    assert meta.get("rt_id"), "a manual replay is its own timed attempt"


def test_listen_while_muted_says_why_instead_of_silence():
    flow, p, ledger, ctrl, model, panel, spoken = _listen_setup()
    p.baseline()
    flow.client.reply = reply(7, "Answer.", turn="stamp#7")
    poll(p, 2)
    ctrl.muted = True
    panel._rendered_entries = model.visible_entries(None)
    idx = next(i for i, e in enumerate(panel._rendered_entries) if e.kind == "reply")
    panel._listen_entry(idx)
    assert spoken == []
    assert any("Listen not played" in s and "muted" in s for s in ctrl.statuses)
    assert any("turn stamp#7" in line and "not played" in line for line in ctrl.lines)
    assert any(n == "speech_outcome" and kw.get("outcome") == "not_requested"
               and kw.get("turn") == "stamp#7" for n, kw in ctrl.events)


def test_unconfirmed_refusal_offers_send_anyway_with_the_exact_box_text():
    """AU rework #2: on a ptyd without the guard, visible box text is ambiguous; the server
    refuses and the operator may confirm EXACTLY that text. The resend carries it."""
    c, calls = client_reply(409, {
        "ok": False, "sent": False, "draft_conflict": True, "draft_kind": "unconfirmed",
        "composer_seen": "say exactly: charlie three",
        "error": "nothing was sent: the terminal's input box shows …"})
    r = c.send_turn("pane-A", "Hello?")
    assert r.conflict["draft_kind"] == "unconfirmed"
    kept = []
    flow = VoiceFlow.__new__(VoiceFlow)
    flow._send_inflight = {}
    ctrl = Ctrl()
    ctrl.composer_result = lambda lane, text, sent, why="", ack=None: kept.append((text, ack))
    flow.ctrl = ctrl
    flow.audio = SimpleNamespace(cancel_speak=lambda *a: None, _err=lambda *a: None)
    flow.pollers = {"cli": SimpleNamespace(arm=lambda c: None)}
    flow.pane_for = lambda _l: "pane-A"
    flow.set_status = lambda *a: None
    sent_kw = []

    def send_turn(pid, text, **kw):
        sent_kw.append(kw)
        return r if not kw else SendResult(True, delivered=True,
                                           commit={"seq": 3, "text": text, "at": 1.0})
    flow.client = SimpleNamespace(send_turn=send_turn)
    flow._send_cli("cli", "Hello?", {"typed": True})
    deadline = time.monotonic() + 2
    while flow._send_inflight and time.monotonic() < deadline:
        time.sleep(0.01)
    assert kept == [("Hello?", "say exactly: charlie three")]
    flow._send_cli("cli", "Hello?", {"typed": True,
                                     "composer_ack": "say exactly: charlie three"})
    deadline = time.monotonic() + 2
    while flow._send_inflight and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sent_kw == [{}, {"composer_ack": "say exactly: charlie three"}]


def test_send_anyway_button_resends_once_with_the_ack():
    from heads.station_lane import LanePanel

    class W:
        def __init__(self): self.text, self.sensitive, self.tip, self.shown = "", True, None, False
        def get_text(self): return self.text
        def set_text(self, t): self.text = t
        def set_sensitive(self, v): self.sensitive = v
        def set_tooltip_text(self, t): self.tip = t
        def grab_focus(self): pass
        def show(self): self.shown = True
        def hide(self): self.shown = False

    panel = LanePanel.__new__(LanePanel)
    panel.lane_id = "cli"
    panel.entry, panel.send_btn, panel.anyway_btn = W(), W(), W()
    sent = []
    panel.st = SimpleNamespace(send_typed=lambda lane, text, composer_ack=None:
                               sent.append((text, composer_ack)))
    panel.entry.text = "Hello?"
    panel.on_typed_send()
    panel.composer_result("Hello?", False, "kept", ack="say exactly: charlie three")
    assert panel.anyway_btn.shown and panel.entry.text == "Hello?"
    panel.on_send_anyway()
    panel.on_send_anyway()                     # a double click does not send twice
    assert sent == [("Hello?", None), ("Hello?", "say exactly: charlie three")]
    assert not panel.anyway_btn.shown


def test_a_wavefront_machine_turn_is_never_spoken_for_the_operators_turn(tmp_path, monkeypatch):
    """AU re-audits 2026-10-26, end to end: the REAL poller on the REAL wavefront provider
    (observatory/wavefront_session.py) over a transcript and the pane's input stream as ptyd's
    input ledger numbers it (every submitted line; machine-only ones as a fingerprint). A machine
    goal that overtakes the operator's closed turn — different text, the same text, read FIRST while the operator's identical line is
    queued — is never spoken and never consumes the operator's
    identity; with the ledger unreadable nothing is spoken until the turn is attributed; the
    operator's own turns speak once each."""
    import hashlib
    import json

    from observatory import config, ptyd_client, wavefront_session

    flow, p, ledger, ctrl, spoke = make()
    root = tmp_path / "wavefront_sessions" / "r1"
    tfile = root / "s1" / "transcript.jsonl"
    tfile.parent.mkdir(parents=True)
    seq = [0]

    def ev(type_, **fields):
        seq[0] += 1
        now = time.time()
        row = {"seq": seq[0], "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
               "at": round(now, 3), "type": type_, **fields}
        with open(tfile, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    def turn(goal, answer):
        ev("user", message={"role": "user", "content": goal})
        ev("assistant", message={"role": "assistant", "content": answer})
        ev("finish", reason="no_action", text=answer)

    stream = []                   # every submitted line, in the order the child received it

    def human(text):              # a person's line: in ptyd's ledger (and the heads' follow)
        ev = ledger.add(text)
        stream.append(("H", ev))
        return ev

    def machine(goal):            # a machine's line: numbered by ptyd, kept as a fingerprint
        stream.append(("M", goal, time.time()))

    def ptyd_log(pid, after=0):   # ptyd's /sessions/<id>/input_log with line numbering
        events, rows = [], []
        for i, row in enumerate(stream, 1):
            if row[0] == "H":
                events.append({**row[1], "line": i})
            else:
                d = wavefront_session._digest(row[1])
                rows.append({"line": i, "at": row[2], "digest": d, "chars": len(row[1]),
                             "command": False,
                             "parts": [{"digest": d, "chars": len(row[1]), "command": False}]})
        return {"ok": True, "seq": ledger.seq, "line": len(stream), "events": events,
                "machine": rows}

    for cache in (wavefront_session._ROOTS, wavefront_session._MISSES, wavefront_session._EVENTS,
                  wavefront_session._ARMED, wavefront_session._JOINED):
        cache.clear()
    monkeypatch.setattr(config, "WAVEFRONT_SESSIONS_DIR", root.parent)
    monkeypatch.setattr(ptyd_client, "list_sessions", lambda: [
        {"id": "pane-A", "argv": ["wavefront"], "transcript_path": str(root)}])
    readable = {"on": True}
    monkeypatch.setattr(ptyd_client, "input_log",
                        lambda pid, after=0: ptyd_log(pid, after) if readable["on"] else None)

    def latest(pid):
        d = wavefront_session.reply(pid) or {}
        text = d.get("text") or ""
        return {**d, "source": "wavefront", "covered": True, "reply_source": "provider_record",
                "hash": hashlib.sha1(text.encode()).hexdigest()[:16] if text else ""}

    flow.client.latest_reply = latest
    ev("system", message={"role": "system", "content": "sys"})
    p.baseline()
    human("my human question")
    poll(p)
    assert p.armed and p.arm_for["seq"] == 1
    turn("my human question", "Human answer, not polled yet.")
    machine("machine-only goal")
    turn("machine-only goal", "MACHINE-ONLY ANSWER")           # a distinct machine goal
    machine("my human question")
    turn("my human question", "MACHINE REPEAT")                # the same text, a machine's line
    poll(p, 3)
    assert spoke == [], "no machine turn is spoken for the operator's turn"
    assert p.armed and p.arm_for["seq"] == 1 and p.last_spoken_hash == "", \
        "the outstanding human identity is not consumed"

    machine("hi")                                              # read FIRST...
    ev("user", message={"role": "user", "content": "hi"})
    human("hi")                                                # ...the operator's "hi" queued
    poll(p)
    assert p.arm_for["seq"] == 2
    ev("assistant", message={"role": "assistant", "content": "MACHINE FIRST ANSWER"})
    ev("finish", reason="no_action", text="MACHINE FIRST ANSWER")
    poll(p, 3)
    assert spoke == [], "the machine's goal does not take the queued line"
    turn("hi", "Your hi.")                                     # the operator's line is read
    poll(p, 3)
    assert [t for t, _m in spoke] == ["Your hi."]

    readable["on"] = False                                     # ledger unavailable
    machine("hello again")                                     # a machine's, ahead in the tty
    human("hello again")                                       # the operator's, behind it
    p.arm({"seq": 3, "text": "hello again", "at": time.time() - 0.2})
    turn("hello again", "UNKNOWN MACHINE ANSWER")
    poll(p, 3)
    assert [t for t, _m in spoke] == ["Your hi."], "unknown provenance is held, not compared"
    assert p.armed and p.arm_for["seq"] == 3
    turn("hello again", "Your hello.")
    poll(p, 3)
    assert [t for t, _m in spoke] == ["Your hi."], "...even for the operator's own goal"
    readable["on"] = True                                      # attribution verified
    poll(p, 3)
    assert [t for t, _m in spoke] == ["Your hi.", "Your hello."]


def test_a_wavefront_turn_must_be_attributed_positively_to_be_spoken():
    """The gate itself: a wavefront reply that does not say "operator" — unknown provenance, or a
    reply shape that does not say at all — is held even when its prompt text and time match the
    armed send, and the arm is not consumed."""
    flow, p, ledger, ctrl, spoke = make()
    p.baseline()
    p.arm({"seq": 3, "text": "hello again", "at": 100.8})
    base = {"ok": True, "role": "assistant", "complete": True, "final": True, "covered": True,
            "source": "wavefront", "input_seq": None, "prompt": "hello again", "prompt_at": 101}
    for d in ({**base, "text": "UNKNOWN", "hash": "u1", "turn": "wavefront:8",
               "attribution": "unknown", "unattributed": True},
              {**base, "text": "NO SAY", "hash": "u2", "turn": "wavefront:9",
               "unattributed": False}):
        flow.client.reply = d
        poll(p, 3)
    assert spoke == [] and p.armed and p.last_spoken_hash == ""
    flow.client.reply = {**base, "text": "Yours.", "hash": "y", "turn": "wavefront:10",
                         "input_seq": 3, "attribution": "operator", "unattributed": False}
    poll(p, 3)
    assert [t for t, _m in spoke] == ["Yours."]
