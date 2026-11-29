"""Offline licence record for the voice tiers (suite_control/licenses.py) + its installer hooks.

The record is documentation tied to what is ACTUALLY installed: every distribution in the
tier's venv with its declared licence and the licence files its wheel shipped, plus every model
asset's sha256/revision, cross-referenced to the committed upstream texts in licenses/voice/.
It must never fail an install, and repair must fill it in for an install that predates it.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from suite_control import licenses
from suite_control.config import load_config
from suite_control.install import Component, Installer
from suite_control.services import venv_python

NOW = "2026-10-30T00:00:00+0000"
REPO = Path(__file__).resolve().parents[1]


def test_installer_notices_distinguish_installed_voice_from_external_nemotron():
    assert licenses.installer_notices(["core", "lab"]) == []
    text = "\n".join(licenses.installer_notices(["core", "voice", "voice-in"]))
    assert "Kokoro" in text and "CC-BY-4.0" in text
    assert "OpenMDW-1.1" in text and "does NOT install Nemotron/NeMo" in text
    assert "unavailable on macOS" in text and "THIRD_PARTY_NOTICES.md" in text
    assert "Resemble AI" not in text


def _installer(root: Path, lines: list | None = None) -> Installer:
    config = load_config(root, environ={"PATH": os.environ.get("PATH", "")})
    sink = lines.append if lines is not None else (lambda *_: None)
    return Installer(config, output=lambda *a: sink(" ".join(str(x) for x in a)))


def _voice_component(root: Path, *, key="voice", tier="voice") -> Component:
    req = root / f"{key}-requirements.txt"
    req.write_text("", encoding="utf-8")
    # the injected smoke replaces the real sidecar boot (no uvicorn in an empty venv)
    return Component(key, tier, None, root / f"{key}-venv", req, (), optional=True,
                     smoke=lambda _python: None)


def _fake_dist(site: Path, name: str, version: str, *, license_expr: str = "",
               files: dict[str, str] | None = None) -> None:
    """A minimal installed distribution: METADATA + RECORD listing ``files``."""
    files = dict(files or {})
    dist = site / f"{name.replace('-', '_')}-{version}.dist-info"
    dist.mkdir(parents=True)
    meta = f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n"
    if license_expr:
        meta += f"License-Expression: {license_expr}\n"
    (dist / "METADATA").write_text(meta, encoding="utf-8")
    record = []
    for rel, text in files.items():
        target = site / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        record.append(f"{rel},,")
    record.append(f"{dist.name}/METADATA,,")
    (dist / "RECORD").write_text("\n".join(record) + "\n", encoding="utf-8")


def _site_packages(venv: Path) -> Path:
    out = subprocess.run([str(venv_python(venv)), "-c",
                          "import sysconfig;print(sysconfig.get_paths()['purelib'])"],
                         capture_output=True, text=True, check=True).stdout.strip()
    return Path(out)


@pytest.fixture(scope="module")
def fake_venv(tmp_path_factory) -> Path:
    venv = tmp_path_factory.mktemp("lic") / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    site = _site_packages(venv)
    _fake_dist(site, "espeakng-loader", "0.2.4",
               files={"espeakng_loader/__init__.py": "", "espeakng_loader/libespeak-ng.so.1": "elf"})
    _fake_dist(site, "kokoro-onnx", "0.4.9",
               files={"kokoro_onnx/__init__.py": "",
                      "kokoro_onnx-0.4.9.dist-info/licenses/LICENSE": "MIT License\n"})
    _fake_dist(site, "plainpkg", "1.0", license_expr="BSD-3-Clause",
               files={"plainpkg/__init__.py": "", "plainpkg-1.0.dist-info/LICENSE.txt": "BSD\n"})
    return venv


def test_collect_packages_reads_the_venvs_own_metadata_and_flags_bundled_native_code(fake_venv):
    pkgs = {p["name"]: p for p in licenses.collect_packages(venv_python(fake_venv))}
    esp = pkgs["espeakng-loader"]
    # the real 0.2.4 wheel declares no licence and ships no licence file: the record must SAY so
    # and point at the committed espeak-ng texts, not leave a silent blank
    assert esp["license_expression"] == "" and esp["license_files"] == []
    assert esp["native_libraries"] == ["espeakng_loader/libespeak-ng.so.1"]
    assert "GPL-3.0-or-later" in esp["review"]["license"]
    assert "licenses/voice/espeak-ng.COPYING" in esp["review"]["notices"]
    kok = pkgs["kokoro-onnx"]
    assert len(kok["license_files"]) == 1 and kok["license_files"][0].endswith("licenses/LICENSE")
    assert Path(kok["license_files"][0]).is_file()          # absolute path inside the venv
    plain = pkgs["plainpkg"]
    assert plain["license_expression"] == "BSD-3-Clause" and "review" not in plain


def test_every_notice_the_tables_name_is_committed():
    base = REPO / licenses.COMMITTED_DIR
    named = {n for note in licenses.NATIVE_NOTES.values() for n in note["notices"]}
    named |= {n for note in licenses.MODEL_NOTES.values() for n in note["notices"]}
    missing = sorted(n for n in named if not (base / n).is_file())
    assert missing == []
    sources = (base / "SOURCES.md").read_text(encoding="utf-8")
    undocumented = sorted(p.name for p in base.iterdir()
                          if p.is_file() and p.name != "SOURCES.md" and p.name not in sources)
    assert undocumented == [], "every committed notice is listed with its source in SOURCES.md"


def test_model_records_carry_hash_or_revision_and_their_notices():
    recs = {r["name"]: r for r in licenses.model_records({
        "kokoro-onnx:voices-v1.0.bin": {"path": "/x/voices-v1.0.bin", "sha256": "ab" * 32,
                                        "bytes": 1},
        "chatterbox:turbo": {"path": "/c/hub/models--ResembleAI--chatterbox-turbo/snapshots/"
                                     "749d1c1a46eb10492095d68fbcf55691ccf137cd",
                             "version": "ResembleAI/chatterbox-turbo", "fingerprint": "f" * 64},
        "mystery:asset": {"path": "/m"},
    })}
    voices = recs["kokoro-onnx:voices-v1.0.bin"]
    assert voices["sha256"] == "ab" * 32
    assert "licenses/voice/SIWIS.ATTRIBUTION.md" in voices["notices"]
    assert "licenses/voice/koniwa.LICENSE_EXCERPT.md" in voices["notices"]
    turbo = recs["chatterbox:turbo"]
    assert turbo["revision"] == "749d1c1a46eb10492095d68fbcf55691ccf137cd"
    assert turbo["repo"] == "ResembleAI/chatterbox-turbo" and "MIT" in turbo["license"]
    assert recs["mystery:asset"]["notices"] == []          # unknown: honest, not invented


def test_voice_tier_install_writes_the_record_and_the_manifest_points_at_it(tmp_path):
    installer = _installer(tmp_path)
    comp = _voice_component(tmp_path)
    assert installer.install_component(comp, offline=True, now=NOW).ok
    entry = installer.manifest.component("voice")
    status = entry["license_record"]
    assert status["ok"] is True and Path(status["path"]).is_file()
    rec = licenses.read_voice_license_record(tmp_path, "voice")
    assert rec["schema"] == licenses.SCHEMA and rec["venv"] == str(comp.venv)
    assert rec["lock_path"] == entry["lock_path"]
    assert isinstance(rec["packages"], list)
    # persisted, not just in memory: a fresh manifest load sees the pointer
    fresh = _installer(tmp_path).manifest.component("voice")
    assert fresh["license_record"]["ok"] is True


def test_non_voice_tier_gets_no_licence_record(tmp_path):
    installer = _installer(tmp_path)
    comp = _voice_component(tmp_path, key="fake", tier="core")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    assert "license_record" not in installer.manifest.component("fake")
    assert not (tmp_path / licenses.RECORD_DIR).exists()


def test_voice_in_install_preserves_attribution_and_model_hashes(tmp_path):
    installer = _installer(tmp_path)
    comp = _voice_component(tmp_path, key="voice-in", tier="voice-in")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    assert licenses.read_voice_license_record(tmp_path, "voice-in")["tier"] == "voice-in"
    files = {"encoder.int8.onnx": {"sha256": "test-digest", "bytes": 42}}
    rec = licenses.model_records({"parakeet:tdt-0.6b-v3-int8": {"files": files}})[0]
    assert rec["files"] == files
    assert "NVIDIA" in rec["owner"] and "CC-BY-4.0" in rec["license"]
    assert "licenses/voice/NVIDIA-Parakeet-v3.MODEL_CARD.md" in rec["notices"]


def test_a_licence_record_failure_never_fails_the_install(tmp_path, monkeypatch):
    lines: list[str] = []
    installer = _installer(tmp_path, lines)
    monkeypatch.setattr(licenses, "collect_packages",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("probe exploded")))
    comp = _voice_component(tmp_path)
    result = installer.install_component(comp, offline=True, now=NOW)
    assert result.ok and result.action == "installed"
    status = installer.manifest.component("voice")["license_record"]
    assert status["ok"] is False and "probe exploded" in status["error"]
    assert any("licence record not written" in line for line in lines)
    assert licenses.read_voice_license_record(tmp_path, "voice") is None


def test_repair_fills_in_a_missing_record_without_rebuilding(tmp_path, monkeypatch):
    installer = _installer(tmp_path)
    comp = _voice_component(tmp_path)
    assert installer.install_component(comp, offline=True, now=NOW).ok
    licenses.record_path(tmp_path, "voice").unlink()      # an install that predates the record
    before = venv_python(comp.venv).stat().st_mtime_ns
    monkeypatch.setattr(installer, "select", lambda tiers=None: [comp])
    actions = installer.repair(rebuild=True, now="2026-10-30T01:00:00+0000")
    assert actions == []                                  # nothing stale: no rebuild happened
    assert venv_python(comp.venv).stat().st_mtime_ns == before
    rec = licenses.read_voice_license_record(tmp_path, "voice")
    assert rec and rec["recorded_at"] == "2026-10-30T01:00:00+0000"
    # a second repair with the record present writes nothing new
    actions = installer.repair(rebuild=True, now="2026-10-30T02:00:00+0000")
    assert licenses.read_voice_license_record(tmp_path, "voice")["recorded_at"] == \
        "2026-10-30T01:00:00+0000"


def test_reader_rejects_foreign_or_corrupt_files(tmp_path):
    path = licenses.record_path(tmp_path, "voice")
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert licenses.read_voice_license_record(tmp_path, "voice") is None
    path.write_text(json.dumps({"schema": "other"}), encoding="utf-8")
    assert licenses.read_voice_license_record(tmp_path, "voice") is None
