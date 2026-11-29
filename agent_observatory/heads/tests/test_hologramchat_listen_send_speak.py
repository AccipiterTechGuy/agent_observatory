"""Regressions for the HologramChat card "reliable listening, sending and audible replies".

Each test reproduces one shape from the 2026-10-24 incident FIRST (the shape that failed), then
pins the corrected behaviour. Run under /usr/bin/python3 (GTK/GStreamer):

    cd agent_observatory && /usr/bin/python3 -m pytest -q heads/tests/test_hologramchat_listen_send_speak.py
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

from heads import audio as audio_mod          # noqa: E402
from heads import devices as devices_mod      # noqa: E402
from heads.audio import AudioEngine           # noqa: E402

BUF = 3200                       # 100 ms of 16 kHz mono s16 (pulsesrc-sized)
QUIET = (b"\x10\x00\xf0\xff" * (BUF // 4))         # ~0.0005 RMS: a room's noise floor
LOUD = (b"\x00\x30\x00\xd0" * (BUF // 4))          # ~0.37 RMS: speech


# --------------------------------------------------------------- doubles
class Lane(SimpleNamespace):
    def phase(self):
        return "talking" if self.voice_phase == "talking" else "idle"


class Ctrl:
    def __init__(self):
        self.lanes = {"cli": Lane(lane_id="cli", voice_state="idle", channel_on=False,
                                  voice_phase="", voice="", pane_id="pane-A",
                                  last_spoke={}, status=""),
                      "local_llm": Lane(lane_id="local_llm", voice_state="idle",
                                        channel_on=False, voice_phase="", voice="",
                                        pane_id="", last_spoke={}, status="")}
        self.lines, self.events, self.statuses, self.outcomes = [], [], [], []
        self._epoch = {"cli": 0, "local_llm": 0}
        self.last_lane_touched = "cli"
        self.tts_active_engine = "kokoro"
        self.rt = 0

    def set_voice_state(self, lane, st): self.lanes[lane].voice_state = st
    def note_station_line(self, lane, text, kind="system"): self.lines.append((lane, text))
    def note_event(self, name, lane="", rt_id="", **kw): self.events.append((name, kw))
    def open_round_trip(self, lane, rt_id="", condition=""):
        self.rt += 1
        return f"rt{self.rt}"
    def current_rt(self, lane): return f"rt{self.rt}"
    def epoch(self, lane): return self._epoch[lane]
    def bump_epoch(self, lane, reason=""):
        self._epoch[lane] += 1
        return self._epoch[lane]
    def invalidate_lane(self, lane, reason=""): return self.bump_epoch(lane, reason)
    def set_status(self, lane, text): self.statuses.append((lane, text))
    def set_agent_talking(self, lane, on): self.lanes[lane].voice_phase = "talking" if on else ""
    def capture_clip_tag(self, lane): return {"lane": lane, "pane_id": "pane-A", "t": time.time()}
    def sidecar_voice_id(self, engine=""): return "af_heart"
    def note_speech_outcome(self, lane, rec, text): self.outcomes.append(rec)
    def latency_snapshot(self, lane=""): return {}
    def note_context(self, *a, **kw): pass


def engine(cfg_audio=None):
    eng = AudioEngine.__new__(AudioEngine)
    eng.ctrl = Ctrl()
    eng.cfg = {"audio": {"vad_on_rms": 0.02, "silence_ms": 600, "mute_all": False,
                         "output_device": "", "output_label": "", "early_end": False,
                         **(cfg_audio or {})},
               "sidecar_base": "http://sidecar.invalid"}
    eng.levels = {"input": 0.0, "output": 0.0}
    eng._cap = None
    eng._cap_lock = threading.Lock()
    eng._chan = {}
    eng._speaking = {}
    eng._spoken = {}
    eng._clip_ctx = {}
    eng._out_levels = []
    eng._out_last_at = 0.0
    eng._echo_coupling = {}
    eng._ptt_lane = None
    eng._ptt_started = 0.0
    eng._last_open_at = time.monotonic()
    eng._last_heard_at = 0.0
    eng._level_at = 0.0
    eng.input_state = {"state": "ok", "usable": True, "device": "mic", "label": "Test mic"}
    eng.input_is_test = False
    eng.devices = {"sources": ["mic"], "sinks": [], "default_source": "mic",
                   "default_sink": "sink-A", "inputs": [], "input_rows": [],
                   "output_rows": [{"name": "sink-A", "label": "Speaker A",
                                    "friendly": "Speaker A · system default",
                                    "is_default": True, "muted": False,
                                    "volume_pct": 60, "form_factor": ""}]}
    eng.player = audio_mod.WavPlayer()
    eng.transmits = []
    eng._transmit = lambda lane, pcm, rt_id="": eng.transmits.append((lane, pcm))
    eng.errors = []
    eng._err = lambda lane, code, msg: (eng.errors.append((lane, code, str(msg))),
                                        eng.ctrl.set_voice_state(lane, "error"))
    eng._note = lambda name, lane="", rt_id="", **kw: eng.ctrl.events.append(
        (name, dict(kw, _t=time.monotonic())))
    eng._set_state = lambda lane, st: eng.ctrl.set_voice_state(lane, st)
    eng._paint_mouth = lambda *a: None
    return eng


def open_cap(eng, owner=("channel", "cli")):
    eng._cap = {"samples": [], "owner": owner, "start_t": time.monotonic(),
                "pipe": object(), "device": "mic", "lock": threading.Lock(),
                "base": 0, "bytes": 0}
    return eng._cap


def feed(eng, data, n=1):
    for _ in range(n):
        eng._ingest_buffer(eng._cap, data)
        eng.levels["input"] = audio_mod.rms_i16(data)


# ===================================================== B. honest microphone
def test_quiet_pcm_is_listening_not_dead_and_missing_buffers_is_a_stall():
    """Incident shape: quiet but FLOWING capture was called dead after 4 s."""
    eng = engine()
    open_cap(eng)
    eng._last_open_at = time.monotonic() - 30          # open for a long while
    feed(eng, QUIET, 5)
    eng._last_heard_at = time.monotonic() - 30         # nothing loud for 30 s
    assert eng.input_stalled() is False, "quiet PCM must never read as a dead input"
    sig = eng.input_signal()
    assert sig["capture"] == "flowing" and sig["sound"] == "quiet"
    feed(eng, LOUD)
    assert eng.input_signal()["sound"] == "speech"
    # actual missing buffers: no data for longer than NO_DATA_STALL_S
    eng._last_buffer_at = time.monotonic() - (audio_mod.NO_DATA_STALL_S + 1)
    assert eng.input_stalled() is True
    assert eng.input_signal()["capture"] == "no-data"


def test_digital_silence_and_system_mute_are_warnings_with_a_cause_then_recover():
    eng = engine()
    open_cap(eng)
    eng.ctrl.lanes["cli"].channel_on = True
    eng.ctrl.lanes["cli"].voice_state = "listening"
    zeros = b"\x00" * BUF
    feed(eng, zeros, 3)
    eng._zero_since = time.monotonic() - (audio_mod.DIGITAL_SILENCE_S + 0.5)
    assert eng.input_signal()["sound"] == "digital-silence"
    eng.check_capture_health()
    assert [e[1] for e in eng.errors] == ["mic-silent"]
    assert eng.ctrl.lanes["cli"].voice_state == "error"
    eng.check_capture_health()                        # same problem: said ONCE
    assert len(eng.errors) == 1
    feed(eng, QUIET)                                   # noise floor is back
    eng.check_capture_health()
    assert eng.ctrl.lanes["cli"].voice_state == "listening"
    assert any("microphone OK again" in t for _l, t in eng.ctrl.lines)
    # the system reports the capture source muted
    eng._muted_sources = {"mic"}
    assert eng.input_signal()["muted"] is True
    eng.check_capture_health()
    assert eng.errors[-1][1] == "mic-muted"
    eng._muted_sources = set()
    eng.check_capture_health()
    assert eng.ctrl.lanes["cli"].voice_state == "listening"


def test_stall_while_bluetooth_headset_is_still_waking_is_not_reported():
    eng = engine()
    eng._cap = {"samples": [], "owner": ("ptt", "cli"), "pipe": None, "waking": {}}
    eng._last_open_at = time.monotonic() - 10
    assert eng.input_stalled() is False
    assert eng.input_signal()["capture"] == "waking"


def test_mic_problem_wording_is_shared_by_banner_chip_and_lane():
    from heads.station import mic_problem, mic_word
    quiet = {"open": True, "usable": True, "label": "Jabra",
             "signal": {"capture": "flowing", "sound": "quiet", "muted": False}}
    assert mic_problem(quiet) is None and mic_word(quiet) == "listening"
    nodata = dict(quiet, signal={"capture": "no-data", "data_age_s": 3.0})
    assert "No audio data" in mic_problem(nodata)[0] and mic_word(nodata) == "check"
    muted = dict(quiet, signal={"capture": "flowing", "sound": "quiet", "muted": True})
    assert "muted" in mic_problem(muted)[0]
    assert mic_word({"open": False, "usable": True}) == "ready"


def test_monitor_is_never_chosen_automatically_but_a_real_mic_is():
    mic = devices_mod.InputDevice(name="usb-mic", description="USB mic",
                                  kind=devices_mod.KIND_MICROPHONE)
    mon = devices_mod.InputDevice(name="sink.monitor", description="Monitor of sink",
                                  kind=devices_mod.KIND_MONITOR, is_monitor=True)
    st = devices_mod.choose_input("", [mon, mic], default_source="sink.monitor")
    assert st["device"] == "usb-mic" and st["usable"]
    st = devices_mod.choose_input("", [mon], default_source="sink.monitor")
    assert not st["usable"], "a playback monitor is never used as the microphone"


# ===================================================== F. bounded capture
def test_open_channel_retains_bounded_pcm_through_silence_and_many_utterances():
    """Incident shape: every buffer was appended forever (~110 MiB/hour)."""
    eng = engine()
    cap = open_cap(eng)
    eng.ctrl.lanes["cli"].channel_on = True
    eng._chan["cli"] = {"on": True, "saw_speech": False, "last_loud": 0.0,
                        "recording": False, "consumed": 0, "barge_ticks": 0}
    cur = eng._chan["cli"]
    peak = 0
    now = [1000.0]

    def tick(data):
        feed(eng, data)
        now[0] += 0.1
        eng._vad_step("cli", cur, now[0])

    # 10 minutes of silence = 6000 buffers; retention stays at the pre-roll
    for _ in range(6000):
        tick(QUIET)
        peak = max(peak, audio_mod.cap_retained_bytes(cap))
    assert peak <= int(audio_mod.PREROLL_S * audio_mod.BYTES_PER_S) + 2 * BUF
    # 200 utterances of 1 s speech + 1 s pause, each sent exactly once and whole
    for _ in range(200):
        for _ in range(10):
            tick(LOUD)
        for _ in range(10):
            tick(QUIET)
        peak = max(peak, audio_mod.cap_retained_bytes(cap))
    assert len(eng.transmits) == 200
    for _lane, clip in eng.transmits:
        loud = clip.count(LOUD)
        assert loud == 10, "each clip carries its whole utterance"
        assert len(clip) <= (10 + 10 + 8) * BUF, "and no audio from earlier utterances"
    # retained stays bounded by pre-roll + one utterance + its silence wait
    assert peak <= (int(audio_mod.PREROLL_S * 10) + 10 + 10 + 2) * BUF
    assert cap["base"] > 6000, "consumed audio was really discarded"


def test_pathological_long_utterance_is_bounded_and_sent():
    eng = engine()
    cap = open_cap(eng)
    eng.ctrl.lanes["cli"].channel_on = True
    eng._chan["cli"] = {"on": True, "saw_speech": False, "last_loud": 0.0,
                        "recording": False, "consumed": 0, "barge_ticks": 0}
    cur = eng._chan["cli"]
    t = 0.0
    for _ in range(int((audio_mod.MAX_UTTERANCE_S + 2) * 10)):
        feed(eng, LOUD)
        t += 0.1
        eng._vad_step("cli", cur, t)
    assert eng.transmits, "the over-long utterance was sent, not held forever"
    assert audio_mod.cap_retained_bytes(cap) <= int(
        audio_mod.MAX_UTTERANCE_S * 1.25 * audio_mod.BYTES_PER_S) + BUF
    assert any("passed" in text for _l, text in eng.ctrl.lines)


def test_longest_single_message_follows_the_setting_and_is_clamped():
    """2026-10-25: Settings → Longest single message (1-10 min). A 3-minute setting keeps
    a 2-minute story in ONE message; the measured range bounds a hand-edited config."""
    from heads.station import UTTERANCE_CHOICES
    assert [v for v, _ in UTTERANCE_CHOICES] == ["60", "120", "180", "300", "600"]
    eng = engine({"max_utterance_s": 180})
    cap = open_cap(eng)
    eng.ctrl.lanes["cli"].channel_on = True
    eng._chan["cli"] = {"on": True, "saw_speech": False, "last_loud": 0.0,
                        "recording": False, "consumed": 0, "barge_ticks": 0}
    cur = eng._chan["cli"]
    t = 0.0
    for _ in range(1200):                          # 2 min of continuous speech
        feed(eng, LOUD)
        t += 0.1
        eng._vad_step("cli", cur, t)
    assert not eng.transmits, "a 2-minute message is not cut under a 3-minute setting"
    for _ in range(620):                           # past 3 min
        feed(eng, LOUD)
        t += 0.1
        eng._vad_step("cli", cur, t)
    assert len(eng.transmits) == 1
    assert audio_mod.cap_retained_bytes(cap) <= int(180 * 1.25 * audio_mod.BYTES_PER_S) + BUF
    assert any("3 min" in text for _l, text in eng.ctrl.lines)
    for raw, want in ((5, 30.0), (99999, 600.0), ("x", audio_mod.MAX_UTTERANCE_S)):
        eng.cfg["audio"]["max_utterance_s"] = raw
        assert eng._max_utterance_s() == want


def test_stop_channel_flush_and_same_lane_ptt_borrow_keep_their_boundaries():
    eng = engine()
    cap = open_cap(eng)
    eng.ctrl.lanes["cli"].channel_on = True
    eng._chan["cli"] = {"on": True, "saw_speech": False, "last_loud": 0.0,
                        "recording": False, "consumed": 0, "barge_ticks": 0}
    for _ in range(50):
        feed(eng, QUIET)                    # 5 s of quiet: trimmed to pre-roll
    # PTT borrows the channel: its window is owned while held
    eng.muted = lambda: False
    eng._lane_visible = lambda _l: True
    eng.cancel_speak = lambda *a, **k: None
    eng.ctrl.invalidate_lane = lambda *a, **k: 0
    eng._safe_input_device = lambda: "mic"
    eng.ptt_down("cli", origin="key")
    start = cap["ptt_from"]
    for _ in range(30):                     # 3 s held; trimming must not eat it
        feed(eng, LOUD)
    assert cap["base"] <= start
    eng._ptt_started = time.monotonic() - 3.0
    eng.ptt_up("cli")
    clip = eng.transmits[-1][1]
    assert clip.count(LOUD) == 30, "the whole borrowed hold, from its own start"
    # stop-channel flush sends exactly the in-progress segment
    cur = eng._chan["cli"]
    cur.update(recording=True, saw_speech=True, consumed=audio_mod.cap_end(cap))
    for _ in range(7):
        feed(eng, LOUD)
    eng._teardown_capture = lambda: setattr(eng, "_cap", None)
    eng.stop_channel("cli")
    assert eng.transmits[-1][1].count(LOUD) == 7


def test_accelerated_ingest_retention_stays_flat():
    """Retention logic only (not process memory): 2 s of wall time feeding 20 s
    of audio at 10x cadence through the production ingest path while silent.
    The real timed process-memory sample of a running app is QA evidence
    (docs/train/hologramchat_listen_send_speak_2026-10/evidence/co/memory_*)."""
    eng = engine()
    cap = open_cap(eng)
    eng._chan["cli"] = {"on": True, "recording": False, "consumed": 0}
    t_end = time.monotonic() + 2.0
    sizes = []
    while time.monotonic() < t_end:
        feed(eng, QUIET, 10)                # 1 s of audio per 0.1 s wall (10x)
        sizes.append(audio_mod.cap_retained_bytes(cap))
        time.sleep(0.1)
    assert max(sizes) <= int(audio_mod.PREROLL_S * audio_mod.BYTES_PER_S) + 2 * BUF
    assert sizes[-1] <= sizes[len(sizes) // 2] + BUF


# ===================================================== E. early end of turn
def early_engine(stt_text, silence_ms=3000):
    eng = engine({"silence_ms": silence_ms, "early_end": True})
    open_cap(eng)
    eng.ctrl.lanes["cli"].channel_on = True
    calls = []

    def stt(pcm):
        calls.append(len(pcm))
        return {"ok": True, "text": stt_text, "engine": "parakeet"}
    eng._stt_request = stt
    sent = []
    eng._transmit = lambda lane, pcm, rt_id="", pre_stt=None: sent.append((pcm, pre_stt))
    eng._chan["cli"] = {"on": True, "saw_speech": False, "last_loud": 0.0,
                        "recording": False, "consumed": 0, "barge_ticks": 0}
    return eng, eng._chan["cli"], calls, sent


def run_vad(eng, cur, data, n, t):
    for _ in range(n):
        feed(eng, data)
        t += 0.1
        eng._vad_step("cli", cur, t)
        time.sleep(0.002)               # let the background transcript land
    return t


def test_finished_sentence_is_sent_long_before_the_configured_pause():
    """Card E: the 3 s pause no longer delays a turn whose sentence is complete."""
    eng, cur, calls, sent = early_engine("What is seven times eleven?")
    t = run_vad(eng, cur, LOUD, 12, 0.0)
    t = run_vad(eng, cur, QUIET, 15, t)            # 1.5 s: a breath, not yet a sentence end
    assert sent == [], "a short breath after a full stop does not send (2026-10-25)"
    t = run_vad(eng, cur, QUIET, 7, t)             # 2.2 s of quiet, pause is 3 s
    assert len(sent) == 1, "sent at the sentence end, not after 3 s"
    pcm, spec = sent[0]
    assert spec is not None and spec["result"]["text"].endswith("?")
    assert len(calls) == 1, "the clip is transcribed once, not twice"
    assert pcm.count(LOUD) == 12
    assert any(n == "speech_end" and kw.get("how") == "sentence-complete"
               for n, kw in eng.ctrl.events)


def test_mid_sentence_pause_still_waits_and_new_speech_voids_the_guess():
    eng, cur, calls, sent = early_engine("so I think that the", silence_ms=2000)
    t = run_vad(eng, cur, LOUD, 10, 0.0)
    t = run_vad(eng, cur, QUIET, 12, t)            # 1.2 s: guess has no full stop
    assert sent == [], "a natural mid-sentence pause is not clipped"
    t = run_vad(eng, cur, LOUD, 8, t)              # they carry on talking
    assert cur.get("spec") is None
    t = run_vad(eng, cur, QUIET, 25, t)            # the full 2 s pause passes
    assert len(sent) == 1 and sent[0][1] is None, "deadline: the whole clip, fresh STT"
    assert sent[0][0].count(LOUD) == 18


# ===================================================== D. interruption / echo
def test_loud_input_during_tts_used_to_be_ignored_and_now_barges_in():
    """Incident shape: the VAD level was forced to zero while the head talked."""
    eng = engine()
    open_cap(eng)
    eng.ctrl.lanes["cli"].channel_on = True
    eng.ctrl.lanes["cli"].voice_phase = "talking"
    eng._speaking["cli"] = {"cancel": threading.Event()}
    cancelled = []
    eng.cancel_speak = lambda lane, reason="": (cancelled.append(reason),
                                                eng._speaking.pop(lane, None))
    eng._echo_coupling["sink-A"] = 0.05          # a headset: little echo
    cur = {"on": True, "saw_speech": False, "last_loud": 0.0, "recording": False,
           "consumed": 0, "barge_ticks": 0}
    eng._chan["cli"] = cur
    t = 100.0
    for _ in range(audio_mod.BARGE_TICKS):
        eng._out_levels.append((time.monotonic(), 0.2))
        feed(eng, LOUD)
        t += 0.08
        eng._vad_step("cli", cur, t)
    assert cancelled == ["voice barge-in"], "the operator's voice stops the speech"
    assert cur["recording"] is True and cur["during_speech"] is True
    assert any(n == "vad_speech_start" and kw.get("barge_in") for n, kw in eng.ctrl.events)


def test_output_only_echo_never_self_triggers_even_at_full_coupling():
    eng = engine()
    open_cap(eng)
    eng.ctrl.lanes["cli"].voice_phase = "talking"
    eng._speaking["cli"] = {"cancel": threading.Event()}
    cancelled = []
    eng.cancel_speak = lambda lane, reason="": cancelled.append(reason)
    cur = {"on": True, "saw_speech": False, "last_loud": 0.0, "recording": False,
           "consumed": 0, "barge_ticks": 0}
    t = 0.0
    import math
    for i in range(200):                       # 16 s of the head's own voice
        out = 0.15 + 0.1 * abs(math.sin(i / 3))
        eng._out_levels.append((time.monotonic(), out))
        eng.levels["input"] = out * 0.9        # a speaker right next to the mic
        t += 0.08
        eng._vad_step("cli", cur, t)
    assert cancelled == [] and not cur["recording"] and not eng.transmits
    # the echo tail after playback ends is still gated
    eng.ctrl.lanes["cli"].voice_phase = ""
    eng._out_last_at = time.monotonic()
    eng.levels["input"] = 0.2
    eng._vad_step("cli", cur, t + 0.08)
    assert not cur["recording"]


def test_transcript_of_the_heads_own_words_is_dropped_but_a_stop_word_is_not():
    from heads.voice_loop import VoiceFlow
    flow = VoiceFlow.__new__(VoiceFlow)
    spoken = {"text": "the build passed and all forty tests are green", "start": 1.0,
              "end": None}
    flow.audio = SimpleNamespace(spoken_echo_context=lambda lane: dict(spoken))
    assert flow.is_own_echo("cli", "all forty tests are green", {"during_speech": True})
    assert not flow.is_own_echo("cli", "please also check the linter",
                                {"during_speech": True})
    assert not flow.is_own_echo("cli", "all forty tests are green", {"during_speech": False,
                                "segment_started": 50.0}) or spoken["end"] is None
    spoken["end"] = 10.0
    assert flow.is_own_echo("cli", "tests are green", {"segment_started": 10.5})
    assert not flow.is_own_echo("cli", "tests are green", {"segment_started": 30.0})
    # a stop word during speech is honoured before the echo check
    sent, stopped = [], []
    flow.ctrl = SimpleNamespace(lane_busy=lambda l: True, note_event=lambda *a, **k: None,
                                lanes={"cli": SimpleNamespace(channel_on=True)})
    flow.pollers, flow._send_inflight, flow._local_inflight = {}, {}, {}
    flow._last_stop = {}
    flow.cancel_native_lane = lambda lane, reason: stopped.append(reason)
    flow.pane_for = lambda l: ""
    flow.set_status = lambda *a: None
    flow.transcribe_to = lambda *a: sent.append(a)
    flow.audio._speaking = {"cli": {}}
    flow.audio._set_state = lambda *a: None
    flow.on_transcript("cli", "stop", {}, {"during_speech": True})
    assert stopped and not sent
    flow._last_stop = {}
    flow.on_transcript("cli", "tests are green", {}, {"during_speech": True})
    assert not sent, "the head's own words are never sent as the operator's turn"


# ===================================================== A4. output selection
def rows(*names, default="", muted=()):
    return [{"name": n, "label": n.upper(), "friendly": n.upper(), "is_default": n == default,
             "muted": n in muted, "volume_pct": 50, "form_factor": ""} for n in names]


def test_stale_pinned_output_is_missing_not_default_and_label_is_corrected():
    """Incident: pinned bluez sink vanished; label still said '· system default'."""
    r = rows("alsa_output.usb-Jabra_Link_370", default="alsa_output.usb-Jabra_Link_370")
    t = devices_mod.choose_output("bluez_output.00_11_22_33_44_55.1", r,
                                  "alsa_output.usb-Jabra_Link_370",
                                  "Jabra Elite 85h · system default")
    assert t["state"] == devices_mod.OUT_MISSING and not t["playable"]
    assert t["device"] == "bluez_output.00_11_22_33_44_55.1", "never silently the default"
    assert t["label"] == "Jabra Elite 85h" and "system default" not in t["label"]
    assert "not connected" in t["reason"]
    assert devices_mod.strip_default_suffix("Jabra Elite 85h · system default") == \
        "Jabra Elite 85h"


def test_automatic_follows_the_current_default_and_pinned_follows_bt_profile():
    r = rows("sink-A", "sink-B", default="sink-B")
    t = devices_mod.choose_output("", r, "sink-B")
    assert t["mode"] == "auto" and t["device"] == "sink-B" and t["playable"]
    bt = rows("bluez_output.AA_BB.headset-head-unit", default="")
    t = devices_mod.choose_output("bluez_output.AA_BB.1", bt, "")
    assert t["playable"] and t["device"] == "bluez_output.AA_BB.headset-head-unit"
    t = devices_mod.choose_output("sink-A", rows("sink-A", muted=("sink-A",)), "sink-A")
    assert t["state"] == devices_mod.OUT_MUTED and not t["playable"]
    zero = rows("sink-A")
    zero[0]["volume_pct"] = 0
    assert devices_mod.choose_output("sink-A", zero, "")["state"] == devices_mod.OUT_MUTED
    assert devices_mod.choose_output("", [], "")["state"] == devices_mod.OUT_NONE


def test_output_devices_parse_mute_volume_and_default_from_pactl_dump():
    dump = ("Sink #1\n\tName: sink-A\n\tDescription: Speaker A\n\tMute: yes\n"
            "\tVolume: front-left: 19660 /  30% / -31.37 dB,   front-right: 19660 /  30%\n"
            "\tProperties:\n\t\tdevice.form_factor = \"headset\"\n"
            "Sink #2\n\tName: sink-B\n\tDescription: Speaker B\n\tMute: no\n"
            "\tVolume: front-left: 65536 / 100% / 0.00 dB\n")
    out = {r["name"]: r for r in devices_mod.output_devices(dump, default_sink="sink-B")}
    assert out["sink-A"]["muted"] and out["sink-A"]["volume_pct"] == 30
    assert out["sink-A"]["form_factor"] == "headset"
    assert out["sink-B"]["is_default"] and "system default" in out["sink-B"]["friendly"]
    assert "system default" not in out["sink-B"]["label"]


def test_missing_output_refuses_before_synthesis_holds_and_resumes_once(monkeypatch):
    eng = engine({"output_device": "bluez_output.GONE.1",
                  "output_label": "Jabra Elite 85h · system default"})
    fetched = []
    monkeypatch.setattr(audio_mod, "urlopen", lambda *a, **k: fetched.append(a))
    resumed = []
    monkeypatch.setattr(audio_mod.GLib, "idle_add", lambda cb, *a: resumed.append(cb))
    eng.speak("cli", "Here is the answer you asked for.",
              meta={"turn": "t-7", "pane": "pane-A", "source": "auto"})
    assert fetched == [], "no synthesis for an output nobody can hear"
    rec = eng.last_outcome["cli"]
    assert rec["outcome"] == "output_unavailable" and rec["turn"] == "t-7"
    assert rec["output_requested"] == "bluez_output.GONE.1"
    assert eng.errors and eng.errors[-1][1] == "output-missing"
    assert "cli" in eng._pending_speech
    eng.resume_held_speech()
    assert resumed == [], "still missing: nothing plays anywhere else"
    eng.devices["output_rows"] += rows("bluez_output.GONE.1")       # it came back
    eng.resume_held_speech()
    assert len(resumed) == 1 and "cli" not in eng._pending_speech
    eng.resume_held_speech()
    assert len(resumed) == 1, "a held reply plays at most once"


def test_held_reply_is_dropped_by_a_newer_turn_or_expiry(monkeypatch):
    eng = engine({"output_device": "gone"})
    monkeypatch.setattr(audio_mod, "urlopen", lambda *a, **k: None)
    played = []
    monkeypatch.setattr(audio_mod.GLib, "idle_add", lambda cb, *a: played.append(cb))
    eng.speak("cli", "first answer", meta={"turn": "1"})
    eng.ctrl.bump_epoch("cli")                    # a new send / pane switch
    eng.devices["output_rows"] += rows("gone")
    eng.resume_held_speech()
    assert played == [] and not eng._pending_speech
    eng.devices["output_rows"] = rows("x")
    eng.speak("cli", "second answer", meta={"turn": "2"})
    eng._pending_speech["cli"]["at"] -= eng.PENDING_SPEECH_S + 1
    eng.resume_held_speech()
    assert played == [] and any("expired" in t for _l, t in eng.ctrl.lines)


def test_muted_output_is_reported_and_held_not_claimed_played(monkeypatch):
    eng = engine()
    eng.devices["output_rows"][0]["muted"] = True
    monkeypatch.setattr(audio_mod, "urlopen", lambda *a, **k: pytest.fail("no synthesis"))
    eng.speak("cli", "an answer", meta={"turn": "3"})
    assert eng.last_outcome["cli"]["outcome"] == "output_muted"
    assert eng.errors[-1][1] == "output-muted"


def test_effective_sink_is_read_from_the_sound_server_not_assumed():
    dump = ('[{"index":7,"sink":762101,"mute":false,"corked":false,'
            '"properties":{"media.name":"audiotest wave","hologramchat.stream":"hologramchat-cli-abc"}},'
            '{"index":8,"sink":50,"properties":{"media.name":"hologramchat-cli-abc"}}]')
    info = audio_mod.sink_input_for("hologramchat-cli-abc", dump)
    assert info == {"sink_index": 762101, "mute": False, "corked": False}
    short = "50\talsa_output.x\tPipeWire\n762101\talsa_output.usb-Jabra_Link\tPipeWire\n"
    assert audio_mod.sink_name_for_index(762101, short) == "alsa_output.usb-Jabra_Link"
    assert audio_mod.sink_input_for("missing", dump) == {}


# ===================================================== E. playback stream
@pytest.fixture
def glib_loop():
    """Production arrangement: the pump runs on the MAIN thread's default
    context, the blocking wait on a worker. (A loop thread aborts once another
    test has initialised GTK on the main thread.)"""
    from gi.repository import GLib
    audio_mod.Gst.init(None)
    ctx = GLib.MainContext.default()

    def run_until(pred, timeout=15.0):
        end = time.monotonic() + timeout
        while not pred():
            assert time.monotonic() < end, "timed out waiting on the main loop"
            ctx.iteration(False)
            time.sleep(0.002)
    yield run_until


def wait_on_worker(run_until, st, timeout=10):
    out = []
    threading.Thread(target=lambda: out.append(st.wait(timeout)), daemon=True).start()
    run_until(lambda: bool(out), timeout + 2)
    return out[0]


def tone(seconds, rate=24000, amp=8000):
    import math
    n = int(seconds * rate)
    return b"".join(int(amp * math.sin(2 * math.pi * 330 * i / rate)).to_bytes(
        2, "little", signed=True) for i in range(n))


def test_one_stream_plays_several_clips_and_reports_honest_endpoints(glib_loop, monkeypatch):
    monkeypatch.setattr(audio_mod.PlaybackStream, "SINK", "fakesink name=out sync=true")
    marks = {}
    cancel = threading.Event()
    st = audio_mod.PlaybackStream(
        "", 24000, cancel,
        on_first_push=lambda w: marks.setdefault("push", time.monotonic()),
        on_first_nonzero=lambda w: marks.setdefault("nonzero", time.monotonic()),
        on_sink_played=lambda w, pos: marks.setdefault("played", (time.monotonic(), pos)),
        stats={}).start()
    t0 = time.monotonic()
    st.feed(b"\x00\x00" * 2400)          # 100 ms leading silence
    st.feed(tone(0.3))
    st.feed(tone(0.3))                   # a second clip, same stream
    st.close_input()
    assert wait_on_worker(glib_loop, st) == "done"
    wall = time.monotonic() - t0
    assert 0.6 <= wall < 3.0, "played at real-time pace, not dumped"
    assert marks["push"] <= marks["nonzero"] <= marks["played"][0]
    # pushing runs ahead of playout; the sink's own position is what says the
    # first NON-silent sample (after 100 ms of silence) was played
    assert marks["played"][1] >= 0.09
    assert marks["played"][0] - marks["push"] >= 0.05, "leading silence is not 'audio'"


def test_stream_cancel_stops_promptly(glib_loop, monkeypatch):
    monkeypatch.setattr(audio_mod.PlaybackStream, "SINK", "fakesink name=out sync=true")
    cancel = threading.Event()
    st = audio_mod.PlaybackStream("", 24000, cancel, stats={}).start()
    st.feed(tone(5.0))
    st.close_input()
    threading.Timer(0.3, cancel.set).start()
    t0 = time.monotonic()
    assert wait_on_worker(glib_loop, st) == "cancelled"
    assert time.monotonic() - t0 < 1.5


def test_next_clip_is_synthesized_while_the_first_plays(glib_loop, monkeypatch):
    """Old loop: clip 1 was fetched synchronously BEFORE clip 0 played."""
    monkeypatch.setattr(audio_mod.PlaybackStream, "SINK", "fakesink name=out sync=true")
    eng = engine()
    timeline = []
    wav = audio_mod.pcm_to_wav(tone(0.4, rate=16000), rate=16000)

    class Resp:
        status = 200
        headers = {"X-TTS-Engine": "kokoro"}
        def __init__(self, delay): self.delay = delay
        def __enter__(self):
            time.sleep(self.delay)
            return self
        def __exit__(self, *a): return False
        def read(self): return wav

    def fake_urlopen(req, timeout=0):
        import json
        part = json.loads(req.data.decode())["text"]
        timeline.append(("fetch-start", part[:12], time.monotonic()))
        return Resp(0.3)
    monkeypatch.setattr(audio_mod, "urlopen", fake_urlopen)
    monkeypatch.setattr(audio_mod, "sink_input_for", lambda name, dump=None: {})
    text = ("First sentence is short. " + "Second part keeps going with many more words "
            "so that it becomes its own clip for the voice engine to make. ") * 2
    eng.speak("cli", text, meta={"turn": "t1", "source": "auto"})
    glib_loop(lambda: "cli" not in eng._speaking
              and bool(getattr(eng, "last_outcome", {}).get("cli")))
    first_push = next(kw for n, kw in eng.ctrl.events if n == "first_audio_pushed")
    assert first_push
    fetches = [t for kind, _p, t in timeline if kind == "fetch-start"]
    assert len(fetches) >= 3
    # first audio does NOT wait for clip 1's synthesis (which ends at fetch+0.3 s)
    assert first_push["_t"] < fetches[1] + 0.3 - 0.05
    assert fetches[1] - fetches[0] < 0.45
    assert eng.last_outcome["cli"]["outcome"] == "played"
    assert eng.last_outcome["cli"]["turn"] == "t1"


# ===================================================== A4. effective route (AU rework #1)
def _route_engine(monkeypatch, pinned, present, effective):
    """Production speak() + real GStreamer (fakesink); only synthesis and the sound
    server's sink-input lookup are substituted."""
    monkeypatch.setattr(audio_mod.PlaybackStream, "SINK", "fakesink name=out sync=true")
    eng = engine({"output_device": pinned, "output_label": pinned})
    eng.devices["output_rows"] = rows(*present)
    wav = audio_mod.pcm_to_wav(tone(0.6, rate=16000), rate=16000)

    class Resp:
        status = 200
        headers = {"X-TTS-Engine": "kokoro"}
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return wav
    monkeypatch.setattr(audio_mod, "urlopen", lambda req, timeout=0: Resp())
    monkeypatch.setattr(audio_mod, "sink_input_for",
                        lambda name, dump=None: {"sink_index": 2, "mute": False,
                                                 "corked": False})
    monkeypatch.setattr(audio_mod, "sink_name_for_index", lambda idx, dump=None: effective)
    return eng


