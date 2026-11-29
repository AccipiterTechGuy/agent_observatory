"""Focused pytest checks for the desktop controller surface (card gate 7):
mic lifecycle / reply identity / hotkey math — no display needed except where
GLib types are imported (system python provides gi)."""
import os
import json
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from heads.motion import (Rect, clamp_into, dodge_step, union_contains,
                                 wander_allowed)
from heads.voice_loop import match_stop
from heads.audio import speech_chunks, clean_speech, rms_i16, wav_to_mono_s16, pcm_to_wav
from heads.session import (strip_memory_citations, strip_copyable,
                                  visible_copy_tail)


def test_second_head_default_off_and_positions_persist(tmp_path):
    from heads.config import Config
    p = tmp_path / "cfg.json"
    c = Config(str(p))
    assert c.lane("local_llm")["visible"] is False
    c.lane("cli")["x"] = 42
    c.save()
    assert Config(str(p)).lane("cli")["x"] == 42


def test_dodge_suppression_invariants():
    area = Rect(0, 0, 1000, 1000)
    pos = Rect(400, 400, 460, 560)
    cfg = {"dodge_radius": 200, "dodge_cooldown_s": 1.2,
           "dodge_speed_px_s": 480, "_cursor_v": (-12.0, 0.0)}
    t = 1000.0
    hit = dodge_step(pos, (pos.cx + 100, pos.cy), t, area, cfg,
                     dragging=False, over_controls=False, suppress_until=0.0)
    assert hit is not None
    cfg2 = dict(cfg, _last_dodge_t=0.0)
    assert dodge_step(pos, (pos.cx + 100, pos.cy), t, area, cfg2,
                      dragging=True, over_controls=False, suppress_until=0.0) is None
    assert dodge_step(pos, (pos.cx + 100, pos.cy), t, area, cfg2,
                      dragging=False, over_controls=True, suppress_until=0.0) is None
    assert dodge_step(pos, (pos.cx + 100, pos.cy), t, area, cfg2,
                      dragging=False, over_controls=False, suppress_until=t + 5) is None
    # and the handle stays reachable: controls region always inside the union test
    rects = [Rect(10, 10, 40, 40)]
    assert union_contains(rects, 20, 20) and not union_contains(rects, 900, 900)


def test_idle_wander_never_moves_during_control_interaction():
    base = dict(now=50.0, last_activity=30.0, enabled=True,
                dragging=False, over_controls=False, menu_open=False,
                ptt_held=False, suppress_until=40.0)
    assert wander_allowed(**base)
    for key, value in (("dragging", True), ("over_controls", True),
                       ("menu_open", True), ("ptt_held", True),
                       ("enabled", False), ("suppress_until", 51.0)):
        assert not wander_allowed(**{**base, key: value}), key


def test_stop_word_tiers_exact_browser_parity():
    assert match_stop("stop")["tier"] == "soft"
    assert match_stop("Stop, stop. Now!")["tier"] == "hard"      # "stop stop" phrase
    assert match_stop("cancel that please")["tier"] == "hard"
    assert match_stop("hold on a sec")["tier"] == "soft"
    assert match_stop("stopwatch the build") is None              # leading token only
    assert match_stop("the word stop appears later") is None


def test_first_chunk_short_and_cleaning():
    text = "Alpha bravo charlie delta echo foxtrot. " * 8
    cs = speech_chunks(text)
    assert len(cs[0]) <= 105
    assert clean_speech("see [docs](http://x.y/z) `code` **b**") == "see docs code b"


def test_wav_round_trip_mono():
    pcm = (b"\x00\x01" * 800)
    w = pcm_to_wav(pcm)
    back, rate = wav_to_mono_s16(w)
    assert back == pcm and rate == 16000


def test_reply_text_sanitizers():
    assert strip_memory_citations('done ⟨memory: ids="2"/>ok') == "done ok"
    assert strip_copyable("```py\nx=1\ny=2\n```") == "x=1"
    assert visible_copy_tail("╭─╮\nturn info\n╰─╯\nreply\n❯ ", "reply") == "reply"
    assert visible_copy_tail("tail line\n❯ mid\n❯ ", "") == "mid"


class _FakeFlow:
    """Drive the pure identity rules of ReplyPoller without threads or GLib."""
    def __init__(self):
        self.lane_id = "cli"
        class C:  pass
        self.client = None
    def pane_for(self, lane):  return "p1"


def test_arm_identity_rules():
    from heads.voice_loop import ReplyPoller
    p = ReplyPoller.__new__(ReplyPoller)
    p.arm_for = {"seq": 42, "text": "hello there", "at": 100.0, "floor": "9"}
    assert p.answers_sent({"input_seq": 42}) is True
    assert p.answers_sent({"input_seq": 41}) is False
    assert p.answers_sent({"prompt": " hello  there ", "prompt_at": 100.2}) is True
    # browser normPrompt folds whitespace but NOT case (app.js 5129)
    assert p.answers_sent({"prompt": " HELLO THERE ", "prompt_at": 100.2}) is False
    assert p.answers_sent({"prompt": "other", "prompt_at": 101}) is False
    # prompt recorded BEFORE the commit -> different (earlier) turn, reject
    assert p.answers_sent({"prompt": "hello there", "prompt_at": 99.0}) is False
    # 50 ms tolerance boundary (record timestamps can round early)
    assert p.answers_sent({"prompt": "hello there", "prompt_at": 99.96}) is True
    assert p.answers_sent({"turn": 10}) is True     # newer than floor
    assert p.answers_sent({"turn": 9}) is False     # same turn as floor
    p.arm_for = None
    assert p.answers_sent({}) is True               # no arm -> unconstrained


def test_mic_gate_uses_segment_active_channel_armed_can_speak():
    """Defect-4 regression: an ARMED (open) hands-free channel with no active
    segment must NOT hold replies back; an active segment must."""
    from heads.audio import AudioEngine
    eng = AudioEngine.__new__(AudioEngine)
    eng._chan = {}
    eng._cap = None
    assert eng.segment_active("cli") is False
    eng._chan["cli"] = {"recording": False}
    assert eng.segment_active("cli") is False        # armed, silent -> speakable
    eng._chan["cli"] = {"recording": True}
    assert eng.segment_active("cli") is True         # mid-utterance -> hold
    eng._chan = {}
    eng._cap = {"owner": ("ptt", "cli")}
    assert eng.segment_active("cli") is True         # PTT held -> hold
    assert eng.segment_active("local_llm") is False  # never cross-lane


