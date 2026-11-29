"""Server request argument tests."""

from vtt import server
from vtt.server import _args_for, _warm


def test_args_for_honors_per_request_engine():
    args = _args_for({"url": "clip.wav", "engine": "nemotron", "language": "en"})
    assert args.engine == "nemotron"
    assert args.language == "en"


def test_args_for_defaults_to_parakeet_with_no_whisper_era_knobs():
    args = _args_for({"url": "clip.wav"})
    assert args.engine == "parakeet"
    # the whisper-era knobs are GONE from the parser (VTT-2): no model/device/
    # compute_type/translate/no_vad attributes for anything to quietly read.
    for gone in ("model", "device", "compute_type", "translate", "no_vad"):
        assert not hasattr(args, gone), gone


def test_transcribe_rejects_translate_with_an_honest_400():
    out = server._transcribe({"url": "clip.wav", "translate": True, "no_summary": True})
    assert out["ok"] is False and out["http_status"] == 400
    assert "translation is no longer supported" in out["error"]


def test_transcribe_rejects_unknown_engine_with_an_honest_400_before_any_work():
    out = server._transcribe({"url": "clip.wav", "engine": "whisper", "no_summary": True})
    assert out["ok"] is False and out["http_status"] == 400
    assert "unknown engine" in out["error"] and "parakeet, nemotron" in out["error"]


# ------------------------------------------------------------------ /warm --
# _warm() is the pre-load path a Settings engine swap hits BEFORE the user's
# next real utterance, so the cold model load never lands inside a live
# /transcribe request.

def test_warm_defaults_to_parakeet_and_reports_ok(monkeypatch):
    calls = []
    monkeypatch.setattr(server.asr, "warm", lambda engine, args: calls.append((engine, args.engine)))
    out = _warm({})
    assert out == {"ok": True, "engine": "parakeet"}
    assert calls == [("parakeet", "parakeet")]


def test_warm_passes_requested_engine_and_model_dir_overrides(monkeypatch):
    calls = []
    monkeypatch.setattr(server.asr, "warm", lambda engine, args: calls.append((engine, args.nemotron_model_dir)))
    out = _warm({"engine": "nemotron", "nemotron_model_dir": "/custom/dir"})
    assert out == {"ok": True, "engine": "nemotron"}
    assert calls == [("nemotron", "/custom/dir")]


def test_warm_is_fail_soft_and_surfaces_the_real_reason(monkeypatch):
    def boom(engine, args):
        raise RuntimeError("nemotron: torch is not installed")

    monkeypatch.setattr(server.asr, "warm", boom)
    out = _warm({"engine": "nemotron"})
    assert out["ok"] is False
    assert out["engine"] == "nemotron"
    assert "torch is not installed" in out["error"]