def _speak_and_wait(eng, glib_loop, turn="t-route"):
    eng.speak("cli", "Route check sentence.", meta={"turn": turn, "source": "auto"})
    glib_loop(lambda: "cli" not in eng._speaking
              and bool(getattr(eng, "last_outcome", {}).get("cli")), 20)
    return eng.last_outcome["cli"]


def test_pinned_ordinary_sink_routed_elsewhere_is_a_failure_not_played(glib_loop, monkeypatch):
    """AU P1: two non-Bluetooth sinks both have an EMPTY Bluetooth address; that must not
    make sink-B count as the pinned sink-A."""
    eng = _route_engine(monkeypatch, "sink-A", ["sink-A", "sink-B"], "sink-B")
    rec = _speak_and_wait(eng, glib_loop)
    assert rec["outcome"] == "playback_failed", rec
    assert rec["output_requested"] == "sink-A" and rec["output_effective"] == "sink-B"
    assert "was not used" in rec["reason"] and "sink-B" in rec["reason"]
    assert eng.errors and eng.errors[-1][1] == "playback-failed"
    held = eng._pending_speech["cli"]
    assert held["wait_change"] is True
    # the same failing route is not retried every poll ...
    resumed = []
    monkeypatch.setattr(audio_mod.GLib, "idle_add", lambda cb, *a: resumed.append(cb))
    eng.resume_held_speech()
    assert resumed == []
    # ... it resumes once the speaker was seen gone and came back
    eng.devices["output_rows"] = rows("sink-B")
    eng.resume_held_speech()
    eng.devices["output_rows"] = rows("sink-A", "sink-B")
    eng.resume_held_speech()
    assert len(resumed) == 1


