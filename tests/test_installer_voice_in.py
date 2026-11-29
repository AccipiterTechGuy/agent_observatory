"""Installer tests for the Parakeet v3 model fetch (voice-in tier, VTT-3).

Every path the card demands is exercised with a SMALL fake archive + injected
failures — no 487 MB download, no real model load: corrupt archive, interrupted
fetch (stale partial), offline honesty, unsafe tar members, failed load smoke,
and the shared-asset rollback that restores the operator's prior model dir.
The real load smoke (sherpa-onnx decoding the bundled en.wav) is monkeypatched;
its real-model run is the acceptance gate's job, not a unit test's.
"""

from __future__ import annotations

import functools
import hashlib
import http.server
import io
import os
import tarfile
import threading
from pathlib import Path

import pytest

import suite_control.assets as asset_mod   # B6: the asset code (and every name
                                           # patched below) is DEFINED here
import suite_control.install as install
from suite_control.config import load_config
from suite_control.download import DownloadError, OfflineError
from suite_control.install import Installer, _safe_extract_tar, _voice_in_assets

NOW = "2026-07-17T00:00:00+0000"


def _installer(root: Path) -> Installer:
    config = load_config(root, environ={"PATH": os.environ.get("PATH", "")})
    inst = Installer(config, output=lambda *_: None)
    inst._asset_journal_begin("voice-in")     # install_tier does this before assets run
    return inst


class _Server:
    def __init__(self, directory: Path):
        handler = functools.partial(http.server.SimpleHTTPRequestHandler,
                                    directory=str(directory))
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.httpd.shutdown()
        self.httpd.server_close()

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.port}/{name}"


# ------------------------- fake-archive helpers ---------------------------- #
_FAKE_FILES = {
    "encoder.int8.onnx": b"fake-encoder-bytes",
    "decoder.int8.onnx": b"fake-decoder-bytes",
    "joiner.int8.onnx": b"fake-joiner-bytes",
    "tokens.txt": b"<blk>\na\nb\n",
}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_archive(dest: Path, dirname: str, files: dict[str, bytes]) -> Path:
    """A tiny tar.bz2 shaped like the real artifact (top-level dir + test_wavs)."""
    with tarfile.open(dest, "w:bz2") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{dirname}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        wav = b"RIFF-not-a-real-wav"
        info = tarfile.TarInfo(f"{dirname}/test_wavs/en.wav")
        info.size = len(wav)
        tar.addfile(info, io.BytesIO(wav))
    return dest


def _pin_fake_model(monkeypatch, url: str, archive: Path,
                    files: dict[str, bytes] = _FAKE_FILES) -> None:
    """Point the module pins at the fake archive, exactly as the card pins the real one."""
    monkeypatch.setattr(asset_mod, "PARAKEET_V3_URL", url)
    monkeypatch.setattr(asset_mod, "PARAKEET_V3_ARCHIVE_SHA256", _sha(archive.read_bytes()))
    monkeypatch.setattr(asset_mod, "PARAKEET_V3_FILES",
                        {name: _sha(data) for name, data in files.items()})


def _model_dir(root: Path) -> Path:
    return install._parakeet_v3_model_dir(root)


def _place_valid_dir(root: Path, files: dict[str, bytes] = _FAKE_FILES) -> Path:
    target = _model_dir(root)
    (target / "test_wavs").mkdir(parents=True)
    for name, data in files.items():
        (target / name).write_bytes(data)
    (target / "test_wavs" / "en.wav").write_bytes(b"RIFF-not-a-real-wav")
    return target


def _no_network(*_a, **_k):
    raise AssertionError("download_file must not be called on this path")


# ------------------------------ happy path --------------------------------- #

