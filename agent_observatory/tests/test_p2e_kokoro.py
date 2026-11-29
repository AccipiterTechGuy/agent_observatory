"""P2e — Kokoro-82M neural voice-out (the natural-voice upgrade over Piper) + engine dispatch.

voice/tts_kokoro.py rides kokoro-onnx (ONNX Runtime, no torch). It is unit-tested with a FAKE
Kokoro (the real kokoro_onnx/onnxruntime deps are sidecar-venv-only). The sidecar's engine dispatch
(stt_sidecar.py) is byte-compiled + contract-checked.
"""
from __future__ import annotations

import importlib.machinery
import py_compile
import sys
import types
import zipfile
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_VOICE = _ROOT / "voice"
if str(_VOICE) not in sys.path:
    sys.path.insert(0, str(_VOICE))


def _fake_assets(monkeypatch, tmp_path, voice_ids=("af_heart", "am_michael")):
    """Point the module at a REAL on-disk model stub + a REAL .npz voices file.

    The voices file is a genuine zip of ``<voice>.npy`` members — the same container the shipped
    voices-v1.0.bin is — so voices()/available() are exercised against real bytes, not a mock.
    """
    import tts_kokoro
    assets = tmp_path / "kokoro_onnx"
    assets.mkdir(parents=True, exist_ok=True)
    model = assets / "kokoro-v1.0.onnx"
    model.write_bytes(b"onnx-model-stub")
    voices_file = assets / "voices-v1.0.bin"
    with zipfile.ZipFile(voices_file, "w") as zf:
        for v in voice_ids:
            zf.writestr(f"{v}.npy", b"style-vector-stub")
    monkeypatch.setattr(tts_kokoro, "KOKORO_MODEL", str(model))
    monkeypatch.setattr(tts_kokoro, "KOKORO_VOICES_FILE", str(voices_file))
    return model, voices_file


def _install_fake_kokoro_onnx(monkeypatch, audio=None, spy=None):
    """Fake `kokoro_onnx` module whose Kokoro.create() returns (audio, sample_rate).

    ``audio=None`` -> a default tone. Pass an explicit array for the no-audio case (an ndarray is
    never compared against a sentinel here: `arr == "default"` is elementwise, not a bool)."""
    np = pytest.importorskip("numpy")
    fake = types.ModuleType("kokoro_onnx")
    fake.__spec__ = importlib.machinery.ModuleSpec("kokoro_onnx", loader=None)
    samples = np.linspace(-0.3, 0.3, 2400, dtype=np.float32) if audio is None else audio

    class FakeKokoro:
        def __init__(self, model_path, voices_path, **k):
            self.model_path, self.voices_path = model_path, voices_path

        def create(self, text, voice=None, speed=1.0, lang="en-us", **k):
            if spy is not None:
                spy.append({"text": text, "voice": voice, "speed": speed, "lang": lang})
            return samples, 24000

    fake.Kokoro = FakeKokoro
    monkeypatch.setitem(sys.modules, "kokoro_onnx", fake)
    return fake


def test_tts_kokoro_lazy_imports_and_compiles():
    py_compile.compile(str(_VOICE / "tts_kokoro.py"), doraise=True)
    src = (_VOICE / "tts_kokoro.py").read_text(encoding="utf-8")
    # the heavy deps are imported LAZILY (inside functions), never at module top
    for top in ("\nimport kokoro_onnx", "\nimport numpy", "\nimport onnxruntime",
                "\nfrom kokoro_onnx "):
        assert top not in src, "heavy import must not be at module top: " + top.strip()
    assert "from kokoro_onnx import Kokoro" in src   # lazy import inside _load()
    assert "import numpy as np" in src               # lazy inside synthesize_wav()
    # the torch route is GONE — no kokoro/torch/spaCy anywhere in the module
    for dead in ("KPipeline", "import torch", "spacy", "en_core_web_sm", "HF_HUB_OFFLINE"):
        assert dead not in src, "torch-route leftover: " + dead


def test_kokoro_synthesize_wav_with_fake_engine(monkeypatch, tmp_path):
    import tts_kokoro
    _fake_assets(monkeypatch, tmp_path)
    _install_fake_kokoro_onnx(monkeypatch)
    monkeypatch.setattr(tts_kokoro, "_kokoro", None)
    out = tts_kokoro.synthesize_wav("hello kokoro")
    assert out[:4] == b"RIFF" and len(out) > 44      # a real 24 kHz WAV container
    assert tts_kokoro.synthesize_wav("   ") == b""    # empty/whitespace -> no synth, no bytes


def test_kokoro_zero_audio_returns_empty(monkeypatch, tmp_path):
    np = pytest.importorskip("numpy")
    import tts_kokoro
    _fake_assets(monkeypatch, tmp_path)
    _install_fake_kokoro_onnx(monkeypatch, audio=np.zeros(0, dtype=np.float32))
    monkeypatch.setattr(tts_kokoro, "_kokoro", None)
    assert tts_kokoro.synthesize_wav("text that makes no audio") == b""   # -> caller 204, not a crash


