"""Offline licence / attribution record for the voice tiers (``voice``, ``gpu-tts``).

After a voice tier commits, the installer writes one JSON record per component to
``<root>/.suite_install_logs/licenses/<component>.json`` (gitignored runtime data, beside the
component's ``.lock`` and manifest). The record ties what was ACTUALLY installed — every
distribution in the tier's venv with its declared licence metadata and the licence files
the wheel itself shipped, plus every model asset with its sha256 / snapshot revision — to the
upstream licence texts committed under ``licenses/voice/`` (see ``licenses/voice/SOURCES.md``).

Nothing large is copied: wheel-shipped licence files are referenced by absolute path inside the
venv (they live and die with it), committed notices by repo-relative path plus sha256. The
Observatory's ``/credits/voice`` page reads this record; it never writes it.

Failure policy: a licence record is documentation, not part of the install contract. A failure
to write one never fails or rolls back an otherwise-good tier — it is reported on the
installer's output and stored as ``license_record: {ok: false, error}`` on the component's
manifest entry, and ``suitectl repair --tier <tier>`` writes it later for an install that has
none (no rebuild needed).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from .services import venv_python

SCHEMA = "suite-voice-licenses/v1"
VOICE_LICENSE_TIERS = ("voice", "voice-in", "gpu-tts")


def installer_notices(tiers) -> list[str]:
    """Explain third-party voice components before staging; never accept terms for users.

    Changed 2026-11-10: make provenance visible in the installer, including the
    separately provisioned Nemotron engine. This is shared, OS-independent data.
    """
    selected = set(tiers)
    if not selected.intersection({"voice", "voice-in", "gpu-tts"}):
        return []
    lines = [
        "Third-party voice components retain their upstream licenses.",
        "Read THIRD_PARTY_NOTICES.md and licenses/voice/SOURCES.md; preserve notices when redistributing.",
    ]
    if "voice" in selected:
        lines.append("TTS: Kokoro (hexgrad / upstream converters); Apache-2.0 model weights, "
                     "with voice-source attribution and separately licensed dependencies (including GPL espeak-ng).")
    if "voice-in" in selected:
        lines.append("ASR: NVIDIA Parakeet TDT v3 (CC-BY-4.0), via sherpa-onnx (Apache-2.0).")
        lines.append("Nemotron 3.5 ASR is a separate NVIDIA model (OpenMDW-1.1) using NeMo "
                     "(Apache-2.0). This installer does NOT install Nemotron/NeMo; the current "
                     "engine requires Linux + NVIDIA CUDA and is unavailable on macOS.")
        lines.append("Nemotron terms/model: https://huggingface.co/nvidia/nemotron-3.5-asr-streaming-0.6b")
    if "gpu-tts" in selected:
        lines.append("GPU TTS: Resemble AI Chatterbox (MIT), with separately licensed PyTorch/CUDA dependencies; "
                     "upstream watermarking is preserved.")
    return lines
COMMITTED_DIR = Path("licenses") / "voice"
RECORD_DIR = Path(".suite_install_logs") / "licenses"

# Run INSIDE the tier's venv (isolated: -I) — the venv's own importlib.metadata is the only
# authority on what is installed there. Emits one JSON document on stdout.
_PACKAGE_PROBE = r"""
import importlib.metadata as md, json, re, sys
NOTICE = re.compile(r"(^|/)(LICEN[CS]E|COPYING|NOTICE|AUTHORS|ThirdPartyNotices)[^/]*$", re.I)
NATIVE = re.compile(r"\.(so(\.[0-9.]+)?|dylib|dll|pyd)$")
out = []
for d in md.distributions():
    m = d.metadata
    files = list(d.files or [])
    notices, native = [], []
    for f in files:
        s = str(f)
        if NOTICE.search(s):
            notices.append(str(d.locate_file(f)))
        elif NATIVE.search(s):
            native.append(s)
    lic = (m.get("License") or "").strip()
    out.append({
        "name": m.get("Name") or "", "version": m.get("Version") or "",
        "license_expression": (m.get("License-Expression") or "").strip(),
        "license": lic.splitlines()[0][:200] if lic else "",
        "classifiers": [c.split("::", 1)[1].strip() for c in (m.get_all("Classifier") or [])
                        if c.startswith("License ::")],
        "license_files": sorted(notices),
        "native_libraries": sorted(native)[:40],
        "home_page": m.get("Home-page") or "",
    })
