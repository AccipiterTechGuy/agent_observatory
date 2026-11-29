"""Focused tests for gallery terminal bindings:
- operator_settings gallery_settings extension
- gallery_store.store.target_for_terminal resolver
- /api/gallery/bindings GET/PUT endpoints
"""
from __future__ import annotations

import asyncio
import importlib
import os
import threading

import httpx
import pytest
import yaml

from gallery_store import manifest, store
from gallery_store.model import empty_manifest, empty_set
from operator_settings import store as op_store


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def settings_file(tmp_path, monkeypatch):
    """Redirect operator_settings to a fresh tmp file."""
    path = tmp_path / "operator_settings.yaml"
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(path))
    return path


@pytest.fixture()
def manifest_env(tmp_path, monkeypatch):
    """Redirect gallery manifest to a fresh tmp data dir."""
    data = tmp_path / "data"
    library = tmp_path / "library"
    monkeypatch.setattr(manifest, "DATA_ROOT", data)
    monkeypatch.setattr(manifest, "LIBRARY_ROOT", library)
    monkeypatch.setattr(manifest, "MANIFEST_PATH", data / "gallery_manifest.json")
    monkeypatch.setattr(manifest, "PENDING_PATH", data / "gallery_manifest.pending.json")
    monkeypatch.setattr(store, "DATA_ROOT", data)
    monkeypatch.setattr(store, "V2_INBOX_DIR", data / "inbox")
    monkeypatch.setattr(store, "V2_STAGING_DIR", data / "staging")
    base = empty_manifest({
        "codex": {"label": "Azure Bot", "set_id": None},
        "claude": {"label": "Ember Bot", "set_id": None},
        "local": {"label": "Slate Bot", "set_id": None},
    })
    manifest.write(base, expected_revision=None)
    return data, library


def _request(method, path, **kwargs):
    app = importlib.import_module("app").app

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(go())


# ---------------------------------------------------------------------------
# Operator settings: gallery_settings section
# ---------------------------------------------------------------------------

class TestGallerySettingsDefaults:
    def test_missing_section_defaults_safely(self, settings_file):
        """A YAML file without gallery_settings returns revision 0 and empty bindings."""
        settings_file.write_text(yaml.dump({"crew": {"all_aboard_timeout_seconds": 3600}}), encoding="utf-8")
        gs = op_store.effective_gallery_settings()
        assert gs["revision"] == 0
        assert gs["terminal_bindings"] == {}

    def test_absent_file_defaults_safely(self, settings_file):
        gs = op_store.effective_gallery_settings()
        assert gs == {"revision": 0, "terminal_bindings": {}, "runtime_map": {}}

    def test_snapshot_includes_gallery_settings(self, settings_file):
        snap = op_store.snapshot()
        assert "gallery_settings" in snap
        assert snap["gallery_settings"]["revision"] == 0

    def test_timing_save_preserves_gallery_bindings(self, settings_file):
        """Saving timing settings must NOT clobber gallery_settings."""
        op_store.save_gallery_settings({"codex": "aabbccdd"}, expected_revision=0)
        op_store.save({"crew": {"all_aboard_timeout_seconds": 7200}})
        gs = op_store.effective_gallery_settings()
        assert gs["terminal_bindings"] == {"codex": "aabbccdd"}

    def test_binding_save_preserves_timing_and_crew(self, settings_file):
        """Saving gallery bindings must NOT clobber timing/crew settings."""
        op_store.save({"crew": {"all_aboard_timeout_seconds": 1234}})
        op_store.save_gallery_settings({"codex": "aabbccdd"}, expected_revision=0)
        loaded = op_store.load()
        assert loaded["crew"]["all_aboard_timeout_seconds"] == 1234

    def test_duplicate_pane_ids_rejected(self, settings_file):
        from operator_settings.store import GalleryRevisionConflict
        with pytest.raises(ValueError, match="duplicate"):
            op_store.save_gallery_settings(
                {"codex": "aabbccdd", "claude": "aabbccdd"}, expected_revision=0)

    def test_invalid_target_id_rejected(self, settings_file):
        with pytest.raises(ValueError, match="invalid target_id"):
            op_store.save_gallery_settings({"INVALID ID!": "aabbccdd"}, expected_revision=0)

    def test_invalid_pane_id_rejected(self, settings_file):
        with pytest.raises(ValueError, match="invalid pane_id"):
            op_store.save_gallery_settings({"codex": "has spaces"}, expected_revision=0)

    def test_gallery_revision_conflict_rejected(self, settings_file):
        from operator_settings.store import GalleryRevisionConflict
        op_store.save_gallery_settings({"codex": "aabbccdd"}, expected_revision=0)
        # revision is now 1; trying with 0 should conflict
        with pytest.raises(GalleryRevisionConflict):
            op_store.save_gallery_settings({"codex": "eeff1122"}, expected_revision=0)

    def test_gallery_revision_increments_on_save(self, settings_file):
        result = op_store.save_gallery_settings({"codex": "aabbccdd"}, expected_revision=0)
        assert result["revision"] == 1
        result2 = op_store.save_gallery_settings({}, expected_revision=1)
        assert result2["revision"] == 2

    def test_malformed_manual_yaml_fails_open(self, settings_file, caplog):
        """Corrupted gallery_settings in YAML logs a warning and falls back to defaults."""
        import logging
        settings_file.write_text(yaml.dump({
            "crew": {"all_aboard_timeout_seconds": 3600},
            "gallery_settings": {"revision": "not-a-number", "terminal_bindings": "wrong-type"},
        }), encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="operator_settings.store"):
            gs = op_store.effective_gallery_settings()
        assert gs["revision"] == 0
        assert gs["terminal_bindings"] == {}

    def test_atomic_write_succeeds(self, settings_file, tmp_path):
        """atomic_write creates the file via mkstemp then os.replace with no temp file left behind."""
        result = op_store.save_gallery_settings({"codex": "aabb1122"}, expected_revision=0)
        loaded_raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
        assert loaded_raw["gallery_settings"]["terminal_bindings"]["codex"] == "aabb1122"
        # mkstemp creates .settings-<random>.tmp — none should remain after write
        leftover = list(settings_file.parent.glob(".settings-*.tmp"))
        assert leftover == [], f"temp files left behind: {leftover}"