def test_pinned_bluetooth_routed_to_alsa_reports_the_real_failure(glib_loop, monkeypatch):
    """AU P1: the rejected route used to surface as 'cancelled / superseded'."""
    eng = _route_engine(monkeypatch, "bluez_output.AA_BB.1", ["bluez_output.AA_BB.1"],
                        "alsa_output.usb-Jabra_Link")
    rec = _speak_and_wait(eng, glib_loop)
    assert rec["outcome"] == "playback_failed", rec
    assert rec["output_effective"] == "alsa_output.usb-Jabra_Link"
    assert eng.errors[-1][1] == "playback-failed"


def test_same_headset_in_another_bluetooth_profile_still_plays(glib_loop, monkeypatch):
    eng = _route_engine(monkeypatch, "bluez_output.AA_BB.1", ["bluez_output.AA_BB.1"],
                        "bluez_output.AA_BB.headset-head-unit")
    rec = _speak_and_wait(eng, glib_loop)
    assert rec["outcome"] == "played", rec


def test_sink_vanishing_after_the_precheck_is_caught_by_the_route_check(glib_loop,
                                                                        monkeypatch):
    """Present at the device precheck, gone when the stream opens: PipeWire puts the stream
    on the default sink — the route check must refuse it."""
    eng = _route_engine(monkeypatch, "sink-A", ["sink-A"], "alsa_output.default")
    rec = _speak_and_wait(eng, glib_loop)
    assert rec["outcome"] == "playback_failed"
    assert devices_mod.same_output_device("sink-A", "sink-A")
    assert not devices_mod.same_output_device("sink-A", "sink-B")
    assert not devices_mod.same_output_device("", "")


