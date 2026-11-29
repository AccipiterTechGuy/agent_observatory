"""P2b — the STT sidecar (voice/), which runs OUTSIDE the read-only observer.

It bridges the browser mic blob -> the VTT service's path-based JSON API (:8077). The pure
bridge (voice/vtt_client.py) is unit-tested directly; the FastAPI wrapper (stt_sidecar.py) needs
python-multipart at import time (a sidecar-venv-only dep, absent from the lab venv), so it is
verified by byte-compile + static contract checks instead.
"""
from __future__ import annotations

import json
import py_compile
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_VOICE = _ROOT / "voice"
if str(_VOICE) not in sys.path:
    sys.path.insert(0, str(_VOICE))


def test_sidecar_files_exist_and_outside_observer():
    for f in ("stt_sidecar.py", "vtt_client.py", "requirements.txt", "run_sidecar.sh"):
        assert (_VOICE / f).is_file(), "voice/" + f + " missing"
    reqs = (_VOICE / "requirements.txt").read_text(encoding="utf-8")
    for dep in ("fastapi", "uvicorn", "python-multipart"):
        assert dep in reqs, "requirements.txt missing " + dep
    # MUST live outside observatory/ so the read-only self-check never scans it (it writes a temp file)
    assert not (_ROOT / "observatory" / "stt_sidecar.py").exists()


# a realistic VTT transcript.txt payload: header + TRANSCRIPT body + TIMESTAMPED SEGMENTS
_RAW_TX = (
    "=" * 88 + "\n  VIDEO -> TEXT TRANSCRIPT\n" + "=" * 88 + "\n"
    "  language    : en\n  model       : parakeet\n" + "=" * 88 + "\n\n"
    "TRANSCRIPT\n" + "-" * 88 + "\n"
    "Hello there, please refactor the parser.\n\n"
    "TIMESTAMPED SEGMENTS\n" + "-" * 88 + "\n"
    "[00:00:00.000 -> 00:00:02.000] Hello there, please refactor the parser.\n"
)


def test_clean_transcript_extracts_spoken_text_only():
    import vtt_client
    assert vtt_client._clean_transcript(_RAW_TX) == "Hello there, please refactor the parser."
    # the header line "VIDEO -> TEXT TRANSCRIPT" must NOT be mistaken for the body marker
    assert "VIDEO" not in vtt_client._clean_transcript(_RAW_TX)
    # no markers -> returned as-is; the no-speech sentinel -> empty (so the UI suppresses it)
    assert vtt_client._clean_transcript("just text") == "just text"
    assert vtt_client._clean_transcript("x\nTRANSCRIPT\n" + "-" * 88 + "\n(no speech detected)\n\nTIMESTAMPED SEGMENTS\n") == ""


def test_vtt_client_sends_local_path_and_returns_clean_text(monkeypatch):
    import vtt_client
    captured = {}

    class _Resp:
        def __init__(self, payload): self._p = payload
        def read(self): return json.dumps(self._p).encode("utf-8")
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _Resp({"ok": True, "transcript": _RAW_TX, "folder": "local/nonexistent-not-holo"})

    monkeypatch.setattr(vtt_client.urllib.request, "urlopen", fake_urlopen)
    out = vtt_client.transcribe_path("/tmp/rec-x.webm")
    assert out == "Hello there, please refactor the parser."   # CLEAN, not the raw file
    assert captured["body"]["url"] == "/tmp/rec-x.webm"          # local PATH goes in the `url` field
    assert captured["body"]["no_summary"] is True               # skip the :8090 LLM probe
    assert captured["body"]["language"] == "auto"               # v3 is multilingual: honest auto mode
                                                                # (forced-"en" died with Whisper, VTT-3)
    assert "8177" in captured["url"], "vtt_client must default to V2 VTT :8177"
    assert captured["timeout"] and captured["timeout"] >= 60     # long timeout (model load)


def test_vtt_client_passes_optional_engine(monkeypatch):
    import vtt_client
    captured = {}
    nemotron_tx = _RAW_TX.replace("model       : parakeet", "model       : nemotron-large-v3")

    class _Resp:
        def read(self): return json.dumps({"ok": True, "transcript": nemotron_tx, "folder": "local/nonexistent-not-holo"}).encode("utf-8")
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=None):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _Resp()

    monkeypatch.setattr(vtt_client.urllib.request, "urlopen", fake_urlopen)
    out = vtt_client.transcribe_path_result("/tmp/rec-x.webm", engine="nemotron")
    assert out["text"] == "Hello there, please refactor the parser."
    assert out["requested_engine"] == "nemotron"
    assert out["engine"] == "nemotron"
    assert out["model"] == "nemotron-large-v3"
    assert captured["body"]["engine"] == "nemotron"


