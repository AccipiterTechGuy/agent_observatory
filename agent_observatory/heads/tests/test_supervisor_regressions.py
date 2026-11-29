"""Regressions found independently during whole-card supervisor acceptance."""
import importlib.util
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from heads.session import TalkClient


def client_reply(body, status=200):
    client = TalkClient.__new__(TalkClient)
    calls = []
    client._req = lambda *a, **kw: calls.append((a, kw)) or (status, body)
    return client.send_turn("owned-qa-pane", "question"), calls


def test_explicit_submit_failure_outranks_a_ledger_event():
    result, calls = client_reply({
        "ok": True, "sent": True, "submitted": False,
        "submit_error": "CLI did not accept the message",
        "input_events": [{"seq": 9, "text": "question", "at": 123.0}],
    })
    assert not result.ok and result.delivered and result.commit is None
    assert "NOT SUBMITTED" in result.error and "CLI did not accept" in result.error
    assert len(calls) == 1 and calls[0][0][2]["guard_approval"] is True


@pytest.mark.parametrize("events", [[], [{"seq": 9, "text": "question"}]])
def test_unbound_delivery_cannot_arm_automatic_speech(events):
    result, _ = client_reply({"ok": True, "input_events": events})
    assert not result.ok and result.delivered and result.commit is None
    assert "no committed text identity" in result.error


def test_mixed_delivery_cannot_arm_and_is_explained_as_mixed_not_missing():
    """Card C: a mixed event IS a committed identity — it is just not only the
    operator's. It stays fail-closed (no commit, nothing armed) and the message
    says what happened instead of claiming no identity was returned."""
    result, _ = client_reply({"ok": True, "input_events": [
        {"seq": 2, "at": 123.0, "text": "it says error idk whyHello?", "mixed": True,
         "sources": ["direct_terminal", "observatory_sendbox"]}]})
    assert not result.ok and result.delivered and result.commit is None
    assert result.mixed
    assert "no committed text identity" not in result.error
    assert "joined to text already in the terminal" in result.error
    assert "#2" in result.error and "direct_terminal" in result.error


def test_accepted_commit_preserves_the_real_writer_identity_and_notice():
    result, _ = client_reply({"ok": True, "submitted": True,
        "input_events": [{"seq": 9, "text": "question", "at": 123.0}]})
    assert result.ok and result.commit == {"seq": 9, "text": "question", "at": 123.0}
    assert result.notice == "sent ✓"


def test_approval_refusal_remains_fail_closed():
    result, _ = client_reply({"ok": False, "hermes_approval": True}, 409)
    assert not result.ok and result.hermes_approval and result.commit is None


def test_browser_fake_audio_is_one_utterance(monkeypatch):
    path = Path(__file__).parents[1] / "qa" / "browser_baseline.py"
    spec = importlib.util.spec_from_file_location("su_browser_baseline", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.shutil, "which", lambda _name: "/chrome")
    calls = []
    monkeypatch.setattr(module.subprocess, "Popen", lambda argv, **kw: calls.append(argv))
    module.launch_chrome("/tmp/isolated", "/tmp/known-speech.wav", 9446, True, [])
    assert "--use-file-for-fake-audio-capture=/tmp/known-speech.wav%noloop" in calls[0]


