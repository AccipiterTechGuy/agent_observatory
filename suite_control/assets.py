"""Install-time model/voice ASSET provisioning — one category: the files the offline
runtime cannot fetch for itself.

Extracted verbatim from ``install.py`` (PLAN_ARCH_REFACTOR card B6). Three tiers own an
asset callback here — voice (kokoro-onnx), voice-in (Parakeet v3) and gpu-tts (Chatterbox
HF snapshots) — and each follows the same shape: pin the bytes, prove the artifact is the
KIND of thing we asked for, prove it LOADS on this machine, and only then record it.

Every callback takes the :class:`~suite_control.install.Installer` as its first argument
and reaches back through its journalled ``asset_reserve_*``/``asset_publish`` seam, so a
kill mid-fetch is undoable. :mod:`suite_control.install` re-exports every name here.
"""

from __future__ import annotations

import hashlib
import subprocess
import tarfile
from pathlib import Path
from typing import TYPE_CHECKING

from .download import DownloadError, OfflineError, download_file, sha256_file
from .txn import _rmtree

if TYPE_CHECKING:                                 # pragma: no cover - typing only
    from .install import Installer


# kokoro-onnx's two assets, pinned by sha256 (measured from the published release). They are plain
# files on a release page — no HF hub, no snapshot dir — which is what lets the runtime be
# network-free without any offline env flags. The voices file carries EVERY voice's style vector,
# so adding a voice is config, not another download. Filenames must match voice/tts_kokoro.py's
# _ASSETS layout exactly.
#
# PURE FP32 (kokoro-v1.0.onnx) — the ONLY kokoro model that ships. No quantized or mixed artifact.
# This is artifact IDENTITY, not a speed preference, and it is the whole reason _kokoro_identity_defect
# below exists:
#   * The release's "kokoro-v1.0.fp16.onnx" contains ZERO float16 tensors. Counted here, in this
#     tree, with _onnx_initializer_dtypes: {FLOAT: 709, UINT8: 128, INT8: 100, INT64: 41, INT32: 46}.
#     It is a MIXED uint8/int8 quantized graph wearing an fp16 name. An earlier pass of this card
#     benchmarked it as "fp16" and shipped it — it was comparing two quantized files and calling one
#     of them fp16.
#   * True fp16 is not the alternative either: a genuine fp16 graph produces all-NaN output on this
#     host (no AVX512-FP16 — f16c converts, it does not compute) at zero speedup.
#   * This file: {FLOAT: 507, INT64: 45, INT32: 2} — no FLOAT16, no UINT8, no INT8.
KOKORO_RELEASE = ("https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0")
KOKORO_MODEL_NAME = "kokoro-v1.0.onnx"
KOKORO_VOICES_NAME = "voices-v1.0.bin"
KOKORO_ASSET_SHA256 = {
    KOKORO_MODEL_NAME: "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5",
    KOKORO_VOICES_NAME: "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
}
# The dtypes an fp32 kokoro graph may contain. FLOAT16/UINT8/INT8 are the quantization tell.
KOKORO_FORBIDDEN_DTYPES = ("FLOAT16", "UINT8", "INT8")

_ONNX_DTYPE = {1: "FLOAT", 2: "UINT8", 3: "INT8", 4: "UINT16", 5: "INT16", 6: "INT32",
               7: "INT64", 8: "STRING", 9: "BOOL", 10: "FLOAT16", 11: "DOUBLE",
               12: "UINT32", 13: "UINT64", 14: "COMPLEX64", 15: "COMPLEX128", 16: "BFLOAT16"}


class ArtifactIdentityError(RuntimeError):
    """A downloaded asset is not the KIND of thing we asked for.

    Deliberately NOT a DownloadError: a fetch that failed or a cache that rotted is an accident a
    tier may be allowed to degrade on, but bytes that are the WRONG ARTIFACT mean the upstream label
    lied. That must stop the install loudly rather than quietly ship the wrong engine. (On the voice
    tier since TTS-2 both are fatal anyway — kokoro is the guaranteed voice, with nothing under it to
    fall back to — but the distinction still holds for the tiers that do degrade.)
    """


def _varint(buf, i: int) -> tuple[int, int]:
    shift = val = 0
    while True:
        byte = buf[i]; i += 1
        val |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return val, i
        shift += 7


