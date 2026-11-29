"""Voice Credits / third-party licences: /credits/voice, /api/voice/licenses, notice texts.

Read-only by construction (api/ is inside the startup self-check's scanned set). Two sources,
never merged: the committed upstream texts under <checkout>/licenses/voice/ and the installed
record the installer writes. A missing record is reported with the command that writes it —
never guessed, never an error page.
"""
from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path

import httpx
import pytest

credits = importlib.import_module("api.credits")
REPO = Path(__file__).resolve().parents[2]


def _get(path: str) -> httpx.Response:
    appmod = importlib.import_module("app")

    async def go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get(path)
    return asyncio.run(go())


@pytest.fixture
def record_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(credits, "RECORD_DIR", tmp_path)
    return tmp_path


def _write_record(directory: Path, component: str, **extra) -> None:
    rec = {
        "schema": "suite-voice-licenses/v1", "component": component, "tier": component,
        "recorded_at": "2026-10-30T00:00:00+0000", "venv": "/v", "python_version": "3.12.3",
        "lock_path": f"/x/.suite_install_logs/{component}.lock",
        "packages": [
            {"name": "espeakng-loader", "version": "0.2.4", "license_expression": "", "license": "",
             "classifiers": [], "license_files": [], "native_libraries": ["libespeak-ng.so.1"],
             "review": {"bundles": "libespeak-ng.so 1.52.0", "license": "GPL-3.0-or-later (espeak-ng)",
                        "notices": ["licenses/voice/espeak-ng.COPYING"]}},
            {"name": "plainpkg", "version": "1.0", "license_expression": "MIT", "license": "",
             "classifiers": [], "license_files": ["/v/lib/plainpkg-1.0.dist-info/LICENSE"],
             "native_libraries": []},
        ],
        "models": [{"name": "kokoro-onnx:voices-v1.0.bin", "path": "/m/voices-v1.0.bin",
                    "sha256": "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
                    "owner": "hexgrad", "license": "Apache-2.0 + CC BY attribution",
                    "notices": ["licenses/voice/SIWIS.ATTRIBUTION.md"]}],
    }
    rec.update(extra)
    (directory / f"{component}.json").write_text(json.dumps(rec), encoding="utf-8")


def test_without_a_record_the_page_says_what_writes_it(record_dir):
    data = _get("/api/voice/licenses").json()
    assert data["ok"] is True
    by = {c["component"]: c for c in data["components"]}
    assert by["voice"]["recorded"] is False
    assert "suitectl.py repair --tier voice" in by["voice"]["status"]
    assert "suitectl.py repair --tier gpu-tts" in by["gpu-tts"]["status"]
    page = _get("/credits/voice")
    assert page.status_code == 200
    assert "not recorded yet" in page.text and "repair --tier voice" in page.text


def test_a_recorded_install_lists_models_flags_and_links_notices_offline(record_dir):
    _write_record(record_dir, "voice")
    data = _get("/api/voice/licenses").json()
    voice = {c["component"]: c for c in data["components"]}["voice"]
    assert voice["recorded"] is True
    assert [p["name"] for p in voice["flagged"]] == ["espeakng-loader"]
    assert voice["flagged"][0]["review"]["notice_urls"] == ["/credits/voice/notice/espeak-ng.COPYING"]
    assert "review" not in [p for p in voice["packages"] if p["name"] == "plainpkg"][0]
    assert voice["models"][0]["notice_urls"] == ["/credits/voice/notice/SIWIS.ATTRIBUTION.md"]
    html = _get("/credits/voice").text
    assert "espeakng-loader 0.2.4" in html and "GPL-3.0-or-later" in html
    assert "bca610b8308e8d99" in html                     # the asset identity, not just a name
    assert 'href="/credits/voice/notice/SIWIS.ATTRIBUTION.md"' in html


def test_a_foreign_or_corrupt_record_reads_as_not_recorded(record_dir):
    (record_dir / "voice.json").write_text("{nope", encoding="utf-8")
    _write_record(record_dir, "gpu-tts", schema="something-else")
    by = {c["component"]: c for c in _get("/api/voice/licenses").json()["components"]}
    assert by["voice"]["recorded"] is False and by["gpu-tts"]["recorded"] is False


def test_voice_in_record_exposes_nvidia_attribution_and_offline_license(record_dir):
    _write_record(record_dir, "voice-in", models=[{
        "name": "parakeet:tdt-0.6b-v3-int8", "owner": "NVIDIA",
        "license": "CC-BY-4.0", "sha256": "verified-model-identity",
        "notices": ["licenses/voice/NVIDIA-Parakeet-v3.MODEL_CARD.md"],
    }])
    by = {c["component"]: c for c in _get("/api/voice/licenses").json()["components"]}
    assert by["voice-in"]["recorded"] is True
    model = by["voice-in"]["models"][0]
    assert model["owner"] == "NVIDIA" and model["license"] == "CC-BY-4.0"
    assert model["notice_urls"] == ["/credits/voice/notice/NVIDIA-Parakeet-v3.MODEL_CARD.md"]
    assert "NVIDIA Parakeet" in _get("/credits/voice").text


def test_every_committed_notice_is_listed_and_served_as_plain_text():
    committed = sorted(p.name for p in (REPO / "licenses" / "voice").iterdir() if p.is_file())
    assert "SOURCES.md" in committed and "espeak-ng.COPYING" in committed
    listed = [n["name"] for n in _get("/api/voice/licenses").json()["notices"]]
    assert sorted(listed) == committed
    resp = _get("/credits/voice/notice/espeak-ng.COPYING")
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/plain")
    assert "GNU GENERAL PUBLIC LICENSE" in resp.text


@pytest.mark.parametrize("name", ["a..b", "..%2F..%2FLICENSE", ".hidden", "nope.txt",
                                  "%2Fetc%2Fpasswd"])
def test_notice_route_cannot_escape_the_notice_directory(name):
    assert _get(f"/credits/voice/notice/{name}").status_code == 404


def test_credits_module_never_writes():
    src = Path(credits.__file__).read_text(encoding="utf-8")
    for forbidden in ("write_text", "write_bytes", "open(", "unlink", "os.replace", "mkdir",
                      "subprocess", "shutil"):
        assert forbidden not in src, forbidden