# ---------- AU rework-#2 regressions ----------

def _fake_engine(monkeypatch_mod=None):
    from heads.audio import AudioEngine
    eng = AudioEngine.__new__(AudioEngine)
    eng._chan = {}
    eng._cap = None
    eng.levels = {"input": 0.0, "output": 0.0}
    eng._ptt_started = 0.0
    eng.armed = []          # release-watch arming log
    eng.errors = []
    eng.transmits = []
    # the card §2/§4 plumbing the real engine owns (device truth + journal)
    eng.devices = {"sources": ["fake-mic"], "sinks": ["fake-out"],
                   "default_source": "fake-mic", "default_sink": "fake-out",
                   "inputs": [], "input_rows": [], "output_rows": []}
    eng.input_state = {"state": "ok", "usable": True, "device": "fake-mic",
                       "label": "Fake Microphone", "test_input": False,
                       "reason": "", "candidates": [], "microphone_hint": ""}
    eng.input_is_test = False
    eng.input_busy_reason = ""
    eng._last_heard_at = 0.0
    eng._last_open_at = 0.0
    eng.events = []         # timing journal recording for assertions
    def mk(state="idle", chan=False):
        return type("L", (), {"voice_state": state, "channel_on": chan})()
    class C:
        def __init__(self):
            self.bumps = []
            self.lanes = {"cli": mk(), "local_llm": mk()}   # fresh per engine!
        def epoch(s, l): return 0
        def bump_epoch(s, l, reason=""): s.bumps.append(reason); return 0
        def invalidate_lane(s, l, reason=""): s.bumps.append(reason); return 0
        def set_voice_state(s, l, st): pass
        def capture_clip_tag(s, l): return {}
        def is_muted(s): return False
        def voice_state_now(s, l): return "idle"
        def note_event(s, name, lane="", rt_id="", **f):
            s_ev = {"name": name, "lane": lane, **f}
            eng.events.append(s_ev)
            return rt_id or f"rt-{lane}"
        def open_round_trip(s, lane, rt_id=""): return rt_id or f"rt-{lane}"
        def current_rt(s, lane): return f"rt-{lane}"
        def latency_snapshot(s, lane=""): return {"metrics": {}}
        def cfg(): pass
    eng.ctrl = C()
    eng.cfg = {"audio": {"mute_all": False, "vad_on_rms": 0.02, "silence_ms": 1500}}
    eng._arm_release_watch = lambda kind, lane: eng.armed.append(lane)
    eng._input_device = lambda: "fake-mic"
    eng._open_capture = lambda owner: (setattr(eng, "_cap",
        {"pipe": None, "samples": [b"x"*3200]*20, "owner": owner, "start_t": 0}), True)[1]
    eng._teardown_capture = lambda error=None: setattr(eng, "_cap", None)
    eng._transmit = lambda lane, pcm, rt_id="": eng.transmits.append((lane, len(pcm)))
    eng._err_real = None
    def fake_err(lane, code, msg):
        eng.errors.append((lane, code, str(msg)))
        eng.ctrl.set_voice_state(lane, "error")
    eng._err = fake_err
    import time as _t
    eng._ptt_started = _t.monotonic() - 5    # pretend a long hold
    return eng


def test_button_ptt_arms_watchdog_key_ptt_does_not():
    """Defect 1: keyboard-origin PTT must NOT arm the pointer-Button1 watchdog
    (it ended real key-held sessions in ~120 ms)."""
    import time
    eng = _fake_engine()
    eng.ptt_down("cli", origin="key")
    assert eng.armed == [], "keyboard path must not arm the pointer watchdog"
    assert eng._cap and eng._cap["owner"] == ("ptt", "cli")
    eng2 = _fake_engine()
    eng2.ptt_down("cli", origin="button")
    assert eng2.armed == ["cli"], "button path keeps its lost-release watchdog"


def test_cross_lane_ptt_against_open_channel_is_refused_not_split():
    """Defect 4: channel ON on local_llm + PTT on cli => honest refusal, no
    competing capture, no silent lane split."""
    eng = _fake_engine()
    eng._chan["local_llm"] = {"on": True, "recording": False}
    eng.ctrl.lanes["local_llm"].channel_on = True
    import time
    eng._cap = {"pipe": None, "samples": [], "owner": ("channel", "local_llm"),
                "start_t": 0}
    eng._ptt_started = time.monotonic()
    eng.ptt_down("cli", origin="button")
    assert eng._cap["owner"] == ("channel", "local_llm"), "channel keeps ownership"
    assert eng.armed == []
    assert eng.errors and eng.errors[0][1] == "channel-busy"


def test_same_lane_ptt_borrows_open_channel():
    eng = _fake_engine()
    eng._cap = {"pipe": None, "samples": [], "owner": ("channel", "cli"),
                "start_t": 0}
    eng.ctrl.lanes["cli"].channel_on = True
    eng.ptt_down("cli", origin="button")
    assert eng._cap["owner"] == ("channel", "cli")   # one pipeline kept
    assert not eng.errors


def test_ptt_actual_speech_end_precedes_release_with_sampling_uncertainty():
    import time
    eng = _fake_engine()
    eng.ptt_down("cli", origin="key")
    hold_started = eng._ptt_started
    time.sleep(0.01)
    heard_mono = time.monotonic() - 0.002
    assert heard_mono > hold_started
    callback_wall = time.time() - 0.002
    eng._last_heard_at = heard_mono
    eng._last_heard_wall = callback_wall
    eng._last_heard_buffer_s = 0.046
    eng._last_heard_rms = 0.081
    eng._last_heard_threshold = 0.024
    eng._last_heard_uncertainty_s = 0.126

    eng.ptt_up("cli")

    actual = next(e for e in eng.events if e["name"] == "speech_actual_end")
    release = next(e for e in eng.events if e["name"] == "ptt_release")
    control_end = next(e for e in eng.events if e["name"] == "speech_end")
    assert actual["mono"] == pytest.approx(heard_mono, abs=1e-6)
    # every journal timestamp is rounded to 1 µs, so this three-term identity
    # carries up to ~1.5 µs of rounding by itself (it flaked at 1e-6)
    assert actual["wall"] == pytest.approx(
        actual["release_wall"] - (actual["release_mono"] - actual["mono"]),
        abs=2e-6)
    assert actual["wall_pairing_method"] == \
        "release wall/mono offset applied to capture mono"
    assert actual["capture_callback_wall"] == pytest.approx(callback_wall, abs=1e-6)
    assert actual["buffer_rms"] == 0.081
    assert actual["threshold_rms"] == 0.024
    assert actual["buffer_duration_s"] == 0.046
    assert actual["sample_interval_s"] == 0.08
    assert actual["uncertainty_s"] == 0.126
    assert actual["uncertainty_basis"] == \
        "80ms level sampling interval + one PCM buffer"
    assert actual["gap_to_release_s"] == pytest.approx(
        release["mono"] - actual["mono"], abs=2e-6)
    assert actual["gap_to_release_uncertainty_s"] == 0.126
    assert actual["mono"] < release["mono"]
    assert control_end["speech_ended_from"] == "control-release"


