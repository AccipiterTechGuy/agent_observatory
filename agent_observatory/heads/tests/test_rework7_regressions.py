"""Focused regressions for operator-observed mic state and stale audio work."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)


def test_refused_ptt_release_clears_only_transient_error():
    from heads.audio import AudioEngine

    eng = AudioEngine.__new__(AudioEngine)
    eng._cap = None
    eng._ptt_started = 0.0
    lane = SimpleNamespace(voice_state="error", channel_on=False)
    eng.ctrl = SimpleNamespace(lanes={"cli": lane}, set_voice_state=lambda l, s:
                               setattr(lane, "voice_state", s))
    eng.ptt_up("cli")
    assert lane.voice_state == "idle"
    assert eng.capture_owner() is None


def test_cross_lane_channel_refusal_release_never_borrows_or_emits_timing():
    from heads.audio import AudioEngine

    eng = AudioEngine.__new__(AudioEngine)
    lane = SimpleNamespace(voice_state="idle", channel_on=False)
    eng._cap = {"owner": ("channel", "cli"), "samples": [b"\0" * 32000]}
    eng._ptt_started = 0.0
    eng._ptt_lane = None
    eng.ctrl = SimpleNamespace(lanes={"local_llm": lane})
    eng._lane_visible = lambda _lane: True
    eng.muted = lambda: False
    eng._err = lambda _lane, _code, _msg: setattr(lane, "voice_state", "error")
    eng._set_state = lambda _lane, state: setattr(lane, "voice_state", state)
    events, transmitted = [], []
    eng._note = lambda name, **kw: events.append((name, kw))
    eng._transmit = lambda *a, **kw: transmitted.append((a, kw))

    eng.ptt_down("local_llm")    # production busy guard refuses the press
    assert lane.voice_state == "error"
    eng.ptt_up("local_llm")      # release must only clear the local error
    assert lane.voice_state == "idle"
    assert eng.capture_owner() == ("channel", "cli")
    assert events == [] and transmitted == []


def test_same_lane_channel_borrow_requires_an_accepted_ptt_down():
    from heads.audio import AudioEngine

    eng = AudioEngine.__new__(AudioEngine)
    lane = SimpleNamespace(voice_state="listening", channel_on=True)
    eng._cap = {"owner": ("channel", "cli"), "samples": [b"\0" * 32000]}
    eng._ptt_started = 0.0
    eng._ptt_lane = None
    eng.ctrl = SimpleNamespace(lanes={"cli": lane})
    events, transmitted = [], []
    eng._note = lambda name, **kw: events.append((name, kw))
    eng._set_state = lambda _lane, state: setattr(lane, "voice_state", state)
    eng._transmit = lambda *a, **kw: transmitted.append((a, kw))

    eng.ptt_up("cli")
    assert events == [] and transmitted == []
    assert eng.capture_owner() == ("channel", "cli")


def test_accepted_same_lane_ptt_borrows_its_channel_tail():
    from heads.audio import AudioEngine

    eng = AudioEngine.__new__(AudioEngine)
    lane = SimpleNamespace(voice_state="listening", channel_on=True)
    eng._cap = {"owner": ("channel", "cli"), "samples": [b"\0" * 32000]}
    eng._ptt_started = 0.0
    eng._ptt_lane = None
    eng.ctrl = SimpleNamespace(
        lanes={"cli": lane}, invalidate_lane=lambda *_a, **_kw: None)
    eng.muted = lambda: False
    eng._lane_visible = lambda _lane: True
    eng.cancel_speak = lambda *_a, **_kw: None
    eng._safe_input_device = lambda: "qa-input"
    eng.input_is_test = True
    events, transmitted = [], []
    eng._note = lambda name, **kw: events.append((name, kw))
    eng._set_state = lambda _lane, state: setattr(lane, "voice_state", state)
    eng._transmit = lambda _lane, pcm: transmitted.append(pcm)

    eng.ptt_down("cli")
    assert eng._ptt_lane == "cli"
    eng._ptt_started = time.monotonic() - 0.25
    eng.ptt_up("cli")
    assert [name for name, _ in events] == ["ptt_down", "ptt_release", "speech_end"]
    assert transmitted and eng.capture_owner() == ("channel", "cli")
    assert eng._ptt_lane is None


def test_timing_journal_first_event_does_not_deadlock():
    from heads.timing import TimingJournal

    journal = TimingJournal()
    result = {}
    worker = threading.Thread(
        target=lambda: result.setdefault(
            "rid", journal.event("ptt_release", lane="local_llm")),
        daemon=True)
    worker.start()
    worker.join(0.3)
    assert not worker.is_alive(), "the first event must not recursively deadlock the journal lock"
    assert result["rid"]
    assert journal.current_rt("local_llm") == result["rid"]


def test_off_channel_error_is_not_painted_as_active_red_control():
    from heads.overlay import channel_appearance

    classes, tip = channel_appearance(False, "error")
    assert "state-error" not in classes
    assert "channel-on" not in classes
    assert "OFF" in tip and "Station" in tip


def test_old_speech_cleanup_cannot_clear_new_handle_or_mouth():
    from heads.audio import AudioEngine

    eng = AudioEngine.__new__(AudioEngine)
    new = {"cancel": threading.Event()}
    old = {"cancel": threading.Event()}
    eng._speaking = {"cli": new}
    eng.levels = {"output": 0.75}
    eng.ctrl = SimpleNamespace(set_agent_talking=lambda *_: pytest.fail(
        "old cleanup changed the current talking flag"),
        overlays={"cli": SimpleNamespace(set_mouth=lambda *_: pytest.fail(
            "old cleanup reset the current mouth"))}, lanes={"cli": SimpleNamespace()})
    eng._cleanup("cli", old, epoch=3, final=True)
    assert eng._speaking["cli"] is new
    assert eng.levels["output"] == 0.75


def test_worker_controller_updates_coalesce_and_touch_views_only_on_main(monkeypatch):
    from heads import controller as controller_module
    from heads.controller import Lane, StationController

    main_thread = threading.get_ident()
    queued = []
    monkeypatch.setattr(controller_module.GLib, "idle_add",
                        lambda cb, *args: queued.append((cb, args)) or len(queued))

    class Overlay:
        def __init__(self, lane):
            self.lane = lane
            self.calls = []

        def set_phase(self, value):
            self.calls.append(("phase", value, threading.get_ident()))

        def update_state(self):
            self.calls.append(("state", self.lane.voice_state,
                               threading.get_ident()))

    class Station:
        def __init__(self):
            self.calls = []

        def on_lane_state(self):
            self.calls.append(threading.get_ident())

    ctrl = StationController.__new__(StationController)
    ctrl._ui_thread_id = main_thread
    ctrl._ui_dispatch_lock = threading.Lock()
    ctrl._ui_pending = {}
    ctrl._ui_scheduled = set()
    ctrl.lanes = {"cli": Lane("cli")}
    ctrl.overlays = {"cli": Overlay(ctrl.lanes["cli"])}
    ctrl.station = Station()
    lane_callback_threads = []
    ctrl._on_lane_state = lambda: lane_callback_threads.append(
        threading.get_ident())

    def worker_updates():
        StationController.set_voice_state(ctrl, "cli", "recording")
        StationController.set_agent_talking(ctrl, "cli", True)
        StationController.set_voice_state(ctrl, "cli", "error")

    worker = threading.Thread(target=worker_updates, name="voice-state-test")
    worker.start()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert len(queued) == 1, "view refreshes must share one pending GTK idle"
    assert ctrl.overlays["cli"].calls == []
    assert ctrl.station.calls == []
    assert lane_callback_threads == []

    cb, args = queued.pop()
    assert cb(*args) is False
    assert ctrl.overlays["cli"].calls == [
        ("phase", "talking", main_thread),
        ("state", "error", main_thread),
    ]
    assert ctrl.station.calls == [main_thread]
    assert lane_callback_threads == [main_thread]


def test_session_switch_cancels_only_the_capture_for_that_lane():
    from heads.audio import AudioEngine

    class Controller:
        def __init__(self):
            self.lanes = {"cli": SimpleNamespace(voice_state="recording",
                                                   channel_on=False),
                          "local_llm": SimpleNamespace(voice_state="recording",
                                                        channel_on=False)}
            self.lines = []

        def current_rt(self, lane): return f"{lane}-old-turn"
        def note_event(self, name, **kw): self.lines.append((name, kw))
        def set_voice_state(self, lane, value):
            self.lanes[lane].voice_state = value
        def note_station_line(self, lane, message):
            self.lines.append(("station", lane, message))

    ctrl = Controller()
    eng = AudioEngine.__new__(AudioEngine)
    eng.ctrl = ctrl
    eng._cap = {"owner": ("ptt", "cli"), "samples": [b"old pane audio"]}
    eng._ptt_started = 10.0
    torn_down = []
    eng._teardown_capture = lambda: (torn_down.append("teardown"),
                                     setattr(eng, "_cap", None))
    eng._set_state = lambda lane, value: ctrl.set_voice_state(lane, value)
    assert eng.cancel_lane_capture("local_llm", "pane switched") is False
    assert eng.capture_owner() == ("ptt", "cli")
    assert eng.cancel_lane_capture("cli", "pane switched") is True
    assert eng.capture_owner() is None
    assert torn_down == ["teardown"]
    assert ctrl.lanes["cli"].voice_state == "idle"
    assert ctrl.lanes["local_llm"].voice_state == "recording"
    assert any(row[0] == "capture_cancelled" for row in ctrl.lines)
    assert any(row[0] == "station" and "discarded" in row[2]
               for row in ctrl.lines)


def test_local_final_during_mute_is_retained_but_never_spoken_after_unmute(monkeypatch):
    from heads import voice_loop
    from heads.voice_loop import VoiceFlow

    callbacks = []
    monkeypatch.setattr(voice_loop.GLib, "idle_add",
                        lambda cb, *args: callbacks.append((cb, args)) or len(callbacks))
    entered = threading.Event()
    release = threading.Event()
    saved = threading.Event()

    class Controller:
        def __init__(self):
            self.epoch_value = 0
            self.muted = False
            self.lanes = {"local_llm": SimpleNamespace(chat_session="",
                                                         pane_id="",
                                                         engine="", status="",
                                                         agent_phase="idle")}
            self.events = []
            self.reply = None

        def invalidate_lane(self, _lid, _why): self.epoch_value += 1
        def epoch(self, _lid): return self.epoch_value
        def current_rt(self, _lid): return ""
        def open_round_trip(self, _lid): return "local-rt-1"
        def set_lane_session(self, lane, sid):
            self.lanes[lane].chat_session = sid
        def session_for(self, lane):
            return self.lanes[lane].chat_session or f"{lane}:session"
        def note_event(self, name, **kw): self.events.append((name, kw))
        def note_context(self, *_a, **_kw): pass
        def set_lane_engine(self, lane, model): self.lanes[lane].engine = model
        def set_status(self, lane, text): self.lanes[lane].status = text
        def note_reply_from(self, _lane, reply):
            self.reply = reply
            saved.set()

    ctrl = Controller()
    flow = VoiceFlow.__new__(VoiceFlow)
    flow.ctrl = ctrl
    flow.client = object()
    flow.cfg = {"local": {"backend": "router", "model": "selected"},
                "router_base": "http://router"}
    flow.audio = SimpleNamespace(cancel_speak=lambda *_: None,
                                 _speaking={}, _err=lambda *_: None)
    flow._baker_hist = {}
    flow._baker_sid = {}
    flow._local_turn = {}
    flow._local_active_identity = {}
    flow._local_inflight = {}
    flow.set_status = lambda lane, text: ctrl.set_status(lane, text)
    flow.pane_for = lambda _lane: ""
    flow.tts_on = lambda _lane: not ctrl.muted
    flow.speak_lane_text = lambda *_: pytest.fail("muted/stale local answer was spoken")

    def real_stream(*_a, **_kw):
        yield {"type": "route", "ready": True, "backend": "router",
               "model": "selected", "display": "selected"}
        entered.set()
        assert release.wait(2)
        yield {"type": "meta", "model": "selected"}
        yield {"type": "delta", "text": "The live local reply is retained."}

    monkeypatch.setattr(voice_loop.backends, "stream_local_chat", real_stream)
    flow._send_local_llm("local_llm", "a committed question", {"rt_id": "local-rt-1"})
    assert entered.wait(2)
    ctrl.muted = True
    ctrl.epoch_value += 1                # same boundary used by mute/hide
    release.set()
    assert saved.wait(3), "the completed answer must enter history during mute"
    end = time.monotonic() + 2
    while flow._local_inflight and time.monotonic() < end:
        time.sleep(0.01)
    assert ctrl.reply and ctrl.reply["text"] == "The live local reply is retained."
    assert flow._baker_hist["local_llm"][-1] == {
        "role": "assistant", "content": "The live local reply is retained."}
    assert callbacks, "speech callback should be queued with the pre-mute epoch"
    cb, args = callbacks.pop()
    assert cb(*args) is False
    ctrl.muted = False
    assert flow.speak_queued_reply("local_llm", "The live local reply is retained.",
                                   1, "", ctrl.session_for("local_llm"),
                                   expected_local_turn=flow._local_active_identity["local_llm"]) is False


def test_explicit_stop_invalidates_late_local_generation(monkeypatch):
    from heads import voice_loop
    from heads.voice_loop import VoiceFlow

    entered = threading.Event()
    release = threading.Event()
    stream_closed = threading.Event()

    class Controller:
        def __init__(self):
            self.epoch_value = 4
            self.lanes = {"local_llm": SimpleNamespace(chat_session="",
                                                         pane_id="",
                                                         engine="", status="",
                                                         agent_phase="idle")}
            self.events = []
            self.replies = []
            self.statuses = []

        def invalidate_lane(self, _lid, _why): self.epoch_value += 1
        def epoch(self, _lid): return self.epoch_value
        def current_rt(self, _lid): return "local-rt-stop"
        def open_round_trip(self, _lid): return "local-rt-stop"
        def set_lane_session(self, lane, sid):
            self.lanes[lane].chat_session = sid
        def session_for(self, lane):
            return self.lanes[lane].chat_session or f"{lane}:session"
        def note_event(self, name, **kw): self.events.append((name, kw))
        def note_context(self, *_a, **_kw): pass
        def set_lane_engine(self, lane, model): self.lanes[lane].engine = model
        def note_reply_from(self, _lane, reply): self.replies.append(reply)

    ctrl = Controller()
    flow = VoiceFlow.__new__(VoiceFlow)
    flow.ctrl = ctrl
    flow.client = object()
    flow.cfg = {"local": {"backend": "router", "model": "selected"},
                "router_base": "http://router"}
    flow.audio = SimpleNamespace(cancel_speak=lambda *_: None,
                                 cancel_lane_capture=lambda *_: False,
                                 _speaking={}, _err=lambda *_: None)
    flow._baker_hist = {}
    flow._baker_sid = {}
    flow._local_turn = {}
    flow._local_active_identity = {}
    flow._local_inflight = {}
    flow.set_status = lambda _lane, text: ctrl.statuses.append(text)
    flow.pane_for = lambda _lane: ""
    flow.tts_on = lambda _lane: True
    flow.speak_lane_text = lambda *_: pytest.fail("stopped generation was spoken")

    def delayed_real_boundary(*_a, **_kw):
        try:
            yield {"type": "route", "ready": True, "backend": "router",
                   "model": "selected", "display": "selected"}
            entered.set()
            assert release.wait(2)
            yield {"type": "meta", "model": "selected"}
            yield {"type": "delta", "text": "This late answer must be discarded."}
        finally:
            stream_closed.set()

    monkeypatch.setattr(voice_loop.backends, "stream_local_chat", delayed_real_boundary)
    flow._send_local_llm("local_llm", "cancel this question", {"rt_id": "local-rt-stop"})
    assert entered.wait(2)
    flow.cancel_native_lane("local_llm", "Station stop")
    assert flow._local_active_identity == {}
    assert flow._local_inflight == {}
    release.set()
    assert stream_closed.wait(3), "the delayed stream should close after observing cancellation"
    assert not ctrl.replies
    assert not flow._baker_hist.get("local_llm")
    assert not any("replied" in status for status in ctrl.statuses)


def test_channel_hotkey_toggles_once_per_physical_hold(monkeypatch):
    from heads import hotkeys

    scheduled = []
    monkeypatch.setattr(hotkeys.GLib, "timeout_add",
                        lambda ms, cb: scheduled.append((ms, cb)) or 42)
    calls = []

    class Cfg:
        def lane(self, _lane): return {"visible": True}

    class Controller:
        cfg = Cfg()
        last_lane_touched = "cli"

        def channel_clicked(self, lane): calls.append(lane)

    mgr = hotkeys.HotkeyManager.__new__(hotkeys.HotkeyManager)
    mgr.cfg = {"hotkeys": {"channel": {"enabled": True,
                                        "target": "cli",
                                        "accel": "<Ctrl><Alt>v"}}}
    mgr.ctrl = Controller()
    mgr._await_release = {}
    mgr._channel_held = None
    mgr._channel_poll_src = None
    mgr._last_press_at = 0.0
    mgr.max_hold_s = 15.0
    mgr._parse = lambda _a: {"keycode": 55, "mods": ["control", "mod1"]}
    down = [True]
    mgr._combo_down = lambda _spec: down[0]
    mgr.on_status = lambda *_a: None

    mgr._on_press_inner("channel")
    assert calls == ["cli"]
    assert scheduled and scheduled[-1][0] == 30
    mgr._last_press_at -= 5
    mgr._on_press_inner("channel")          # X autorepeat callback while held
    assert calls == ["cli"], "one physical hold must issue exactly one toggle"
    assert mgr._poll_channel_release() is True
    down[0] = False                         # physical key/modifier release
    assert mgr._poll_channel_release() is False
    assert mgr._channel_held is None

    mgr._last_press_at -= 5
    mgr._on_press_inner("channel")          # a new physical press is accepted
    assert calls == ["cli", "cli"]


@pytest.mark.parametrize("initially_unreadable", [False, True])
def test_ptt_watchdog_latches_autorepeat_until_observed_keyup(
        monkeypatch, initially_unreadable):
    """A forced 15 s end cannot let X autorepeat reopen PTT while the original
    shortcut remains down. An unreadable X keymap is conservatively still held
    and remains latched until a later poll proves release."""
    from heads import hotkeys

    scheduled = []
    monkeypatch.setattr(
        hotkeys.GLib, "timeout_add",
        lambda ms, cb: scheduled.append((ms, cb)) or (40 + len(scheduled)))
    monkeypatch.setattr(hotkeys.GLib, "source_remove", lambda _source: None)
    now = [100.0]
    monkeypatch.setattr(hotkeys.time, "monotonic", lambda: now[0])

    keycode = 55
    spec = {"keycode": keycode, "mods": []}
    down = [True]
    readable = [not initially_unreadable]

    class LaneCfg:
        def lane(self, _lane): return {"visible": True}

    class Controller:
        cfg = LaneCfg()
        last_lane_touched = "cli"

        def __init__(self): self.calls = []
        def ptt_down(self, lane, origin="button"):
            self.calls.append(("down", lane, origin))
        def ptt_up(self, lane): self.calls.append(("up", lane))

    mgr = hotkeys.HotkeyManager.__new__(hotkeys.HotkeyManager)
    mgr.cfg = {"hotkeys": {"ptt": {"enabled": True, "target": "cli",
                                     "accel": "<Ctrl><Alt>p"}}}
    mgr.ctrl = Controller()
    mgr._held = {"name": "ptt", "lane": "cli", "spec": spec,
                 "t0": now[0] - 16}
    mgr._await_release = {}
    mgr._await_poll_srcs = {}
    mgr._last_press_at = now[0] - 5
    mgr._poll_src = 39
    mgr.max_hold_s = 15.0
    mgr._parse = lambda _accel: spec
    mgr._state_bits = lambda: (
        [] if not readable[0] else
        ([0] * (keycode // 8 + 1)))
    mgr._key_down = lambda bits, code: (
        bool(down[0]) if bits and code == keycode else False)
    mgr.on_status = lambda *_args: None

    assert mgr._poll_release() is False
    assert mgr.ctrl.calls == [("up", "cli")]
    assert mgr.pending_release_latch("ptt")
    assert scheduled and scheduled[-1][0] == 30
    release_watch = scheduled[-1][1]

    # Repeated accelerator callbacks well after the 15 s watchdog must not
    # begin another capture, including when query_keymap has failed.
    now[0] = 116.0
    mgr._on_press_inner("ptt")
    assert mgr.ctrl.calls == [("up", "cli")]
    assert mgr.pending_release_latch("ptt")
    assert release_watch() is True

    # Once the map is readable and reports key-up, the latch clears; a later
    # physical press is accepted normally.
    readable[0] = True
    down[0] = False
    now[0] = 117.0
    assert release_watch() is False
    assert not mgr.pending_release_latch("ptt")
    down[0] = True
    now[0] = 118.0
    mgr._on_press_inner("ptt")
    assert mgr.ctrl.calls[-1] == ("down", "cli", "key")


def test_hotkey_channel_refuses_hidden_lane_without_toggling(monkeypatch):
    from heads import hotkeys

    calls, statuses = [], []
    class Cfg:
        def lane(self, _lane): return {"visible": False}
    class Controller:
        cfg = Cfg()
        last_lane_touched = "cli"
        def channel_clicked(self, lane): calls.append(lane)

    mgr = hotkeys.HotkeyManager.__new__(hotkeys.HotkeyManager)
    mgr.cfg = {"hotkeys": {"channel": {"enabled": True,
                                        "target": "cli",
                                        "accel": "<Ctrl><Alt>v"}}}
    mgr.ctrl = Controller()
    mgr._await_release = {}
    mgr._last_press_at = 0.0
    mgr.max_hold_s = 15.0
    mgr._parse = lambda _a: {"keycode": 55, "mods": ["control", "mod1"]}
    mgr.on_status = lambda name, msg: statuses.append((name, msg))
    mgr._on_press_inner("channel")
    assert calls == []
    assert statuses and "hidden" in statuses[-1][1]
    assert getattr(mgr, "_channel_held", None) is None


def test_queued_agent_reply_is_rejected_after_epoch_change(monkeypatch):
    from heads import voice_loop
    from heads.voice_loop import ReplyPoller, VoiceFlow

    callbacks = []
    monkeypatch.setattr(voice_loop.GLib, "idle_add",
                        lambda cb: callbacks.append(cb) or len(callbacks))

    class Controller:
        def __init__(self):
            self.epoch_value = 7
            self.lanes = {"cli": SimpleNamespace(pane_id="pane-A", chat_session="")}
            self.cfg = SimpleNamespace(lane=lambda _lid: {"visible": True})
            self.events = []

        def epoch(self, _lid): return self.epoch_value
        def session_for(self, _lid): return "pane-A"
        def note_context(self, *_a, **_kw): pass
        def note_event(self, name, **kw): self.events.append((name, kw))
        def current_rt(self, _lid): return "cli-rt"
        def note_spoken(self, *_a): pass

    class Client:
        def latest_reply(self, _pid):
            return {"ok": True, "text": "A real committed reply.",
                    "complete": True, "final": True, "role": "assistant",
                    "turn": 41, "input_seq": 9, "hash": "hash-41",
                    "covered": True, "source": "test-live"}

    ctrl = Controller()
    flow = VoiceFlow.__new__(VoiceFlow)
    flow.ctrl, flow.client = ctrl, Client()
    flow.pollers = {}
    flow.tts_on = lambda _lid: True
    flow.mic_listening = lambda _lid: False
    flow.lane_speaking = lambda _lid: False
    flow.show_reply = lambda *_: None
    spoke = []
    flow.speak_lane_text = lambda lid, text: spoke.append((lid, text)) or False
    p = ReplyPoller("cli", flow)
    p.baselined = True
    p.arm({"seq": 9, "text": "question", "at": 1.0, "floor": "0",
           "rt_id": "cli-rt"})
    flow.pollers["cli"] = p

    p.poll_once()
    assert callbacks, "a matching committed final should queue speech"
    ctrl.epoch_value += 1       # mute/hide/session switch before GTK idle runs
    assert callbacks[0]() is False
    assert spoke == [], "the queued reply must not cross the cancellation epoch"


def test_auto_model_choice_honors_exact_selected_model(monkeypatch):
    from heads import backends

    models = [
        {"id": "active-model", "route": "active-model", "title": "Active",
         "state": "running"},
        {"id": "selected-model", "route": "selected-model", "title": "Chosen",
         "state": "running"},
        {"id": "stopped-model", "route": "stopped-model", "title": "Stopped",
         "state": "stopped"},
    ]
    monkeypatch.setattr(backends, "router_models", lambda *_a, **_kw: {
        "ok": True, "models": models, "running": ["active-model", "selected-model"],
        "active": "active-model"})
    monkeypatch.setattr(backends, "lab_ping", lambda *_a, **_kw: {
        "ok": True, "ready": True, "model": "lab-model"})

    chosen = backends.resolve("http://router", "http://obs",
                               {"backend": "auto", "model": "selected-model"})
    assert chosen["ready"] and chosen["backend"] == "router"
    assert chosen["model"] == "selected-model"

    stopped = backends.resolve("http://router", "http://obs",
                               {"backend": "auto", "model": "stopped-model"})
    assert not stopped["ready"] and "stopped" in stopped["reason"]
    assert stopped["backend"] == "router"

    unknown = backends.resolve("http://router", "http://obs",
                               {"backend": "auto", "model": "not-advertised"})
    assert not unknown["ready"] and "not a model" in unknown["reason"]
    assert "unknown model" in unknown["display"]

    auto = backends.resolve("http://router", "http://obs",
                            {"backend": "auto", "model": ""})
    assert auto["ready"] and auto["backend"] == "router"
    assert auto["model"] == "default"


def test_router_resolves_exact_canonical_id_before_active_alias_route(monkeypatch):
    from heads import backends

    # Router's real listing shape: active alias comes first and shares its
    # route with the canonical model selected by the operator.
    models = [
        {"id": "default", "route": "xolotl", "title": "",
         "state": "active-alias"},
        {"id": "xolotl-deepseek-v41-1017", "route": "xolotl",
         "title": "Xolotl DeepSeek V4.1", "state": "running"},
        {"id": "xolotl", "route": "xolotl-deepseek-v41-1017",
         "title": "Xolotl route", "state": "route"},
        {"id": "stopped-model", "route": "stopped-route",
         "title": "Stopped", "state": "stopped"},
        {"id": "stopped-alias", "route": "stopped-route",
         "title": "Stopped route alias", "state": "active-alias"},
        {"id": "broken-alias", "route": "missing-canonical",
         "title": "Broken route", "state": "route"},
        {"id": "cycle-a", "route": "cycle-b",
         "title": "Cycle A", "state": "route"},
        {"id": "cycle-b", "route": "cycle-a",
         "title": "Cycle B", "state": "route"},
    ]
    monkeypatch.setattr(backends, "router_models", lambda *_a, **_kw: {
        "ok": True, "models": models,
        "running": ["xolotl-deepseek-v41-1017"], "active": "xolotl"})
    monkeypatch.setattr(backends, "lab_ping", lambda *_a, **_kw: {
        "ok": True, "ready": True, "model": "lab-model"})

    for backend in ("router", "auto"):
        exact = backends.resolve(
            "http://router", "http://obs",
            {"backend": backend, "model": "xolotl-deepseek-v41-1017"})
        assert exact["ready"] and exact["backend"] == "router", exact
        assert exact["model"] == "xolotl-deepseek-v41-1017", exact

    # Route aliases also resolve to the running canonical row, while an exact
    # stopped id remains stopped even though a first-row alias shares its route.
    route_alias = backends.resolve(
        "http://router", "http://obs",
        {"backend": "auto", "model": "xolotl"})
    assert route_alias["ready"] and route_alias["model"] == "xolotl-deepseek-v41-1017"
    # A real state=route row is also a selectable alias and must resolve to
    # the canonical running row rather than appearing stopped itself.
    named_route_alias = backends.resolve(
        "http://router", "http://obs",
        {"backend": "router", "model": "xolotl"})
    assert named_route_alias["ready"]
    assert named_route_alias["model"] == "xolotl-deepseek-v41-1017"
    stopped = backends.resolve(
        "http://router", "http://obs",
        {"backend": "router", "model": "stopped-model"})
    assert not stopped["ready"] and "stopped" in stopped["reason"]
    broken = backends.resolve(
        "http://router", "http://obs",
        {"backend": "router", "model": "broken-alias"})
    assert not broken["ready"] and "no canonical model row" in broken["reason"]
    assert "unavailable" in broken["display"]
    cyclic = backends.resolve(
        "http://router", "http://obs",
        {"backend": "router", "model": "cycle-a"})
    assert not cyclic["ready"] and "no canonical model row" in cyclic["reason"]

    auto = backends.resolve("http://router", "http://obs",
                            {"backend": "auto", "model": ""})
    assert auto["ready"] and auto["model"] == "default"
    assert "xolotl-deepseek-v41-1017" in auto["display"]


def test_request_drain_calibration_interval_contains_delayed_tone_start():
    from heads.qa.onset_probe import origin_from_request_drain

    # Controlled paplay wrapper: request at 20.0, 300 ms launch delay, a 60 ms
    # tone and return after drain at 20.36. The true capture origin is 20.0.
    got = origin_from_request_drain(
        request_wall=20.0, request_mono=10.0,
        drain_wall=20.36, drain_mono=10.36,
        tone_sample_index=4800, rate=16000, tone_ms=60,
        window_ms=30, output_slack_s=0.03)
    assert got["uncertainty_s"] > 0.18
    assert got["origin_low_wall"] <= 20.0 <= got["origin_high_wall"]
    assert got["request_drain_s"] == pytest.approx(0.36)
    assert got["tone_onset_bracket_high_wall"] == pytest.approx(20.30)

    with pytest.raises(ValueError, match="discontinuity"):
        origin_from_request_drain(
            request_wall=20.0, request_mono=10.0,
            drain_wall=20.38, drain_mono=10.36,
            tone_sample_index=4800, rate=16000, tone_ms=60)


def test_timing_report_never_claims_target_from_center_without_upper_bound():
    from heads.qa.report_timing import evaluate_audible_target

    rows = [
        {"rt_id": "warm-1"},
        {"rt_id": "warm-2"},
    ]
    onset = {
        "warm-1": {
            "device_agreement": "measured",
            "final_ready_to_first_audible_device_s": 0.42,
            "final_ready_to_first_audible_device_low_s": 0.38,
            "final_ready_to_first_audible_device_high_s": 0.47,
        },
        # Legacy rows only have a center. It is not a conservative bound.
        "warm-2": {
            "device_agreement": "measured",
            "final_ready_to_first_audible_device_s": 0.30,
        },
    }
    got = evaluate_audible_target(
        rows, onset, 1.5, 2.0,
        calibration_valid=True, device_validity=True)
    assert got["status"] == "UNPROVEN"
    assert got["n"] == 1 and got["total"] == 2
    assert got["missing"] == ["warm-2"]

    complete = dict(onset)
    complete["warm-2"] = {
        "device_agreement": "measured",
        "final_ready_to_first_audible_device_s": 0.30,
        "final_ready_to_first_audible_device_low_s": 0.27,
        "final_ready_to_first_audible_device_high_s": 0.35,
    }
    good = evaluate_audible_target(
        rows, complete, 1.5, 2.0,
        calibration_valid=True, device_validity=True)
    assert good["status"] == "MET"
    assert good["n"] == 2 and good["median"] == pytest.approx(0.41)


def test_timing_report_requires_valid_calibration_and_monitored_device():
    from heads.qa.report_timing import evaluate_audible_target

    rows = [{"rt_id": "warm-1"}]
    onset = {"warm-1": {
        "device_agreement": "measured",
        "final_ready_to_first_audible_device_s": 0.42,
        "final_ready_to_first_audible_device_low_s": 0.38,
        "final_ready_to_first_audible_device_high_s": 0.47,
    }}
    for calibration_valid, device_validity in ((False, True), (True, None),
                                                 (True, False)):
        got = evaluate_audible_target(
            rows, onset, 1.5, 2.0,
            calibration_valid=calibration_valid,
            device_validity=device_validity)
        assert got["status"] == "UNPROVEN"
        assert got["n"] == 1


def test_station_checkbutton_click_map_anchors_to_visible_label():
    from heads.station import control_map_anchor

    class Label:
        def get_visible(self): return True

    label = Label()

    class CheckButton:
        def get_child(self): return label

    check = CheckButton()
    assert control_map_anchor(check, CheckButton) is label

    class HiddenCheckButton(CheckButton):
        class HiddenLabel:
            def get_visible(self): return False
        def get_child(self): return self.HiddenLabel()

    hidden = HiddenCheckButton()
    assert control_map_anchor(hidden, CheckButton) is hidden


def test_station_control_map_publisher_debounces_layout_signals(monkeypatch):
    from heads import station as station_module
    from heads.station import StationWindow, station_map_signature

    queued = []
    removed = []
    def add(delay, callback):
        queued.append((delay, callback))
        return len(queued)
    monkeypatch.setattr(station_module.GLib, "timeout_add", add)
    monkeypatch.setattr(station_module.GLib, "source_remove", removed.append)
    dirty_calls = []
    fake = SimpleNamespace(_visible=True, _map_publish_source=0,
                           _map_force_pending=False, _map_dirty=False,
                           _log_control_map=lambda: False)
    def mark_dirty():
        if not fake._map_dirty:
            fake._map_dirty = True
            dirty_calls.append(True)
    fake._mark_control_map_dirty = mark_dirty

    # Initial placement, then configure/size-allocate/scroll callbacks coalesce
    # into one post-layout publication instead of leaving a one-shot old map.
    StationWindow._schedule_control_map(fake, delay_ms=700, force=True)
    assert queued[-1][0] == 700 and fake._map_force_pending
    StationWindow._schedule_control_map(fake, object())
    assert removed == [1] and queued[-1][0] == 150
    assert len(dirty_calls) == 1, "pending layout invalidates the old map immediately"

    base = {"_window": [284, 192, 1120, 760], "cli.chan_btn": [346, 640],
            "second_chk": [828, 220]}
    moved = {**base, "_window": [102, 129, 1120, 760]}
    reflowed = {**base, "cli.chan_btn": [346, 710], "second_chk": [882, 220]}
    scrolled = {**base, "cli.chan_btn": [346, 490]}
    sig = station_map_signature(base)
    assert len({sig, station_map_signature(moved),
                station_map_signature(reflowed),
                station_map_signature(scrolled)}) == 4


def test_combo_shrink_applies_renderer_and_widget_constraints():
    from heads.station import _shrink_combo, Pango

    class Cell:
        def __init__(self): self.props = {}
        def set_property(self, key, value): self.props[key] = value

    class Combo:
        def __init__(self): self.cell = Cell(); self.size = None; self.expand = None
        def get_cells(self): return [self.cell]
        def set_size_request(self, w, h): self.size = (w, h)
        def set_hexpand(self, value): self.expand = value
        def set_tooltip_text(self, value): self.tooltip = value

    combo = Combo()
    _shrink_combo(combo, 14)
    assert combo.cell.props == {
        "ellipsize": Pango.EllipsizeMode.END,
        "width-chars": 1,
        "max-width-chars": 14,
    }
    assert combo.size == (112, -1) and combo.expand is True


def test_battery_capture_ownership_uses_verified_instance_pid(monkeypatch):
    import json
    from heads.qa import live_battery

    owner = {"pid": 424556, "cmdline": ["python3", "/tmp/native_inspector.py"],
             "lock_path": "/qa/state/heads/instance.lock"}
    monkeypatch.setattr(live_battery, "_APP_OWNER_IDENTITY", None)
    monkeypatch.setattr(live_battery, "app_instance_identity", lambda: owner)
    streams = [
        {"index": 8, "properties": {"application.process.id": "424556",
                                     "application.name": "native_inspector.py"}},
        {"index": 9, "properties": {"application.process.id": "777",
                                     "application.name": "desktop head unrelated monitor recorder"}},
    ]
    calls = []
    monkeypatch.setattr(live_battery.subprocess, "run", lambda *a, **kw: (
        calls.append((a, kw)) or SimpleNamespace(stdout=json.dumps(streams))))
    assert live_battery.held_capture_count() == 1
    assert calls[0][0][0] == ["pactl", "-f", "json", "list", "source-outputs"]

    # An unowned stream lacking process identity prevents a false zero/PASS.
    streams.append({"index": 10, "properties": {"application.name": "unknown"}})
    assert live_battery.held_capture_count() == -1


def test_battery_instance_lock_accepts_the_heads_app_and_observer_only(tmp_path, monkeypatch):
    from heads.qa import live_battery

    state = tmp_path / "state"
    proc = tmp_path / "proc"
    pid = 424556
    (state / "heads").mkdir(parents=True)
    (state / "heads" / "instance.lock").write_text(str(pid), encoding="utf-8")
    pdir = proc / str(pid)
    pdir.mkdir(parents=True)
    (pdir / "cmdline").write_bytes(b"/usr/bin/python3\0/tmp/native_inspector.py\0--observe\0")
    (pdir / "stat").write_text(f"{pid} (python3) S 1 2 3\n", encoding="utf-8")
    monkeypatch.setattr(live_battery, "state_dir", lambda: str(state / "heads"))
    monkeypatch.setattr(live_battery, "PROC_ROOT", str(proc))
    owner = live_battery.app_instance_identity()
    assert (owner and owner["pid"] == pid
            and any("native_inspector.py" in arg for arg in owner["cmdline"]))

    (pdir / "cmdline").write_bytes(b"/usr/bin/python3\0/tmp/unrelated.py\0")
    assert live_battery.app_instance_identity() is None


def test_browser_baseline_uses_page_latest_reply_receipt_not_external_poll_time():
    from heads.qa import browser_baseline as bb

    source = bb.reply_receipt_hook_script("pane/with space")
    assert "window.fetch = function(input, init)" in source
    assert "originalFetch.apply(this, arguments)" in source
    assert "response.clone()" in source and "return response;" in source
    assert "/latest_reply" in source and "Date.now() / 1000" in source
    assert "stable_reads" in source and "settled" in source
    assert "typeof d.final === 'boolean' ? d.final : null" in source

    # An identical answer on a later turn is a new committed reply even though
    # its content hash is unchanged.
    repeated = {"turn": "t2", "hash": "same", "role": "assistant",
                "text": "OK.", "complete": True}
    assert bb.fresh_committed_reply(repeated, "t1", "same")
    assert not bb.fresh_committed_reply(repeated, "t2", "same")
    assert not bb.fresh_committed_reply({**repeated, "role": "user"}, "t1", "same")

    receipt = {"turn": "t2", "hash": "same", "role": "assistant",
              "complete": True, "final": None, "stable_reads": 2,
              "settled": True, "wall": 10.0}
    assert bb.matching_browser_final_receipt(
        [receipt], repeated, "t1", "same", press_wall=9.0) is receipt
    assert bb.matching_browser_final_receipt(
        [{**receipt, "settled": False}], repeated, "t1", "same",
        press_wall=9.0) is None
    assert bb.matching_browser_final_receipt(
        [receipt], repeated, "t1", "same", press_wall=11.0) is None
    assert bb.matching_browser_final_receipt(
        [{**receipt, "hash": "other"}], repeated, "t1", "same",
        press_wall=9.0) is None


def test_desktop_tts_uses_concrete_default_voice_and_case_insensitive_engine_header(monkeypatch):
    import json
    from heads import controller as controller_module
    from heads.controller import StationController
    from heads.audio import (pinned_tts_payload, resolve_tts_identity,
                                   response_header, tts_engine_matches)

    class Reply:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_a): return False
        def read(self):
            return json.dumps({"engines": {"kokoro": {"default": "af_heart"}}}).encode()

    requested = []
    def urlopen(req, timeout=0):
        requested.append((getattr(req, "full_url", req), timeout))
        return Reply()
    monkeypatch.setattr(controller_module.urllib.request, "urlopen", urlopen)

    ctrl = StationController.__new__(StationController)
    ctrl.cfg = {"sidecar_base": "http://sidecar"}
    assert ctrl.sidecar_voice_id("kokoro") == "af_heart"
    assert ctrl.sidecar_voice("kokoro") == "af_heart (sidecar default for kokoro)"
    assert requested[0][0] == "http://sidecar/tts_catalog"

    engine, voice = resolve_tts_identity("KOKORO", "", ctrl.sidecar_voice_id("kokoro"))
    assert (engine, voice) == ("kokoro", "af_heart")
    assert pinned_tts_payload("hello", "cli", engine, voice) == {
        "text": "hello", "lane": "cli", "engine": "kokoro", "voice": "af_heart"}

    # urllib's header mapping may preserve the server's lowercase spelling.
    headers = {"x-tts-engine": "Kokoro"}
    assert response_header(headers, "X-TTS-Engine") == "Kokoro"
    assert tts_engine_matches(headers, "kokoro")
    assert not tts_engine_matches({"x-tts-engine": "chatterbox"}, "kokoro")
    assert not tts_engine_matches({}, "kokoro")

    # If the catalogue is unavailable, the same engine's live health response
    # can establish its exact voice. Never substitute a hardcoded default or
    # accept another engine's voice as identity.
    class HealthReply(Reply):
        def __init__(self, engine, voice):
            self.engine, self.voice = engine, voice
        def read(self):
            return json.dumps({"engine": self.engine, "voice": self.voice}).encode()
    def unavailable_catalog_then_health(req, timeout=0):
        url = getattr(req, "full_url", req)
        if str(url).endswith("/tts_catalog"):
            raise OSError("catalog unavailable")
        return HealthReply("kokoro", "live-kokoro-voice")
    monkeypatch.setattr(controller_module.urllib.request, "urlopen",
                        unavailable_catalog_then_health)
    live = StationController.__new__(StationController)
    live.cfg = {"sidecar_base": "http://sidecar"}
    assert live.sidecar_voice_id("kokoro") == "live-kokoro-voice"

    # An unknown default is not cached as a permanent failure: an unrelated
    # engine's health voice is rejected, then a recovered catalog can supply
    # the selected engine's exact default on the next round trip.
    class EmptyCatalog(Reply):
        def read(self): return b'{"engines":{"chatterbox":{"default":""}}}'
    class RecoveredCatalog(Reply):
        def read(self): return b'{"engines":{"chatterbox":{"default":"voice-x"}}}'
    catalog_calls = 0
    def recover_by_catalog(req, timeout=0):
        nonlocal catalog_calls
        url = getattr(req, "full_url", req)
        if str(url).endswith("/tts_catalog"):
            catalog_calls += 1
            return EmptyCatalog() if catalog_calls == 1 else RecoveredCatalog()
        return HealthReply("kokoro", "wrong-engine-voice")
    monkeypatch.setattr(controller_module.urllib.request, "urlopen", recover_by_catalog)
    retry = StationController.__new__(StationController)
    retry.cfg = {"sidecar_base": "http://sidecar"}
    assert retry.sidecar_voice_id("chatterbox") == ""
    assert retry.sidecar_voice_id("chatterbox") == "voice-x"


def test_feed_keeps_observatory_heads_when_only_sidecar_health_fails(monkeypatch):
    from heads import controller as controller_module
    from heads.controller import Lane, StationController

    class StopAfterOne:
        def __init__(self): self.calls = 0
        def is_set(self):
            self.calls += 1
            return self.calls > 1

    calls = []
    def get_json(url, timeout=5.0):
        calls.append(url)
        if url.endswith("/api/heads/assignments"):
            return {"ok": True, "heads": [], "assignments": {}}
        if url.endswith("/api/heads/sessions"):
            return {"terminals": []}
        if url.endswith("/tts_health"):
            raise OSError("isolated sidecar outage")
        raise AssertionError(url)

    monkeypatch.setattr(controller_module, "_get_json", get_json)
    monkeypatch.setattr(controller_module.time, "sleep", lambda _s: None)
    dispatched = []
    ctrl = StationController.__new__(StationController)
    ctrl.cfg = {"observatory_base": "http://obs", "sidecar_base": "http://side"}
    ctrl._stop = StopAfterOne()
    ctrl.services_ok = {"observatory": None, "sidecar": None}
    ctrl.dispatch_ui = lambda key, *args: dispatched.append((key, args))
    ctrl._apply_feed = lambda *args: None
    ctrl._apply_service_states = lambda: None
    ctrl._feed_loop()

    assert calls == ["http://obs/api/heads/assignments", "http://obs/api/heads/sessions",
                     "http://side/tts_health"]
    assert ctrl.services_ok == {"observatory": True, "sidecar": False}
    assert dispatched and dispatched[0][0] == "feed"
    assert dispatched[0][1][3] == {}

    class Cfg(dict):
        def lane(self, _lid): return {"pane_id": ""}

    ctrl = StationController.__new__(StationController)
    ctrl.cfg = Cfg()
    ctrl.lanes = {"cli": Lane("cli"), "local_llm": Lane("local_llm")}
    ctrl.overlays = {}
    ctrl.tts_active_engine = "kokoro"
    ctrl.refresh_views = lambda: None
    fresh_heads = {"assignments": {"cli": "head-a"},
                   "heads": [{"slug": "head-a", "name": "A",
                              "voices": {"kokoro": "af_bella"}}]}
    ctrl._apply_feed(fresh_heads, {"terminals": []}, {})
    assert ctrl.tts_active_engine == "kokoro"
    assert ctrl.lanes["cli"].head_name == "A"
    assert ctrl.lanes["cli"].voice == "af_bella"


def test_live_battery_refuses_channel_cleanup_when_capture_query_fails(monkeypatch):
    from heads.qa import live_battery

    monkeypatch.setattr(live_battery, "held_capture_count", lambda: -1)
    monkeypatch.setattr(live_battery, "drive", lambda *a, **kw: pytest.fail(
        "uncertain capture ownership must not toggle a channel"))
    result = live_battery.ensure_channel_off("local_llm")
    assert result["channel_clear"] is False
    assert result["cleanup_lane"] == "local_llm"
    assert "cannot inspect" in result["error"]


def test_monitor_stop_only_kills_owned_keepalive_process():
    from heads.qa.onset_probe import CalibratedMonitor

    mon = CalibratedMonitor("unused")
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)",
         "paplay /tmp/unrelated/silent.wav"], start_new_session=True)
    owned = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             start_new_session=True)
    mon._ka_proc = owned
    mon._ka_stop = threading.Event()
    try:
        mon.stop()
        assert owned.poll() is not None, "the QA-owned child process group must stop"
        assert unrelated.poll() is None, "unrelated paplay-like process must survive"
    finally:
        if unrelated.poll() is None:
            unrelated.terminate()
            unrelated.wait(timeout=3)


def _unavailable_ctrl():
    from heads.controller import Lane, StationController

    class Cfg(dict):
        def lane(self, _lid): return {"pane_id": ""}

    ctrl = StationController.__new__(StationController)
    ctrl.cfg = Cfg()
    ctrl.lanes = {"cli": Lane("cli"), "local_llm": Lane("local_llm")}
    ctrl.overlays = {}
    ctrl.tts_active_engine = ""
    ctrl.refresh_views = lambda: None
    ctrl.dispatch_ui = lambda *a: None
    cancels = []
    ctrl.audio = SimpleNamespace(
        cancel_lane_capture=lambda lane, reason: cancels.append(("capture", lane, reason)),
        cancel_speak=lambda lane, reason: cancels.append(("speak", lane, reason)))
    ctrl.invalidate_lane = lambda lane, reason: cancels.append(("epoch", lane, reason))

    def set_status(lane, text):
        ctrl.lanes[lane].status = text
    ctrl.set_status = set_status
    return ctrl, cancels


def test_unavailable_session_cancels_the_mic_once_not_every_feed_tick():
    """2026-10-25: the transcript view rewrote the lane status ("— no transcript
    for this agent —") between feed ticks, so the status-text dedupe never held
    and an open hands-free channel was killed every ~2.6 s."""
    ctrl, cancels = _unavailable_ctrl()
    ctrl.lanes["cli"].pane_id = "gone"
    for _ in range(4):
        ctrl._apply_feed({}, {"terminals": []}, {})
        ctrl.set_status("cli", "— no transcript for this agent —")
    assert [c for c in cancels if c[0] == "capture"] == [
        ("capture", "cli", "selected pane unavailable")]
    # the session comes back: one "available" line, and a later outage cancels again
    ctrl._apply_feed({}, {"terminals": [{"pane_id": "gone", "command": "claude"}]}, {})
    assert ctrl.lanes["cli"].status == "selected session is available"
    ctrl._apply_feed({}, {"terminals": []}, {})
    assert len([c for c in cancels if c[0] == "capture"]) == 2


def test_unavailable_cancel_line_does_not_claim_the_session_changed():
    from heads.audio import AudioEngine

    lines = []
    ctrl = SimpleNamespace(
        lanes={"cli": SimpleNamespace(voice_state="recording", channel_on=False)},
        current_rt=lambda lane: "", note_event=lambda *a, **kw: None,
        set_voice_state=lambda lane, v: None,
        note_station_line=lambda lane, msg: lines.append(msg))
    eng = AudioEngine.__new__(AudioEngine)
    eng.ctrl = ctrl
    eng._cap = {"owner": ("ptt", "cli"), "samples": []}
    eng._ptt_started = 1.0
    eng._teardown_capture = lambda: setattr(eng, "_cap", None)
    eng._set_state = lambda lane, value: None
    assert eng.cancel_lane_capture("cli", "selected pane unavailable") is True
    assert "is unavailable" in lines[-1] and "changed" not in lines[-1]


def test_talking_to_refuses_a_session_that_has_closed():
    from heads import station_lane
    from heads.station_lane import LanePanel

    switched, lines, idles = [], [], []
    panel = LanePanel.__new__(LanePanel)
    panel.lane_id = "cli"
    panel._syncing = False
    panel.render = lambda force=False: None
    panel.st = SimpleNamespace(
        client=SimpleNamespace(pane_state=lambda pid: (
            {"pane_id": pid} if pid == "live" else None)),
        ctrl=SimpleNamespace(
            lanes={"cli": SimpleNamespace(pane_id="live")},
            flow=None,
            set_lane_pane=lambda lane, pid: switched.append(pid),
            note_station_line=lambda lane, msg: lines.append(msg)))
    orig = station_lane.GLib.idle_add
    station_lane.GLib.idle_add = lambda cb, *a: idles.append(cb)
    try:
        panel.on_pane_changed(SimpleNamespace(get_active_id=lambda: "closed"))
    finally:
        station_lane.GLib.idle_add = orig
    assert switched == [] and idles and "has closed" in lines[-1]
    panel.st.ctrl.lanes["cli"].pane_id = "other"
    panel.on_pane_changed(SimpleNamespace(get_active_id=lambda: "live"))
    assert switched == ["live"]


def test_station_combos_ignore_the_mouse_wheel():
    """2026-10-25: scrolling the Settings page over the speaker combo re-picked
    the output (replies went silently to S/PDIF). The wheel must scroll the
    page, never change a combo."""
    gi = pytest.importorskip("gi")
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gdk, Gtk
    from heads.station_widgets import _no_wheel_all

    box = Gtk.Box()
    inner = Gtk.Box()
    combo = Gtk.ComboBoxText()
    for i in ("a", "b", "c"):
        combo.append(i, i)
    combo.set_active_id("a")
    inner.pack_start(combo, False, False, 0)
    box.pack_start(inner, False, False, 0)
    _no_wheel_all(box)
    ev = Gdk.Event.new(Gdk.EventType.SCROLL)
    ev.scroll.direction = Gdk.ScrollDirection.DOWN
    combo.emit("scroll-event", ev)
    assert combo.get_active_id() == "a"


def test_hold_to_talk_follows_the_longest_single_message_setting(monkeypatch):
    """2026-10-25: a held shortcut was force-released at a fixed 15 s and a held button at
    20 s, cutting a long message off. Both now follow Settings → Longest single message."""
    from heads import hotkeys

    limit = [300.0]
    released, statuses = [], []
    ctrl = SimpleNamespace(audio=SimpleNamespace(_max_utterance_s=lambda: limit[0]),
                           ptt_up=lambda lane: released.append(lane))
    mgr = hotkeys.HotkeyManager.__new__(hotkeys.HotkeyManager)
    mgr.ctrl = ctrl
    mgr.max_hold_s = None
    mgr._await_release = {}
    mgr._combo_down = lambda _spec: True
    mgr.on_status = lambda name, text: statuses.append(text)
    mgr._set_release_latch = lambda *a: None
    now = [1000.0]
    monkeypatch.setattr(hotkeys.time, "monotonic", lambda: now[0])
    mgr._held = {"lane": "cli", "spec": {}, "t0": 1000.0}
    now[0] = 1000.0 + 120                    # 2 min held: far past the old 15 s
    assert mgr._poll_release() is True and released == []
    now[0] = 1000.0 + 301                    # past the 5 min setting
    assert mgr._poll_release() is False and released == ["cli"]
    assert "300 s" in statuses[-1] and "Longest single message" in statuses[-1]
    mgr.max_hold_s = 15.0                    # an explicit override still wins
    assert mgr._hold_limit_s() == 15.0