@pytest.mark.parametrize("late_cancel", [False, True])
def test_cli_worker_never_arms_an_unbound_or_cancelled_ack(late_cancel):
    from heads.session import SendResult
    from heads.voice_loop import VoiceFlow

    epoch = [0]
    entered, release = threading.Event(), threading.Event()
    arms, errors, events = [], [], []
    flow = VoiceFlow.__new__(VoiceFlow)
    flow._send_inflight = {}
    flow.ctrl = SimpleNamespace(
        invalidate_lane=lambda *_: epoch.__setitem__(0, epoch[0] + 1),
        epoch=lambda *_: epoch[0],
        note_event=lambda name, **kw: events.append((name, kw)),
        current_rt=lambda *_: "rt", open_round_trip=lambda *_: "rt")
    flow.audio = SimpleNamespace(cancel_speak=lambda *_: None,
                                 _err=lambda *a: errors.append(a))
    flow.pollers = {"cli": SimpleNamespace(arm=lambda commit: arms.append(commit))}
    flow.pane_for = lambda *_: "owned-pane"
    flow.set_status = lambda *_: None

    def send(*_):
        entered.set()
        assert release.wait(2)
        return SendResult(True, delivered=True, commit=(
            {"seq": 9, "text": "question", "at": 123.0} if late_cancel else None))

    flow.client = SimpleNamespace(send_turn=send)
    flow._send_cli("cli", "question")
    assert entered.wait(2)
    if late_cancel:
        epoch[0] += 1
    release.set()
    deadline = time.monotonic() + 2
    while flow._send_inflight and time.monotonic() < deadline:
        time.sleep(.01)
    assert not flow._send_inflight and not arms
    assert any(name == "sent" and (kw.get("cancelled") if late_cancel
                                  else kw.get("ok") is False)
               for name, kw in events)
    assert bool(errors) is (not late_cancel)


def test_local_sse_preserves_utf8_across_read_boundaries():
    from heads.backends import _sse_lines

    class Response:
        def __init__(self):
            self.parts = iter([b'data: {"text":"caf\xc3', b'\xa9 \xe2',
                               b'\x82\xac"}\n\n'])

        def read(self, _size):
            return next(self.parts, b"")

    assert list(_sse_lines(Response())) == ['{"text":"café €"}']


def test_progress_cannot_replace_the_first_recorded_final():
    from heads.transcript import LaneTranscript

    transcript = LaneTranscript("cli")
    transcript.note_reply("session", {"turn": 1, "text": "The real final.",
                                      "complete": True, "final": True})
    transcript.note_reply("session", {"turn": 1, "progress": "working note",
                                      "complete": False})
    reply = transcript.latest_reply("session")
    assert reply.text == "The real final." and reply.state == "complete"
    assert len(transcript.entries) == 1


@pytest.mark.parametrize("area,geometry,edge,expected", [
    ((0,0,1920,1080),(0,0,1920,1080),("bottom",38),(0,0,1920,1042)),
    ((0,0,1920,1042),(0,0,1920,1080),("bottom",38),(0,0,1920,1042)),
    ((1920,0,1280,800),(1920,0,1280,800),("bottom",40),(1920,0,1280,760)),
    ((0,0,1920,1080),(0,0,1920,1080),("top",38),(0,38,1920,1042)),
    ((0,0,1920,1080),(0,0,1920,1080),("left",38),(38,0,1882,1080)),
    ((0,0,1920,1080),(0,0,1920,1080),("right",38),(0,0,1882,1080)),
])
def test_auto_hidden_panel_cannot_cover_floating_controls(area,geometry,edge,expected):
    from heads.motion import Rect
    from heads.screens import reserve_panels
    assert reserve_panels(Rect(*area),Rect(*geometry),[edge]) == Rect(*expected)


def test_panel_geometry_tracks_monitor_and_ignores_invalid_rows():
    from heads.screens import panel_edges
    assert panel_edges(['1:0:bottom','2:1:left','broken','3:-1:top'],
                       ['1:38','2:40','3:10','broken']) == {
                           0:[('bottom',38)],1:[('left',40)]}


@pytest.mark.parametrize("rows,exit_code,minimum,expected", [
    (0,0,0,False),(1,1,0,False),(4,0,5,False),(5,0,5,True),(1,None,0,True)])
def test_measurement_driver_rejects_missing_or_failed_samples(rows,exit_code,minimum,expected):
    path = Path(__file__).parents[1] / "qa" / "output_onset.py"
    spec = importlib.util.spec_from_file_location("su_output_onset", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    doc = {"calibration":{"calibrated":True},"rows_with_valid_onset":rows,
           "summary":{"device_validity":{"valid":True}}}
    assert module.measurement_ok(doc,exit_code,minimum) is expected