def test_voice_in_fetches_verifies_smokes_and_publishes(tmp_path, monkeypatch):
    srv = tmp_path / "srv"
    srv.mkdir()
    archive = _build_archive(srv / "pk.tar.bz2", install.PARAKEET_V3_DIRNAME, _FAKE_FILES)
    smoked: list[Path] = []
    monkeypatch.setattr(asset_mod, "_parakeet_v3_load_defect",
                        lambda python, d, env: smoked.append(Path(d)) or None)
    inst = _installer(tmp_path)
    with _Server(tmp_path / "srv") as server:
        _pin_fake_model(monkeypatch, server.url("pk.tar.bz2"), archive)
        assets = _voice_in_assets(inst, Path("python3"), {}, False)

    target = _model_dir(tmp_path)
    assert target.is_dir()
    for name, data in _FAKE_FILES.items():
        assert (target / name).read_bytes() == data
    assert (target / "test_wavs" / "en.wav").is_file()
    # the smoke ran against the STAGED extract, before publication
    assert smoked and smoked[0] != target
    (record,) = assets
    assert record["name"] == "parakeet:tdt-0.6b-v3-int8"
    assert record["path"] == str(target)
    assert record["fingerprint"] == install._snapshot_fingerprint(target)
    assert "load smoke" in record["validated_by"]
    # no transient leftovers beside the published dir
    leftovers = [p.name for p in target.parent.iterdir() if p.name != target.name]
    assert leftovers == []


def test_voice_in_component_is_wired_to_the_asset_callback(tmp_path):
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    table = install.component_table(config)
    assert table["voice-in"].assets is _voice_in_assets


# ------------------------------ corruption --------------------------------- #

def test_voice_in_corrupt_archive_fails_and_publishes_nothing(tmp_path, monkeypatch):
    srv = tmp_path / "srv"
    srv.mkdir()
    archive = _build_archive(srv / "pk.tar.bz2", install.PARAKEET_V3_DIRNAME, _FAKE_FILES)
    inst = _installer(tmp_path)
    monkeypatch.setattr(asset_mod, "_parakeet_v3_load_defect", lambda *a: None)
    with _Server(srv) as server:
        _pin_fake_model(monkeypatch, server.url("pk.tar.bz2"), archive)
        # corrupt AFTER pinning: the pin now disagrees with the served bytes
        archive.write_bytes(b"garbage" + archive.read_bytes())
        with pytest.raises(DownloadError, match="checksum mismatch"):
            _voice_in_assets(inst, Path("python3"), {}, False)
    assert not _model_dir(tmp_path).exists()
    inst._undo_assets()                        # what the aborting tier runs next
    assert list(_model_dir(tmp_path).parent.iterdir()) == []


def test_voice_in_inner_file_mismatch_is_rejected_before_publish(tmp_path, monkeypatch):
    srv = tmp_path / "srv"
    srv.mkdir()
    archive = _build_archive(srv / "pk.tar.bz2", install.PARAKEET_V3_DIRNAME,
                             {**_FAKE_FILES, "encoder.int8.onnx": b"tampered"})
    inst = _installer(tmp_path)
    monkeypatch.setattr(asset_mod, "_parakeet_v3_load_defect", lambda *a: None)
    with _Server(srv) as server:
        # outer pin matches the served archive, but the inner encoder pin does not
        monkeypatch.setattr(asset_mod, "PARAKEET_V3_URL", server.url("pk.tar.bz2"))
        monkeypatch.setattr(asset_mod, "PARAKEET_V3_ARCHIVE_SHA256",
                            _sha(archive.read_bytes()))
        monkeypatch.setattr(asset_mod, "PARAKEET_V3_FILES",
                            {name: _sha(data) for name, data in _FAKE_FILES.items()})
        with pytest.raises(DownloadError, match="encoder.int8.onnx does not match"):
            _voice_in_assets(inst, Path("python3"), {}, False)
    assert not _model_dir(tmp_path).exists()
    inst._undo_assets()
    assert list(_model_dir(tmp_path).parent.iterdir()) == []


# --------------------------- interrupted fetch ----------------------------- #

def test_voice_in_recovers_from_a_stale_interrupted_partial(tmp_path, monkeypatch):
    """A previous kill left a garbage .partial beside the archive path: the
    resilient downloader must discard/restart it and the install still lands."""
    srv = tmp_path / "srv"
    srv.mkdir()
    archive = _build_archive(srv / "pk.tar.bz2", install.PARAKEET_V3_DIRNAME, _FAKE_FILES)
    inst = _installer(tmp_path)
    monkeypatch.setattr(asset_mod, "_parakeet_v3_load_defect", lambda *a: None)
    # the archive downloads into the journalled staging path (.<name>.incoming),
    # so an interrupted fetch leaves its .partial BESIDE that staging path
    stale = (_model_dir(tmp_path).parent
             / f".{install.PARAKEET_V3_DIRNAME}.tar.bz2.incoming.partial")
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"half-written garbage from an interrupted fetch")
    with _Server(srv) as server:
        _pin_fake_model(monkeypatch, server.url("pk.tar.bz2"), archive)
        assets = _voice_in_assets(inst, Path("python3"), {}, False)
    assert _model_dir(tmp_path).is_dir()
    assert not stale.exists()
    assert assets[0]["name"] == "parakeet:tdt-0.6b-v3-int8"