# ---------------------------------------------------------------------------
# Resolver: target_for_terminal
# ---------------------------------------------------------------------------

class TestTargetForTerminal:
    def test_explicit_binding_overrides_runtime(self, settings_file, manifest_env):
        bindings = {"codex": "aabb1122"}
        target_id, source = store.target_for_terminal("aabb1122", "claude", "claude", bindings)
        assert target_id == "codex"
        assert source == "explicit"

    def test_two_codex_panes_resolve_different_targets(self, settings_file, manifest_env):
        bindings = {"codex": "pane-01", "claude": "pane-02"}
        t1, s1 = store.target_for_terminal("pane-01", "codex", "codex", bindings)
        t2, s2 = store.target_for_terminal("pane-02", "codex", "codex", bindings)
        assert t1 == "codex" and s1 == "explicit"
        assert t2 == "claude" and s2 == "explicit"
        assert t1 != t2

    def test_unbound_terminal_retains_runtime_mapping(self, settings_file, manifest_env):
        bindings = {}
        target_id, source = store.target_for_terminal("aaaa1111", "codex", "codex", bindings)
        assert target_id == "codex"
        assert source == "runtime"

    def test_stale_target_in_binding_falls_back(self, settings_file, manifest_env):
        """A binding whose target was deleted falls back to runtime resolver."""
        bindings = {"deleted-target": "aabb1122"}
        target_id, source = store.target_for_terminal("aabb1122", "codex", "codex", bindings)
        # deleted-target not in manifest, so falls back to runtime
        assert source in ("runtime", "fallback")

    def test_unbound_claude_terminal_resolves_to_claude(self, settings_file, manifest_env):
        bindings = {}
        target_id, source = store.target_for_terminal("aaaa0001", "claude", "claude", bindings)
        assert target_id == "claude"
        assert source == "runtime"


# ---------------------------------------------------------------------------
# /api/gallery/bindings endpoints
# ---------------------------------------------------------------------------

