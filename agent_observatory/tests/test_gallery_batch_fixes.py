"""Regressions for the CLI Gallery (GAL-02/03/05/07/09) and HGC Gallery (GCG-02/03/04/05/08)
fixes from observatory_bug_report. Front-end ones (GAL-06/08, GCG-06/07) are browser-checked."""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import threading
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image

from gallery_store import manifest, store
from gallery_store.model import empty_manifest, empty_set
from head_animator import heads


def _png(size=(480, 480)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, "navy").save(out, "PNG")
    return out.getvalue()


def _complete(set_id):
    s = empty_set(set_id)
    for status in s["slots"]:
        s["slots"][status]["photo"] = {
            "path": f"{set_id}/{status}.png", "sha256": "a" * 64, "bytes": 10,
            "width": 480, "height": 480, "media_type": "image/png",
            "imported_at": "2026-06-20T00:00:00Z"}
    return s


@pytest.fixture()
def g(tmp_path, monkeypatch):
    data, library = tmp_path / "data", tmp_path / "library"
    monkeypatch.setattr(manifest, "DATA_ROOT", data)
    monkeypatch.setattr(manifest, "LIBRARY_ROOT", library)
    monkeypatch.setattr(manifest, "MANIFEST_PATH", data / "gallery_manifest.json")
    monkeypatch.setattr(manifest, "PENDING_PATH", data / "gallery_manifest.pending.json")
    monkeypatch.setattr(store, "DATA_ROOT", data)
    monkeypatch.setattr(store, "V2_INBOX_DIR", data / "inbox")
    monkeypatch.setattr(store, "V2_STAGING_DIR", data / "staging")
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "operator_settings.yaml"))
    from observatory import holo_terminal as ht
    monkeypatch.setattr(ht, "list_panes_rich", lambda: [])
    base = empty_manifest({"codex": {"label": "Azure Bot", "set_id": "robot-01"},
                           "claude": {"label": "Ember Bot", "set_id": "robot-01"}})
    base["sets"]["robot-01"] = _complete("robot-01")
    manifest.write(base, expected_revision=None, bump=False)
    return data, library


def _req(method, path, **kw):
    app = importlib.import_module("app").app

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test") as c:
            return await c.request(method, path, **kw)
    return asyncio.run(go())


def _rev():
    return manifest.read()["revision"]


def _runtime_rev():
    return _req("GET", "/api/gallery/bindings").json()["revision"]


# ---- GAL-02: a runtime chip pointing at a target blocks its removal; a stale entry never poisons saves
def test_removing_a_runtime_targeted_bot_is_refused(g):
    r = _req("PUT", "/api/gallery/runtime-map", json={"revision": _runtime_rev(),
                                                      "runtime_map": {"grok": "claude"}})
    assert r.status_code == 200, r.text
    r = _req("DELETE", "/api/gallery/targets/claude", json={"revision": _rev()})
    assert r.status_code == 400 and "grok" in r.json()["error"]


def test_a_chip_set_after_the_delete_was_staged_blocks_the_commit(g):
    assert _req("DELETE", "/api/gallery/targets/claude", json={"revision": _rev()}).status_code == 200
    _req("PUT", "/api/gallery/runtime-map", json={"revision": _runtime_rev(),
                                                  "runtime_map": {"grok": "claude"}})
    r = _req("POST", "/api/gallery/targets/commit", json={"revision": _rev()})
    assert r.status_code == 400 and "claude" in r.json()["error"]
    assert "claude" in manifest.read()["bot_targets"]


