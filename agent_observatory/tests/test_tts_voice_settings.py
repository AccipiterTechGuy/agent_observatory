"""TTS voice selection + engine routing (docs/archive/PLAN_TTS_VOICE_SETTINGS.md).

House testing style (see test_p2d_tts.py): the PURE modules (tts_chatterbox, the voices()
inventories) get real behavioral tests — stdlib/monkeypatch only; the FastAPI routes and the
browser JS live in the sidecar venv / browser, so they are byte-compiled + static-contract
checked. The live behavior is verified at deploy and by the independent auditor.
"""
from __future__ import annotations

import io
import json
import py_compile
import shutil
import subprocess
import sys
import time
import urllib.error
import zipfile
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_VOICE = _ROOT / "voice"
if str(_VOICE) not in sys.path:
    sys.path.insert(0, str(_VOICE))

import tts_chatterbox  # noqa: E402
import tts_kokoro      # noqa: E402


# --------------------------------------------------------------- tts_chatterbox (behavioral)
class _FakeResp(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _reset_health_cache():
    tts_chatterbox._health_cache.update(t=0.0, ok=False)


def test_chatterbox_available_true_on_health_ok(monkeypatch):
    _reset_health_cache()
    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen",
                        lambda url, timeout=None: _FakeResp(b'{"ok": true}'))
    assert tts_chatterbox.available() is True


def test_chatterbox_available_false_when_down_and_cached(monkeypatch):
    _reset_health_cache()
    calls = {"n": 0}

    def boom(url, timeout=None):
        calls["n"] += 1
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen", boom)
    assert tts_chatterbox.available() is False
    assert tts_chatterbox.available() is False       # within the TTL -> served from cache
    assert calls["n"] == 1, "the health probe must be cached, not re-fired per call"
    _reset_health_cache()


def test_chatterbox_synthesize_posts_text_voice_chunk(monkeypatch):
    sent = {}

    def fake_urlopen(req, timeout=None):
        sent["url"] = req.full_url
        sent["payload"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp(b"RIFF" + b"\x00" * 100)    # > 44 bytes == audio

    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen", fake_urlopen)
    wav = tts_chatterbox.synthesize_wav("Hello there.", "lumencore")
    assert wav.startswith(b"RIFF") and len(wav) > 44
    assert sent["url"].endswith("/tts")
    assert sent["payload"]["text"] == "Hello there."
    assert sent["payload"]["voice"] == "lumencore"
    assert sent["payload"]["chunk"] is True, "chunking must always be on (the eval's long-text cliff)"


def test_chatterbox_synthesize_empty_text_no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no request may be made for empty text")

    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen", boom)
    assert tts_chatterbox.synthesize_wav("   ") == b""


def test_chatterbox_synthesize_omits_empty_voice(monkeypatch):
    sent = {}

    def fake_urlopen(req, timeout=None):
        sent["payload"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp(b"RIFF" + b"\x00" * 100)

    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen", fake_urlopen)
    tts_chatterbox.synthesize_wav("hi", "")
    assert "voice" not in sent["payload"], "empty voice -> server default, key omitted"


def test_chatterbox_tiny_body_is_no_audio(monkeypatch):
    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen",
                        lambda req, timeout=None: _FakeResp(b"RIFF"))
    assert tts_chatterbox.synthesize_wav("hi") == b""   # <= RIFF header == no audio -> 204 upstream


def test_chatterbox_voices_lists_heads_with_refs(monkeypatch):
    body = json.dumps({"voices": [                       # real server shape (list_voices)
        {"head": "lumencore", "has_ref": True, "ref_seconds": 16.0},
        {"head": "sagenode", "has_ref": False},          # no clip -> not offerable
        "bare-string-head",
    ]}).encode()
    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen",
                        lambda url, timeout=None: _FakeResp(body))
    assert tts_chatterbox.voices() == ["lumencore", "bare-string-head"]


def test_chatterbox_voices_empty_when_down(monkeypatch):
    def boom(url, timeout=None):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen", boom)
    assert tts_chatterbox.voices() == []