out.sort(key=lambda p: p["name"].lower())
json.dump(out, sys.stdout)
"""

# Bundled native code whose licence the wheel metadata does NOT state (or states only for the
# Python wrapper). Keyed by distribution name (PEP 503 normalised). See THIRD_PARTY_NOTICES.md.
NATIVE_NOTES: dict[str, dict[str, Any]] = {
    "espeakng-loader": {
        "bundles": "libespeak-ng.so 1.52.0 + espeak-ng-data (built from espeak-ng tag 1.52.0)",
        "license": "GPL-3.0-or-later (espeak-ng); wrapper MIT",
        "notices": ["espeak-ng.COPYING", "espeak-ng.COPYING.APACHE", "espeak-ng.COPYING.BSD2",
                    "espeak-ng.COPYING.UCD", "espeakng-loader.LICENSE"],
        "note": "the 0.2.4 wheel ships NO licence file and no licence metadata; the committed "
                "copies are the only local notice",
    },
    "phonemizer-fork": {
        "bundles": "pure Python", "license": "GPL-3.0-or-later",
        "notices": ["phonemizer-fork.LICENSE"],
    },
    "soundfile": {
        "bundles": "libsndfile 1.2.2 (_soundfile_data/libsndfile_*.so)",
        "license": "LGPL-2.1-or-later (libsndfile); wrapper BSD-3-Clause",
        "notices": ["libsndfile.COPYING", "LGPL-2.1.txt", "python-soundfile.LICENSE"],
    },
    "soxr": {
        "bundles": "libsoxr (statically linked into soxr_ext) + PFFFT",
        "license": "LGPL-2.1-or-later (libsoxr); wrapper LGPL-2.1-or-later; PFFFT BSD-like",
        "notices": ["libsoxr.LICENSE", "python-soxr.LICENSE", "pffft.LICENSE", "LGPL-2.1.txt"],
    },
    "pykakasi": {
        "bundles": "pure Python + dictionaries", "license": "GPL-3.0-or-later",
        "notices": ["pykakasi.COPYING"],
    },
    "resemble-perth": {
        "bundles": "PerTh watermark network weights (perth_net_250000.pth.tar)",
        "license": "MIT", "notices": ["resemble-perth.LICENSE"],
    },
    "chatterbox-tts": {"bundles": "pure Python", "license": "MIT",
                       "notices": ["chatterbox.LICENSE"]},
    "kokoro-onnx": {"bundles": "pure Python", "license": "MIT",
                    "notices": ["kokoro-onnx.LICENSE"]},
}
_NVIDIA_NOTE = {
    "bundles": "NVIDIA CUDA runtime libraries", "license": "NVIDIA proprietary (EULA)",
    "notices": [],
    "note": "fetched by pip from PyPI under NVIDIA's own terms; not redistributable in a bundle "
            "without checking NVIDIA's EULA redistribution clauses",
}

# Model assets (manifest asset name -> provenance + the committed notices that cover it).
MODEL_NOTES: dict[str, dict[str, Any]] = {
    "parakeet:tdt-0.6b-v3-int8": {
        "owner": "NVIDIA (Parakeet TDT 0.6b v3), ONNX conversion distributed by k2-fsa/sherpa-onnx",
        "license": "CC-BY-4.0 — NVIDIA Parakeet TDT 0.6b v3; int8 ONNX conversion",
        "upstream": "https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3",
        "notices": ["NVIDIA-Parakeet-v3.MODEL_CARD.md", "CC-BY-4.0.legalcode.txt"],
    },
    "kokoro-onnx:kokoro-v1.0.onnx": {
        "owner": "hexgrad (Kokoro-82M weights); ONNX conversion by taylorchu; released by "
                 "thewh1teagle/kokoro-onnx model-files-v1.0",
        "license": "Apache-2.0 (weights, per the Kokoro-82M model card); MIT (taylorchu "
                   "conversion tooling)",
        "upstream": "https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.0",
        "notices": ["hexgrad-Kokoro-82M.MODEL_CARD.md", "Apache-2.0.txt",
                    "taylorchu-kokoro-onnx.LICENSE"],
    },
    "kokoro-onnx:voices-v1.0.bin": {
        "owner": "hexgrad (Kokoro-82M voice style vectors), repackaged by thewh1teagle",
        "license": "Apache-2.0 per the Kokoro-82M model card; jf_gongitsune, jf_nezumi, "
                   "jf_tebukuro, jm_kumo derive from CC BY 3.0 koniwa/tnc audio and ff_siwis "
                   "from CC BY 4.0 SIWIS audio — attribution carried here",
        "upstream": "https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.0",
        "notices": ["hexgrad-Kokoro-82M.MODEL_CARD.md", "hexgrad-Kokoro-82M.VOICES.md",
                    "Apache-2.0.txt", "koniwa.LICENSE_EXCERPT.md", "CC-BY-3.0.legalcode.txt",
                    "SIWIS.ATTRIBUTION.md", "CC-BY-4.0.legalcode.txt"],
    },
    "chatterbox:original": {
        "owner": "Resemble AI", "license": "MIT (Hugging Face model card metadata)",
        "upstream": "https://huggingface.co/ResembleAI/chatterbox",
        "notices": ["ResembleAI-chatterbox.MODEL_CARD.md", "chatterbox.LICENSE"],
    },
    "chatterbox:turbo": {
        "owner": "Resemble AI", "license": "MIT (Hugging Face model card metadata)",
        "upstream": "https://huggingface.co/ResembleAI/chatterbox-turbo",
        "notices": ["ResembleAI-chatterbox-turbo.MODEL_CARD.md", "chatterbox.LICENSE"],
    },
}


def _norm(name: str) -> str:
    return name.lower().replace("_", "-").replace(".", "-")


def record_path(root: Path, component: str) -> Path:
    return Path(root) / RECORD_DIR / f"{component}.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def committed_notices(root: Path) -> list[dict[str, str]]:
    """Every committed notice file with its sha256 (SOURCES.md included)."""
    base = Path(root) / COMMITTED_DIR
    if not base.is_dir():
        return []
    return [{"file": str(COMMITTED_DIR / p.name), "sha256": _sha256(p)}
            for p in sorted(base.iterdir()) if p.is_file()]


def collect_packages(python: Path, *, timeout: float = 120.0) -> list[dict[str, Any]]:
    """The venv's installed distributions with licence metadata (raises on failure)."""
    proc = subprocess.run([str(python), "-I", "-c", _PACKAGE_PROBE], capture_output=True,
                          text=True, check=False, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"package probe failed: {(proc.stderr or proc.stdout).strip()[-300:]}")
    packages = json.loads(proc.stdout)
    for pkg in packages:
        key = _norm(pkg.get("name", ""))
        note = NATIVE_NOTES.get(key) or (_NVIDIA_NOTE if key.startswith("nvidia-") else None)
        if note:
            pkg["review"] = {**note, "notices": [str(COMMITTED_DIR / n) for n in note["notices"]]}
    return packages


