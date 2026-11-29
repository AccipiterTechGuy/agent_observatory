from __future__ import annotations

import json

import pytest

from gallery_store import manifest
from gallery_store.model import (
    STATUSES,
    ManifestError,
    RevisionConflict,
    empty_manifest,
    empty_set,
    resolve_slot,
    validate_manifest,
)


@pytest.fixture()
def paths(tmp_path, monkeypatch):
    data = tmp_path / "data"
    library = tmp_path / "library"
    monkeypatch.setattr(manifest, "DATA_ROOT", data)
    monkeypatch.setattr(manifest, "LIBRARY_ROOT", library)
    monkeypatch.setattr(manifest, "MANIFEST_PATH", data / "gallery_manifest.json")
    monkeypatch.setattr(manifest, "PENDING_PATH", data / "gallery_manifest.pending.json")
    return data, library


def _asset(path):
    return {"path": path, "sha256": "a" * 64, "bytes": 10, "width": 480,
            "height": 480, "media_type": "image/png", "imported_at": "2026-06-20T00:00:00Z"}


def test_statuses_are_the_locked_canonical_order():
    assert STATUSES == ("thinking", "working", "waiting", "idle", "long_idle", "finished", "exited")


def test_atomic_write_and_stale_revision(paths):
    m = empty_manifest({})
    first = manifest.write(m, expected_revision=None)
    assert first["revision"] == 1
    with pytest.raises(RevisionConflict):
        manifest.write(first, expected_revision=0)
    assert manifest.read()["revision"] == 1
    assert not list(paths[0].glob("*.tmp"))


def test_malformed_schema_id_path_and_hash_fail(paths):
    m = empty_manifest({})
    m["sets"]["robot-01"] = empty_set("Robot 1")
    m["sets"]["robot-01"]["slots"]["idle"]["photo"] = _asset("../escape.png")
    with pytest.raises(ManifestError, match="unsafe media path"):
        validate_manifest(m, paths[1])
    m["sets"]["robot-01"]["slots"]["idle"]["photo"] = _asset("robot-01/idle.png")
    m["sets"]["robot-01"]["slots"]["idle"]["photo"]["sha256"] = "bad"
    with pytest.raises(ManifestError, match="sha256"):
        validate_manifest(m, paths[1])
    m["sets"] = {"../bad": empty_set("bad")}
    with pytest.raises(ManifestError, match="set id"):
        validate_manifest(m, paths[1])


def test_fallback_resolution_and_loop_detection(paths):
    m = empty_manifest({})
    m["sets"]["robot-07"] = empty_set("Robot 7")
    slots = m["sets"]["robot-07"]["slots"]
    slots["idle"]["photo"] = _asset("robot-07/idle.png")
    slots["thinking"]["fallback_from"] = "idle"
    got = resolve_slot(m, "robot-07", "thinking")
    assert got["photo"]["path"] == "robot-07/idle.png"
    assert got["fallback_from"] == "idle"
    slots["idle"]["fallback_from"] = "thinking"
    slots["idle"]["photo"] = None
    with pytest.raises(ManifestError, match="fallback loop"):
        validate_manifest(m, paths[1])


def test_corrupt_pending_does_not_replace_saved(paths):
    saved = manifest.write(empty_manifest({}), expected_revision=None)
    manifest.PENDING_PATH.write_text("{broken", encoding="utf-8")
    assert manifest.read_pending() is None
    assert manifest.read() == saved


def test_pending_commit_and_discard(paths):
    saved = manifest.write(empty_manifest({}), expected_revision=None)
    staged = dict(saved)
    staged["sets"] = {"robot-01": empty_set("Robot 1")}
    manifest.stage(staged, expected_revision=saved["revision"])
    assert manifest.read_pending()["sets"]["robot-01"]["label"] == "Robot 1"
    manifest.discard_pending()
    assert not manifest.PENDING_PATH.exists()
    manifest.stage(staged, expected_revision=saved["revision"])
    committed = manifest.commit_pending(expected_revision=saved["revision"])
    assert committed["revision"] == saved["revision"] + 1
    assert not manifest.PENDING_PATH.exists()