def test_vtt_client_rejects_unhonored_nemotron(monkeypatch):
    import vtt_client
    captured = {}

    class _Resp:
        def read(self):
            return json.dumps({"ok": True, "transcript": _RAW_TX,
                               "meta": {"transcript_source": "parakeet"},
                               "folder": "local/nonexistent-not-holo"}).encode("utf-8")
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=None):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _Resp()

    monkeypatch.setattr(vtt_client.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="did not honor engine=nemotron"):
        vtt_client.transcribe_path_result("/tmp/rec-x.webm", engine="nemotron")
    assert captured["body"]["engine"] == "nemotron"


# --------------------------------------------------------- no SILENT engine substitution
# The bridge only names engines it knows — parakeet and nemotron, exactly what the service has
# since VTT-2 (2026-07-16) removed its fallback engine. An engine missing from that allowlist
# reaches VTT as NO `engine` field at all, VTT runs its DEFAULT, and the reply honestly carries an
# empty `requested_engine` (the pre-fix hole, live 2026-07-12: a pick outside the allowlist came
# back transcribed by Parakeet with nothing on /talk's "requested X · used Y" line to tell). Same
# class as the nemotron gaps above: the user picks one engine and another answers, invisibly.

def _fake_vtt(monkeypatch, transcript, meta=None):
    """Stub :8077. Returns the captured request body for assertions."""
    import vtt_client
    captured = {}

    class _Resp:
        def read(self):
            payload = {"ok": True, "transcript": transcript, "folder": "local/nonexistent-not-holo"}
            if meta is not None:
                payload["meta"] = meta
            return json.dumps(payload).encode("utf-8")
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=None):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _Resp()

    monkeypatch.setattr(vtt_client.urllib.request, "urlopen", fake_urlopen)
    return captured


def test_vtt_client_treats_the_removed_whisper_engine_as_unknown(monkeypatch):
    # A stale localStorage pick of the REMOVED engine (saved before the upgrade) must not cost
    # the utterance: it is no longer in the allowlist, so no `engine` field goes out, VTT's
    # default runs, and the reply honestly reports that nothing was requested.
    import vtt_client
    captured = _fake_vtt(monkeypatch, _RAW_TX)
    out = vtt_client.transcribe_path_result("/tmp/rec-x.webm", engine="whisper")
    assert "engine" not in captured["body"]
    assert out["requested_engine"] == "" and out["engine"] == "parakeet"


def test_vtt_client_rejects_a_nemotron_pick_answered_by_any_other_engine(monkeypatch):
    # With the fallback engine removed there is NO legitimate degrade target: a nemotron pick
    # answered by anything else (here an OLD service still running its since-removed fallback)
    # must be loud instead of a transcript labelled with an engine that never ran.
    import vtt_client
    stale_tx = _RAW_TX.replace("model       : parakeet", "model       : faster-whisper large-v3")
    _fake_vtt(monkeypatch, stale_tx)
    with pytest.raises(RuntimeError, match="did not honor engine=nemotron"):
        vtt_client.transcribe_path_result("/tmp/rec-x.webm", engine="nemotron")


def test_vtt_client_surfaces_the_honest_http_error_body(monkeypatch):
    # VTT-2: the service answers an impossible request with a REAL 400/503 whose JSON body names
    # the reason. The bridge must surface THAT reason — never a bare "HTTP Error 503".
    import io
    import urllib.error
    import vtt_client

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 503,  "Service Unavailable", {},
            io.BytesIO(json.dumps({"ok": False, "error": "nemotron: CUDA is not available to torch"}).encode("utf-8")))

    monkeypatch.setattr(vtt_client.urllib.request, "urlopen", boom)
    with pytest.raises(RuntimeError, match="CUDA is not available"):
        vtt_client.transcribe_path_result("/tmp/rec-x.webm", engine="nemotron")


def test_vtt_client_ignores_an_unknown_engine_instead_of_costing_the_utterance(monkeypatch):
    # A stale/garbage localStorage value must not hard-fail the mic: no `engine` field, VTT's
    # default runs, and requested_engine is honestly empty (we never asked for anything).
    import vtt_client
    captured = _fake_vtt(monkeypatch, _RAW_TX)
    out = vtt_client.transcribe_path_result("/tmp/rec-x.webm", engine="vosk")
    assert "engine" not in captured["body"]
    assert out["requested_engine"] == "" and out["engine"] == "parakeet"


def test_warm_engine_rejects_the_removed_whisper_engine_without_a_network_call(monkeypatch):
    # The removed engine's name must never reach :8077 as a warm request — it is not an engine
    # the service has, and warming the default in its place would be the silent substitution.
    import vtt_client
    called = []
    monkeypatch.setattr(vtt_client.urllib.request, "urlopen", lambda *a, **k: called.append(1))
    out = vtt_client.warm_engine("whisper")
    assert out["ok"] is False and "unknown engine" in out["error"]
    assert called == []