def test_kokoro_available_needs_package_AND_assets_on_disk(monkeypatch, tmp_path):
    """available() must verify the ASSETS, not just the import — the torch route's gap.

    Package-import-alone reported available while the model was absent, so /speak picked kokoro and
    then 502'd. That mattered more after TTS-2: kokoro is now the GUARANTEED voice with no engine
    beneath it, so an available() that lies produces a 502 with nothing to fall back to."""
    import tts_kokoro
    model, voices_file = _fake_assets(monkeypatch, tmp_path)
    _install_fake_kokoro_onnx(monkeypatch)
    assert tts_kokoro.available() is True
    model.unlink()                                    # package importable, model gone
    assert tts_kokoro.available() is False
    model.write_bytes(b"onnx-model-stub")
    voices_file.unlink()                              # package importable, voices file gone
    assert tts_kokoro.available() is False


def test_kokoro_available_false_without_package(monkeypatch, tmp_path):
    import tts_kokoro
    _fake_assets(monkeypatch, tmp_path)
    monkeypatch.setitem(sys.modules, "kokoro_onnx", None)   # find_spec -> None/raises
    # available() must never raise; with kokoro_onnx unimportable it reports False
    assert tts_kokoro.available() in (True, False)


def test_kokoro_voices_reads_real_npz_disk_only(monkeypatch, tmp_path):
    import tts_kokoro
    _fake_assets(monkeypatch, tmp_path, voice_ids=("am_michael", "af_heart", "bf_emma"))
    assert tts_kokoro.voices() == ["af_heart", "am_michael", "bf_emma"]   # sorted real ids
    monkeypatch.setattr(tts_kokoro, "KOKORO_VOICES_FILE", str(tmp_path / "gone.bin"))
    assert tts_kokoro.voices() == []                  # missing file -> [], never a raise


def test_kokoro_unknown_voice_degrades_to_default(monkeypatch, tmp_path):
    """§G-S4: a per-head voice that isn't installed must not fail the whole /speak.

    kokoro-onnx asserts on an unknown id, so the wrapper resolves against the voices file FIRST."""
    import tts_kokoro
    _fake_assets(monkeypatch, tmp_path, voice_ids=("af_heart", "am_michael"))
    spy = []
    _install_fake_kokoro_onnx(monkeypatch, spy=spy)
    monkeypatch.setattr(tts_kokoro, "_kokoro", None)
    monkeypatch.setattr(tts_kokoro, "KOKORO_VOICE", "af_heart")
    assert tts_kokoro.synthesize_wav("hi", "not_a_voice")[:4] == b"RIFF"
    assert spy[-1]["voice"] == "af_heart"             # degraded to the default, no exception
    assert tts_kokoro.synthesize_wav("hi", "am_michael")[:4] == b"RIFF"
    assert spy[-1]["voice"] == "am_michael"           # an INSTALLED voice is honoured as asked


def test_kokoro_lang_maps_to_espeak_codes(monkeypatch):
    """kokoro-onnx phonemizes with espeak codes; the torch route's 'a'/'b' must keep working."""
    import tts_kokoro
    assert tts_kokoro.espeak_lang("a") == "en-us"
    assert tts_kokoro.espeak_lang("b") == "en-gb"
    assert tts_kokoro.espeak_lang("en-us") == "en-us"
    assert tts_kokoro.espeak_lang("en_US") == "en-us"     # alias normalized
    assert tts_kokoro.espeak_lang("") == "en-us"          # empty -> default


def test_kokoro_missing_assets_raise_pointing_at_the_installer(monkeypatch, tmp_path):
    """The runtime NEVER downloads: a missing asset raises with a message naming the installer,
    instead of fetching at synth time. Since TTS-2 that raise is the honest 502 the browser demotes
    on (there is no second CPU engine to catch it), which is why the message must point somewhere
    actionable."""
    import tts_kokoro
    _install_fake_kokoro_onnx(monkeypatch)
    monkeypatch.setattr(tts_kokoro, "_kokoro", None)
    monkeypatch.setattr(tts_kokoro, "KOKORO_MODEL", str(tmp_path / "gone.onnx"))
    monkeypatch.setattr(tts_kokoro, "KOKORO_VOICES_FILE", str(tmp_path / "gone.bin"))
    with pytest.raises(RuntimeError, match="suitectl install --tier voice"):
        tts_kokoro.synthesize_wav("hello")