def test_silent_ptt_and_pre_hold_channel_speech_have_no_actual_end():
    import time
    eng = _fake_engine()
    eng.ptt_down("cli", origin="key")
    eng._last_heard_at = 0.0
    eng.ptt_up("cli")
    assert not any(e["name"] == "speech_actual_end" for e in eng.events)
    assert any(e["name"] == "ptt_release" for e in eng.events)

    # Borrowing a still-open channel must not relabel speech heard before this
    # physical PTT hold as the current hold's speech end.
    borrowed = _fake_engine()
    borrowed._cap = {"pipe": None, "samples": [],
                     "owner": ("channel", "cli"), "start_t": 0}
    borrowed.ctrl.lanes["cli"].channel_on = True
    borrowed._last_heard_at = time.monotonic() - 0.1
    borrowed._last_heard_wall = time.time() - 0.1
    borrowed.ptt_down("cli", origin="key")
    assert borrowed._last_heard_at < borrowed._ptt_started
    borrowed.ptt_up("cli")
    assert not any(e["name"] == "speech_actual_end" for e in borrowed.events)


def test_channel_open_refused_while_other_lane_holds_ptt():
    eng = _fake_engine()
    eng._cap = {"pipe": None, "samples": [], "owner": ("ptt", "cli"), "start_t": 0}
    eng.start_channel("local_llm")
    assert eng.errors and eng.errors[0][1] == "ptt-busy"
    assert eng.ctrl.lanes["local_llm"].channel_on is False


def test_rebind_conflict_keeps_previous_binding(tmp_path):
    """Defect 2: a failed rebind must leave the OLD grab live and roll back
    the config value."""
    import sys, types
    fake_kb = types.SimpleNamespace(
        calls=[], _bound=set(),
        bind=lambda a, cb: (fake_bind(a, cb)),
        unbind=lambda a: fake_unbind(a),
        init=lambda: None)
    def fake_bind(a, cb):
        if a == "<Ctrl><Alt>j":       # pretend it is taken by the desktop
            return False
        fake_kb._bound.add(a); fake_kb.calls.append(("bind", a)); return True
    def fake_unbind(a):
        fake_kb._bound.discard(a); fake_kb.calls.append(("unbind", a))
    sys.modules.setdefault("gi", types.ModuleType("gi"))   # hotkeys imports gi at module level; already real on system python
    import heads.hotkeys as hk
    orig = hk.Keybinder
    hk.Keybinder = fake_kb
    try:
        from heads.config import Config
        cfg = Config(str(tmp_path / "c.json"))
        calls = []
        mgr = hk.HotkeyManager.__new__(hk.HotkeyManager)
        mgr.cfg = cfg
        mgr._bound = {}
        mgr._failed = {}
        mgr.status = {}
        mgr._held = None
        mgr._last_press_at = 0.0
        mgr.on_status = lambda k, m: calls.append((k, m))
        st = mgr.rebind("ptt", accel="<Ctrl><Alt>p", enabled=True)
        assert st["registered"] and mgr._bound.get("ptt") == "<Ctrl><Alt>p"
        st = mgr.rebind("ptt", accel="<Ctrl><Alt>j", enabled=True)   # conflict
        assert not st["registered"] and "already taken" in st["error"]
        assert mgr._bound.get("ptt") == "<Ctrl><Alt>p", "old grab must survive"
        assert cfg["hotkeys"]["ptt"]["accel"] == "<Ctrl><Alt>p", "config rolled back"
        assert ("unbind", "<Ctrl><Alt>p") not in fake_kb.calls, "old never unbound first"
        # and the surviving binding still fires
        ok = fake_kb.bind("<Ctrl><Alt>p", None)
        assert ok
    finally:
        hk.Keybinder = orig


def test_mute_all_really_stops_capture_and_playback():
    """`set_mute_all` is called by the Station checkbox; until this fix the
    AudioEngine had no such method, so muting repainted the button while the
    microphone stayed open and speech kept playing."""
    eng = _fake_engine()
    eng._speaking = {"cli": {"cancel": __import__("threading").Event()}}
    eng._chan = {"cli": {"on": True, "recording": True}}
    eng.ctrl.lanes["cli"].channel_on = True
    eng._cap = {"pipe": None, "samples": [], "owner": ("channel", "cli"), "start_t": 0}
    cancelled = []
    eng.cancel_speak = lambda lane_id, reason="": cancelled.append(lane_id)
    eng.set_mute_all(True)
    assert cancelled == ["cli"]
    assert eng._cap is None, "mute must release the microphone"
    assert eng.ctrl.lanes["cli"].channel_on is False
    assert eng._chan == {}


def test_lane_hidden_releases_only_its_own_lane():
    eng = _fake_engine()
    eng._speaking = {"local_llm": {"cancel": __import__("threading").Event()}}
    eng._chan = {"local_llm": {"on": True, "recording": True}}
    eng.ctrl.lanes["local_llm"].channel_on = True
    eng._cap = {"pipe": None, "samples": [], "owner": ("channel", "local_llm"),
                "start_t": 0}
    hidden = []
    eng.cancel_speak = lambda lane_id, reason="": hidden.append(lane_id)
    eng.lane_hidden("local_llm")
    assert hidden == ["local_llm"]
    assert eng._cap is None
    assert eng.ctrl.lanes["local_llm"].voice_state == "idle"
    # the OTHER lane keeps its pipeline when this one hides
    eng2 = _fake_engine()
    eng2._speaking = {}
    eng2._chan = {}
    eng2._cap = {"pipe": None, "samples": [], "owner": ("ptt", "cli"), "start_t": 0}
    eng2.lane_hidden("local_llm")
    assert eng2._cap is not None, "never tear down another lane's capture"