# -------------------------------- offline ---------------------------------- #

def test_voice_in_offline_without_model_is_an_explicit_error(tmp_path, monkeypatch):
    inst = _installer(tmp_path)
    monkeypatch.setattr(asset_mod, "download_file", _no_network)
    with pytest.raises(OfflineError, match="re-run install --tier voice-in"):
        _voice_in_assets(inst, Path("python3"), {}, True)


def test_voice_in_offline_with_valid_dir_records_without_network(tmp_path, monkeypatch):
    _place_valid_dir(tmp_path)
    monkeypatch.setattr(asset_mod, "PARAKEET_V3_FILES",
                        {name: _sha(data) for name, data in _FAKE_FILES.items()})
    monkeypatch.setattr(asset_mod, "_parakeet_v3_load_defect", lambda *a: None)
    monkeypatch.setattr(asset_mod, "download_file", _no_network)
    inst = _installer(tmp_path)
    assets = _voice_in_assets(inst, Path("python3"), {}, True)
    assert assets[0]["validated_by"].startswith("existing dir")


def test_voice_in_offline_with_unloadable_cache_is_explicit(tmp_path, monkeypatch):
    _place_valid_dir(tmp_path)
    monkeypatch.setattr(asset_mod, "PARAKEET_V3_FILES",
                        {name: _sha(data) for name, data in _FAKE_FILES.items()})
    monkeypatch.setattr(asset_mod, "_parakeet_v3_load_defect", lambda *a: "onnx load exploded")
    monkeypatch.setattr(asset_mod, "download_file", _no_network)
    inst = _installer(tmp_path)
    with pytest.raises(OfflineError, match="unusable"):
        _voice_in_assets(inst, Path("python3"), {}, True)
    # the operator's cache was NOT displaced: offline has nothing to replace it with
    assert _model_dir(tmp_path).is_dir()


# ----------------------------- unsafe archives ------------------------------ #

@pytest.mark.parametrize("evil_name", ["../evil.txt", "/abs/evil.txt",
                                       "dir/../../evil.txt"])
def test_safe_extract_rejects_path_escapes(tmp_path, evil_name):
    archive = tmp_path / "evil.tar.bz2"
    with tarfile.open(archive, "w:bz2") as tar:
        info = tarfile.TarInfo(evil_name)
        info.size = 4
        tar.addfile(info, io.BytesIO(b"evil"))
    dest = tmp_path / "out"
    dest.mkdir()
    with pytest.raises(DownloadError, match="unsafe|escapes"):
        _safe_extract_tar(archive, dest)
    assert list(dest.iterdir()) == []          # validated BEFORE any byte lands
    assert not (tmp_path / "evil.txt").exists()


@pytest.mark.parametrize("linkname", ["symlink", "hardlink"])
def test_safe_extract_rejects_links(tmp_path, linkname):
    archive = tmp_path / "evil.tar.bz2"
    with tarfile.open(archive, "w:bz2") as tar:
        info = tarfile.TarInfo("dir/link")
        info.type = tarfile.SYMTYPE if linkname == "symlink" else tarfile.LNKTYPE
        info.linkname = "/etc/passwd"
        tar.addfile(info)
    dest = tmp_path / "out"
    dest.mkdir()
    with pytest.raises(DownloadError, match="unsafe member type"):
        _safe_extract_tar(archive, dest)
    assert list(dest.iterdir()) == []