def test_listen_to_a_missing_output_reports_for_that_reply(monkeypatch):
    eng = engine({"output_device": "gone", "output_label": "Gone speaker"})
    monkeypatch.setattr(audio_mod, "urlopen", lambda *a, **k: pytest.fail("no synthesis"))
    eng.speak("cli", "the reply that was clicked",
              meta={"source": "listen", "turn": "stamp#7", "pane": "p", "session": "p"})
    rec = eng.last_outcome["cli"]
    assert rec["outcome"] == "output_unavailable" and rec["source"] == "listen"
    assert rec["turn"] == "stamp#7" and rec["output_requested"] == "gone"
    assert eng.errors[-1][1] == "output-missing"


def test_capture_device_disconnect_stops_capture_and_reports_its_return():
    """Card B disconnect (Automatic too): the open capture's device left the system — never
    keep recording whatever PipeWire moved the stream to; say when it is back."""
    eng = engine()
    open_cap(eng)
    eng.ctrl.lanes["cli"].channel_on = True
    eng._chan["cli"] = {"on": True, "recording": False, "consumed": 0}
    eng.input_state["label"] = "USB mic"
    stopped = []
    eng.stop_channel = lambda lane, flush=True: (stopped.append(lane),
                                                 eng._chan.pop(lane, None),
                                                 setattr(eng, "_cap", None))
    eng._teardown_capture = lambda: setattr(eng, "_cap", None)
    eng.devices["sources"] = ["other-mic"]           # "mic" is gone
    eng.check_capture_health()
    assert stopped == ["cli"] and eng._cap is None
    assert eng.errors[-1][1] == "input-gone" and "never switched" in eng.errors[-1][2]
    eng.check_capture_health()
    assert len(eng.errors) == 1, "said once"
    eng.devices["sources"] = ["other-mic", "mic"]    # plugged back in
    eng.check_capture_health()
    assert any("USB mic is connected again" in t for _l, t in eng.ctrl.lines)