def test_every_wired_controller_method_exists():
    """Bug class guard: the shipped audio API grew calls to
    `lane_hidden`/`set_mute_all` that never existed (found live at the second
    head toggle + mute). Every cross-module call target in the package must be
    a real method, because these only raise when the operator clicks."""
    import ast
    import os
    import re as _re
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    pkg = os.path.join(root, "heads")
    members = {}
    for fn in os.listdir(pkg):
        if not fn.endswith(".py"):
            continue
        tree = ast.parse(open(os.path.join(pkg, fn), encoding="utf-8").read())
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            names = set()
            for m in node.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    names.add(m.name)
                if isinstance(m, ast.FunctionDef) and m.name == "__init__":
                    for st in ast.walk(m):
                        if isinstance(st, ast.Assign):
                            for t in st.targets:
                                if (isinstance(t, ast.Attribute)
                                        and isinstance(t.value, ast.Name)
                                        and t.value.id == "self"):
                                    names.add(t.attr)
            members[node.name] = names
    owners = {"audio": "AudioEngine", "station": "StationWindow",
              "flow": "VoiceFlow", "hotkeys": "HotkeyManager",
              "client": "TalkClient", "player": "WavPlayer",
              "ctrl": "StationController", "st": "StationWindow",
              "model": "LaneTranscript"}
    missing = []
    for fn in os.listdir(pkg):
        if not fn.endswith(".py"):
            continue
        src = open(os.path.join(pkg, fn), encoding="utf-8").read()
        for m in _re.finditer(r"self\.(%s)\.([A-Za-z_]\w*)\s*\(" % "|".join(owners), src):
            owner, name = m.group(1), m.group(2)
            cls = owners[owner]
            if cls in members and name not in members[cls]:
                missing.append(f"{fn}: self.{owner}.{name}() -> {cls}")
    assert not missing, "wiring calls targets that do not exist:\n" + "\n".join(sorted(set(missing)))


def test_station_no_phantom_entry_for_textless_reads():
    """A provider record can answer with a turn but no text yet; that must not
    paint an empty '[reply(codex,working)]' line (seen live on the second
    head), and the later read that carries the text must be the first line."""
    visible, lines = [True], []
    panel = _view_panel(visible, lines)
    panel.show_reply({"hash": "", "turn": 7, "source": "codex", "complete": False})
    panel.show_reply({"text": "", "turn": 7, "source": "codex", "complete": True})
    assert lines == [], f"nothing to display yet, observed {lines}"
    panel.show_reply({"hash": "h7", "text": "Seventeen.", "turn": 7,
                      "source": "codex", "complete": True})
    assert len(lines) == 1 and "Seventeen." in lines[0]


def _view_panel(visible_holder, lines):
    """A LanePanel with the minimal text-buffer adapter from the train
    reproducer: proves the VIEW contract (append once per entry, nothing lost
    while hidden) without a display."""
    from types import SimpleNamespace

    from heads.station import LanePanel
    from heads.transcript import LaneTranscript
    panel = LanePanel.__new__(LanePanel)
    panel.lane_id = "cli"
    panel._syncing = False
    panel._rendered_keys = ()
    panel._rendered_lines = []
    panel._model = LaneTranscript("cli")
    panel._model.set_session("cli:view")

    class Buffer:
        def get_end_iter(self):
            return None

        def get_start_iter(self):
            return None

        def insert(self, position, text):
            lines.append(text)

        def delete(self, a, b):
            lines.clear()

    panel.transcript = SimpleNamespace(get_buffer=lambda: Buffer(),
                                       get_parent=lambda: None)
    panel.all_sessions_chk = SimpleNamespace(get_active=lambda: False)
    panel._visible_station = lambda: visible_holder[0]
    panel.st = None
    return panel


def test_station_shows_distinct_turns_with_identical_answers():
    """Card §1 / reproducer case 1: turns 3 and 4 with the same text AND the
    same hash are two conversations and must produce two entries."""
    visible, lines = [True], []
    panel = _view_panel(visible, lines)
    for turn in (3, 4):
        panel.show_reply(dict(hash="same-text-hash", text="Tokyo.",
                              source="codex", complete=True, turn=turn))
    assert len(lines) == 2, f"expected 2 entries, observed {len(lines)}"
    assert panel.latest_reply_text() == "Tokyo."
    # re-reading either turn changes nothing (no duplicates on the same poll)
    for turn in (3, 4):
        panel.show_reply(dict(hash="same-text-hash", text="Tokyo.",
                              source="codex", complete=True, turn=turn))
    assert len(lines) == 2


def test_station_keeps_latest_reply_received_while_hidden():
    """Card §1 / reproducer case 2: a reply that lands while the Station is
    hidden must be the visible latest reply when it reopens."""
    visible, lines = [False], []
    panel = _view_panel(visible, lines)
    reply = dict(hash="h1", text="Tokyo.", source="codex", complete=True, turn=3)
    panel.show_reply(reply)
    assert lines == [], "hidden Station must not paint"
    assert panel.latest_reply_text() == "Tokyo.", "model must keep it anyway"
    visible[0] = True
    panel.show_reply(reply)              # the poller re-delivers the same reply
    assert len(lines) == 1, f"expected the latest reply once, observed {len(lines)}"
    # and an explicit reopen replays the model without duplicating it
    panel.render(force=True)
    assert len(lines) == 1


def test_station_repeated_polls_one_line_and_session_isolation():
    """The AU defect 3 duplicate case, plus: switching sessions must not show
    another session's answer, and the model still keeps both."""
    visible, lines = [True], []
    panel = _view_panel(visible, lines)
    d = dict(hash="h1", text="Tokyo.", source="codex", complete=True, turn=3)
    for _ in range(15):
        panel.show_reply(dict(d))
    assert len(lines) == 1
    # same turn, longer text = the SAME conversation entry growing, never a
    # duplicate line (the partial->final rule)
    panel.show_reply(dict(d, hash="h2", text="Paris."))
    assert len(lines) == 1, "one entry per committed turn, redrawn in place"
    assert "Paris." in lines[0] and "Tokyo." not in "".join(lines)
    assert panel.latest_reply_text() == "Paris."
    # a DIFFERENT turn with the same text is a second entry
    panel.show_reply(dict(hash="h2", text="Paris.", source="codex",
                          complete=True, turn=4))
    assert len(lines) == 2

    model = panel.model()
    model.set_session("other-pane")
    panel.render(force=True)
    assert lines == [], "a different session's transcript must not leak"
    assert len(model.lines(None)) == 2, "the earlier conversation is still retained"
    model.note_reply("other-pane", {"hash": "h3", "text": "Berlin.",
                                    "turn": 1, "complete": True})
    panel.render(force=True)
    assert len(lines) == 1 and "Berlin." in lines[0]