def _pb_fields(buf, start: int, end: int):
    """Yield (field_no, wire_type, payload) over one protobuf message. Payload is (lo, hi) for
    length-delimited fields, the value for varints, None otherwise."""
    i = start
    while i < end:
        key, i = _varint(buf, i)
        fno, wt = key >> 3, key & 7
        if wt == 2:
            ln, i = _varint(buf, i)
            yield fno, wt, (i, i + ln)
            i += ln
        elif wt == 0:
            val, i = _varint(buf, i)
            yield fno, wt, val
        elif wt == 5:
            yield fno, wt, None; i += 4
        elif wt == 1:
            yield fno, wt, None; i += 8
        else:
            raise ValueError(f"unsupported protobuf wire type {wt}")


def _onnx_initializer_dtypes(path: Path) -> dict[str, int]:
    """Count the model's initializer (weight) DTYPES by name, stdlib only.

    Reads the ONNX protobuf directly rather than importing `onnx`: this runs inside the voice venv,
    whose whole purpose in this card is being small, and the walk needs exactly three field numbers
    from a stable spec — ModelProto.graph=7, GraphProto.initializer=5, TensorProto.data_type=2.
    """
    buf = memoryview(path.read_bytes())
    counts: dict[str, int] = {}
    for fno, wt, pay in _pb_fields(buf, 0, len(buf)):
        if fno != 7 or wt != 2:                       # ModelProto.graph
            continue
        g0, g1 = pay
        for gf, gwt, gpay in _pb_fields(buf, g0, g1):
            if gf != 5 or gwt != 2:                   # GraphProto.initializer (TensorProto)
                continue
            t0, t1 = gpay
            for tf, twt, tpay in _pb_fields(buf, t0, t1):
                if tf == 2 and twt == 0:              # TensorProto.data_type
                    name = _ONNX_DTYPE.get(tpay, str(tpay))
                    counts[name] = counts.get(name, 0) + 1
                    break
    return counts


def _kokoro_identity_defect(model: Path) -> str | None:
    """TIER-0: is this file actually the fp32 graph we asked for? None = yes.

    WHY A CHECKSUM IS NOT ENOUGH — the reason this function exists. KOKORO_ASSET_SHA256 pinned the
    previous artifact's exact bytes and the install passed, because a checksum proves WHICH BYTES
    you got, never WHAT THEY ARE. The pinned file was a mixed uint8/int8 quantized graph published
    under an "fp16" name; every integrity check we had agreed the bytes were the ones we asked for,
    and they were — we had asked for the wrong ones. Counting the initializer dtypes is the check
    that catches a mislabelled artifact, so it runs on EVERY install, before these bytes are ever
    recorded or served.
    """
    try:
        counts = _onnx_initializer_dtypes(model)
    except Exception as exc:                          # unparseable = not a model we should ship
        return f"could not read {model.name} as an ONNX graph ({exc})"
    if not counts:
        return f"{model.name} has no initializers — not a usable ONNX graph"
    bad = {d: n for d, n in counts.items() if d in KOKORO_FORBIDDEN_DTYPES}
    if bad:
        return (f"{model.name} is not the pure-fp32 graph this suite ships: it carries "
                + ", ".join(f"{n} {d}" for d, n in sorted(bad.items()))
                + f" initializer(s) (full census: {counts}). A quantized/mixed artifact — check the "
                f"upstream label, it has been wrong before.")
    return None


def _stderr_tail(text: str, limit: int = 600) -> str:
    """The END of a subprocess's stderr — where the real exception is.

    ML libraries print pages of deprecation/rate-limit warnings first, so truncating
    the HEAD reports a warning as if it were the failure (it hid a real G2P bug once).
    """
    stripped = (text or "").strip()
    return stripped[-limit:] if len(stripped) > limit else stripped