# ---- route held for the WHOLE reply (AU rework #2)
def _moving_route_engine(monkeypatch, pinned, sinks_over_time, muted_after=None):
    """The sound server answers sink A first, then (after `len(sinks_over_time)-1` reads) the
    last entry: a stream moved mid-reply. Optionally the sink reads muted after N reads."""
    monkeypatch.setattr(audio_mod.PlaybackStream, "SINK", "fakesink name=out sync=true")
    monkeypatch.setattr(audio_mod.AudioEngine, "ROUTE_WATCH_S", 0.1)
    eng = engine({"output_device": pinned, "output_label": pinned})
    eng.devices["output_rows"] = rows(*{s for s in sinks_over_time})
    wav = audio_mod.pcm_to_wav(tone(2.5, rate=16000), rate=16000)

    class Resp:
        status = 200
        headers = {"X-TTS-Engine": "kokoro"}
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return wav
    monkeypatch.setattr(audio_mod, "urlopen", lambda req, timeout=0: Resp())
    reads = {"n": 0}

    def where(name, dump=None):
        reads["n"] += 1
        return {"sink_index": min(reads["n"], len(sinks_over_time)) - 1, "mute": False,
                "corked": False}
    monkeypatch.setattr(audio_mod, "sink_input_for", where)
    monkeypatch.setattr(audio_mod, "sink_name_for_index",
                        lambda idx, dump=None: sinks_over_time[idx])
    monkeypatch.setattr(audio_mod, "sink_muted",
                        lambda name, out=None: bool(muted_after and reads["n"] >= muted_after))
    return eng, reads


