"""Parity proof for the vtt-owned PyAV decoder (vtt/audio_decode.py).

The whole point of vtt.audio_decode is to be a drop-in replacement for the
upstream faster-whisper package's `decode_audio` (the decoder it was derived
from — see the MIT attribution in vtt/audio_decode.py) so the engines
(parakeet, nemotron, diarize) don't depend on that package. These tests decode
the SAME fixtures through both implementations and assert identical output —
shape, dtype and sample values. Fixtures are generated deterministically at
test time (no binary blobs in git): a 44.1 kHz stereo WAV (exercises mixdown +
resample) and a 48 kHz mono WebM/Opus (exercises the mic-upload container path).

The upstream reference decoder stopped being a project dependency when the
Whisper engine was removed (VTT-2, 2026-07-16), so the parity half of this
module now runs only where the reference package happens to be installed
(e.g. a dev box) and skips cleanly everywhere else.
"""
import wave
from pathlib import Path

import numpy as np
import pytest

av = pytest.importorskip("av", reason="PyAV required for decode tests")
# The upstream reference decoder is OPTIONAL since VTT-2 (no longer a project dep):
# only the parity_* tests need it; the decoder's own sanity tests always run.
try:
    import faster_whisper.audio as fw_audio
except ImportError:
    fw_audio = None

needs_reference = pytest.mark.skipif(
    fw_audio is None, reason="upstream reference decoder not installed (parity-only)"
)

from vtt.audio_decode import decode_audio


def _sine_pcm(sr: int, seconds: float, channels: int) -> np.ndarray:
    """Deterministic int16 PCM: a different sine per channel + a quiet sweep."""
    t = np.arange(int(sr * seconds), dtype=np.float64) / sr
    chans = []
    for c in range(channels):
        f = 220.0 * (c + 1)
        sig = 0.5 * np.sin(2 * np.pi * f * t) + 0.1 * np.sin(2 * np.pi * (f * 3.01) * t)
        chans.append(sig)
    pcm = np.stack(chans, axis=1)  # (n, channels)
    return (pcm * 32000.0).astype(np.int16)


def _write_wav(path: Path, pcm: np.ndarray, sr: int) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(pcm.shape[1])
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def _write_webm_opus(path: Path, pcm_mono: np.ndarray, sr: int) -> None:
    """Encode mono s16 PCM to a WebM/Opus file with PyAV (Opus wants 48 kHz)."""
    assert sr == 48000, "Opus fixtures must be 48 kHz"
    with av.open(str(path), mode="w") as container:
        stream = container.add_stream("libopus", rate=sr)
        frame = av.AudioFrame.from_ndarray(
            pcm_mono.reshape(1, -1), format="s16", layout="mono"
        )
        frame.sample_rate = sr
        for packet in stream.encode(frame):
            container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)


@pytest.fixture(scope="module")
def wav_fixture(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("audio") / "tone_stereo_44k.wav"
    _write_wav(path, _sine_pcm(44100, 1.5, channels=2), 44100)
    return path


@pytest.fixture(scope="module")
def webm_fixture(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("audio") / "tone_mono_48k.webm"
    _write_webm_opus(path, _sine_pcm(48000, 1.5, channels=1)[:, 0], 48000)
    return path


def _assert_parity(path: Path, sampling_rate: int) -> None:
    ours = decode_audio(str(path), sampling_rate=sampling_rate)
    ref = fw_audio.decode_audio(str(path), sampling_rate=sampling_rate)
    assert ours.dtype == np.float32 and ref.dtype == np.float32
    assert ours.shape == ref.shape
    np.testing.assert_allclose(ours, ref, rtol=0, atol=0)


@needs_reference
def test_wav_parity_16k(wav_fixture):
    """Stereo 44.1 kHz WAV → mono 16 kHz: mixdown + resample identical."""
    _assert_parity(wav_fixture, 16000)


@needs_reference
def test_wav_parity_native_rate(wav_fixture):
    """Same WAV at a second target rate (diarize can ask for sd.sample_rate)."""
    _assert_parity(wav_fixture, 8000)


@needs_reference
def test_webm_opus_parity_16k(webm_fixture):
    """Mono 48 kHz WebM/Opus (the mic-upload container) → 16 kHz identical."""
    _assert_parity(webm_fixture, 16000)


def test_wav_decode_sanity(wav_fixture):
    """Output is real audio, not silence: ~1.5 s at 16 kHz, non-trivial energy."""
    audio = decode_audio(str(wav_fixture), sampling_rate=16000)
    assert audio.ndim == 1
    assert abs(len(audio) - int(1.5 * 16000)) < 1600  # within 0.1 s
    assert float(np.abs(audio).max()) > 0.2


@needs_reference
def test_split_stereo_parity(wav_fixture):
    """split_stereo returns matching (left, right) pairs in both decoders."""
    ours_l, ours_r = decode_audio(str(wav_fixture), sampling_rate=16000, split_stereo=True)
    ref_l, ref_r = fw_audio.decode_audio(str(wav_fixture), sampling_rate=16000, split_stereo=True)
    for ours, ref in ((ours_l, ref_l), (ours_r, ref_r)):
        assert ours.dtype == ref.dtype == np.float32
        assert ours.shape == ref.shape
        np.testing.assert_allclose(ours, ref, rtol=0, atol=0)


@needs_reference
def test_file_like_input(wav_fixture):
    """The contract accepts a file-like object, same as the reference decoder."""
    with open(wav_fixture, "rb") as f:
        ours = decode_audio(f, sampling_rate=16000)
    with open(wav_fixture, "rb") as f:
        ref = fw_audio.decode_audio(f, sampling_rate=16000)
    np.testing.assert_allclose(ours, ref, rtol=0, atol=0)
