"""P2d — voice-OUT (TTS): the local Kokoro sidecar that reads the agent's replies aloud (Issue 2).

Scope: the SIDECAR ROUTE (stt_sidecar.py ``/speak`` + ``/tts_health``) and the FRONTEND contract
(voice.js: prefer the sidecar's neural voice, fall back to the browser). The route needs
python-multipart at import, so it is byte-compiled + static-contract-checked, like the STT wrapper.

TTS-2 (2026-07-16) removed piper, and with it this file's engine-wrapper unit tests — they drove
``voice/tts_piper.py``, which no longer exists. Nothing is left uncovered: the surviving engine's
wrapper has the SAME properties pinned against the real kokoro module in test_p2e_kokoro.py
(synthesis, zero-audio -> b"" -> 204, available() needing package AND assets, unknown voice
degrading to the default, missing assets raising at the installer). What lives HERE is the part
that was never piper-specific: the route + the browser contract, and the rule that voice assets are
INSTALLER-owned rather than fetched at runtime.
"""
from __future__ import annotations

import py_compile
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_VOICE = _ROOT / "voice"
if str(_VOICE) not in sys.path:
    sys.path.insert(0, str(_VOICE))


def test_voice_bootstrap_is_installer_owned_not_runtime():
    """P2 moved the voice deps + asset fetch out of runtime startup and into the transactional
    installer (ledger #12/#14): the sidecar wrapper still delegates to suitectl, the installer owns
    the engine install + asset download, and the services.py runtime NEVER pip-installs or
    downloads — it verifies and routes a missing env to `suitectl install`.

    TTS-2 re-pointed the engine at kokoro-onnx; the RULE is unchanged, only its subject."""
    suite_root = _ROOT.parent
    wrapper = (_VOICE / "run_sidecar.sh").read_text(encoding="utf-8")
    services = (suite_root / "suite_control" / "services.py").read_text(encoding="utf-8")
    # "the installer" is install.py + the asset module card B6 split out of it: the
    # ownership rule this test guards is about the installer, not about one file.
    installer = "".join((suite_root / "suite_control" / f"{name}.py").read_text(encoding="utf-8")
                        for name in ("install", "assets"))
    voice_reqs = (_VOICE / "requirements.txt").read_text(encoding="utf-8")
    lifecycle = (suite_root / "suite_control" / "manager.py").read_text(encoding="utf-8")
    # runtime launch still delegates to suitectl
    assert "suitectl.py" in wrapper and "start sidecar" in wrapper
    # the engine dependency + its asset fetch are INSTALLER-owned (install time)
    assert "kokoro-onnx" in voice_reqs
    assert "piper-tts" not in voice_reqs           # TTS-2: the engine is gone from the venv
    assert "KOKORO_ASSET_SHA256" in installer      # assets are checksum-pinned, not fetched blind
    assert "kokoro_voices" in installer
    # the runtime launch path must NOT install packages or download assets
    assert "pip install" not in services
    assert "download_voices" not in services
    # runtime instead verifies the env and points a missing one at the installer
    assert "install --tier" in services
    assert "VOICE_SIDECAR_SETUP_ONLY" in lifecycle


def test_sidecar_speak_route_contract():
    py_compile.compile(str(_VOICE / "stt_sidecar.py"), doraise=True)
    src = (_VOICE / "stt_sidecar.py").read_text(encoding="utf-8")
    assert "import tts_kokoro" in src
    assert "import tts_piper" not in src           # TTS-2: the engine is gone
    assert '@app.post("/speak")' in src and '@app.get("/tts_health")' in src
    assert "_tts_engine()" in src                                    # swappable engine dispatch
    assert "asyncio.to_thread(mod.synthesize_wav" in src             # synth off the event loop (active engine)
    assert 'media_type="audio/wav"' in src
    assert "503" in src                                              # unavailable -> the page falls back
    # GET must be allowed so the browser's cross-origin /tts_health probe passes CORS
    assert '"GET"' in src and "allow_origins=_ALLOWED_ORIGINS" in src
    assert 'allow_origins=["*"]' not in src                          # never a wildcard


# (The voice.js browser playback contract retired on 2026-10-30 with the browser HologramChat.)