def test_channel_button_never_looks_on_when_the_engine_refused():
    """Operator report 2026-10-21: the 🎧 channel control read as 'stays on and
    does not go off when clicked again'. Root causes, each pinned here:
      * the tooltip was only updated for non-idle states, so "Voice channel
        OPEN — listening" survived the channel closing;
      * a refused open painted the button like an active one;
      * without an audio engine the controller flipped channel_on anyway."""
    import inspect
    from heads.overlay import channel_appearance

    on_cls, on_tip = channel_appearance(True, "listening")
    off_cls, off_tip = channel_appearance(False, "idle")
    err_cls, err_tip = channel_appearance(False, "error")

    assert "channel-on" in on_cls and "ON" in on_tip
    # OFF must carry its OWN tooltip text: a missing tip is what left the stale
    # "OPEN — listening" on screen. And it must say OFF.
    assert off_tip and off_tip.startswith("Voice channel OFF"), off_tip
    assert "channel-on" not in off_cls
    # a refused open is NOT on, and says so
    assert "channel-on" not in err_cls and err_tip.startswith("Voice channel OFF")
    assert "did not open" in err_tip
    # the visual is derived from the engine flag, not the transient state
    src = inspect.getsource(__import__("heads.overlay", fromlist=["HeadOverlay"]
                                       ).HeadOverlay._set_voice_state)
    assert "channel_visual" in src and "set_tooltip_text" in src

    from heads.controller import StationController
    from heads.config import Config
    import tempfile, os
    with tempfile.TemporaryDirectory() as td:
        cfg = Config(os.path.join(td, "c.json"))
        c = StationController(cfg)
        c.audio = None                      # engine failed to start
        c.set_voice_state = lambda lid, st: setattr(c.lanes[lid], "voice_state", st)
        c.set_status = lambda lid, t: setattr(c.lanes[lid], "status", t)
        c.channel_clicked("cli")
        assert c.lanes["cli"].channel_on is False, "no engine => no fake ON"
        assert c.lanes["cli"].voice_state == "error"
        assert c.channel_visual("cli") == (False, "error")


def test_input_shape_is_reasserted_not_only_rebuilt_on_change():
    """A WM restack can drop input_shape_combine_region; the click-through
    region then swallows clicks on the round buttons (the 'channel will not turn
    off' report). _update_input_region must re-apply periodically and whenever
    _reassert_shape() invalidated the cache."""
    import inspect
    from heads import overlay as ov
    src = inspect.getsource(ov.HeadOverlay._update_input_region)
    assert "_last_shape_assert" in src and "_shape_dirty" in src
    assert "_reassert_shape" in dir(ov.HeadOverlay)
    rsrc = inspect.getsource(ov.HeadOverlay._reassert_shape)
    assert "_shape_dirty" in rsrc, "re-assert must actually dirty the cache"
    wins = inspect.getsource(ov.HeadOverlay.__init__)
    for ev in ("realize", "map-event", "configure-event"):
        assert ev in wins, f"{ev} must re-arm the input shape"


def test_station_has_no_floater_layering_policy_any_more():
    """Superseded by the operator's 2026-10-22 ruling: Station and floaters are
    EXCLUSIVE presentations, so there is no 'heads behind/above Station'
    restacking left to get wrong (the old heads_top checkbox is gone)."""
    from heads.station import StationWindow
    assert not hasattr(StationWindow, "_apply_head_layering")
    assert not hasattr(StationWindow, "on_heads_layer_toggled")


def test_rebind_while_held_latches_against_autorepeat_reopen():
    """Live proof found it: ending a hold on rebind while the key was STILL DOWN
    let X autorepeat immediately start a new recording (a stuck mic the operator
    never asked for). The manager must latch until physical release."""
    import inspect
    from heads import hotkeys as hk
    src = inspect.getsource(hk.HotkeyManager._on_press_inner)
    assert "_await_release" in src and "_combo_down" in src
    rsrc = inspect.getsource(hk.HotkeyManager.rebind)
    assert "_set_release_latch(name, held)" in rsrc

    # behavioural: latch set -> press ignored while the keys read as down
    mgr = hk.HotkeyManager.__new__(hk.HotkeyManager)
    from heads.config import Config
    import tempfile, os
    with tempfile.TemporaryDirectory() as td:
        cfg = Config(os.path.join(td, "c.json"))
        mgr.cfg = cfg
        calls = []

        class C:
            last_lane_touched = "cli"
            lanes = {"cli": type("L", (), {"visible": True})()}

            class _Cfg:
                @staticmethod
                def lane(lid):
                    return {"visible": True}
            cfg = _Cfg()

            def ptt_down(self, lane, origin="button"):
                calls.append(("down", origin))

            def ptt_up(self, lane):
                calls.append(("up", lane))
        mgr.ctrl = C()
        mgr._held = None
        mgr._last_press_at = 0.0
        mgr._poll_src = None
        mgr.status = {}
        mgr._bound = {}
        import time as _tt
        mgr._await_release = {"ptt": _tt.monotonic()}
        mgr.max_hold_s = 15.0
        mgr.on_status = lambda *a: None
        mgr._parse = lambda accel: {"keycode": 33, "mods": ["control", "mod1"],
                                    "mod_mask": 12}
        mgr._combo_down = lambda spec: True          # key physically still down
        from gi.repository import GLib as _GLib
        mgr._GLib_timeout = _GLib.timeout_add
        _GLib.timeout_add = lambda *a, **k: 0        # no real main loop in tests
        import time as _t
        mgr._last_press_at = _t.monotonic() - 5      # clear the burst guard
        mgr._on_press("ptt")
        assert calls == [], "autorepeat must not open a second recording"
        assert mgr.pending_release_latch("ptt")
        mgr._combo_down = lambda spec: False         # operator released the key
        mgr._on_press("ptt")
        assert calls and calls[-1][0] == "down", "a real new press must work again"
        assert not mgr.pending_release_latch("ptt")

        # A stale latch must not age out while the physical shortcut still
        # reads as held; that can be a watchdog-ended key still autorepeating.
        mgr._held = None            # the previous press opened a hold; no loop here
        mgr._poll_src = None
        calls.clear()
        mgr._await_release = {"ptt": _tt.monotonic() - (mgr.max_hold_s + 1)}
        mgr._await_spec = {"name": "ptt", "spec":
                           {"keycode": 33, "mods": ["control", "mod1"]}}
        mgr._await_poll_srcs = {}
        mgr._combo_down = lambda spec: True
        mgr._last_press_at = _tt.monotonic() - 5
        mgr._on_press("ptt")
        assert calls == [], f"a still-held shortcut must stay latched, got {calls}"
        assert mgr.pending_release_latch("ptt")
        mgr._combo_down = lambda spec: False
        assert mgr._poll_await_release("ptt") is False
        assert not mgr.pending_release_latch("ptt")
        mgr._combo_down = lambda spec: True   # now a genuine new key-down
        mgr._last_press_at = _tt.monotonic() - 5
        mgr._on_press("ptt")
        assert calls == [("down", "key")], "re-arm after observed key-up"
        _GLib.timeout_add = mgr._GLib_timeout