def test_chatterbox_module_is_stdlib_only():
    src = (_VOICE / "tts_chatterbox.py").read_text(encoding="utf-8")
    for banned in ("import requests", "import httpx", "import aiohttp"):
        assert banned not in src, "the adapter must not add deps to the sidecar venv"


# --------------------------------------------------------------- voices() inventories (behavioral)
def test_kokoro_voices_lists_installed_voice_ids():
    # Disk-only inventory against the REAL installed voices file: every returned id must be a real
    # style vector inside it, and the function must not import numpy/onnxruntime (kokoro-onnx is
    # sidecar-venv-only, not installed in this venv) — it reads the .npz with stdlib zipfile.
    names = tts_kokoro.voices()
    assert isinstance(names, list)
    voices_file = Path(tts_kokoro.KOKORO_VOICES_FILE)
    if not voices_file.is_file():
        assert names == []          # no assets installed -> honest empty inventory, never a guess
        return
    with zipfile.ZipFile(voices_file) as zf:
        real = {n[:-4] for n in zf.namelist() if n.endswith(".npy")}
    assert names and set(names) == real           # the REAL ids, all of them, nothing invented
    assert names == sorted(names)
    for n in names:
        assert n in real, n


# --------------------------------------------------------------- sidecar routing (static contract)
def test_sidecar_routing_contract():
    py_compile.compile(str(_VOICE / "stt_sidecar.py"), doraise=True)
    src = (_VOICE / "stt_sidecar.py").read_text(encoding="utf-8")
    assert "import tts_chatterbox" in src
    # chatterbox is registered but EXPLICIT-ONLY: never part of the implicit fallback chain (D4)
    assert '"chatterbox": tts_chatterbox' in src
    # TTS-2: the implicit chain is kokoro ALONE — piper is gone, and chatterbox must never join it
    assert '_CHAIN_ENGINES = ("kokoro",)' in src
    assert '"piper"' not in src and "tts_piper" not in src
    assert "for e in _CHAIN_ENGINES" in src
    # /speak: optional engine param tried first, chain kept as fallback; the engine that ran is
    # reported in X-TTS-Engine (D2) and CORS exposes it so the browser may read it
    assert '(payload or {}).get("engine")' in src
    assert "X-TTS-Engine" in src and 'expose_headers=["X-TTS-Engine"]' in src
    # catalog endpoint enumerates real voices per engine (D5)
    assert '@app.get("/tts_catalog")' in src and "mod.voices()" in src
    # health reports chatterbox availability for the Settings UI
    assert '"chatterbox": tts_chatterbox.available()' in src


def test_sidecar_engine_pick_degrades_not_fails():
    src = (_VOICE / "stt_sidecar.py").read_text(encoding="utf-8")
    speak = src[src.find('@app.post("/speak")'):]
    # the requested engine must be PREPENDED to the chain, not replace it — a bad pick degrades
    assert "+ [c for c in chain if c[0] != requested]" in speak
    # and only an AVAILABLE requested engine is honored (a down chatterbox falls straight through)
    assert "_ENGINES[requested].available()" in speak


# The browser wiring (voice.js speak + the Settings localStorage engine key) retired on 2026-10-30
# with the browser HologramChat; the engine is a server-owned setting now (operator_settings holo).


# ============================================================== two-voices-at-once (the /speak ring
# + the fixes it convicted). Root cause, measured on GET /speak_log: chatterbox synthesizes at
# ~20 ms/char, so a 3.5k-char reply takes ~70 s — but voice.js aborted every /speak at a FLAT 20 s,
# threw the requested voice away and re-read the whole reply through the ROBOTIC browser engine for
# minutes, which then talked over the other lane's §G-S4 speech (two voices, two different stories).
# --------------------------------------------------------------- the /speak ring (behavioral)
import speak_log  # noqa: E402