def test_cleanup_folder_only_removes_our_holo_rec_dirs(monkeypatch, tmp_path):
    import vtt_client
    monkeypatch.setattr(vtt_client, "VTT_OUTPUT_ROOT", str(tmp_path))
    ours = tmp_path / "local" / "holo-rec-xyz"; ours.mkdir(parents=True); (ours / "t.txt").write_text("x", encoding="utf-8")
    other = tmp_path / "local" / "important-corpus"; other.mkdir(parents=True)
    vtt_client._cleanup_folder("local/holo-rec-xyz")
    vtt_client._cleanup_folder("local/important-corpus")
    vtt_client._cleanup_folder("../escape-attempt")       # traversal -> no-op, no crash
    assert not ours.exists(), "our holo-rec-* folder must be cleaned up"
    assert other.exists(), "a non-holo-rec folder must NEVER be deleted"


def test_warm_engine_posts_to_the_warm_endpoint(monkeypatch):
    import vtt_client
    captured = {}

    class _Resp:
        def read(self): return json.dumps({"ok": True, "engine": "nemotron"}).encode("utf-8")
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _Resp()

    monkeypatch.setattr(vtt_client.urllib.request, "urlopen", fake_urlopen)
    out = vtt_client.warm_engine("nemotron")
    assert out == {"ok": True, "engine": "nemotron"}
    assert captured["url"].endswith("/warm")
    assert captured["body"] == {"engine": "nemotron"}
    assert captured["timeout"] and captured["timeout"] >= 60   # generous: a cold model load


def test_warm_engine_rejects_unknown_engine_without_a_network_call(monkeypatch):
    import vtt_client
    called = []
    monkeypatch.setattr(vtt_client.urllib.request, "urlopen", lambda *a, **k: called.append(1))
    out = vtt_client.warm_engine("vosk")       # not an engine VTT has
    assert out["ok"] is False and "unknown engine" in out["error"]
    assert called == []


def test_warm_engine_surfaces_the_real_load_failure(monkeypatch):
    import vtt_client

    class _Resp:
        def read(self): return json.dumps({"ok": False, "error": "nemotron: torch is not installed"}).encode("utf-8")
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(vtt_client.urllib.request, "urlopen", lambda req, timeout=None: _Resp())
    out = vtt_client.warm_engine("nemotron")
    assert out == {"ok": False, "engine": "nemotron", "error": "nemotron: torch is not installed"}


def test_warm_engine_surfaces_connection_failure_never_raises(monkeypatch):
    import vtt_client

    def boom(req, timeout=None):
        raise OSError("Connection refused")

    monkeypatch.setattr(vtt_client.urllib.request, "urlopen", boom)
    out = vtt_client.warm_engine("parakeet")
    assert out["ok"] is False and "Connection refused" in out["error"]


def test_vtt_client_raises_on_service_error(monkeypatch):
    import vtt_client

    class _Resp:
        def read(self): return json.dumps({"ok": False, "error": "decode failed"}).encode("utf-8")
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(vtt_client.urllib.request, "urlopen", lambda req, timeout=None: _Resp())
    with pytest.raises(RuntimeError):
        vtt_client.transcribe_path("/tmp/rec-x.webm")   # ok:false (HTTP 200) must raise, not return ""


def test_sidecar_wrapper_compiles_and_is_cors_locked():
    py_compile.compile(str(_VOICE / "stt_sidecar.py"), doraise=True)   # valid syntax
    src = (_VOICE / "stt_sidecar.py").read_text(encoding="utf-8")
    # CORS limited to the observatory page origin — never a wildcard.
    # Origin is env-driven (OBSERVATORY_PORT, default 8131 for V2 — never V1 8031).
    assert "_ALLOWED_ORIGINS" in src and "OBSERVATORY_PORT" in src and "8131" in src
    assert '"8031"' not in src and "'8031'" not in src
    assert "allow_origins=_ALLOWED_ORIGINS" in src
    assert 'allow_origins=["*"]' not in src and "allow_origins='*'" not in src
    # bridges via the pure client off the event loop, caps the body, and cleans up the temp file
    assert "vtt_client.transcribe_path" in src and "asyncio.to_thread" in src
    assert "engine: str = Form" in src and "requested_engine" in src
    assert "_MAX_BYTES" in src and "tempfile.mkstemp" in src
    assert "os.remove(path)" in src and "finally:" in src
    # early Content-Length guard (reject oversize before the parser spools to disk)
    assert "content-length" in src.lower() and "413" in src
    # /warm_stt: pre-load an engine on :8077 ahead of the user's next real utterance
    assert '"/warm_stt"' in src and "vtt_client.warm_engine" in src