def test_hotkey_live_proof_script_is_importable_and_well_formed():
    """AU could not RUN the proof harness (fake-config and keysym-signature
    crashes). Compile it and check the live-API usage it broke on."""
    import os
    import py_compile
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(os.path.dirname(here), "qa", "hotkey_live_proof.py")
    py_compile.compile(path, doraise=True)
    src = open(path, encoding="utf-8").read()
    assert 'holder("j"' in src, "holder() takes ONE keysym name"
    assert "self.cfg = cfg" in src and "FakeLaneCfg(cfg)" not in src
    assert "control/mod1" in src, "production reports slash-joined modifiers"
    assert "GLib.timeout_add" in src and "Gtk.main()" in src, \
        "the rebind-while-held step needs a running GLib loop"


def test_station_channel_toggle_is_wired_to_the_shared_controller(tmp_path):
    """The Station's channel control is the locked head's ROUND button (no
    rectangular legacy toggle). It must go through the SAME single
    controller/owner as the floater (card C) and must paint the engine's
    answer, so a refused open never looks ON. Emitted in-process."""
    pytest.importorskip("gi")
    from heads.config import Config
    from heads.controller import StationController

    cfg = Config(str(tmp_path / "cfg.json"))
    ctrl = StationController(cfg)
    toggles = []

    class StubAudio:
        devices = {"sources": [], "sinks": [], "inputs": [], "input_rows": [],
                   "output_rows": [], "default_source": "", "default_sink": ""}

        def toggle_channel(self, lid):
            toggles.append(lid)
            lane = ctrl.lanes[lid]
            # the engine decides the flag (like start/stop_channel does)
            lane.channel_on = not lane.channel_on

        def input_truth(self):
            return {"state": "ok", "usable": True, "label": "mic", "reason": "",
                    "test_input": False, "stalled": False, "open": False}

        def input_block_reason(self):
            return ""

        def refresh_devices(self):
            return {}

        def input_device_state(self):
            return {"state": "ok", "usable": True, "label": "mic", "reason": "",
                    "test_input": False}

    ctrl.audio = StubAudio()
    ctrl.client = None
    from heads.station import StationWindow
    win = StationWindow(ctrl, cfg)
    ctrl.station = win
    ctrl.mode = "station"
    win.sync_heads()
    head = ctrl.station_heads["cli"]
    assert not hasattr(win.panels["cli"], "chan_btn"), "legacy Voice-channel toggle is back"

    def painted_on():
        head.update_state()
        return head.btn_channel.get_style_context().has_class("channel-on")

    assert ctrl.lanes["cli"].channel_on is False and not painted_on()
    head.btn_channel.clicked()               # the real clicked signal
    assert toggles == ["cli"]
    assert ctrl.lanes["cli"].channel_on is True and painted_on()
    head.btn_channel.clicked()
    assert toggles == ["cli", "cli"]
    assert ctrl.lanes["cli"].channel_on is False and not painted_on()

    # a REFUSED open must stay painted OFF (never a lying ON)
    class DeadAudio(StubAudio):
        def toggle_channel(self, lid):
            toggles.append("refused:" + lid)     # engine declines, flag stays off

    ctrl.audio = DeadAudio()
    head.btn_channel.clicked()
    assert toggles[-1] == "refused:cli"
    assert ctrl.lanes["cli"].channel_on is False
    assert not painted_on(), \
        "the Station must not keep showing an open channel the engine refused"
    win.destroy()


def test_note_reaches_the_journal(tmp_path):
    """AudioEngine._note must land in the controller's journal.

    A blanket rename once turned the helper's body into `self._note(...)` —
    infinite recursion, swallowed by its own try/except, so EVERY audio-engine
    timing event (ptt_down, speech_end, clip_captured, stt_*, tts_*, mouth_onset,
    speech_done) vanished and the journal stopped growing while the app kept
    working. The auditor caught it; this pins it."""
    import json
    import os

    from heads.audio import AudioEngine
    from heads.config import Config
    from heads.controller import StationController
    from heads.timing import TimingJournal

    path = str(tmp_path / "journal.jsonl")
    cfg = Config(str(tmp_path / "cfg.json"))
    ctrl = StationController(cfg)
    ctrl.journal = TimingJournal(path)
    eng = AudioEngine.__new__(AudioEngine)
    eng.ctrl = ctrl

    rid = ctrl.open_round_trip("cli")
    eng._note("ptt_down", lane="cli", rt_id=rid, origin="button",
              device="fake-mic", borrowed_channel=True)
    ctrl.note_event("speech_done", lane="cli", rt_id=rid, metrics={"x": 1})

    assert os.path.exists(path), "the journal file was never written"
    rows = [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]
    names = [r.get("name") for r in rows]
    assert "ptt_down" in names, f"helper did not reach the journal: {names}"
    assert "speech_done" in names
    assert any(r.get("borrowed_channel") for r in rows)
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "audio.py"), encoding="utf-8").read()
    body = src[src.index("    def _note("):src.index("    def _safe_input_device(")]
    assert "self.ctrl.note_event(" in body and "self._note(name" not in body, \
        "_note must delegate to the controller, never to itself"