class TestBindingsEndpoints:
    def test_get_bindings_empty(self, settings_file, manifest_env, monkeypatch):
        """GET /api/gallery/bindings returns ok with empty bindings when none are set."""
        # Stub out list_panes_rich to return empty
        import observatory.holo_terminal as ht
        monkeypatch.setattr(ht, "list_panes_rich", lambda: [])
        r = _request("GET", "/api/gallery/bindings")
        assert r.status_code == 200
        d = r.json()
        assert d["ok"] is True
        assert d["bindings"] == {}
        assert d["terminals"] == []
        assert d["stale"] == []

    def test_get_bindings_distinguishes_live_and_stale(self, settings_file, manifest_env, monkeypatch):
        """Stale bindings (pane gone) appear in stale list, not terminals."""
        import observatory.holo_terminal as ht
        monkeypatch.setattr(ht, "list_panes_rich", lambda: [
            {"pane_id": "livepane", "addr": "livepane", "command": "codex",
             "agent_kind": "codex", "cwd": "/work/foo", "label": "codex"},
        ])
        op_store.save_gallery_settings(
            {"codex": "livepane", "claude": "gonepane"}, expected_revision=0)
        r = _request("GET", "/api/gallery/bindings")
        d = r.json()
        assert d["ok"] is True
        live_ids = {t["pane_id"] for t in d["terminals"]}
        assert "livepane" in live_ids
        stale_ids = {s["pane_id"] for s in d["stale"]}
        assert "gonepane" in stale_ids

    def test_put_bindings_saves_correctly(self, settings_file, manifest_env, monkeypatch):
        """PUT /api/gallery/bindings saves valid bindings and returns new revision."""
        import observatory.holo_terminal as ht
        monkeypatch.setattr(ht, "list_panes_rich", lambda: [
            {"pane_id": "aabb1122", "addr": "aabb1122", "command": "codex",
             "agent_kind": "codex", "cwd": "/foo", "label": "codex"},
        ])
        r = _request("PUT", "/api/gallery/bindings",
                     json={"revision": 0, "bindings": {"codex": "aabb1122"}})
        assert r.status_code == 200
        d = r.json()
        assert d["ok"] is True
        assert d["revision"] == 1
        assert d["bindings"]["codex"] == "aabb1122"

    def test_put_bindings_revision_conflict_returns_409(self, settings_file, manifest_env, monkeypatch):
        """Stale revision on PUT /api/gallery/bindings returns 409."""
        import observatory.holo_terminal as ht
        monkeypatch.setattr(ht, "list_panes_rich", lambda: [])
        r = _request("PUT", "/api/gallery/bindings",
                     json={"revision": 99, "bindings": {}})
        assert r.status_code == 409

    def test_put_bindings_rejects_nonexistent_target(self, settings_file, manifest_env, monkeypatch):
        """PUT with a target_id not in the saved manifest is rejected."""
        import observatory.holo_terminal as ht
        monkeypatch.setattr(ht, "list_panes_rich", lambda: [
            {"pane_id": "aabb1122", "addr": "aabb1122", "command": "codex",
             "agent_kind": "codex", "cwd": "/", "label": "codex"},
        ])
        r = _request("PUT", "/api/gallery/bindings",
                     json={"revision": 0, "bindings": {"nonexistent": "aabb1122"}})
        assert r.status_code == 400

    def test_put_bindings_rejects_duplicate_pane_id(self, settings_file, manifest_env, monkeypatch):
        """PUT with the same pane_id for two targets is rejected."""
        import observatory.holo_terminal as ht
        monkeypatch.setattr(ht, "list_panes_rich", lambda: [
            {"pane_id": "samepane", "addr": "samepane", "command": "codex",
             "agent_kind": "codex", "cwd": "/", "label": "codex"},
        ])
        r = _request("PUT", "/api/gallery/bindings",
                     json={"revision": 0,
                           "bindings": {"codex": "samepane", "claude": "samepane"}})
        assert r.status_code == 400

    def test_put_bindings_preserves_unchanged_stale(self, settings_file, manifest_env, monkeypatch):
        """An unchanged stale binding may remain even when the pane is not live."""
        import observatory.holo_terminal as ht
        # Set initial binding to a gone pane
        op_store.save_gallery_settings({"codex": "gonepane"}, expected_revision=0)
        # Live panes are empty
        monkeypatch.setattr(ht, "list_panes_rich", lambda: [])
        # Resend the same stale binding unchanged — should be accepted
        r = _request("PUT", "/api/gallery/bindings",
                     json={"revision": 1, "bindings": {"codex": "gonepane"}})
        assert r.status_code == 200

    def test_put_bindings_rejects_newly_invented_dead_pane(self, settings_file, manifest_env, monkeypatch):
        """A pane_id that was never saved and is not live should be rejected."""
        import observatory.holo_terminal as ht
        monkeypatch.setattr(ht, "list_panes_rich", lambda: [])
        r = _request("PUT", "/api/gallery/bindings",
                     json={"revision": 0, "bindings": {"codex": "invented-pane"}})
        assert r.status_code == 400


