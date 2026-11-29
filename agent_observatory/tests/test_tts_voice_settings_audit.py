"""INDEPENDENT AUDITOR tests for commit d94f348 (TTS engine+voice selection).

Written by the Opus auditor — SEPARATE from the implementer's test_tts_voice_settings.py.
Verifies the plan's invariants against the SOURCE behaviorally (fastapi + the voice modules are
importable in this venv), plus the gaps the implementer's suite left uncovered:
  - the explicit-ONLY invariant proven from _engine_order()/_engine_chain() (D4)
  - the prepend-dedupe (a chain engine picked explicitly is attempted exactly once)
  - chatterbox unreachable via the implicit chain even when available()
  - health-cache TTL EXPIRY (implementer only tested caching WITHIN the TTL)
  - available() False on ok:false / non-200
  - MAX_TEXT truncation; voice forwarded verbatim; empty-text -> 204
  - kokoro.voices() does NOT import torch (verified in a clean subprocess)
"""
from __future__ import annotations

import asyncio
import io
import json
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_VOICE = _ROOT / "voice"
if str(_VOICE) not in sys.path:
    sys.path.insert(0, str(_VOICE))

import tts_chatterbox  # noqa: E402
import tts_kokoro      # noqa: E402

# The sidecar's /transcribe route uses Form/File, which makes FastAPI demand python-multipart at
# import time — it is NOT in this test venv (only in the sidecar's runtime venv), which is why the
# implementer static-checked the sidecar. We only exercise the JSON /speak routing, so neutralize
# that one import-time guard so we can load the module and test its ACTUAL functions behaviorally.
try:
    import fastapi.dependencies.utils as _fdu  # noqa: E402
    _fdu.ensure_multipart_is_installed = lambda: None
except Exception:  # pragma: no cover
    pass

import stt_sidecar     # noqa: E402  (fastapi is present in this venv; multipart guard neutralized)


# --------------------------------------------------------------------------- helpers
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


class _FakeEngine:
    """A stand-in TTS engine module with the (available(), synthesize_wav()) contract."""

    def __init__(self, name, avail=True, wav=b"RIFF" + b"\x00" * 100, fail=False):
        self.name = name
        self._avail = avail
        self._wav = wav
        self.fail = fail
        self.calls = []

    def available(self):
        return self._avail

    def synthesize_wav(self, text, voice=None):
        self.calls.append((text, voice))
        if self.fail:
            raise RuntimeError("synth boom in %s" % self.name)
        if not (text or "").strip():
            return b""
        return self._wav


def _install_fakes(monkeypatch, kok=None, cb=None):
    kok = kok or _FakeEngine("kokoro")
    cb = cb or _FakeEngine("chatterbox", avail=False)
    monkeypatch.setattr(stt_sidecar, "_ENGINES", {"kokoro": kok, "chatterbox": cb})
    # default TTS_ENGINE is kokoro; keep it deterministic regardless of the runner env
    monkeypatch.setattr(stt_sidecar, "_TTS_ENGINE", "kokoro")
    return kok, cb


def _speak(payload):
    return asyncio.run(stt_sidecar.speak(payload))


# --------------------------------------------------------------- EXPLICIT-ONLY invariant (D4)
def test_engine_order_never_contains_chatterbox():
    # From the SOURCE: the implicit order pool is kokoro ALONE since TTS-2 dropped piper —
    # chatterbox is absent no matter what TTS_ENGINE is set to.
    assert "chatterbox" not in stt_sidecar._engine_order()
    assert set(stt_sidecar._CHAIN_ENGINES) == {"kokoro"}


def test_chain_excludes_chatterbox_even_when_available(monkeypatch):
    _install_fakes(monkeypatch, cb=_FakeEngine("chatterbox", avail=True))
    names = [n for n, _ in stt_sidecar._engine_chain()]
    assert "chatterbox" not in names, "chatterbox must NEVER be in the implicit chain (D4)"


def test_no_engine_pick_cannot_reach_chatterbox_even_up(monkeypatch):
    cb = _FakeEngine("chatterbox", avail=True)
    kok, cb = _install_fakes(monkeypatch, cb=cb)
    resp = _speak({"text": "hello"})
    assert resp.headers["X-TTS-Engine"] == "kokoro"
    assert cb.calls == [], "a /speak WITHOUT engine must never touch chatterbox"


# --------------------------------------------------------------- explicit pick + prepend-dedupe
def test_explicit_chatterbox_runs_when_available(monkeypatch):
    cb = _FakeEngine("chatterbox", avail=True)
    _install_fakes(monkeypatch, cb=cb)
    resp = _speak({"text": "hi", "engine": "chatterbox"})
    assert resp.headers["X-TTS-Engine"] == "chatterbox"
    assert cb.calls, "explicit chatterbox pick (available) must actually run it"


def test_explicit_chatterbox_down_degrades_to_chain(monkeypatch):
    cb = _FakeEngine("chatterbox", avail=False)
    kok, cb = _install_fakes(monkeypatch, cb=cb)
    resp = _speak({"text": "hi", "engine": "chatterbox"})
    assert resp.status_code == 200
    assert resp.headers["X-TTS-Engine"] == "kokoro", "down pick must degrade, not 5xx"
    assert cb.calls == []


def test_prepend_dedupe_chain_engine_attempted_once(monkeypatch):
    # requested=kokoro (a CHAIN engine) that FAILS at synth must be tried EXACTLY once — the
    # prepend must remove the dup from the chain, not double it. Pre-TTS-2 the fall-through landed
    # on piper; now there is nothing beneath kokoro, so the honest answer is 502 — but the dedupe
    # property this test exists for is unchanged and still worth pinning: one attempt, not two.
    kok = _FakeEngine("kokoro", fail=True)
    _install_fakes(monkeypatch, kok=kok)
    resp = _speak({"text": "hi", "engine": "kokoro"})
    assert resp.status_code == 502
    assert len(kok.calls) == 1, "kokoro must be attempted once, not duplicated by the prepend"