def model_records(assets: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """One record per installed model asset: identity (sha256 / revision) + its notices."""
    out = []
    for name in sorted(assets):
        asset = assets[name] or {}
        path = str(asset.get("path") or "")
        rec: dict[str, Any] = {"name": name, "path": path,
                               "sha256": asset.get("sha256") or "",
                               "fingerprint": asset.get("fingerprint") or "",
                               "bytes": asset.get("bytes"),
                               "validated_by": asset.get("validated_by") or ""}
        if asset.get("files"):
            rec["files"] = asset["files"]  # keep the installer's per-file model hashes
        if name.startswith("chatterbox:") and path:
            # HF cache layout: .../models--<org>--<repo>/snapshots/<commit-sha>
            rec["revision"] = Path(path).name
            rec["repo"] = asset.get("version") or ""
        note = MODEL_NOTES.get(name)
        if note:
            rec.update({k: v for k, v in note.items() if k != "notices"})
            rec["notices"] = [str(COMMITTED_DIR / n) for n in note["notices"]]
        else:
            rec["notices"] = []
            rec["license"] = "not reviewed by this record — see THIRD_PARTY_NOTICES.md"
        out.append(rec)
    return out


def build_record(root: Path, component: str, entry: dict[str, Any],
                 assets: dict[str, dict[str, Any]], packages: list[dict[str, Any]],
                 *, now: str) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "component": component,
        "tier": entry.get("tier") or component,
        "recorded_at": now,
        "venv": entry.get("venv_path") or "",
        "python_version": entry.get("python_version") or "",
        "lock_path": entry.get("lock_path") or "",
        "packages_fingerprint": entry.get("packages_fingerprint") or "",
        "requirements_path": entry.get("requirements_path") or "",
        "packages": packages,
        "models": model_records(assets),
        "committed_notices": committed_notices(root),
        "review": "THIRD_PARTY_NOTICES.md",
        "disclaimer": "An inventory of declared licences and shipped notice files, not a legal "
                      "opinion. What each licence asks of you is in THIRD_PARTY_NOTICES.md.",
    }


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def write_voice_license_record(root: Path, component: str, entry: dict[str, Any],
                               assets: dict[str, dict[str, Any]], *, now: str) -> Path:
    """Write the record for one installed component (raises on failure — callers decide)."""
    venv = Path(entry.get("venv_path") or "")
    packages = collect_packages(venv_python(venv))
    record = build_record(root, component, entry, assets, packages, now=now)
    path = record_path(root, component)
    _atomic_write_json(path, record)
    return path