# ---------------------------------------------------------------------------
# Regression tests for GPT auditor findings
# ---------------------------------------------------------------------------

class TestRegressionFixes:
    """Regression coverage for findings 2, 5, and 6."""

    def test_find2_put_empty_bindings_clears_previously_saved(self, settings_file, manifest_env, monkeypatch):
        """Finding 2: PUT {} (JS filters '' sentinels before sending) clears all saved bindings."""
        import observatory.holo_terminal as ht
        monkeypatch.setattr(ht, "list_panes_rich", lambda: [
            {"pane_id": "aabb1122", "addr": "aabb1122", "command": "codex",
             "agent_kind": "codex", "cwd": "/foo", "label": "codex"},
        ])
        # Save a binding first
        op_store.save_gallery_settings({"codex": "aabb1122"}, expected_revision=0)
        assert op_store.effective_gallery_settings()["terminal_bindings"] == {"codex": "aabb1122"}

        # PUT with empty bindings (mirrors what JS does after filtering "" sentinels)
        r = _request("PUT", "/api/gallery/bindings", json={"revision": 1, "bindings": {}})
        assert r.status_code == 200
        d = r.json()
        assert d["ok"] is True
        assert d["bindings"] == {}

        # Verify storage is actually cleared
        gs = op_store.effective_gallery_settings()
        assert gs["terminal_bindings"] == {}

    def test_find5_put_bindings_rejects_single_extra_key(self, settings_file, manifest_env, monkeypatch):
        """Finding 5: PUT /api/gallery/bindings returns 400 when an unknown field is present."""
        import observatory.holo_terminal as ht
        monkeypatch.setattr(ht, "list_panes_rich", lambda: [])
        r = _request("PUT", "/api/gallery/bindings",
                     json={"revision": 0, "bindings": {}, "extra": "field"})
        assert r.status_code == 400
        error_msg = r.json().get("error", "")
        assert "unexpected" in error_msg.lower()

    def test_find5_put_bindings_rejects_multiple_extra_keys(self, settings_file, manifest_env, monkeypatch):
        """Finding 5: multiple unknown keys are all reported in the rejection."""
        import observatory.holo_terminal as ht
        monkeypatch.setattr(ht, "list_panes_rich", lambda: [])
        r = _request("PUT", "/api/gallery/bindings",
                     json={"revision": 0, "bindings": {}, "foo": 1, "bar": 2})
        assert r.status_code == 400
        error_msg = r.json().get("error", "")
        assert "unexpected" in error_msg.lower()

    def test_find6_duplicate_pane_in_yaml_first_wins_second_dropped(self, settings_file, caplog):
        """Finding 6: duplicate pane_id in YAML fails open — second occurrence is dropped with warning."""
        import logging
        settings_file.write_text(yaml.dump({
            "gallery_settings": {
                "revision": 1,
                "terminal_bindings": {"codex": "shared-pane", "claude": "shared-pane"},
            }
        }), encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="operator_settings.store"):
            gs = op_store.effective_gallery_settings()

        # Exactly one binding survives (duplicate dropped)
        assert len(gs["terminal_bindings"]) == 1
        # "shared-pane" maps to exactly one target
        assert list(gs["terminal_bindings"].values()).count("shared-pane") == 1
        # A warning about the duplicate must have been emitted
        assert any("duplicate" in r.message.lower() for r in caplog.records)

    def test_find6_valid_bindings_preserved_when_duplicate_dropped(self, settings_file, caplog):
        """Finding 6: non-duplicate bindings survive even when a later duplicate is rejected."""
        import logging
        settings_file.write_text(yaml.dump({
            "gallery_settings": {
                "revision": 1,
                "terminal_bindings": {
                    "codex": "pane-aaa",
                    "claude": "pane-bbb",
                    "local": "pane-bbb",  # duplicate of claude's pane
                },
            }
        }), encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="operator_settings.store"):
            gs = op_store.effective_gallery_settings()

        bindings = gs["terminal_bindings"]
        # Exactly 2 survive (the third is the duplicate)
        assert len(bindings) == 2
        # pane-bbb appears exactly once
        assert list(bindings.values()).count("pane-bbb") == 1
        # A duplicate warning was logged
        assert any("duplicate" in r.message.lower() for r in caplog.records)