def _voice_assets(installer: "Installer", python: Path, env: dict[str, str], offline: bool) -> list[dict]:
    """Install-time voice-asset provisioning (moved out of run_sidecar.sh — ledger #12/#14).

    Provisions the voice set the product declares (PLAN_TTS_VOICE_SETTINGS.md: kokoro ships
    af_heart + am_michael, both carried by the one voices file) — REQUIRED, because the runtime is
    offline and cannot fetch a missing voice.

    THE GUARANTEED-VOICE ANCHOR (TTS-2, 2026-07-16). The design is unchanged — the voice tier still
    promises one voice that is always there — but the engine carrying it is now kokoro-onnx, not
    piper. That inverts the old arrangement: kokoro used to be allowed to DEGRADE because piper was
    the floor beneath it. With piper gone there is no floor, so a kokoro failure must FAIL the tier.
    Letting it degrade here would ship a voice tier that cannot speak — precisely the outcome the
    guaranteed-voice rule exists to prevent — and the runtime never downloads, so a missing asset
    can never repair itself later.
    """
    return _warm_kokoro(installer, python, env, offline)


def _warm_kokoro(installer: "Installer", python: Path, env: dict[str, str],
                 offline: bool) -> list[dict]:
    """Install-time Kokoro provisioning: the ONNX model AND the voices file.

    Required, not best-effort: the runtime never downloads (voice/tts_kokoro.py fails closed
    on a missing asset), so a file that is not on disk at install time can never appear later
    — a silent skip would ship a broken voice-out.

    Both assets are plain checksummed downloads (kokoro-onnx needs no HF hub), so unlike the
    old torch warm they CAN be staged: each lands in a transaction-owned staging path and is
    published only once complete, so a kill at any point leaves the operator's original or a
    recorded, undoable creation.
    """
    assets_dir = installer.config.kokoro_assets
    records = []
    fetched = []
    for name in (KOKORO_MODEL_NAME, KOKORO_VOICES_NAME):
        dest = assets_dir / name
        digest = KOKORO_ASSET_SHA256[name]
        # A cached file is trusted only if its bytes match the PIN — a mismatch (or absence)
        # means re-fetch. The pin makes this cheaper and stricter than the torch route's
        # load-probe-per-file: corruption is caught by arithmetic, not by a heuristic.
        if dest.is_file() and sha256_file(dest).lower() == digest:
            continue
        if dest.exists():
            if offline:
                raise OfflineError(
                    f"offline: cached kokoro-onnx asset {name} at {dest} does not match its "
                    f"pinned sha256 and cannot be re-fetched; re-run install with network access")
            installer.output(f"  cached kokoro-onnx {name} does not match its pinned sha256; "
                             f"setting it aside and re-fetching")
            installer.asset_reserve_replace(dest)       # journalled BEFORE the move
        elif offline:
            raise OfflineError(
                f"offline: kokoro-onnx asset {name} missing at {dest}; "
                f"re-run install --tier voice with network access")
        staged = installer.asset_reserve_create(dest)
        installer.output(f"  fetching kokoro-onnx {name} -> {assets_dir} "
                         f"(install-time, so the runtime stays network-free) ...")
        download_file(f"{KOKORO_RELEASE}/{name}", staged, sha256=digest,
                      offline=offline, timeout=120.0)
        installer.asset_publish(staged, dest)
        fetched.append(name)
    for name in (KOKORO_MODEL_NAME, KOKORO_VOICES_NAME):
        if not (assets_dir / name).is_file():
            raise DownloadError(f"kokoro-onnx asset missing after fetch: {assets_dir / name}")
    # TIER-0 ARTIFACT IDENTITY — runs on EVERY install, before the smoke and before anything is
    # recorded. A mislabelled artifact is the wrong engine about to be served, so it FAILS the
    # install loudly. Since TTS-2 every kokoro failure fails the voice tier (it is the guaranteed
    # voice), but this stays a distinct error type because it means the upstream label lied.
    defect = _kokoro_identity_defect(assets_dir / KOKORO_MODEL_NAME)
    if defect:
        raise ArtifactIdentityError(f"refusing to install kokoro: {defect}")
    # Bytes match the pins; still prove they LOAD — and that every voice the suite is
    # configured to speak actually synthesizes — before recording them. A pin proves the
    # file is the one we meant; only a real synth proves the engine (onnxruntime + the
    # bundled espeak-ng) works on THIS machine.
    wanted = [v for v in dict.fromkeys(
        [*installer.config.kokoro_voices, installer.config.kokoro_voice]) if v]
    defect = _kokoro_load_defect(python, wanted, env, assets_dir)
    if defect:
        raise DownloadError(f"Kokoro synth smoke failed for {wanted}: {defect}")
    for name in (KOKORO_MODEL_NAME, KOKORO_VOICES_NAME):
        path = assets_dir / name
        records.append({
            "name": f"kokoro-onnx:{name}", "path": str(path),
            "sha256": KOKORO_ASSET_SHA256[name], "bytes": path.stat().st_size,
            "version": name,
            "validated_by": ("pinned sha256 + synth smoke" if name in fetched
                             else "existing file: pinned sha256 + synth smoke"),
        })
    return records


