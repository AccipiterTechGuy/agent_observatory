"""HologramChat speech identity (card 2026-10-30, A3-A6): the selected engine and the selected
head's voice FOR THAT ENGINE are resolved together on each new speech request.

The shape that failed before this card: the controller resolved ``lane.voice`` with the
sidecar's implicit default engine (``/tts_health.engine`` — always "kokoro"), so choosing
Chatterbox sent a Kokoro voice id (or nothing) with ``engine=chatterbox``.
"""
from __future__ import annotations

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from heads import audio as audio_mod                    # noqa: E402
from heads.controller import Lane, StationController     # noqa: E402
from heads.tests.test_hologramchat_listen_send_speak import engine as audio_engine  # noqa: E402

HEADS = {"assignments": {"cli": "lumencore", "local_llm": "sagenode"},
         "heads": [{"slug": "lumencore", "name": "LumenCore",
                    "voices": {"kokoro": "am_michael", "chatterbox": "lumencore"}},
                   {"slug": "sagenode", "name": "SageNode",
                    "voices": {"chatterbox": "sagenode"}},
                   {"slug": "plain", "name": "Plain", "voices": {"kokoro": "af_bella"}}]}


def _vs(engine, rev=1, **kw):
    return {"ok": True, "tts_engine": engine, "stt_engine": kw.get("stt", ""),
            "silence_ms": kw.get("silence", 3000), "revision": rev, "conflicts": []}


class _Cfg(dict):
    def lane(self, _lid):
        return {"pane_id": "", "visible": True}


def controller(audio=None):
    c = StationController.__new__(StationController)
    c.cfg = _Cfg(audio={"tts_engine": "chatterbox", "stt_engine": "nemotron",
                        "silence_ms": 600},                 # legacy native values
                 sidecar_base="http://sidecar.invalid", observatory_base="http://obs.invalid")
    c.lanes = {"cli": Lane("cli"), "local_llm": Lane("local_llm")}
    c.overlays = {}
    c.tts_active_engine = ""
    c.voice_settings = {}
    c.audio = audio
    c.refresh_views = lambda: None
    c.dispatch_ui = lambda key, cb, *a, **k: cb(*a, **k)
    c._sidecar_voice_cache = {"kokoro": "af_heart"}        # the catalog's concrete default
    return c


def feed(c, engine, rev=1, heads=HEADS, sidecar_engine="kokoro"):
    c._apply_feed(dict(heads, voice_settings=_vs(engine, rev)), {"terminals": []},
                  {"ok": True, "engine": sidecar_engine})


def test_the_sidecar_default_engine_never_decides_the_voice():
    c = controller()
    feed(c, "chatterbox", sidecar_engine="kokoro")
    assert c.tts_active_engine == "kokoro"                # reported…
    assert c.selected_tts_engine() == "chatterbox"        # …never the choice
    assert c.speech_identity("local_llm") == {
        "engine": "chatterbox", "voice": "sagenode", "head_slug": "sagenode",
        "head_name": "SageNode", "problem": ""}
    assert c.speech_identity("cli")["voice"] == "lumencore"


def test_kokoro_uses_the_heads_kokoro_voice_or_kokoros_concrete_default():
    c = controller()
    feed(c, "kokoro")
    assert c.speech_identity("cli")["voice"] == "am_michael"
    sage = c.speech_identity("local_llm")
    assert (sage["engine"], sage["voice"], sage["problem"]) == ("kokoro", "af_heart", "")


def test_chatterbox_without_a_clone_is_a_setup_problem_not_a_borrowed_voice():
    c = controller()
    heads = {"assignments": {"cli": "plain", "local_llm": "sagenode"}, "heads": HEADS["heads"]}
    feed(c, "chatterbox", heads=heads)
    ident = c.speech_identity("cli")
    assert ident["voice"] == "" and ident["engine"] == "chatterbox"
    assert "no Chatterbox voice" in ident["problem"] and "HGC Gallery" in ident["problem"]
    assert "af_bella" not in json.dumps(ident) and "af_heart" not in json.dumps(ident)