def _component_assets(manifest_assets: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    names = entry.get("assets") or []
    return {n: manifest_assets[n] for n in names if isinstance(manifest_assets.get(n), dict)}


def ensure_record(installer: Any, key: str, *, now: str, force: bool = False) -> dict[str, Any]:
    """Write (or with ``force`` rewrite) one component's record; NEVER raises.

    Returns the status now stored on the manifest component entry as ``license_record``,
    or ``{}`` when there was nothing to do (not a voice tier, or already recorded) — the
    caller saves the manifest only on a non-empty result.
    """
    manifest = installer.manifest
    entry = manifest.component(key)
    if not entry or entry.get("tier") not in VOICE_LICENSE_TIERS:
        return {}
    root = Path(installer.config.root)
    if not force and record_path(root, key).is_file() and (entry.get("license_record") or {}).get("ok"):
        return {}                          # already recorded: nothing to do
    try:
        path = write_voice_license_record(
            root, key, entry, _component_assets(manifest.data.get("assets") or {}, entry), now=now)
        status = {"ok": True, "path": str(path), "at": now}
    except Exception as exc:  # noqa: BLE001 — documentation must never fail an install
        status = {"ok": False, "error": str(exc)[:300], "at": now}
        installer.output(f"  WARNING: {key}: licence record not written ({status['error']}); "
                         f"the install itself is unaffected — re-run "
                         f"`suitectl repair --tier {entry.get('tier')}` to retry")
    manifest.record_component(key, {**entry, "license_record": status})
    return status


def record_tier_licenses(installer: Any, entries: dict[str, Any], *, now: str) -> None:
    """Post-commit hook: record every just-committed voice component. Never raises."""
    wrote = False
    for key in entries:
        if ensure_record(installer, key, now=now, force=True):
            wrote = True
    if wrote:
        try:
            installer.manifest.save(now=now)
        except OSError as exc:
            installer.output(f"  WARNING: manifest not updated with the licence record ({exc})")


def read_voice_license_record(root: Path, component: str) -> dict[str, Any] | None:
    """The stored record, or None when absent/unreadable (never raises)."""
    try:
        data = json.loads(record_path(root, component).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == SCHEMA else None