def _kokoro_load_defect(python: Path, voices: list[str], env: dict[str, str],
                        assets_dir: Path) -> str | None:
    """Synthesize one line per voice through kokoro-onnx itself — the real runtime path.

    This is what the sidecar does on a /speak, so a clean return proves the whole chain:
    onnxruntime loads the quantized model, the voices file parses, the espeak-ng bundled in
    the espeakng-loader wheel phonemizes, each configured voice exists, and audio comes out
    non-empty. No network is involved at all, so there is nothing to force offline.

    The espeak path preflight is not paranoia: espeak-ng copies the data path into a fixed
    160-byte ``path_home`` buffer, so a venv nested deeper than that silently TRUNCATES it,
    finds no data, and falls back to the path compiled into the wheel on its CI builder —
    reporting `/home/runner/work/espeakng-loader/...` , which names neither the real cause nor
    this machine. Measured exactly: <=159 phonemizes, >=160 fails. The suite's own install
    stages at `<venv>.incoming`, which is 9 chars longer than the promoted path, so the
    staged smoke is the first place a deep checkout trips it. Diagnose it here rather than
    let that red herring reach the operator.
    """
    probe = (
        "import sys\n"
        "import espeakng_loader\n"
        "_data = espeakng_loader.get_data_path()\n"
        "if len(_data) >= 160:\n"
        "    raise SystemExit(\n"
        "        'espeak-ng data path is %d chars (%s); espeak-ng truncates it into a 160-byte '\n"
        "        'buffer, so it cannot find its data and falls back to the wheel build path. '\n"
        "        'Install the suite at a shorter path (<=159 chars to this dir).' % (len(_data), _data))\n"
        "from kokoro_onnx import Kokoro\n"
        "k = Kokoro(sys.argv[1], sys.argv[2])\n"
        "have = set(k.get_voices())\n"
        "for v in sys.argv[3:]:\n"
        "    if v not in have:\n"
        "        raise SystemExit('voice %r not in the voices file' % v)\n"
        "    audio, rate = k.create('Voice check.', voice=v, lang='en-us')\n"
        "    if audio is None or len(audio) == 0:\n"
        "        raise SystemExit('voice %r produced no audio' % v)\n"
    )
    try:
        result = subprocess.run(
            [str(python), "-c", probe, str(assets_dir / KOKORO_MODEL_NAME),
             str(assets_dir / KOKORO_VOICES_NAME), *voices],
            env=env, capture_output=True, text=True, check=False, timeout=1800,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not run the synth smoke ({exc})"
    if result.returncode == 0:
        return None
    return _stderr_tail(result.stderr or result.stdout, 250) or "synth failed"


# The chatterbox server's CAPABILITY set, with the HF repo each model pulls and the
# class that fetches it. This mirrors head_animator/tts/server.py:62
# ``MODELS = ("original", "turbo")`` — the models the server advertises and will load
# LAZILY on any request. CHATTERBOX_PRELOAD only decides which of them are loaded
# eagerly at boot, so it must NOT narrow what the installer provisions: with an
# offline runtime, a model the server accepts but the cache lacks is a request that
# fails in production.
CHATTERBOX_MODELS = {
    "original": ("ResembleAI/chatterbox",
                 "from chatterbox.tts import ChatterboxTTS as M"),
    "turbo": ("ResembleAI/chatterbox-turbo",
              "from chatterbox.tts_turbo import ChatterboxTurboTTS as M"),
}
_WEIGHT_SUFFIXES = {".safetensors", ".bin", ".pt", ".ckpt", ".onnx"}


def _hf_snapshot(cache: Path, repo: str) -> tuple[Path, Path | None]:
    """The repo's cache dir and its newest snapshot (exact repo — never a glob)."""
    repo_dir = cache / "hub" / ("models--" + repo.replace("/", "--"))
    snapshots = sorted(p for p in (repo_dir / "snapshots").glob("*")) \
        if (repo_dir / "snapshots").is_dir() else []
    return repo_dir, (snapshots[-1] if snapshots else None)


def _snapshot_defect(repo_dir: Path, snapshot: Path | None) -> str | None:
    """Completeness/integrity contract for an HF snapshot — None when sound.

    "The directory exists" is not a contract: an aborted fetch leaves ``.incomplete``
    blobs and dangling snapshot symlinks that only fail at load time, offline, in
    production. Check for those explicitly, and verify content against the
    authoritative hash HF itself recorded where one is available (the hub stores LFS
    blobs under their sha256 etag, so the blob's FILENAME is a published checksum).
    """
    if snapshot is None:
        return "no snapshot in cache"
    if any((repo_dir / "blobs").glob("*.incomplete")):
        return "interrupted download (.incomplete blobs present)"
    entries = [p for p in snapshot.rglob("*") if p.is_symlink() or p.is_file()]
    dangling = [p for p in entries if not p.exists()]
    if dangling:
        return f"{len(dangling)} dangling blob link(s), e.g. {dangling[0].name}"
    if not any(p.suffix in _WEIGHT_SUFFIXES for p in entries):
        return "no model weight file"
    for entry in entries:
        if not entry.is_symlink():
            continue
        blob = entry.resolve()
        if blob.parent.name != "blobs" or len(blob.name) != 64:
            continue                      # not an LFS blob: no published hash to check
        try:
            int(blob.name, 16)
        except ValueError:
            continue
        if sha256_file(blob).lower() != blob.name.lower():
            return f"blob {entry.name} does not match its published sha256"
    return None


def _model_load_defect(python: Path, import_line: str, env: dict[str, str]) -> str | None:
    """Load the model from the cache, offline — the independent validity check.

    A weight-shaped filename proves nothing about its contents, and fingerprinting the
    bytes we already have just makes corruption its own baseline. Loading is what the
    runtime does, and it is what fails on garbage.
    """
    try:
        probe = subprocess.run(
            [str(python), "-c", f"{import_line}; M.from_pretrained(device='cpu')"],
            env={**env, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"},
            capture_output=True, text=True, check=False, timeout=3600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not run the load smoke ({exc})"
    if probe.returncode == 0:
        return None
    return _stderr_tail(probe.stderr or probe.stdout, 250) or "load failed"


def _snapshot_fingerprint(snapshot: Path) -> str:
    """Cheap integrity fingerprint: every file's relative path + size.

    Hashing multi-GB weights on every verify would be unusable; a path+size manifest
    still catches a missing, truncated or swapped file, which is what a wiped or
    half-restored cache actually looks like.
    """
    entries = sorted((str(p.relative_to(snapshot)), p.stat().st_size)
                     for p in snapshot.rglob("*") if p.is_file())
    return hashlib.sha256(repr(entries).encode("utf-8")).hexdigest()


def _gpu_tts_assets(installer: "Installer", python: Path, env: dict[str, str], offline: bool) -> list[dict]:
    """Install-time Chatterbox weight prefetch — REQUIRED for the gpu-tts tier.

    The server advertises MODELS=(original, turbo) and loads EITHER lazily on request,
    calling ``from_pretrained`` — while the runtime is offline. So every capability is
    provisioned, independently of CHATTERBOX_PRELOAD: preload only chooses what loads
    eagerly at boot, and narrowing the install to it would ship a server that accepts
    a model whose weights are not on disk. A model that is missing or whose snapshot
    is incomplete fails the tier honestly — it never degrades into a multi-GB download
    at boot, and an original-only cache is never accepted as "the weights are
    installed".
    """
    cache = installer.config.hf_cache
    wanted = list(CHATTERBOX_MODELS)          # the capability set, NOT the preload subset
    # preload is an eager-load subset: it may not name a model the server cannot serve.
    preload = [m.strip() for m in installer.config.chatterbox_preload.split(",") if m.strip()]
    unknown = [m for m in preload if m not in CHATTERBOX_MODELS]
    if unknown:
        raise DownloadError(f"unknown chatterbox model(s) in chatterbox_preload: "
                            f"{', '.join(unknown)} (have: {', '.join(CHATTERBOX_MODELS)})")
    assets: list[dict] = []
    for model in wanted:
        repo, import_line = CHATTERBOX_MODELS[model]
        repo_dir, snapshot = _hf_snapshot(cache, repo)
        defect = _snapshot_defect(repo_dir, snapshot)
        if defect:
            if offline:
                raise OfflineError(
                    f"offline: Chatterbox '{model}' weights ({repo}) unusable — {defect}; "
                    f"re-run install --tier gpu-tts with network access"
                )
            installer.output(f"  warming Chatterbox '{model}' ({repo}) into {cache} "
                             f"(install-time, so runtime stays offline) ...")
            warm = subprocess.run(
                [str(python), "-c", f"{import_line}; M.from_pretrained(device='cpu')"],
                env=env, capture_output=True, text=True, check=False, timeout=3600,
            )
            if warm.returncode != 0:
                raise DownloadError(f"Chatterbox '{model}' prefetch failed: "
                                    f"{_stderr_tail(warm.stderr)}")
            repo_dir, snapshot = _hf_snapshot(cache, repo)
            defect = _snapshot_defect(repo_dir, snapshot)
            if defect:
                raise DownloadError(f"Chatterbox '{model}' still unusable after prefetch: {defect}")
        # Independent validity: LOAD the model from the cache, offline. Structural checks
        # cannot tell a real weight file from a same-shaped file full of garbage, and
        # fingerprinting first would enshrine that garbage as the baseline.
        load_defect = _model_load_defect(python, import_line, env)
        if load_defect:
            raise DownloadError(
                f"Chatterbox '{model}' ({repo}) does not load from {snapshot}: {load_defect}; "
                f"refusing to record an unusable asset as installed"
            )
        assets.append({"name": f"chatterbox:{model}", "path": str(snapshot), "version": repo,
                       "fingerprint": _snapshot_fingerprint(snapshot),
                       "validated_by": "offline from_pretrained load smoke",
                       "note": "HF snapshot: completeness-checked (no .incomplete blobs, no "
                               "dangling links, weights present, published blob sha256 verified) "
                               "+ offline load smoke + path/size fingerprint"})
    return assets


# --------------------------------------------------------------------------- #
# Parakeet v3 model (voice-in tier) — VTT-3                                    #
# --------------------------------------------------------------------------- #
# Pinned at BOTH levels because the k2-fsa `asr-models` release channel is
# ROLLING (assets can be replaced in place): the archive sha256 is the GitHub
# API digest, independently reproduced by download+hash on this host, and the
# four inner files are pinned individually so a tampered/torn archive that
# somehow passed the outer hash still cannot publish a wrong model.
# (VTT-3 research synthesis, 3 independent researchers, 2026-07-16.)
PARAKEET_V3_DIRNAME = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"
PARAKEET_V3_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/"
                   f"asr-models/{PARAKEET_V3_DIRNAME}.tar.bz2")
# Changed 2026-11-10: upstream release replaced 2026-11-07; digest verified
# against GitHub release metadata, inner files rehashed and real decode tested.
# Evidence: docs/macos-install/evidence/parakeet-upstream-review.json.
PARAKEET_V3_ARCHIVE_SHA256 = "1495e91b59d7fc53ddca91f3431758ec99f8fa253fdb0e1e851be0f72b14b0f9"
# name -> sha256 of every REQUIRED file inside the archive's top-level dir.
PARAKEET_V3_FILES = {
    "encoder.int8.onnx": "1afbe69c1ffdabee94755f42e4daf1d93549131a3da11356bda84fcef0f2c479",
    "decoder.int8.onnx": "0222a86147299d4dee90edf95b6d13827edb42ad8b7c9cf0b2582f030937c0b5",
    "joiner.int8.onnx": "cbd02f3696e9944970111fb439d9c3fd365a80374565f13f2b9c7007d253fc98",
    "tokens.txt": "d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d",
}

# Load smoke run inside the STAGED voice-in venv: build the real recognizer and
# decode the bundled English test wav — hashing proves the bytes, loading+decoding
# proves the model. stdlib-only besides sherpa_onnx (wave/array read the 16k mono
# PCM16 test wav), so the probe adds no dependency to the venv it validates.
_PARAKEET_V3_SMOKE = r"""
import array, sys, wave
import sherpa_onnx
d = sys.argv[1]
rec = sherpa_onnx.OfflineRecognizer.from_transducer(
    encoder=d + "/encoder.int8.onnx", decoder=d + "/decoder.int8.onnx",
    joiner=d + "/joiner.int8.onnx", tokens=d + "/tokens.txt",
    num_threads=2, sample_rate=16000, feature_dim=80,
    decoding_method="greedy_search", model_type="nemo_transducer")
with wave.open(d + "/test_wavs/en.wav") as w:
    assert w.getnchannels() == 1 and w.getsampwidth() == 2, "test wav not mono PCM16"
    rate = w.getframerate()
    pcm = array.array("h")
    pcm.frombytes(w.readframes(w.getnframes()))
stream = rec.create_stream()
stream.accept_waveform(rate, [x / 32768.0 for x in pcm])
rec.decode_stream(stream)
text = stream.result.text.strip()
assert text, "decoded EMPTY text from the bundled en.wav"
print(text)
"""


def _parakeet_v3_model_dir(root: Path) -> Path:
    return (root / "video_transformation_to_text" / "models" / "parakeet"
            / PARAKEET_V3_DIRNAME)


def _parakeet_v3_dir_defect(model_dir: Path) -> str | None:
    """Checksum contract for an already-on-disk v3 dir — None when every pinned
    file is present and matches its published sha256 (the smoke wav must exist
    too, since the load smoke decodes it)."""
    if not model_dir.is_dir():
        return "model dir missing"
    for name, digest in PARAKEET_V3_FILES.items():
        path = model_dir / name
        if not path.is_file():
            return f"missing {name}"
        if sha256_file(path).lower() != digest:
            return f"{name} does not match its pinned sha256"
    if not (model_dir / "test_wavs" / "en.wav").is_file():
        return "missing test_wavs/en.wav (bundled smoke material)"
    return None


def _parakeet_v3_load_defect(python: Path, model_dir: Path, env: dict[str, str]) -> str | None:
    """Load the model with the venv's own sherpa-onnx and decode the bundled
    en.wav — the independent, offline validity check. None when sound."""
    try:
        probe = subprocess.run(
            [str(python), "-c", _PARAKEET_V3_SMOKE, str(model_dir)],
            env=env, capture_output=True, text=True, check=False, timeout=900,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not run the load smoke ({exc})"
    if probe.returncode == 0:
        return None
    return _stderr_tail(probe.stderr or probe.stdout, 250) or "load failed"


def _safe_extract_tar(archive: Path, dest: Path) -> None:
    """Extract ``archive`` into ``dest``, refusing anything that could write
    outside it: absolute names, ``..`` traversal, and non-file/dir members
    (sym/hard links, devices, FIFOs). Validation happens over the WHOLE member
    list before a single byte is extracted, so a rejected archive leaves nothing
    behind."""
    dest = dest.resolve()
    with tarfile.open(archive, "r:bz2") as tar:
        members = tar.getmembers()
        for member in members:
            name = member.name
            parts = Path(name).parts
            if member.name.startswith(("/", "\\")) or (parts and parts[0].endswith(":")):
                raise DownloadError(f"unsafe absolute path in archive: {name!r}")
            if ".." in parts:
                raise DownloadError(f"unsafe path traversal in archive: {name!r}")
            if not (member.isfile() or member.isdir()):
                raise DownloadError(
                    f"unsafe member type in archive: {name!r} "
                    f"(links/devices/FIFOs are rejected)")
            resolved = (dest / name).resolve()
            if resolved != dest and dest not in resolved.parents:
                raise DownloadError(f"archive member escapes the extract dir: {name!r}")
        try:
            tar.extractall(dest, members=members, filter="data")
        except TypeError:                     # Python < 3.11.4: no filter= parameter
            tar.extractall(dest, members=members)


def _voice_in_assets(installer: "Installer", python: Path, env: dict[str, str],
                     offline: bool) -> list[dict]:
    """Install-time Parakeet v3 model provisioning (VTT-3) — REQUIRED for voice-in.

    The runtime NEVER downloads (parakeet.py's contract), so the model must be on
    disk when the tier commits. Flow: verify any existing dir against the pinned
    inner sha256s + a real load smoke (an unfetched cache is UNTRUSTED); otherwise
    download the pinned archive through the resilient downloader (checksum before
    extraction), safe-extract to a journalled staging path, verify the four inner
    sha256s, smoke-load + decode the bundled en.wav with the staged venv's own
    sherpa-onnx, and only then atomically publish the dir. The v2 dir is NEVER
    touched — it stays on disk as the instant rollback (VTT_PARAKEET_DIR).
    """
    model_dir = _parakeet_v3_model_dir(installer.config.root)
    dir_defect = _parakeet_v3_dir_defect(model_dir)
    if dir_defect is None:
        # Bytes match the pins; still prove they LOAD before recording them.
        load_defect = _parakeet_v3_load_defect(python, model_dir, env)
        if load_defect is None:
            return [_parakeet_v3_asset_record(model_dir, "existing dir: pinned sha256s + load smoke")]
        if offline:
            raise OfflineError(
                f"offline: cached Parakeet v3 model at {model_dir} is unusable "
                f"({load_defect}) and cannot be re-fetched; re-run install with network access")
        installer.output(f"  cached Parakeet v3 model is unusable ({load_defect}); "
                         f"setting it aside and re-fetching")
        installer.asset_reserve_replace(model_dir)     # journalled BEFORE the move
    elif model_dir.exists():
        if offline:
            raise OfflineError(
                f"offline: Parakeet v3 model at {model_dir} is incomplete ({dir_defect}) "
                f"and cannot be re-fetched; re-run install with network access")
        installer.output(f"  Parakeet v3 model dir is incomplete ({dir_defect}); "
                         f"setting it aside and re-fetching")
        installer.asset_reserve_replace(model_dir)     # journalled BEFORE the move
    elif offline:
        raise OfflineError(
            f"offline: Parakeet v3 model missing at {model_dir}; "
            f"re-run install --tier voice-in with network access")

    # -- fetch: archive and staging dir are BOTH journalled creations, so a kill
    # or a tier abort at any point rolls the shared models/ dir back exactly.
    staging_dir = installer.asset_reserve_create(model_dir)
    archive = installer.asset_reserve_create(model_dir.parent / f"{PARAKEET_V3_DIRNAME}.tar.bz2")
    try:
        installer.output(f"  fetching Parakeet v3 int8 ({PARAKEET_V3_URL}) ...")
        download_file(PARAKEET_V3_URL, archive, sha256=PARAKEET_V3_ARCHIVE_SHA256,
                      offline=offline, timeout=120.0)
        _rmtree(staging_dir)
        staging_dir.mkdir(parents=True, exist_ok=True)
        _safe_extract_tar(archive, staging_dir)
        inner = staging_dir / PARAKEET_V3_DIRNAME
        if not inner.is_dir():
            raise DownloadError(
                f"archive did not contain the expected top-level dir {PARAKEET_V3_DIRNAME!r}")
        for name, digest in PARAKEET_V3_FILES.items():
            path = inner / name
            if not path.is_file():
                raise DownloadError(f"extracted archive is missing {name}")
            actual = sha256_file(path)
            if actual.lower() != digest:
                raise DownloadError(
                    f"extracted {name} does not match its pinned sha256 "
                    f"(expected {digest}, got {actual})")
        load_defect = _parakeet_v3_load_defect(python, inner, env)
        if load_defect:
            raise DownloadError(
                f"freshly extracted Parakeet v3 model does not load ({load_defect}); "
                f"refusing to record an unusable asset as installed")
        installer.asset_publish(inner, model_dir)
    finally:
        # The archive and the (now-emptied) staging shell are transient either way:
        # on success the model was published; on failure the raised error aborts the
        # tier and the journal replay removes anything this left behind.
        archive.unlink(missing_ok=True)
        _rmtree(staging_dir)
    return [_parakeet_v3_asset_record(model_dir, "pinned archive+file sha256s + load smoke (decoded en.wav)")]


def _parakeet_v3_asset_record(model_dir: Path, validated_by: str) -> dict:
    files = {name: {"sha256": digest, "bytes": (model_dir / name).stat().st_size}
             for name, digest in PARAKEET_V3_FILES.items()}
    return {"name": "parakeet:tdt-0.6b-v3-int8", "path": str(model_dir),
            "version": PARAKEET_V3_DIRNAME,
            "fingerprint": _snapshot_fingerprint(model_dir),
            "files": files, "validated_by": validated_by,
            "note": "voice-in default ASR model (VTT-3); v2 dir is retained untouched "
                    "as the instant rollback (VTT_PARAKEET_DIR override)"}