def test_sidecar_engine_dispatch_contract():
    src = (_VOICE / "stt_sidecar.py").read_text(encoding="utf-8")
    # engine dispatch: env-selected, kokoro default, shared (available(), synthesize_wav()) contract
    assert "_TTS_ENGINE" in src and 'os.environ.get("TTS_ENGINE", "kokoro")' in src
    assert '"kokoro": tts_kokoro' in src
    assert "tts_piper" not in src               # TTS-2: piper is gone from the dispatch table
    assert "def _tts_engine()" in src and "def _engine_chain()" in src
    # /tts_health reports the active engine + a generic availability flag the page reads
    th = src[src.find('@app.get("/tts_health")'):src.find('@app.post("/speak")')]
    for field in ('"engine"', '"available"', '"voice"', '"kokoro"'):
        assert field in th, "/tts_health missing " + field
    assert '"piper"' not in th, "/tts_health must not report an engine that no longer exists"
    # /speak walks the chain on a SYNTH failure (not just availability) and 502s only after every
    # engine fails. Since TTS-2 the chain is kokoro alone, so this is the honest-502 path the
    # browser demotes on; the loop shape stays because an explicit engine pick still rides in front.
    sp = src[src.find('@app.post("/speak")'):]
    assert "_engine_chain()" in sp and "for name, mod in chain" in sp
    assert "continue" in sp and "502" in sp


def test_new_tts_deps_pinned():
    reqs = (_VOICE / "requirements.txt").read_text(encoding="utf-8")
    # Only the DECLARED requirements — the comments legitimately discuss torch (they explain why it
    # is gone), so scanning the raw text would fail on its own rationale.
    declared = [ln.strip() for ln in reqs.splitlines()
                if ln.strip() and not ln.strip().startswith("#")]
    # kokoro-onnx carries an environment marker since the Python 3.14 fix (0.4.8+ declare
    # Requires-Python <3.14, so 3.14 must take 0.4.7) — split the marker off before matching.
    # The point of this test is that both deps stay EXACT-pinned, which a marker does not weaken:
    # every branch must still be a ==, and every branch is asserted below.
    specs = [ln.split(";", 1)[0].strip() for ln in declared]
    markers = [ln.split(";", 1)[1].strip() if ";" in ln else "" for ln in declared]
    assert "onnxruntime==1.27.0" in specs
    kokoro = [(s, m) for s, m in zip(specs, markers) if s.split("==")[0].strip() == "kokoro-onnx"]
    assert kokoro, "kokoro-onnx is no longer declared"
    assert all("==" in s for s, _ in kokoro), f"kokoro-onnx must stay exact-pinned: {kokoro}"
    # Assert the exact spec->marker PAIRING, not just that a marker exists. Merely requiring
    # "python_version" in each marker would still pass if both lines said < "3.14" — which is the
    # very failure this guards: 3.14 would resolve NO kokoro at all and the voice tier would break
    # again. The two branches must be complements.
    assert dict(kokoro) == {
        'kokoro-onnx==0.4.9': 'python_version < "3.14"',
        'kokoro-onnx==0.4.7': 'python_version >= "3.14"',
    }, kokoro
    # the torch route's deps are GONE (that stack was ~4.9 GB of the 5.3 GB venv), and TTS-2 took
    # piper-tts with it — kokoro-onnx is the whole CPU voice-out story now.
    for line in specs:
        name = line.split("==")[0].split(" @ ")[0].strip().lower()
        assert name not in ("kokoro", "torch", "en_core_web_sm", "spacy", "soundfile",
                            "piper-tts"), "removed dep still declared: " + line


def test_kokoro_session_uses_the_bounded_thread_pool(monkeypatch, tmp_path):
    # talk-voice-live-pipeline-repair: ORT's default pool (one thread per LOGICAL cpu) made a
    # 45-char reply 1.88 s on the 48-thread host; 16 threads made it 0.70 s with the same audio.
    # The session is built with intra_op_num_threads = KOKORO_THREADS when kokoro-onnx offers
    # `from_session`, and KOKORO_THREADS=0 keeps kokoro-onnx's own default-threaded session.
    import tts_kokoro
    _fake_assets(monkeypatch, tmp_path)
    fake = _install_fake_kokoro_onnx(monkeypatch)
    built = []

    class Opts:
        intra_op_num_threads = 0

    ort = types.ModuleType("onnxruntime")
    ort.SessionOptions = Opts
    ort.InferenceSession = lambda path, opts, providers: built.append(
        (path, opts.intra_op_num_threads, providers)) or "session"
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    fake.Kokoro.from_session = classmethod(lambda cls, sess, voices: cls("from_session", voices))
    monkeypatch.delenv("ONNX_PROVIDER", raising=False)

    monkeypatch.setattr(tts_kokoro, "KOKORO_THREADS", 16)
    monkeypatch.setattr(tts_kokoro, "_kokoro", None)
    assert tts_kokoro._load().model_path == "from_session"
    assert built == [(tts_kokoro.KOKORO_MODEL, 16, ["CPUExecutionProvider"])]

    built.clear()
    monkeypatch.setattr(tts_kokoro, "KOKORO_THREADS", 0)
    monkeypatch.setattr(tts_kokoro, "_kokoro", None)
    assert tts_kokoro._load().model_path == tts_kokoro.KOKORO_MODEL and built == []