def test_switching_engines_back_and_forth_keeps_both_maps_on_both_lanes():
    c = controller()
    seen = []
    for rev, eng in enumerate(("kokoro", "chatterbox", "kokoro", "chatterbox"), 1):
        feed(c, eng, rev=rev)
        seen.append((c.speech_identity("cli")["voice"], c.speech_identity("local_llm")["voice"]))
    assert seen == [("am_michael", "af_heart"), ("lumencore", "sagenode"),
                    ("am_michael", "af_heart"), ("lumencore", "sagenode")]
    assert c.lanes["cli"].voices == {"kokoro": "am_michael", "chatterbox": "lumencore"}


def test_legacy_native_values_are_only_the_bootstrap_before_the_first_answer():
    c = controller()
    assert c.speech_pref("silence_ms") == 600             # bootstrap: the app's own file
    feed(c, "kokoro")
    assert c.speech_pref("silence_ms") == 3000            # canonical from then on
    assert c.speech_pref("stt_engine") == ""
    assert c.selected_tts_engine() == "kokoro"


def test_an_engine_change_drops_held_speech_and_a_head_change_too():
    dropped = []

    class A:
        def drop_held_speech(self, lane, reason):
            dropped.append((lane, reason))

    c = controller(A())
    feed(c, "kokoro", rev=1)
    assert dropped == []
    feed(c, "chatterbox", rev=2)
    assert {d[0] for d in dropped} == {"cli", "local_llm"}
    assert all("chatterbox" in d[1] for d in dropped)
    dropped.clear()
    swapped = {"assignments": {"cli": "plain", "local_llm": "sagenode"}, "heads": HEADS["heads"]}
    feed(c, "chatterbox", rev=2, heads=swapped)
    assert dropped == [("cli", "head changed to plain")]