def test_stream_moved_after_a_good_first_lookup_is_stopped_and_reported(glib_loop,
                                                                         monkeypatch):
    """AU rework #2 P1: the route was checked once; a stream moved A->B mid-reply played on
    and was reported played/effective A."""
    eng, reads = _moving_route_engine(monkeypatch, "sink-A",
                                      ["sink-A", "sink-A", "sink-A", "sink-B"])
    t0 = time.monotonic()
    rec = _speak_and_wait(eng, glib_loop, turn="t-move")
    assert reads["n"] >= 4, "the route is re-read while the reply plays"
    assert rec["outcome"] == "playback_failed", rec
    assert rec["output_effective"] == "sink-B" and "sink-B" in rec["reason"]
    assert time.monotonic() - t0 < 2.4, "stopped mid-reply, not played to the end"
    assert eng._pending_speech["cli"]["wait_change"] is True
    moves = [kw for n, kw in eng.ctrl.events if n == "output_route"]
    assert [m.get("effective") for m in moves] == ["sink-A", "sink-B"]
    assert moves[-1].get("previous") == "sink-A"


def test_sink_muted_mid_reply_stops_and_holds_for_unmute(glib_loop, monkeypatch):
    eng, reads = _moving_route_engine(monkeypatch, "sink-A", ["sink-A"], muted_after=3)
    rec = _speak_and_wait(eng, glib_loop, turn="t-mute")
    assert rec["outcome"] == "output_muted", rec
    assert eng.errors[-1][1] == "output-muted"
    held = eng._pending_speech["cli"]
    assert held["wait_change"] is False
    resumed = []
    monkeypatch.setattr(audio_mod.GLib, "idle_add", lambda cb, *a: resumed.append(cb))
    eng.devices["output_rows"][0]["muted"] = True      # the poll sees it muted ...
    eng.resume_held_speech()
    assert resumed == []
    eng.devices["output_rows"][0]["muted"] = False     # ... then unmuted
    eng.resume_held_speech()
    assert len(resumed) == 1


def test_automatic_output_following_a_new_default_mid_reply_keeps_playing(glib_loop,
                                                                          monkeypatch):
    """Automatic follows the system default: a move to the new default is not an error,
    and the outcome names where it really played."""
    eng, reads = _moving_route_engine(monkeypatch, "", ["sink-A", "sink-A", "sink-B"])
    eng.devices["default_sink"] = "sink-A"
    rec = _speak_and_wait(eng, glib_loop, turn="t-auto")
    assert rec["outcome"] == "played" and rec["output_effective"] == "sink-B"


def test_mid_sentence_pause_honours_a_pause_longer_than_three_seconds():
    """2026-10-25: Settings offers 4-6 s, so a thinking pause mid-story is not cut at 3 s."""
    from heads.station import VAD_CHOICES
    assert {"4000", "5000", "6000"} <= set(dict(VAD_CHOICES))
    eng, cur, calls, sent = early_engine("and the little boy loved", silence_ms=5000)
    t = run_vad(eng, cur, LOUD, 10, 0.0)
    t = run_vad(eng, cur, QUIET, 40, t)            # 4 s of quiet: still within the pause
    assert sent == []
    t = run_vad(eng, cur, QUIET, 12, t)            # past 5 s: sent as it is
    assert len(sent) == 1
