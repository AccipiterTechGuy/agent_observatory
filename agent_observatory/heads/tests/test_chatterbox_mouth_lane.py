"""Chatterbox lip-sync lane (heads/audio.py MOUTH_HOLD_ENGINES).

Incident shape: Chatterbox synthesizes the whole reply before its first sample (2-10 s), while
the head enters "talking" when the request goes out; with no envelope the 3D model flapped its
procedural mouth with no voice. The Chatterbox lane holds the mouth shut until the first sample.
Kokoro's route is frozen: the same slow sidecar must produce NO extra mouth paints for it.

    cd agent_observatory && /usr/bin/python3 -m pytest -q heads/tests/test_chatterbox_mouth_lane.py
"""
from __future__ import annotations

import json
import time

from heads import audio as audio_mod
from heads.tests.test_hologramchat_listen_send_speak import engine, glib_loop, tone  # noqa: F401

SYNTH_DELAY_S = 0.6


def _slow_sidecar(monkeypatch, served_engine):
    wav = audio_mod.pcm_to_wav(tone(0.5, rate=24000), rate=24000)

    class Resp:
        status = 200
        headers = {"X-TTS-Engine": served_engine}
        def __enter__(self):
            time.sleep(SYNTH_DELAY_S)            # the synthesis wait the mouth must not fill
            return self
        def __exit__(self, *a): return False
        def read(self): return wav

    def fake_urlopen(req, timeout=0):
        assert json.loads(req.data.decode())["engine"] == served_engine
        return Resp()
    monkeypatch.setattr(audio_mod.PlaybackStream, "SINK", "fakesink name=out sync=true")
    monkeypatch.setattr(audio_mod, "urlopen", fake_urlopen)
    monkeypatch.setattr(audio_mod, "sink_input_for", lambda name, dump=None: {})


def _speak(eng, glib_loop, engine_name, voice):
    paints = []
    eng._paint_mouth = lambda lane, v: paints.append((time.monotonic(), lane, v))
    eng.speak("cli", "Mouth lane check sentence.", voice=voice, engine=engine_name,
              meta={"turn": "t-mouth", "source": "auto"})
    glib_loop(lambda: "cli" not in eng._speaking
              and bool(getattr(eng, "last_outcome", {}).get("cli")), 20)
    first = next(kw["_t"] for n, kw in eng.ctrl.events if n == "first_audio_pushed")
    return paints, first


def test_chatterbox_mouth_is_held_closed_until_the_first_sample(glib_loop, monkeypatch):
    _slow_sidecar(monkeypatch, "chatterbox")
    eng = engine()
    paints, first = _speak(eng, glib_loop, "chatterbox", "lumencore")
    assert eng.last_outcome["cli"]["outcome"] == "played", eng.last_outcome["cli"]
    before = [p for p in paints if p[0] < first]
    # the whole synthesis wait is covered by a fresh closed-mouth envelope ...
    assert len(before) >= int(SYNTH_DELAY_S / audio_mod.MOUTH_HOLD_PERIOD_S) - 1, before
    assert all(v == 0.0 and lane == "cli" for _t, lane, v in before)
    gaps = [b[0] - a[0] for a, b in zip(before, before[1:])]
    assert max(gaps) < 0.22, gaps          # the avatar's envelope-freshness window
    # ... and the real envelope takes over once audio is pushed
    assert any(v > 0.05 for t, _l, v in paints if t >= first)


def test_kokoro_route_gets_no_mouth_hold(glib_loop, monkeypatch):
    """Kokoro is the verified route: the Chatterbox lane must never run for it."""
    _slow_sidecar(monkeypatch, "kokoro")
    eng = engine()
    paints, first = _speak(eng, glib_loop, "kokoro", "af_heart")
    assert eng.last_outcome["cli"]["outcome"] == "played", eng.last_outcome["cli"]
    assert [p for p in paints if p[0] < first] == []
    assert not any(t.name.startswith("tts-mouth-hold") for t in __import__("threading").enumerate())


def test_mouth_hold_stops_when_the_speech_is_cancelled(glib_loop, monkeypatch):
    _slow_sidecar(monkeypatch, "chatterbox")
    eng = engine()
    paints = []
    eng._paint_mouth = lambda lane, v: paints.append((time.monotonic(), v))
    eng.speak("cli", "Cancelled before any audio.", voice="lumencore", engine="chatterbox",
              meta={"turn": "t-cancel", "source": "auto"})
    time.sleep(0.25)
    eng._speaking["cli"]["cancel"].set()
    t_cancel = time.monotonic()
    glib_loop(lambda: "cli" not in eng._speaking, 10)
    time.sleep(0.3)
    assert all(v == 0.0 for _t, v in paints)
    assert not [t for t, _v in paints if t > t_cancel + audio_mod.MOUTH_HOLD_PERIOD_S + 0.05]
