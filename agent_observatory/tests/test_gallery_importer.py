from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from PIL import Image

from gallery_store import importer
from gallery_store.model import ManifestError


def _png(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (480, 480), "black").save(path)


def test_filename_aliases_are_canonical():
    assert importer.normalize_status("finnish_v2_vid.mp4") == "finished"
    assert importer.normalize_status("vid_Long_idle.mp4") == "long_idle"
    assert importer.normalize_status("Thinking.png") == "thinking"
    assert importer.normalize_status("working_v2.png") == "working"


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot create a folder whose name ends in a space")
def test_exact_trailing_space_subtree_is_excluded(tmp_path):
    root = tmp_path / "source"
    good = root / "Robot 1" / "idle.png"
    bad = root / "Do not use " / "idle.png"
    near = root / "Do not use" / "idle.png"
    for p in (good, bad, near):
        _png(p)
    assert importer.is_excluded(bad, root)
    assert not importer.is_excluded(good, root)
    assert not importer.is_excluded(near, root)


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot create a folder whose name ends in a space")
def test_scanner_reports_fallbacks_without_copying(tmp_path):
    root = tmp_path / "source"
    _png(root / "Robot 7" / "idle_v2.png")
    _png(root / "Robot 7" / "long_idle_v2.png")
    _png(root / "Do not use " / "thinking.png")
    report = importer.scan_source(root, score_frames=False)
    assert report["sets"]["robot-07"]["candidates"]["thinking"] == {
        "photos": [], "videos": [], "decision": "missing", "fallback_from": "idle"}
    assert report["sets"]["robot-07"]["candidates"]["exited"]["fallback_from"] == "long_idle"
    assert report["excluded"] == ["Do not use /thinking.png"]
    assert list(tmp_path.rglob("*library*")) == []


def test_archive_dry_run_commit_hash_and_rollback(tmp_path):
    holo = tmp_path / "holo"
    data = tmp_path / "data"
    a = holo / "anim" / "idle.webm"
    b = holo / "agents" / "codex" / "anim" / "working.webm"
    library = holo / "library" / "robot-01" / "videos" / "idle.webm"
    for p, body in ((a, b"a"), (b, b"bb"), (library, b"managed")):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
    dry = importer.archive_legacy_videos(holo_root=holo, data_root=data, commit=False, timestamp="t")
    assert dry["count"] == 2 and a.exists() and b.exists()
    done = importer.archive_legacy_videos(holo_root=holo, data_root=data, commit=True, timestamp="t")
    assert done["count"] == dry["count"]
    assert not a.exists() and not b.exists() and library.exists()
    inv = Path(done["archive_root"]) / "inventory.json"
    inventory = json.loads(inv.read_text(encoding="utf-8"))
    assert all((inv.parent / f["path"]).read_bytes() in (b"a", b"bb") for f in inventory["files"])
    rolled = importer.rollback_archive(inv, holo_root=holo)
    assert rolled["count"] == 2 and a.read_bytes() == b"a" and b.read_bytes() == b"bb"


def test_rollback_refuses_hash_mismatch(tmp_path):
    holo = tmp_path / "holo"
    data = tmp_path / "data"
    clip = holo / "anim" / "idle.webm"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"original")
    done = importer.archive_legacy_videos(holo_root=holo, data_root=data, commit=True, timestamp="t")
    inv = Path(done["archive_root"]) / "inventory.json"
    (inv.parent / "anim" / "idle.webm").write_bytes(b"tampered")
    with pytest.raises(ManifestError, match="hash mismatch"):
        importer.rollback_archive(inv, holo_root=holo)


def _archived_inv(tmp_path):
    holo = tmp_path / "holo"
    data = tmp_path / "data"
    clip = holo / "anim" / "idle.webm"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"original")
    done = importer.archive_legacy_videos(holo_root=holo, data_root=data, commit=True, timestamp="t")
    return holo, Path(done["archive_root"]) / "inventory.json"


def test_rollback_refuses_stale_holo_root(tmp_path):
    # Worktree-safety guard: an inventory whose recorded holo_root no longer matches the restore
    # target (here a since-deleted .crew-worktrees/<id>/…/static/holo) must be REFUSED, not mkdir'd.
    holo, inv = _archived_inv(tmp_path)
    stale = tmp_path / "gone" / "static" / "holo"   # never created
    payload = json.loads(inv.read_text(encoding="utf-8"))
    payload["holo_root"] = str(stale)
    inv.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ManifestError, match="does not match"):
        importer.rollback_archive(inv, holo_root=holo)
    assert not stale.exists(), "rollback must not recreate the phantom holo_root"


def test_rollback_refuses_foreign_existing_holo_root(tmp_path):
    # The exact wrong-target case the audit flagged: the recorded holo_root points at ANOTHER
    # checkout's static/holo that STILL EXISTS on disk. Against the default target (this checkout's
    # manifest.PKG_ROOT/static/holo) it must REFUSE — not restore into the foreign tree.
    holo, inv = _archived_inv(tmp_path)
    foreign = tmp_path / "foreign_checkout" / "static" / "holo"
    foreign.mkdir(parents=True)                     # EXISTS — is_dir() alone would not catch this
    payload = json.loads(inv.read_text(encoding="utf-8"))
    payload["holo_root"] = str(foreign)
    inv.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ManifestError, match="does not match"):
        importer.rollback_archive(inv)              # default target = this checkout's static/holo
    assert not (foreign / "anim" / "idle.webm").exists(), "must not restore into a foreign holo_root"