def test_a_failed_station_save_keeps_the_canonical_value(monkeypatch):
    c = controller()
    feed(c, "kokoro")
    done = []

    def boom(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr("heads.controller.urllib.request.urlopen", boom)
    c.save_speech_settings({"tts_engine": "chatterbox"}, on_done=lambda ok, err: done.append((ok, err)))
    deadline = time.monotonic() + 5
    while not done and time.monotonic() < deadline:
        time.sleep(0.01)
    assert done and done[0][0] is False and "not reachable" in done[0][1]
    assert c.selected_tts_engine() == "kokoro"


def test_a_station_save_adopts_the_servers_answer(monkeypatch):
    c = controller()
    feed(c, "kokoro")
    posted = []

    class R:
        def __init__(self, body): self.body = body
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return self.body

    def fake(req, timeout=5):
        posted.append((req.full_url, json.loads(req.data)))
        return R(json.dumps(_vs("chatterbox", rev=9)).encode())
    monkeypatch.setattr("heads.controller.urllib.request.urlopen", fake)
    done = []
    c.save_speech_settings({"tts_engine": "chatterbox"}, on_done=lambda ok, err: done.append(ok))
    deadline = time.monotonic() + 5
    while not done and time.monotonic() < deadline:
        time.sleep(0.01)
    assert posted == [("http://obs.invalid/api/heads/voice_settings", {"tts_engine": "chatterbox"})]
    assert done == [True] and c.selected_tts_engine() == "chatterbox"
    assert c.lanes["local_llm"].voice == "sagenode"


# ------------------------------------------------------------- the request itself
def _speak_engine(selected, lane_voices, head="sagenode", name="SageNode"):
    eng = audio_engine()
    eng.ctrl.lanes["local_llm"].voices = dict(lane_voices)
    eng.ctrl.lanes["local_llm"].head_slug = head
    eng.ctrl.lanes["local_llm"].head_name = name
    real = controller()
    real.lanes = eng.ctrl.lanes
    real.voice_settings = _vs(selected)
    eng.ctrl.speech_identity = real.speech_identity
    eng.ctrl.speech_pref = real.speech_pref
    eng.ctrl.selected_tts_engine = real.selected_tts_engine
    eng._speech_outcome = lambda lane, handle, kind, why, **_: eng.ctrl.outcomes.append(
        {"kind": kind, "why": why, "engine": handle.get("engine"), "voice": handle.get("voice")})
    return eng


def test_speak_pins_the_selected_engine_and_this_heads_clone(monkeypatch):
    eng = _speak_engine("chatterbox", {"chatterbox": "sagenode", "kokoro": "af_bella"})
    sent = []

    def fake_urlopen(req, timeout=None):
        sent.append(json.loads(req.data))
        raise OSError("stop here")
    monkeypatch.setattr(audio_mod, "urlopen", fake_urlopen)
    monkeypatch.setattr(eng, "output_truth", lambda: {"playable": True, "device": "sink-A",
                                                      "mode": "pinned", "state": "ok"})
    eng.speak("local_llm", "Hello there.", meta={"source": "test"})
    deadline = time.monotonic() + 5
    while not sent and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sent and sent[0]["engine"] == "chatterbox" and sent[0]["voice"] == "sagenode"
    assert sent[0]["lane"] == "local_llm"


def test_speak_with_no_clone_fails_visibly_and_sends_nothing(monkeypatch):
    eng = _speak_engine("chatterbox", {"kokoro": "af_bella"}, head="plain", name="Plain")
    monkeypatch.setattr(audio_mod, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no /speak")))
    eng.speak("local_llm", "Hello there.", meta={"source": "test"})
    assert eng.errors and eng.errors[0][1] == "tts-voice-unknown"
    assert "Plain has no Chatterbox voice" in eng.errors[0][2]
    assert eng.ctrl.outcomes[0]["kind"] == "synthesis_failed"


def test_held_speech_is_dropped_not_replayed_after_the_engine_changes(monkeypatch):
    eng = _speak_engine("kokoro", {"kokoro": "af_bella", "chatterbox": "sagenode"})
    eng._pending_speech = {"local_llm": {"text": "held", "voice": "af_bella", "engine": "kokoro",
                                         "head": "sagenode", "meta": {}, "epoch": 0,
                                         "at": time.monotonic(), "state": "missing",
                                         "device": "", "wait_change": False}}
    eng.ctrl.voice_settings = None
    real_sel = eng.ctrl.selected_tts_engine
    monkeypatch.setattr(eng, "output_truth", lambda: {"playable": True, "device": "sink-A",
                                                      "label": "Speaker A"})
    monkeypatch.setattr(eng, "muted", lambda: False)
    eng.ctrl.selected_tts_engine = lambda: "chatterbox"
    replayed = []
    monkeypatch.setattr(audio_mod.GLib, "idle_add", lambda fn: replayed.append(fn))
    assert eng.resume_held_speech() == []
    assert replayed == [] and "local_llm" not in eng._pending_speech
    assert any("dropped" in t for _, t in eng.ctrl.lines)
    eng.ctrl.selected_tts_engine = real_sel


def test_held_speech_still_resumes_with_its_own_identity_when_nothing_changed(monkeypatch):
    eng = _speak_engine("kokoro", {"kokoro": "af_bella"})
    eng._pending_speech = {"local_llm": {"text": "held", "voice": "af_bella", "engine": "kokoro",
                                         "head": "sagenode", "meta": {}, "epoch": 0,
                                         "at": time.monotonic(), "state": "missing",
                                         "device": "", "wait_change": False}}
    monkeypatch.setattr(eng, "output_truth", lambda: {"playable": True, "device": "sink-A",
                                                      "label": "Speaker A"})
    monkeypatch.setattr(eng, "muted", lambda: False)
    replayed = []
    monkeypatch.setattr(audio_mod.GLib, "idle_add", lambda fn: replayed.append(fn))
    assert eng.resume_held_speech() == ["local_llm"] and len(replayed) == 1


def test_stt_engine_and_pause_come_from_the_canonical_settings(monkeypatch):
    eng = _speak_engine("kokoro", {})
    eng.ctrl.speech_pref = lambda name: {"stt_engine": "nemotron", "silence_ms": 1500,
                                         "tts_engine": "kokoro"}[name]
    captured = {}

    def fake_multipart(field, name, data, extra):
        captured["extra"] = extra
        return b"", "multipart/form-data; boundary=x"
    monkeypatch.setattr(audio_mod, "_multipart", fake_multipart)

    class R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"ok": true, "text": "hi", "engine": "nemotron"}'
    monkeypatch.setattr(audio_mod, "urlopen", lambda req, timeout=None: R())
    monkeypatch.setattr(audio_mod, "pcm_to_wav", lambda pcm: b"RIFF")
    eng._stt_request(b"\x00\x00")
    assert captured["extra"] == {"engine": "nemotron"}
    assert eng._pref("silence_ms") == 1500


def _engines_payload(job, state, actions, stt_status="failed"):
    return {"ok": True, "selected": "kokoro", "engines": {
        "kokoro": {"label": "Kokoro", "state": state, "actions": actions,
                   "detail": ["repair was cancelled — recovering: suitectl repair --tier voice "
                              "--no-rebuild, suitectl start sidecar"], "job": job},
        "chatterbox": {"label": "Chatterbox", "state": "not-installed", "actions": ["install"]}},
        "stt": {"effective": "", "note": "Nemotron cannot run here",
                "engines": {"parakeet": {"label": "Parakeet", "status": "available",
                                         "available": True},
                            "nemotron": {"label": "Nemotron", "status": stt_status,
                                         "available": False}}}}


def test_the_station_shows_cancelling_and_recovery_until_the_job_ends():
    """AU rework #2 P2: a cancelling/recovering job read as 'stopped' with Start/Repair."""
    from types import SimpleNamespace
    from heads.station import StationWindow

    class Label:
        text = ""
        def get_text(self): return self.text
        def set_text(self, t): self.text = t
    acts = []
    fake = SimpleNamespace(engine_lbl=Label(), stt_lbl=Label(), _STATE_WORDS=StationWindow._STATE_WORDS,
                           _STT_WORDS=StationWindow._STT_WORDS,
                           ctrl=SimpleNamespace(selected_tts_engine=lambda: "kokoro",
                                                voice_settings={}),
                           _set_engine_actions=lambda e, a: acts.append((e, a)))
    job = {"action": "repair", "state": "cancelling", "step": 2, "phase": "recovery",
           "recovery_step": 2, "steps": ["suitectl stop sidecar", "suitectl install --tier voice",
                                         "suitectl start sidecar"],
           "recovery_steps": ["suitectl repair --tier voice --no-rebuild",
                              "suitectl start sidecar"]}
    StationWindow._show_engines(fake, _engines_payload(job, "recovering", []))
    assert "Kokoro: recovering…" in fake.engine_lbl.text
    assert "repair recovery 2/2: suitectl start sidecar" in fake.engine_lbl.text
    assert acts[-1] == ("kokoro", [])
    assert "Nemotron: cannot run here" in fake.stt_lbl.text
    StationWindow._show_engines(fake, _engines_payload(dict(job, phase=None), "cancelling", []))
    assert "Kokoro: cancelling…" in fake.engine_lbl.text
    assert "repair: cancel requested at step 2/3" in fake.engine_lbl.text
    StationWindow._show_engines(fake, _engines_payload({}, "ready", ["restart"],
                                                       stt_status="checking"))
    assert "Nemotron: checking…" in fake.stt_lbl.text and acts[-1] == ("kokoro", ["restart"])
