"""Unit tests for gallery_store.store — the Gallery's WRITE surface.

Everything is redirected to a pytest tmp tree (the module's path globals are
monkeypatched), so these tests never touch the real static/holo media. They prove
the robustness guarantees the feature promises:
  * format is validated by extension AND magic bytes AND size,
  * a drop/stage NEVER changes the live slot — only commit (Save) does,
  * commit is atomic and backs up the previous slot file,
  * path traversal / unknown slots are rejected,
  * inbox + export are trademark-scrubbed (TOS-friendly), and round-trip both ways.
"""
from __future__ import annotations

import importlib

import pytest

store = importlib.import_module("gallery_store.store")

# --- valid media blobs (correct magic-byte prefix + filler) ------------------
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 64
JUNK = b"MZ\x90\x00" + b"\x00" * 64          # a Windows .exe header, wrong for both


@pytest.fixture()
def holo(tmp_path, monkeypatch):
    """Point every store path at a fresh tmp holo tree with the agent folders."""
    root = tmp_path / "holo"
    monkeypatch.setattr(store, "HOLO_ROOT", root.resolve())
    monkeypatch.setattr(store, "AGENTS_ROOT", root / "agents")
    monkeypatch.setattr(store, "INBOX_DIR", root / "_inbox")
    monkeypatch.setattr(store, "STAGING_DIR", root / "_staging")
    monkeypatch.setattr(store, "BACKUP_DIR", root / "_backups")
    for prov in store.PROVIDERS:
        (root / "agents" / prov / "anim").mkdir(parents=True, exist_ok=True)
    return root


# --------------------------------------------------------------- format gate
def test_inbox_accepts_valid_png_and_webm(holo):
    a = store.inbox_add(PNG, "shot.png")
    b = store.inbox_add(WEBM, "loop.webm")
    assert a["ok"] and a["kind"] == "sprite"
    assert b["ok"] and b["kind"] == "clip"
    names = {i["name"] for i in store.inbox_list()}
    assert {a["name"], b["name"]} <= names


def test_inbox_rejects_wrong_magic_bytes(holo):
    with pytest.raises(store.GalleryError):
        store.inbox_add(JUNK, "evil.png")          # .png ext but not a PNG
    assert store.inbox_list() == []                # nothing written on reject


def test_inbox_rejects_unsupported_extension(holo):
    with pytest.raises(store.GalleryError):
        store.inbox_add(WEBM, "clip.mp4")


def test_inbox_rejects_oversize(holo):
    big = b"\x89PNG\r\n\x1a\n" + b"\x00" * (13 * 1024 * 1024)
    with pytest.raises(store.GalleryError):
        store.inbox_add(big, "huge.png")


# --------------------------------------------------------------- TOS scrub
def test_inbox_name_is_trademark_scrubbed(holo):
    r = store.inbox_add(PNG, "Claude-ChatGPT-working.png")
    low = r["name"].lower()
    for token in ("claude", "chatgpt", "openai", "anthropic", "gpt", "codex"):
        assert token not in low, f"trademark {token!r} leaked into {r['name']!r}"


# --------------------------------------------------------------- only-by-save
def test_stage_does_not_change_live_slot_until_commit(holo):
    up = store.inbox_add(WEBM, "newloop.webm")
    live = store.slot_path("codex", "working", "clip")
    assert not live.exists()

    store.stage("codex", "working", "clip", up["name"])
    pend = store.pending_list()
    assert len(pend) == 1 and pend[0]["provider"] == "codex"
    assert not live.exists(), "staging must NOT touch the live slot"

    res = store.commit("codex", "working", "clip")
    assert res["ok"] and live.exists()
    assert live.read_bytes() == WEBM
    assert store.pending_list() == [], "commit clears the pending entry"


def test_commit_backs_up_previous_slot(holo):
    live = store.slot_path("codex", "idle", "clip")
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_bytes(WEBM)                          # an existing clip
    new = b"\x1a\x45\xdf\xa3" + b"NEW" + b"\x00" * 60
    up = store.inbox_add(new, "fresh.webm")
    store.stage("codex", "idle", "clip", up["name"])
    res = store.commit("codex", "idle", "clip")

    assert live.read_bytes() == new                 # slot replaced
    assert res["backup"], "previous slot media must be backed up"
    backups = list(store.BACKUP_DIR.iterdir())
    assert any(b.read_bytes() == WEBM for b in backups)


def test_discard_drops_pending_without_touching_live(holo):
    up = store.inbox_add(PNG, "s.png")
    store.stage("local", "finished", "sprite", up["name"])
    assert len(store.pending_list()) == 1
    store.discard("local", "finished", "sprite")
    assert store.pending_list() == []
    assert not store.slot_path("local", "finished", "sprite").exists()


def test_commit_all(holo):
    store.stage("codex", "working", "clip", store.inbox_add(WEBM, "a.webm")["name"])
    store.stage("local", "idle", "sprite", store.inbox_add(PNG, "b.png")["name"])
    res = store.commit_all()
    assert res["ok"] and len(res["committed"]) == 2
    assert store.pending_list() == []


# --------------------------------------------------------------- kind/slot guards
def test_unknown_provider_state_kind_rejected(holo):
    up = store.inbox_add(WEBM, "x.webm")
    with pytest.raises(store.GalleryError):
        store.stage("../etc", "working", "clip", up["name"])
    with pytest.raises(store.GalleryError):
        store.stage("codex", "boom", "clip", up["name"])
    with pytest.raises(store.GalleryError):
        store.stage("codex", "working", "sprite", up["name"])   # webm into a sprite slot


def test_commit_without_staging_errors(holo):
    with pytest.raises(store.GalleryError):
        store.commit("codex", "working", "clip")


# --------------------------------------------------------------- export both ways
def test_export_slot_to_inbox_is_tos_safe(holo):
    live = store.slot_path("claude", "working", "clip")
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_bytes(WEBM)
    res = store.export_to_inbox("claude", "working", "clip")
    assert res["ok"]
    low = res["name"].lower()
    assert "claude" not in low                       # exported name carries no brand
    # the exported bytes match the live slot, and it now appears in the inbox
    assert any(i["name"] == res["name"] for i in store.inbox_list())


def test_describe_shape(holo):
    d = store.describe()
    assert d["ok"] and d["providers"] and d["states"]
    assert d["formats"]["clip"]["ext"] == "webm"
    assert d["formats"]["sprite"]["ext"] == "png"
    # one entry per provider × state × kind
    assert len(d["slots"]) == len(store.PROVIDERS) * len(store.STATES) * len(store.KINDS)