# ---------------------------------------------------------------------------
# Concurrent write serialization regression
# ---------------------------------------------------------------------------

class TestConcurrentBindingSave:
    """Regression for the race condition in save_gallery_settings.

    Before the fix: two threads both passed the revision==0 check, then
    raced to write to the same .tmp path — producing either silent overwrite
    (both HTTP 200) or corrupt temp-file content (HTTP 400).

    After the fix: _SETTINGS_LOCK serializes load→check→write, and mkstemp
    gives each thread a unique temp file, so exactly one thread succeeds and
    the other always gets GalleryRevisionConflict.
    """

    def test_concurrent_same_revision_exactly_one_wins(self, settings_file):
        """Two concurrent writers with expected_revision=0: exactly one 200, one 409."""
        successes: list[dict] = []
        conflicts: list[Exception] = []
        other_errors: list[Exception] = []
        # Barrier synchronizes both threads so they hit the lock at the same time,
        # maximising the chance of exposing a missing serialization.
        barrier = threading.Barrier(2)

        def writer(target_id: str, pane_id: str) -> None:
            barrier.wait()
            try:
                result = op_store.save_gallery_settings(
                    {target_id: pane_id}, expected_revision=0)
                successes.append(result)
            except op_store.GalleryRevisionConflict as exc:
                conflicts.append(exc)
            except Exception as exc:  # noqa: BLE001
                other_errors.append(exc)

        t1 = threading.Thread(target=writer, args=("codex", "pane-aaa"))
        t2 = threading.Thread(target=writer, args=("claude", "pane-bbb"))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert not other_errors, f"unexpected errors: {other_errors}"
        assert len(successes) == 1, f"expected 1 success, got {len(successes)}: {successes}"
        assert len(conflicts) == 1, f"expected 1 conflict, got {len(conflicts)}"

        # File must contain valid YAML with exactly the winner's binding and revision=1
        gs = op_store.effective_gallery_settings()
        assert gs["revision"] == 1
        assert len(gs["terminal_bindings"]) == 1
        assert gs["terminal_bindings"] == successes[0]["terminal_bindings"]

    def test_sequential_writes_still_work_after_lock_added(self, settings_file):
        """Sanity-check: sequential writes with correct revision increments succeed."""
        r1 = op_store.save_gallery_settings({"codex": "pane-001"}, expected_revision=0)
        assert r1["revision"] == 1
        r2 = op_store.save_gallery_settings({"codex": "pane-002"}, expected_revision=1)
        assert r2["revision"] == 2
        gs = op_store.effective_gallery_settings()
        assert gs["terminal_bindings"] == {"codex": "pane-002"}
        assert gs["revision"] == 2


# ---------------------------------------------------------------------------
# save_runtime_map: unit tests
# ---------------------------------------------------------------------------