def test_a_stale_runtime_entry_is_dropped_by_the_next_save(g):
    from operator_settings import store as ops
    ops.save_runtime_map({"grok": "claude"}, _runtime_rev())
    data = manifest.read()                     # the target vanished out from under the map
    del data["bot_targets"]["claude"]
    manifest.write(data, expected_revision=data["revision"])
    r = _req("PUT", "/api/gallery/runtime-map", json={"revision": _runtime_rev(),
                                                      "runtime_map": {"grok": "claude", "kimi": "codex"}})
    assert r.status_code == 200, r.text
    assert r.json()["runtime_map"] == {"kimi": "codex"}
    # a NEW unknown target is still refused
    r = _req("PUT", "/api/gallery/runtime-map", json={"revision": _runtime_rev(),
                                                      "runtime_map": {"qwen": "nope"}})
    assert r.status_code == 400


# ---- GAL-03: parallel staging never loses an edit; parallel commits never both succeed
def _inbox_png():
    return _req("POST", "/api/gallery/inbox?name=x.png", content=_png()).json()["id"]


def test_parallel_stage_calls_keep_every_slot(g):
    rev = _rev()
    statuses = list(manifest.read()["statuses"])
    ids = [_inbox_png() for _ in statuses]
    barrier = threading.Barrier(len(statuses))

    def go(status, iid):
        barrier.wait()
        store.stage_slot_v2("robot-01", status, "photo", iid, rev)

    threads = [threading.Thread(target=go, args=a) for a in zip(statuses, ids)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    pending = manifest.read_pending()
    assert all(pending["sets"]["robot-01"]["slots"][s]["photo"].get("_inbox_id") == i
               for s, i in zip(statuses, ids))


def test_parallel_same_revision_commits_give_one_success(g):
    rev = _rev()
    store.create_set_v2("A", rev)
    store.create_set_v2("B", rev)
    iid_a, iid_b = _inbox_png(), _inbox_png()
    store.stage_slot_v2("a", "idle", "photo", iid_a, rev)
    store.stage_slot_v2("b", "idle", "photo", iid_b, rev)
    results, barrier = [], threading.Barrier(2)

    def go(set_id):
        barrier.wait()
        try:
            results.append(store.commit_set_v2(set_id, rev)["ok"])
        except Exception as exc:  # noqa: BLE001
            results.append(type(exc).__name__)
    ts = [threading.Thread(target=go, args=(s,)) for s in ("a", "b")]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(map(str, results)) == ["RevisionConflict", "True"]


# ---- GAL-05: an oversized upload is refused before it is buffered / decoded
def test_oversized_inbox_upload_is_refused_by_the_capped_read(g):
    r = _req("POST", "/api/gallery/inbox?name=x.png",
             content=b"\x89PNG\r\n\x1a\n" + b"0" * store.PHOTO_MAX_BYTES)
    assert r.status_code == 400 and "too large" in r.json()["error"]


def test_capped_reader_refuses_on_the_declared_length_without_reading():
    from api.upload_body import BodyTooLarge, read_capped

    class R:
        headers = {"content-length": str(10 ** 9)}
        async def stream(self):
            raise AssertionError("must not read the body")
            yield b""
    with pytest.raises(BodyTooLarge):
        asyncio.run(read_capped(R(), 1024))


def test_huge_dimension_png_is_refused_without_decoding(tmp_path):
    from gallery_store import importer
    p = tmp_path / "big.png"
    Image.new("RGB", (6000, 6000), (1, 2, 3)).save(p, "PNG", compress_level=9)
    loaded = []
    orig = Image.Image.load
    Image.Image.load = lambda self, *a, **k: (loaded.append(1), orig(self, *a, **k))[1]
    try:
        with pytest.raises(Exception, match="480x480"):
            importer._probe_png(p)
    finally:
        Image.Image.load = orig
    assert loaded == []


# ---- GAL-07: a per-set Cancel only discards that set
def test_per_set_discard_keeps_other_staged_edits(g):
    rev = _rev()
    store.create_set_v2("Other", rev)
    store.stage_slot_v2("robot-01", "idle", "photo", _inbox_png(), rev)
    r = _req("POST", "/api/gallery/sets/robot-01/discard", json={"revision": rev})
    assert r.status_code == 200, r.text
    pending = manifest.read_pending()
    assert "other" in pending["sets"]                                   # the other edit survived
    assert pending["sets"]["robot-01"] == manifest.read()["sets"]["robot-01"]


# ---- GAL-09: copying a slot that is only staged copies the staged bytes, and saves
def test_copying_a_staged_only_slot_commits(g):
    rev = _rev()
    store.create_set_v2("Src", rev)
    store.create_set_v2("Dst", rev)
    for s in manifest.read()["statuses"]:
        store.stage_slot_v2("src", s, "photo", _inbox_png(), rev)
    store.stage_slot_copy_v2("dst", "working", "photo", "src", "idle", rev)
    asset = manifest.read_pending()["sets"]["dst"]["slots"]["working"]["photo"]
    assert asset.get("_inbox_id") and not asset.get("_copy_from")
    assert store.commit_set_v2("dst", rev)["ok"]
    assert (g[1] / "dst" / "working.png").exists()


# ---- GCG: head uploads
@pytest.fixture()
def hd(tmp_path, monkeypatch):
    root = tmp_path / "heads"
    (root / "h1").mkdir(parents=True)
    (root / "h1" / "head.json").write_text(json.dumps(
        {"name": "H1", "model": "model.glb", "sleeping": "sleeping.glb",
         "voice": {"chatterbox": "h1"}}), encoding="utf-8")
    (root / "h1" / "voice").mkdir()
    (root / "h1" / "voice" / "ref.wav").write_bytes(b"RIFF" + b"\0" * 60)
    monkeypatch.setattr(heads, "HEADS", str(root))
    monkeypatch.setattr(heads, "TARGET_ASSIGNMENTS_FILE", str(root / "target_assignments.json"))
    return root


GLB_A, GLB_B = b"glTF" + b"A" * 20, b"glTF" + b"B" * 20


def test_sleeping_upload_named_model_glb_keeps_the_default_mesh(hd):
    heads.upload_head_asset("h1", "model", GLB_A, "model.glb")
    head = heads.upload_head_asset("h1", "sleeping", GLB_B, "model.glb")
    assert (hd / "h1" / "model.glb").read_bytes() == GLB_A
    assert head["assets"]["sleeping"]["file"] != "model.glb"
    assert (hd / "h1" / head["assets"]["sleeping"]["file"]).read_bytes() == GLB_B


def test_a_non_glb_body_is_refused(hd):
    with pytest.raises(ValueError, match="not a .glb"):
        heads.upload_head_asset("h1", "model", b"<html>nope</html>", "model.glb")


def test_url_hostile_file_names_are_made_safe(hd):
    head = heads.upload_head_asset("h1", "model", GLB_A, "head #1?v%41.glb")
    name = head["assets"]["model"]["file"]
    assert not any(c in name for c in "#?% ") and name.endswith(".glb")
    assert head["assets"]["model"]["url"].endswith("/" + name)


def test_existing_odd_names_get_quoted_urls(hd):
    (hd / "h1" / "a#b.glb").write_bytes(GLB_A)
    cfg = json.loads((hd / "h1" / "head.json").read_text(encoding="utf-8"))
    cfg["model"] = "a#b.glb"
    (hd / "h1" / "head.json").write_text(json.dumps(cfg), encoding="utf-8")
    head = heads._catalog_head("h1")
    assert head["assets"]["model"]["url"].endswith("/a%23b.glb")


def test_a_voice_set_during_an_upload_survives(hd, monkeypatch):
    real = heads._write_temp
    def slow(folder, blob):
        out = real(folder, blob)
        heads.set_head_voice("h1", "chatterbox", "")        # lands while the mesh is "writing"
        heads.set_head_voice("h1", "chatterbox", "h1")
        cfg = json.loads((hd / "h1" / "head.json").read_text(encoding="utf-8"))
        cfg["notes"] = "edited mid-upload"
        heads._write_config(str(hd / "h1"), cfg)
        return out
    monkeypatch.setattr(heads, "_write_temp", slow)
    heads.upload_head_asset("h1", "model", GLB_A, "new.glb")
    cfg = json.loads((hd / "h1" / "head.json").read_text(encoding="utf-8"))
    assert cfg["model"] == "new.glb" and cfg["notes"] == "edited mid-upload"
    assert cfg["voice"] == {"chatterbox": "h1"}


@pytest.mark.parametrize("payload", [{"engine": "chatterbox"}, {"engine": "chatterbox", "id": None},
                                     {"engine": "chatterbox", "id": 123},
                                     {"engine": "chatterbox", "id": ["h1"]}])
def test_voice_route_needs_a_string_id(hd, payload):
    r = _req("POST", "/api/gcg-gallery/heads/h1/voice", json=payload)
    assert r.status_code == 400
    assert json.loads((hd / "h1" / "head.json").read_text(encoding="utf-8"))["voice"] == {"chatterbox": "h1"}


def test_oversized_preview_is_refused_by_the_capped_read(hd):
    r = _req("POST", "/api/gcg-gallery/heads/h1/asset?kind=preview&filename=p.png",
             content=b"x" * (heads.MAX_PREVIEW_BYTES + 1))
    assert r.status_code == 400 and "too large" in r.json()["error"]


def test_capped_reader_stops_a_stream_past_the_cap():
    from api.upload_body import BodyTooLarge, read_capped

    class R:
        headers = {}
        async def stream(self):
            for _ in range(100):
                yield b"x" * 1024
    with pytest.raises(BodyTooLarge):
        asyncio.run(read_capped(R(), 10 * 1024))


def test_concurrent_model_and_sleeping_uploads_of_one_name_get_two_files(hd, monkeypatch):
    """Both uploads finish writing before either is renamed: the second rename must still see
    the first one's head.json and pick another name (GCG-02 audit)."""
    real, both = heads._write_temp, threading.Barrier(2)
    def gated(folder, blob):
        out = real(folder, blob)
        both.wait(5)
        return out
    monkeypatch.setattr(heads, "_write_temp", gated)
    ts = [threading.Thread(target=heads.upload_head_asset, args=("h1", k, b, "x.glb"))
          for k, b in (("model", GLB_A), ("sleeping", GLB_B))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    cfg = json.loads((hd / "h1" / "head.json").read_text(encoding="utf-8"))
    assert cfg["model"] != cfg["sleeping"]
    assert (hd / "h1" / cfg["model"]).read_bytes() == GLB_A
    assert (hd / "h1" / cfg["sleeping"]).read_bytes() == GLB_B


def test_a_runtime_chip_also_blocks_the_assignments_commit_route(g):
    assert _req("DELETE", "/api/gallery/targets/claude", json={"revision": _rev()}).status_code == 200
    _req("PUT", "/api/gallery/runtime-map", json={"revision": _runtime_rev(),
                                                  "runtime_map": {"grok": "claude"}})
    r = _req("POST", "/api/gallery/assignments/commit", json={"revision": _rev()})
    assert r.status_code == 400 and "claude" in manifest.read()["bot_targets"]


@pytest.mark.parametrize("name", [
    "create_set_v2", "stage_slot_v2", "stage_slot_copy_v2", "stage_assignment_v2", "commit_set_v2",
    "commit_assignments_v2", "discard_set_v2", "discard_v2", "create_target_v2",
    "stage_target_rename_v2", "stage_target_set_v2", "stage_target_delete_v2", "commit_targets_v2"])
def test_every_manifest_mutator_runs_under_the_lock(name):
    """GAL-03: each read-modify-write holds MANIFEST_LOCK for its whole length (the audit caught
    one that lost its decorator)."""
    fn = getattr(store, name)
    assert getattr(fn, "__wrapped__", None) is not None, f"{name} is not @_manifest_locked"
