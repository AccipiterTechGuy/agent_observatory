"""Pure tests for vtt.nemotron.

No torch, no NeMo import, no model load, no PyAV. Tests exercise the local path guards, the
mic-clip transcode (the decoder itself is stubbed — `_decode_16k_mono` is the module's one decode
door), return-shape normalization, and the whole-clip segment shape with a fake model.
"""
import os
import tempfile
import types
import wave
from pathlib import Path

import pytest

from vtt import nemotron

np = pytest.importorskip("numpy")   # a hard dep of NeMo; the transcode needs it


def _opts(model_dir=None, language="en"):
    return types.SimpleNamespace(nemotron_model_dir=model_dir, language=language)


# --------------------------------------------------------------------- mic-clip transcode
# NeMo reads audio through libsndfile, which cannot open the browser mic's webm/opus container:
# before the fix EVERY /talk nemotron utterance died on 'Format not recognised' and silently came
# back from the since-removed fallback engine (live 2026-07-12). transcribe() now hands NeMo a
# decoded temp WAV instead — and must never leak that temp, nor turn a decode failure into a crash.

_SAMPLES = np.array([0.0, 0.5, -0.5, 1.0, -1.0], dtype="float32")
_PCM16 = [0, 16383, -16383, 32767, -32767]          # _SAMPLES * 32767, truncated toward zero
_WEBM_MAGIC = b"\x1a\x45\xdf\xa3"                   # EBML header — what MediaRecorder actually sends


def _webm(path: Path) -> Path:
    """A file whose BYTES are (the start of) a webm container — never a RIFF/WAVE."""
    path.write_bytes(_WEBM_MAGIC + b"\x00opus payload")
    return path


def _wav(path: Path, samples=_SAMPLES) -> Path:
    """A real 16 kHz mono RIFF/WAVE file on disk."""
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes((np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())
    return path


def _model_dir(tmp_path: Path) -> str:
    d = tmp_path / "model"
    d.mkdir()
    (d / "nemotron-test.nemo").write_bytes(b"x")
    return str(d)


def _sandbox_tmpdir(tmp_path, monkeypatch) -> Path:
    """Point tempfile at an EMPTY dir of our own, so "was the temp WAV cleaned up?" is a question
    the filesystem answers exactly (no other process's /tmp noise)."""
    sandbox = tmp_path / "tmpdir"
    sandbox.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(sandbox))
    return sandbox


def _read_wav(path: Path):
    with wave.open(str(path), "rb") as wf:
        params = (wf.getnchannels(), wf.getsampwidth(), wf.getframerate())
        frames = wf.readframes(wf.getnframes())
    return params, list(np.frombuffer(frames, dtype="<i2"))


def test_as_nemo_readable_passes_a_real_wav_through_untouched(tmp_path, monkeypatch):
    def _never(media):
        raise AssertionError("a real WAV must not be re-decoded")

    monkeypatch.setattr(nemotron, "_decode_16k_mono", _never)
    clip = _wav(tmp_path / "clip.wav")
    path, tmp = nemotron._as_nemo_readable(clip)
    assert (path, tmp) == (clip, None)          # NeMo gets the original file; nothing to clean up


def test_as_nemo_readable_transcodes_a_webm_to_a_16k_mono_temp_wav(tmp_path, monkeypatch):
    sandbox = _sandbox_tmpdir(tmp_path, monkeypatch)
    monkeypatch.setattr(nemotron, "_decode_16k_mono", lambda media: _SAMPLES)

    path, tmp = nemotron._as_nemo_readable(_webm(tmp_path / "clip.webm"))
    try:
        assert tmp == str(path) and path.suffix == ".wav" and path.parent == sandbox
        assert _read_wav(path) == ((1, 2, 16000), _PCM16)   # what libsndfile CAN open
    finally:
        os.unlink(tmp)