class TestSaveRuntimeMap:
    def test_save_runtime_map_roundtrips(self, settings_file):
        """save_runtime_map persists and effective_gallery_settings returns the map."""
        result = op_store.save_runtime_map({"grok": "codex", "claude": "claude"}, expected_revision=0)
        assert result["revision"] == 1
        assert result["runtime_map"] == {"grok": "codex", "claude": "claude"}
        gs = op_store.effective_gallery_settings()
        assert gs["runtime_map"] == {"grok": "codex", "claude": "claude"}
        assert gs["revision"] == 1

    def test_save_runtime_map_revision_conflict(self, settings_file):
        from operator_settings.store import GalleryRevisionConflict
        with pytest.raises(GalleryRevisionConflict):
            op_store.save_runtime_map({"grok": "codex"}, expected_revision=99)

    def test_save_runtime_map_empty_clears_all(self, settings_file):
        op_store.save_runtime_map({"grok": "codex"}, expected_revision=0)
        op_store.save_runtime_map({}, expected_revision=1)
        gs = op_store.effective_gallery_settings()
        assert gs["runtime_map"] == {}

    def test_save_runtime_map_does_not_clobber_bindings(self, settings_file):
        """Saving runtime_map must preserve existing terminal_bindings."""
        op_store.save_gallery_settings({"codex": "pane-aaa"}, expected_revision=0)
        op_store.save_runtime_map({"grok": "codex"}, expected_revision=1)
        gs = op_store.effective_gallery_settings()
        assert gs["terminal_bindings"] == {"codex": "pane-aaa"}
        assert gs["runtime_map"] == {"grok": "codex"}

    def test_save_gallery_settings_does_not_clobber_runtime_map(self, settings_file):
        """Saving terminal_bindings must preserve existing runtime_map (regression for cross-clobber bug)."""
        op_store.save_runtime_map({"grok": "codex", "opencode": "claude"}, expected_revision=0)
        op_store.save_gallery_settings({"codex": "pane-aaa"}, expected_revision=1)
        gs = op_store.effective_gallery_settings()
        assert gs["runtime_map"] == {"grok": "codex", "opencode": "claude"}
        assert gs["terminal_bindings"] == {"codex": "pane-aaa"}


# ---------------------------------------------------------------------------
# PUT /api/gallery/runtime-map endpoint tests
# ---------------------------------------------------------------------------

class TestRuntimeMapEndpoint:
    def test_put_runtime_map_saves_and_returns(self, settings_file, manifest_env):
        r = _request("PUT", "/api/gallery/runtime-map",
                     json={"revision": 0, "runtime_map": {"grok": "codex", "claude": "claude"}})
        assert r.status_code == 200
        d = r.json()
        assert d["ok"] is True
        assert d["revision"] == 1
        assert d["runtime_map"] == {"grok": "codex", "claude": "claude"}

    def test_put_runtime_map_revision_conflict_returns_409(self, settings_file, manifest_env):
        r = _request("PUT", "/api/gallery/runtime-map",
                     json={"revision": 99, "runtime_map": {}})
        assert r.status_code == 409

    def test_put_runtime_map_rejects_nonexistent_target(self, settings_file, manifest_env):
        """A target_id not in the saved manifest must be rejected."""
        r = _request("PUT", "/api/gallery/runtime-map",
                     json={"revision": 0, "runtime_map": {"grok": "ghost-target"}})
        assert r.status_code == 400
        assert "ghost-target" in r.json()["error"]

    def test_put_runtime_map_rejects_extra_keys(self, settings_file, manifest_env):
        r = _request("PUT", "/api/gallery/runtime-map",
                     json={"revision": 0, "runtime_map": {}, "extra": "bad"})
        assert r.status_code == 400

    def test_put_runtime_map_empty_clears(self, settings_file, manifest_env):
        _request("PUT", "/api/gallery/runtime-map",
                 json={"revision": 0, "runtime_map": {"grok": "codex"}})
        r = _request("PUT", "/api/gallery/runtime-map",
                     json={"revision": 1, "runtime_map": {}})
        assert r.status_code == 200
        assert r.json()["runtime_map"] == {}

    def test_get_bindings_includes_runtime_map(self, settings_file, manifest_env, monkeypatch):
        """GET /api/gallery/bindings must include runtime_map field."""
        import observatory.holo_terminal as ht
        monkeypatch.setattr(ht, "list_panes_rich", lambda: [])
        op_store.save_runtime_map({"opencode": "codex"}, expected_revision=0)
        r = _request("GET", "/api/gallery/bindings")
        assert r.status_code == 200
        d = r.json()
        assert "runtime_map" in d
        assert d["runtime_map"] == {"opencode": "codex"}