def test_voice_in_rejects_an_archive_with_unsafe_members(tmp_path, monkeypatch):
    srv = tmp_path / "srv"
    srv.mkdir()
    archive = srv / "pk.tar.bz2"
    with tarfile.open(archive, "w:bz2") as tar:
        for name, data in _FAKE_FILES.items():
            info = tarfile.TarInfo(f"{install.PARAKEET_V3_DIRNAME}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        info = tarfile.TarInfo(f"{install.PARAKEET_V3_DIRNAME}/../../../evil.txt")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"evil"))
    inst = _installer(tmp_path)
    monkeypatch.setattr(asset_mod, "_parakeet_v3_load_defect", lambda *a: None)
    with _Server(srv) as server:
        _pin_fake_model(monkeypatch, server.url("pk.tar.bz2"), archive)
        with pytest.raises(DownloadError, match="unsafe|escapes"):
            _voice_in_assets(inst, Path("python3"), {}, False)
    assert not _model_dir(tmp_path).exists()
    assert not (tmp_path / "evil.txt").exists()


# ------------------------------ failed smoke -------------------------------- #

def test_voice_in_failed_load_smoke_never_publishes(tmp_path, monkeypatch):
    srv = tmp_path / "srv"
    srv.mkdir()
    archive = _build_archive(srv / "pk.tar.bz2", install.PARAKEET_V3_DIRNAME, _FAKE_FILES)
    inst = _installer(tmp_path)
    monkeypatch.setattr(asset_mod, "_parakeet_v3_load_defect",
                        lambda *a: "decoded EMPTY text from the bundled en.wav")
    with _Server(srv) as server:
        _pin_fake_model(monkeypatch, server.url("pk.tar.bz2"), archive)
        with pytest.raises(DownloadError, match="does not load"):
            _voice_in_assets(inst, Path("python3"), {}, False)
    assert not _model_dir(tmp_path).exists()
    inst._undo_assets()
    assert list(_model_dir(tmp_path).parent.iterdir()) == []


# ------------------------- untrusted cache + rollback ----------------------- #

def test_voice_in_unloadable_cache_is_quarantined_and_refetched(tmp_path, monkeypatch):
    target = _place_valid_dir(tmp_path)
    srv = tmp_path / "srv"
    srv.mkdir()
    archive = _build_archive(srv / "pk.tar.bz2", install.PARAKEET_V3_DIRNAME, _FAKE_FILES)
    verdicts = iter(["stale onnx opset", None])           # cached fails, refetch loads
    monkeypatch.setattr(asset_mod, "_parakeet_v3_load_defect",
                        lambda *a: next(verdicts))
    inst = _installer(tmp_path)
    with _Server(srv) as server:
        _pin_fake_model(monkeypatch, server.url("pk.tar.bz2"), archive)
        assets = _voice_in_assets(inst, Path("python3"), {}, False)
    assert target.is_dir()                                # fresh copy published
    quarantined = target.with_name(target.name + ".corrupt")
    assert quarantined.is_dir()                           # operator's cache set aside, not deleted
    assert assets[0]["validated_by"].endswith("load smoke (decoded en.wav)")


def test_voice_in_rollback_restores_the_operators_prior_model_dir(tmp_path, monkeypatch):
    """The card's rollback demand: a tier abort AFTER the model dir was replaced
    must put the operator's original bytes back exactly."""
    target = _model_dir(tmp_path)
    (target / "test_wavs").mkdir(parents=True)
    (target / "encoder.int8.onnx").write_bytes(b"operator's drifted encoder")
    inst = _installer(tmp_path)
    srv = tmp_path / "srv"
    srv.mkdir()
    archive = _build_archive(srv / "pk.tar.bz2", install.PARAKEET_V3_DIRNAME, _FAKE_FILES)
    monkeypatch.setattr(asset_mod, "_parakeet_v3_load_defect", lambda *a: None)
    with _Server(srv) as server:
        _pin_fake_model(monkeypatch, server.url("pk.tar.bz2"), archive)
        _voice_in_assets(inst, Path("python3"), {}, False)
    assert (target / "encoder.int8.onnx").read_bytes() == _FAKE_FILES["encoder.int8.onnx"]
    # ... a later component in the tier fails -> the tier replays the undo journal
    inst._undo_assets()
    assert (target / "encoder.int8.onnx").read_bytes() == b"operator's drifted encoder"
    assert not target.with_name(target.name + ".corrupt").exists()