def test_unknown_engine_is_plain_chain(monkeypatch):
    kok, cb = _install_fakes(monkeypatch)
    resp = _speak({"text": "hi", "engine": "garbage"})
    assert resp.headers["X-TTS-Engine"] == "kokoro"
    assert cb.calls == []


# --------------------------------------------------------------- voice + boundary behavior
def test_voice_forwarded_verbatim(monkeypatch):
    kok, cb = _install_fakes(monkeypatch)
    _speak({"text": "hi", "voice": "af_heart"})
    assert kok.calls[-1] == ("hi", "af_heart")


def test_empty_voice_becomes_none(monkeypatch):
    kok, cb = _install_fakes(monkeypatch)
    _speak({"text": "hi", "voice": ""})
    assert kok.calls[-1] == ("hi", None)


def test_empty_text_returns_204(monkeypatch):
    kok, cb = _install_fakes(monkeypatch)
    resp = _speak({"text": "   "})
    assert resp.status_code == 204


def test_non_string_text_is_400(monkeypatch):
    _install_fakes(monkeypatch)
    resp = _speak({"text": 123})
    assert resp.status_code == 400


def test_all_engines_fail_is_502(monkeypatch):
    # Kokoro IS the chain since TTS-2, so its synth failure is the whole chain failing -> an honest
    # 502. No silent demotion to a worse engine; the browser reads the 502 and falls back itself.
    kok = _FakeEngine("kokoro", fail=True)
    _install_fakes(monkeypatch, kok=kok)
    resp = _speak({"text": "hi"})
    assert resp.status_code == 502


def test_no_engine_available_is_503(monkeypatch):
    kok = _FakeEngine("kokoro", avail=False)
    cb = _FakeEngine("chatterbox", avail=False)
    _install_fakes(monkeypatch, kok=kok, cb=cb)
    resp = _speak({"text": "hi"})
    assert resp.status_code == 503


# --------------------------------------------------------------- chatterbox health cache
def test_health_cache_ttl_expiry(monkeypatch):
    _reset_health_cache()
    clock = {"t": 1000.0}
    monkeypatch.setattr(tts_chatterbox.time, "monotonic", lambda: clock["t"])
    state = {"ok": False}

    def fake(url, timeout=None):
        return _FakeResp(b'{"ok": true}' if state["ok"] else b'{"ok": false}')

    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen", fake)
    assert tts_chatterbox.available() is False          # first probe: down
    state["ok"] = True
    clock["t"] += 1.0                                    # still within TTL -> stale False served
    assert tts_chatterbox.available() is False
    clock["t"] += tts_chatterbox._HEALTH_TTL_S + 0.1     # past TTL -> re-probe -> now True
    assert tts_chatterbox.available() is True
    _reset_health_cache()


def test_available_false_on_ok_false(monkeypatch):
    _reset_health_cache()
    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen",
                        lambda url, timeout=None: _FakeResp(b'{"ok": false}'))
    assert tts_chatterbox.available() is False
    _reset_health_cache()


def test_available_false_on_non_200(monkeypatch):
    _reset_health_cache()
    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen",
                        lambda url, timeout=None: _FakeResp(b'{"ok": true}', status=500))
    assert tts_chatterbox.available() is False
    _reset_health_cache()


# --------------------------------------------------------------- chatterbox synthesize edges
def test_synthesize_truncates_to_max_text(monkeypatch):
    sent = {}

    def fake(req, timeout=None):
        sent["payload"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp(b"RIFF" + b"\x00" * 100)

    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen", fake)
    tts_chatterbox.synthesize_wav("x" * (tts_chatterbox.MAX_TEXT + 500))
    assert len(sent["payload"]["text"]) == tts_chatterbox.MAX_TEXT


def test_voices_tolerates_malformed(monkeypatch):
    monkeypatch.setattr(tts_chatterbox.urllib.request, "urlopen",
                        lambda url, timeout=None: _FakeResp(b'{"voices": null}'))
    assert tts_chatterbox.voices() == []


# --------------------------------------------------------------- voices() inventories (real disk)
def test_kokoro_voices_real_disk_has_af_heart():
    # The voices .npz is a gitignored install asset — absent in fresh worktrees (crew/train
    # runs), where this real-disk audit is meaningless. Skip there; the installed checkout
    # still asserts.
    if not Path(tts_kokoro.KOKORO_VOICES_FILE).is_file():
        pytest.skip(f"kokoro voices file not installed: {tts_kokoro.KOKORO_VOICES_FILE}")
    assert "af_heart" in tts_kokoro.voices()


def test_kokoro_voices_does_not_import_torch():
    # Clean subprocess: importing tts_kokoro + calling voices() must not pull torch (heavy) in.
    code = (
        "import sys; sys.path.insert(0, %r);"
        "import tts_kokoro; tts_kokoro.voices();"
        "assert 'torch' not in sys.modules, 'voices() must not import torch';"
        "print('OK')" % str(_VOICE)
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0 and "OK" in out.stdout, out.stderr


# --------------------------------------------------------------- CORS + JS static contracts
def test_cors_exposes_tts_engine_header():
    src = (_VOICE / "stt_sidecar.py").read_text(encoding="utf-8")
    assert 'expose_headers=["X-TTS-Engine"]' in src


# The voice.js localStorage engine read and the Settings localStorage engine key retired on
# 2026-10-30 with the browser HologramChat; the engine is a server-owned setting now.