def _load_sq():
    import importlib, sys as _sys
    qa = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "qa")
    if qa not in _sys.path:
        _sys.path.insert(0, qa)
    importlib.invalidate_caches()
    import station_qa as sq
    return sq


def _map_line(window, point, *, wall=None, pid=4242, xid=31337, generation=1):
    meta = {"wall_time": time.time() if wall is None else wall,
            "monotonic_time": time.monotonic(), "pid": pid,
            "window_xid": xid, "generation": generation}
    payload = {"_window": json.loads(window), "cli.chan_btn": json.loads(point),
               "__map": meta}
    return "2026-10-22 02:00:00 i INFO [station-map] " + json.dumps(payload) + "\n"


def test_station_qa_prefers_the_apps_own_control_map(tmp_path):
    """AU round #3: the harness kept clicking its own stale probe point
    ([338,508]) while the app had already published the real toggle at
    [346,596]. station_qa must consume the app's [station-map] when present."""
    sq = _load_sq()
    log = tmp_path / "app.log"
    log.write_text(_map_line("[284, 132, 1385, 880]", "[346, 596]"), encoding="utf-8")
    m = sq.app_control_map(str(log))
    assert m.get("cli.chan_btn") == [346, 596], m
    got, src = sq.layout(str(tmp_path / "cfg.json"), 1385, 880, str(log))
    assert "app:" in src and got["cli.chan_btn"] == [346, 596], src
    assert sq.app_control_map(str(tmp_path / "empty.log")) == {}
    # the LAST map line in a log wins (the app re-publishes while open)
    log.write_text(_map_line("[0, 0, 1120, 760]", "[100, 100]")
                   + _map_line("[0, 0, 1120, 760]", "[1028, 582]",
                               generation=2), encoding="utf-8")
    assert sq.app_control_map(str(log))["cli.chan_btn"] == [1028, 582]


def test_station_qa_ignores_stale_scratch_logs(tmp_path, monkeypatch):
    """AU round #7 item 3: a leftover /tmp QA log carrying an old 1385x880 map
    used to OVERRIDE the live window's own 1120x760 map purely because of glob
    ordering, sending clicks to [1245,538] instead of [1028,582]. The primary
    app log is the authority; scratch logs are a last-resort fallback."""
    sq = _load_sq()
    live = tmp_path / "heads.log"
    live.write_text(_map_line("[300, 120, 1120, 760]", "[1028, 582]"), encoding="utf-8")
    stale = tmp_path / "live_old_run.log"
    stale.write_text(_map_line("[284, 132, 1385, 880]", "[1245, 538]"), encoding="utf-8")
    os.utime(stale, (time.time() + 3600, time.time() + 3600))   # scratch looks NEWER
    monkeypatch.setattr(sq, "PRIMARY_LOG", str(live))
    monkeypatch.setattr(sq, "STALE_SCRATCH", (str(stale),))
    m, src, _age = sq.app_control_map_with_source()
    assert m["cli.chan_btn"] == [1028, 582], (m, src)
    assert "scratch" not in src, src
    # and with NO primary map, the scratch fallback is still used (and named)
    live.write_text("nothing here\n", encoding="utf-8")
    m2, src2, _ = sq.app_control_map_with_source()
    assert m2["cli.chan_btn"] == [1245, 538] and "scratch-fallback" in src2, src2


def test_station_qa_source_prefix_is_the_accepted_map_contract(tmp_path, monkeypatch):
    """AU round #9 defect: layout() stopped returning the literal
    'app:control_map', but station_qa's CLI still compared against it, so a
    perfectly good live map was discarded and the harness fell back to
    probe_layout's stale coordinates (clicks reported 'unknown control
    cli.chan_btn', known=[]).

    The rule that makes this hard to break: a source beginning with 'app:' means
    an ACCEPTED (non-empty) map was returned, and a REFUSAL is prefixed
    'app-refused:' - so a caller can distinguish them by prefix alone, which a
    bare startswith('app:') check on the OLD strings could not do (the refusals
    used to read 'app:heads.log:stale:800s' and WOULD have matched).

    Deliberately tests app_control_map_with_source() for the refusal cases:
    layout() falls through to a second-process layout probe there, which needs a
    display and does not belong in a unit test.
    """
    sq = _load_sq()
    live = tmp_path / "heads.log"
    live.write_text(_map_line("[300, 120, 1120, 760]", "[346, 640]"), encoding="utf-8")
    monkeypatch.setattr(sq, "PRIMARY_LOG", str(live))
    monkeypatch.setattr(sq, "STALE_SCRATCH", ())

    def cli_accepts(source: str) -> bool:      # the CLI's actual predicate
        return source.startswith("app:")

    m, src, _age = sq.app_control_map_with_source(
        expect_window_size=(1120, 760))
    assert m.get("cli.chan_btn") == [346, 640], m
    assert src == "app:" + os.path.basename(str(live)), src
    assert cli_accepts(src) and not src.startswith("app-refused"), src

    got, src2 = sq.layout(str(tmp_path / "cfg.json"), 1120, 760, str(live))
    assert cli_accepts(src2), src2
    assert got.get("cli.chan_btn") == [346, 640], got   # app maps are FLAT

    # stale -> refused with a prefix the CLI must NOT accept
    old = time.time() - 7200
    live.write_text(_map_line("[300, 120, 1120, 760]", "[346, 640]",
                              wall=old), encoding="utf-8")
    os.utime(live, (old, old))
    m3, src3, _ = sq.app_control_map_with_source(ttl_s=600)
    assert m3 == {} and src3.startswith("app-refused:") and "stale" in src3, src3
    assert not cli_accepts(src3), src3

    # size mismatch -> same rule (fresh mtime so TTL is not the reason)
    live.write_text(_map_line("[300, 120, 1120, 760]", "[346, 640]"), encoding="utf-8")
    m4, src4, _ = sq.app_control_map_with_source(expect_window_size=(1400, 900))
    assert m4 == {} and src4.startswith("app-refused:") and "size-mismatch" in src4, src4
    assert not cli_accepts(src4), src4

    # scratch fallback is an ACCEPTED map and stays labelled as scratch
    live.write_text("no map here\n", encoding="utf-8")
    scratch = tmp_path / "live_old.log"
    scratch.write_text(_map_line("[0, 0, 1120, 760]", "[999, 999]"), encoding="utf-8")
    monkeypatch.setattr(sq, "STALE_SCRATCH", (str(scratch),))
    m5, src5, _ = sq.app_control_map_with_source()
    assert m5.get("cli.chan_btn") == [999, 999] and cli_accepts(src5), src5
    assert "scratch-fallback" in src5, src5