def test_speak_log_records_a_request(monkeypatch):
    speak_log.clear()
    e = speak_log.record(requested_engine="chatterbox", ran_engine="chatterbox", voice="custom-head",
                         lane="local", text="hello world", status=200)
    assert e["requested_engine"] == "chatterbox" and e["ran_engine"] == "chatterbox"
    assert e["voice"] == "custom-head" and e["lane"] == "local"
    assert e["chars"] == 11 and e["text_head"] == "hello world" and e["status"] == 200
    assert e["seq"] >= 1 and e["ts"] > 0 and e["ms"] >= 0
    assert speak_log.entries() == [e]


def test_speak_log_text_head_is_capped_but_chars_is_the_full_length():
    speak_log.clear()
    e = speak_log.record(text="x" * 500)
    assert e["chars"] == 500                                   # the TRUE length of what was spoken
    assert len(e["text_head"]) == speak_log.TEXT_HEAD_CHARS    # ...but only a head is retained


def test_speak_log_records_the_engine_that_REALLY_ran_after_a_fallback():
    """The pick can degrade (chatterbox down -> kokoro). The ring must show BOTH, or a two-voices
    report is unanswerable: requested says what the user chose, ran says what they actually heard."""
    speak_log.clear()
    e = speak_log.record(requested_engine="chatterbox", ran_engine="kokoro", voice="custom-head",
                         text="hi", status=200, error="chatterbox: connection refused")
    assert e["requested_engine"] == "chatterbox" and e["ran_engine"] == "kokoro"
    assert "refused" in e["error"]


def test_speak_log_keeps_the_synth_window_so_overlapping_speech_is_visible():
    speak_log.clear()
    e = speak_log.record(started=time.time() - 2.0, text="hi")   # arrived 2 s ago
    assert e["ms"] >= 1900, "ms must measure the SYNTH WINDOW (ts -> now), not be zero"


def test_speak_log_ring_is_capped_and_keeps_the_NEWEST():
    speak_log.clear()
    for i in range(speak_log.RING_MAX + 10):
        speak_log.record(text="req-%d" % i)
    got = speak_log.entries()
    assert len(got) == speak_log.RING_MAX                       # bounded: it can never grow
    assert got[-1]["text_head"] == "req-%d" % (speak_log.RING_MAX + 9)
    assert got[0]["seq"] < got[-1]["seq"]                       # oldest first


def test_speak_log_seq_is_monotonic_across_clears():
    """A caller snapshots max(seq) and reads 'everything after N' — so seq must never go backwards."""
    speak_log.clear()
    first = speak_log.record(text="a")["seq"]
    speak_log.clear()
    assert speak_log.record(text="b")["seq"] > first


def test_speak_log_is_stdlib_only():
    """It must import WITHOUT the sidecar venv — that is what makes the ring unit-testable here."""
    src = (_VOICE / "speak_log.py").read_text(encoding="utf-8")
    for banned in ("import fastapi", "from fastapi", "import requests", "import httpx"):
        assert banned not in src, "the ring must not add deps to the sidecar venv"


# --------------------------------------------------------------- the /speak_log route (static contract)
def test_sidecar_exposes_speak_log_and_records_every_outcome():
    py_compile.compile(str(_VOICE / "stt_sidecar.py"), doraise=True)
    src = (_VOICE / "stt_sidecar.py").read_text(encoding="utf-8")
    assert "import speak_log" in src
    assert '@app.get("/speak_log")' in src
    speak = src[src.find('@app.post("/speak")'):src.find('@app.get("/speak_log")')]
    # the ring is fed on EVERY exit — success, no-audio, no-engine and total failure alike, else the
    # log lies by omission exactly when something went wrong
    for status in ("status=200", "status=204", "status=503", "status=502", "status=400"):
        assert "speak_log.record(" in speak and status in speak, status
    assert "ran_engine=name" in speak            # the engine that ACTUALLY ran (post-fallback truth)
    assert "started=t0" in speak                 # ...and the synth window


# The voice.js hang-deadline harness and the /talk held-reply gate retired on 2026-10-30 with the
# browser HologramChat; the desktop app's per-engine speak timeout is pinned in heads/tests.
