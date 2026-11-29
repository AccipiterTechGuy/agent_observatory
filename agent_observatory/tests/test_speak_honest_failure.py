"""/speak HONEST-FAILURE rule (operator ruling 2026-07-16) — behavioral, not string-matched.

The rule under test: an explicit ``engine`` + explicit ``voice`` pair (a per-head CUSTOM
assignment riding the request) must NEVER be answered by a different engine/voice. Its failure is
a 502 naming exactly what broke, mirrored into the speak_log ring — the auditor's earlier repro
(POST /speak {engine: chatterbox, voice: sagenode} with :8095 down answered 200 by kokoro) is the
regression this pins dead. Engine-only and voice-only requests keep the old degrade-never-hard-
fail chain byte-for-byte.

The sidecar's fastapi/python-multipart deps live only in its OWN venv (voice/.venv), where pytest
does not — so this test drives the REAL /speak coroutine in a subprocess under that venv (house
style: like the node subprocess runs for voice.js). Fake engine modules stand in for the real
ones; no server, no network, no models.
"""
from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_VOICE = _HERE.parent / "voice"


def _sidecar_python() -> Path:
    """The service venv that runs the sidecar (suite_control/services.py): voice/.venv. The CODE
    under test is always THIS tree's voice/ (sys.path[0] in the driver) — the venv only supplies
    fastapi. A worktree carries no untracked venv, so fall back to the MAIN checkout's copy via
    git's common dir (no hardcoded absolute paths)."""
    local = _VOICE / ".venv" / "bin" / "python"
    if local.exists():
        return local
    try:
        common = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=str(_HERE), capture_output=True, text=True, timeout=30, check=True,
         encoding="utf-8").stdout.strip()
        return Path(common).parent / "agent_observatory" / "voice" / ".venv" / "bin" / "python"
    except Exception:
        return local


_SIDECAR_PY = _sidecar_python()

_DRIVER = textwrap.dedent("""
    import asyncio, json, sys, types

    sys.path.insert(0, sys.argv[1])          # THIS tree's voice/ — never a shadowing install
    import stt_sidecar, speak_log

    def eng(avail, wav=b"RIFF" + b"0" * 100, boom=False):
        m = types.SimpleNamespace()
        m.available = lambda: avail
        def synth(text, voice=None):
            if boom:
                raise RuntimeError("engine exploded")
            return wav
        m.synthesize_wav = synth
        return m

    def run(payload):
        r = asyncio.run(stt_sidecar.speak(payload))
        entry = speak_log.entries()[-1]
        body = None
        ctype = (r.headers.get("content-type") or "") if hasattr(r, "headers") else ""
        if ctype.startswith("application/json"):
            body = json.loads(bytes(r.body))
        return {
            "status": r.status_code,
            "ran": r.headers.get("x-tts-engine") if hasattr(r, "headers") else None,
            "error": (body or {}).get("error") if body else None,
            "log": {k: entry.get(k) for k in ("requested_engine", "ran_engine", "voice", "status", "error")},
        }

    out = {}
    E = stt_sidecar._ENGINES
    # kokoro + piper up (the chain), chatterbox DOWN — the auditor's live repro state
    E.update(kokoro=eng(True), piper=eng(True), chatterbox=eng(False))
    out["pinned_engine_down"] = run({"text": "hi", "engine": "chatterbox", "voice": "sagenode", "lane": "audit"})
    # chatterbox UP but synth explodes (e.g. the voice's ref clip deleted -> the server 404s)
    E.update(chatterbox=eng(True, boom=True))
    out["pinned_synth_fails"] = run({"text": "hi", "engine": "chatterbox", "voice": "sagenode"})
    # chatterbox UP and working -> the pair is honored and the header names it
    E.update(chatterbox=eng(True))
    out["pinned_ok"] = run({"text": "hi", "engine": "chatterbox", "voice": "sagenode"})
    # ENGINE-ONLY pick of a down engine: the OLD degrade path, untouched (speech never breaks
    # where no specific voice was promised)
    E.update(chatterbox=eng(False))
    out["engine_only_degrades"] = run({"text": "hi", "engine": "chatterbox"})
    # voice-only request: the chain runs it exactly as before
    out["voice_only_chain"] = run({"text": "hi", "voice": "af_heart"})
    print(json.dumps(out))
""")


@pytest.fixture(scope="module")
def speak_results():
    if not _SIDECAR_PY.exists():
        pytest.skip(f"sidecar venv python not found at {_SIDECAR_PY} — cannot drive the real /speak")
    proc = subprocess.run(
        [str(_SIDECAR_PY), "-c", _DRIVER, str(_VOICE)],
        capture_output=True, text=True, timeout=120,
     encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_pinned_pair_engine_down_is_a_502_not_a_substitution(speak_results):
    r = speak_results["pinned_engine_down"]
    assert r["status"] == 502
    assert r["ran"] is None, "NOTHING may synthesize in place of the assigned voice"
    assert "chatterbox" in r["error"] and "NOT" in r["error"]
    # ...and the ring tells the same story: requested named, nothing ran, the reason recorded
    assert r["log"]["requested_engine"] == "chatterbox"
    assert r["log"]["ran_engine"] == ""
    assert r["log"]["voice"] == "sagenode"
    assert r["log"]["status"] == 502 and r["log"]["error"]


def test_pinned_pair_synth_failure_stays_on_its_engine(speak_results):
    r = speak_results["pinned_synth_fails"]
    assert r["status"] == 502
    assert r["ran"] is None, "a synth-time failure must not fall over to another engine"
    assert "chatterbox" in (r["log"]["error"] or "")
    assert r["log"]["ran_engine"] == ""


def test_pinned_pair_honored_when_the_engine_works(speak_results):
    r = speak_results["pinned_ok"]
    assert r["status"] == 200
    assert r["ran"] == "chatterbox"
    assert r["log"]["ran_engine"] == "chatterbox" and r["log"]["voice"] == "sagenode"


def test_engine_only_pick_keeps_the_old_degrade_chain(speak_results):
    r = speak_results["engine_only_degrades"]
    assert r["status"] == 200
    assert r["ran"] == "kokoro", "no voice was promised — the chain answers, honestly headered"
    assert r["log"]["requested_engine"] == "chatterbox" and r["log"]["ran_engine"] == "kokoro"


def test_voice_only_request_unchanged(speak_results):
    r = speak_results["voice_only_chain"]
    assert r["status"] == 200 and r["ran"] == "kokoro"


# The BROWSER half of this rule (voice.js playback never substituting a voice) retired on
# 2026-10-30 with the browser HologramChat; the desktop app's pinned-failure contract is pinned in
# heads/tests (test_rework7_regressions.py).