def test_as_nemo_readable_does_not_trust_a_wav_suffix(tmp_path, monkeypatch):
    # A .wav-NAMED webm is still a webm: decode it. Trusting the NAME would hand libsndfile a
    # container it can't open — the same 'Format not recognised' silent-substitution hole, reopened.
    monkeypatch.setattr(nemotron, "_decode_16k_mono", lambda media: _SAMPLES)
    liar = _webm(tmp_path / "clip.wav")
    path, tmp = nemotron._as_nemo_readable(liar)
    try:
        assert tmp and path != liar
        assert _read_wav(path) == ((1, 2, 16000), _PCM16)
    finally:
        os.unlink(tmp)


def test_as_nemo_readable_leaves_no_temp_behind_when_the_wav_write_fails(tmp_path, monkeypatch):
    # Decode succeeds, the WRITE dies (disk full): the half-made temp is this function's to clean
    # up — transcribe() never learns its name, so nothing else can.
    sandbox = _sandbox_tmpdir(tmp_path, monkeypatch)
    monkeypatch.setattr(nemotron, "_decode_16k_mono", lambda media: _SAMPLES)

    def _no_space(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(wave, "open", _no_space)
    with pytest.raises(OSError):
        nemotron._as_nemo_readable(_webm(tmp_path / "clip.webm"))
    assert list(sandbox.iterdir()) == []


def test_transcribe_hands_nemo_a_readable_wav_and_removes_it_afterwards(tmp_path, monkeypatch):
    sandbox = _sandbox_tmpdir(tmp_path, monkeypatch)
    seen = {}

    class FakeModel:
        def transcribe(self, audio, **kw):
            seen["path"] = Path(audio[0])
            seen["params"], seen["pcm"] = _read_wav(seen["path"])   # NeMo could really open it
            return ["hello from a mic clip <en-US>"]

    monkeypatch.setattr(nemotron, "_nemo_model", lambda checkpoint, opts: FakeModel())
    monkeypatch.setattr(nemotron, "_decode_16k_mono", lambda media: _SAMPLES)

    clip = _webm(tmp_path / "clip.webm")
    segments, info = nemotron.transcribe(clip, _opts(_model_dir(tmp_path)))

    assert [s.text for s in segments] == ["hello from a mic clip"]
    assert info.model_label.startswith("nemotron")
    assert seen["path"] != clip and seen["params"] == (1, 2, 16000) and seen["pcm"] == _PCM16
    assert not seen["path"].exists() and list(sandbox.iterdir()) == []   # temp removed on success


def test_transcribe_removes_the_temp_wav_when_nemo_fails(tmp_path, monkeypatch):
    sandbox = _sandbox_tmpdir(tmp_path, monkeypatch)
    seen = {}

    class FakeModel:
        def transcribe(self, audio, **kw):
            seen["path"] = Path(audio[0])
            raise RuntimeError("CUDA out of memory")

    monkeypatch.setattr(nemotron, "_nemo_model", lambda checkpoint, opts: FakeModel())
    monkeypatch.setattr(nemotron, "_decode_16k_mono", lambda media: _SAMPLES)

    with pytest.raises(nemotron.NemotronUnavailable, match="transcription failed"):
        nemotron.transcribe(_webm(tmp_path / "clip.webm"), _opts(_model_dir(tmp_path)))
    assert seen["path"] and not seen["path"].exists()      # a failed clip must not litter /tmp
    assert list(sandbox.iterdir()) == []


def test_transcribe_raises_unavailable_when_the_clip_cannot_be_decoded(tmp_path, monkeypatch):
    # An undecodable clip must surface as NemotronUnavailable — the ONE exception the router and
    # the lab server know how to report honestly (503 "engine unavailable" with the reason). A raw
    # decoder exception here would crash the whole transcript instead.
    sandbox = _sandbox_tmpdir(tmp_path, monkeypatch)

    def _cannot(media):
        raise RuntimeError("Invalid data found when processing input")

    monkeypatch.setattr(nemotron, "_nemo_model", lambda checkpoint, opts: object())
    monkeypatch.setattr(nemotron, "_decode_16k_mono", _cannot)

    with pytest.raises(nemotron.NemotronUnavailable, match="Invalid data found"):
        nemotron.transcribe(_webm(tmp_path / "clip.webm"), _opts(_model_dir(tmp_path)))
    assert list(sandbox.iterdir()) == []


def test_resolve_model_dir_prefers_explicit(tmp_path, monkeypatch):
    monkeypatch.setenv("VTT_NEMOTRON_DIR", "/env/path")
    explicit = tmp_path / "model"
    assert nemotron._resolve_model_dir(_opts(str(explicit))) == explicit


def test_resolve_model_dir_uses_env(monkeypatch):
    monkeypatch.setenv("VTT_NEMOTRON_DIR", "/env/nemotron")
    assert str(nemotron._resolve_model_dir(_opts())) == "/env/nemotron"


def test_resolve_checkpoint_requires_model_dir(tmp_path):
    missing = tmp_path / "missing"
    with pytest.raises(nemotron.NemotronUnavailable):
        nemotron._resolve_checkpoint(missing)


def test_resolve_checkpoint_requires_nemo_file(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    with pytest.raises(nemotron.NemotronUnavailable):
        nemotron._resolve_checkpoint(model_dir)


def test_resolve_checkpoint_prefers_nemotron_named_file(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    other = model_dir / "other.nemo"
    preferred = model_dir / "nemotron-3.5-asr-streaming-0.6b.nemo"
    other.write_bytes(b"x")
    preferred.write_bytes(b"x")
    assert nemotron._resolve_checkpoint(model_dir) == preferred


def test_clean_text_strips_terminal_language_tag():
    assert nemotron._clean_text("Hello world. <en-US>") == "Hello world."


def test_prediction_text_handles_strings_dicts_and_objects():
    hyp = types.SimpleNamespace(text="object text <en-US>")
    assert nemotron._prediction_text(["plain text"]) == "plain text"
    assert nemotron._prediction_text([{"pred_text": "dict text"}]) == "dict text"
    assert nemotron._prediction_text([hyp]) == "object text"


def test_info_and_segment_expose_writer_attrs():
    seg = nemotron.Seg(0.0, 1.5, "hello")
    info = nemotron.Info(duration=1.5)
    assert (seg.start, seg.end, seg.text, seg.words) == (0.0, 1.5, "hello", None)
    assert seg.avg_logprob is None
    assert seg.no_speech_prob is None
    assert info.language == "en"
    assert info.language_probability is None
    assert info.duration == 1.5
    assert info.model_label == "nemotron-3.5-asr-streaming-0.6b"


def test_transcribe_raises_unavailable_for_missing_model_dir(tmp_path):
    missing = tmp_path / "no_such_model_dir"
    with pytest.raises(nemotron.NemotronUnavailable):
        nemotron.transcribe("nonexistent.wav", _opts(str(missing)))


def test_warm_raises_unavailable_for_missing_model_dir(tmp_path):
    # warm() must surface the SAME real reason as transcribe() — no silent success.
    missing = tmp_path / "no_such_model_dir"
    with pytest.raises(nemotron.NemotronUnavailable):
        nemotron.warm(_opts(str(missing)))


def test_warm_populates_the_model_cache(tmp_path, monkeypatch):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "nemotron-test.nemo").write_bytes(b"x")

    calls = []
    monkeypatch.setattr(nemotron, "_nemo_model", lambda checkpoint, opts: calls.append(checkpoint) or object())
    nemotron.warm(_opts(str(model_dir)))
    assert calls == [model_dir / "nemotron-test.nemo"]


def test_transcribe_with_fake_nemo_model(tmp_path, monkeypatch):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "nemotron-test.nemo").write_bytes(b"x")

    class FakeModel:
        def transcribe(self, audio, batch_size=1, return_hypotheses=False,
                       target_lang=None, att_context_size=None, strip_lang_tags=True):
            assert audio == ["clip.wav"]
            assert batch_size == 1
            assert target_lang == "en-US"
            return ["hello from nemotron <en-US>"]

    monkeypatch.setattr(nemotron, "_nemo_model", lambda checkpoint, opts: FakeModel())
    monkeypatch.setattr(nemotron, "_duration_s", lambda media: 2.25)

    segments, info = nemotron.transcribe("clip.wav", _opts(str(model_dir)))
    assert [s.text for s in segments] == ["hello from nemotron"]
    assert segments[0].start == 0.0
    assert segments[0].end == 2.25
    assert info.model_label.startswith("nemotron")