def test_station_qa_cli_refuses_to_click_probe_coordinates(monkeypatch, capsys):
    """Round #9's silent fallback, closed at the CLI boundary.

    If the live map cannot be used, clicking probe coordinates is WORSE than
    doing nothing: the click lands on some other widget and still reports
    success (that is exactly how a valid map became an 'unknown control
    cli.chan_btn, known=[]' run). station_qa must exit 4 unless the operator
    deliberately opts into the second-process probe.
    """
    import importlib
    sq = _load_sq()
    importlib.reload(sq)

    # a live Station window exists, but the map is REFUSED (stale)
    monkeypatch.setattr(sq, "live_station_geometry",
                        lambda title: [{"x": 284, "y": 192, "w": 1120, "h": 760,
                                        "name": "HologramChat Station"}])
    monkeypatch.setattr(sq, "layout",
                        lambda cfg, w, h, log="", live_window=None: (
                            {"controls": {"cli.chan_btn": [1, 1]},
                             "_window": [0, 0, 999, 999]},
                            "app-refused:heads.log:stale:800s"))
    monkeypatch.delenv("STATION_QA_ALLOW_PROBE", raising=False)
    monkeypatch.setattr("sys.argv", ["station_qa", "click", "cli.chan_btn",
                                     "--config", "x.json"])
    rc = sq.main()
    out = capsys.readouterr().out
    assert rc == 4, (rc, out)
    assert "REFUSED" in out and "stale" in out, out
    assert '"fell_back_to_probe_layout": false' in out, out

    # with the explicit opt-in it may fall back, and says so
    monkeypatch.setenv("STATION_QA_ALLOW_PROBE", "1")
    monkeypatch.setattr(sq, "click", lambda *a, **k: None)   # real name: click(x, y)
    rc2 = sq.main()
    out2 = capsys.readouterr().out
    assert '"fell_back_to_probe_layout": true' in out2, out2
    assert rc2 != 4


def test_station_qa_refuses_stale_geometry_and_old_maps(tmp_path, monkeypatch):
    """A plausible-but-wrong map is worse than none: mismatched window size or a
    map older than the TTL must return empty so the caller fails loudly."""
    sq = _load_sq()
    live = tmp_path / "heads.log"
    live.write_text(_map_line("[284, 132, 1385, 880]", "[1245, 538]"), encoding="utf-8")
    monkeypatch.setattr(sq, "PRIMARY_LOG", str(live))
    monkeypatch.setattr(sq, "STALE_SCRATCH", ())
    m, src, _ = sq.app_control_map_with_source(expect_window_size=(1120, 760))
    assert m == {} and "size-mismatch" in src, src
    old = time.time() - 7200
    live.write_text(_map_line("[284, 132, 1385, 880]", "[1245, 538]",
                              wall=old), encoding="utf-8")
    os.utime(live, (old, old))
    m2, src2, _ = sq.app_control_map_with_source(ttl_s=600)
    assert m2 == {} and "stale" in src2, src2
    # same file, TTL disabled -> usable again (explicit opt-out, not silence)
    assert sq.app_control_map_with_source(ttl_s=0)[0]["cli.chan_btn"] == [1245, 538]


def test_station_qa_refuses_moved_or_different_window_map(tmp_path):
    sq = _load_sq()
    log = tmp_path / "app.log"
    log.write_text(_map_line("[284, 192, 1120, 760]", "[346, 640]",
                             pid=41, xid=91), encoding="utf-8")
    live = {"x": 102, "y": 129, "w": 1120, "h": 760,
            "pid": 41, "xid": 91}
    got, source, _ = sq.app_control_map_with_source(
        str(log), expect_window=live)
    assert got == {} and "position-mismatch" in source, source

    live.update(x=284, y=192, pid=42, xid=92)
    got, source, _ = sq.app_control_map_with_source(
        str(log), expect_window=live)
    assert got == {} and "identity-mismatch" in source, source


def test_station_qa_refuses_map_while_same_window_layout_is_dirty(tmp_path):
    sq = _load_sq()
    log = tmp_path / "app.log"
    pid, xid = 41, 91
    current = time.time()
    log.write_text(_map_line("[284, 192, 1120, 760]", "[346, 640]",
                             wall=current, pid=pid, xid=xid, generation=4),
                   encoding="utf-8")
    dirty = {"wall_time": current + 0.01, "monotonic_time": time.monotonic(),
             "pid": pid, "window_xid": xid, "generation": 5}
    with log.open("a", encoding="utf-8") as fh:
        fh.write("2026-10-22 02:00:01 i INFO [station-map-dirty] "
                 + json.dumps(dirty) + "\n")
    live = {"x": 284, "y": 192, "w": 1120, "h": 760,
            "pid": pid, "xid": xid}
    got, source, _ = sq.app_control_map_with_source(str(log), expect_window=live)
    assert got == {} and "map-dirty" in source, source

    # Once the debounced post-layout publication lands, that generation is
    # safe to click even though the invalidation record remains in the log.
    with log.open("a", encoding="utf-8") as fh:
        fh.write(_map_line("[284, 192, 1120, 760]", "[882, 220]",
                           wall=current + 0.02, pid=pid, xid=xid,
                           generation=5))
    got, source, _ = sq.app_control_map_with_source(str(log), expect_window=live)
    assert got.get("second_chk") is None  # fixture only includes chan_btn
    assert got.get("cli.chan_btn") == [882, 220] and source.startswith("app:"), source


def test_station_qa_uses_embedded_map_time_and_refuses_legacy_map(tmp_path):
    sq = _load_sq()
    log = tmp_path / "app.log"
    old = time.time() - 7200
    log.write_text(_map_line("[0, 0, 1120, 760]", "[100, 100]",
                             wall=old), encoding="utf-8")
    os.utime(log, None)  # unrelated recent log activity cannot refresh the map
    got, source, _ = sq.app_control_map_with_source(str(log), ttl_s=600)
    assert got == {} and "stale" in source, source

    legacy = {"_window": [0, 0, 1120, 760], "cli.chan_btn": [100, 100]}
    log.write_text("[station-map] " + json.dumps(legacy) + "\n", encoding="utf-8")
    got, source, _ = sq.app_control_map_with_source(str(log))
    assert got == {} and "identity-missing" in source, source
