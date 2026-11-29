"""Focused tests for dynamic bot target operations:
- create_target_v2, stage_target_rename_v2, stage_target_set_v2,
  stage_target_delete_v2, commit_targets_v2
- /api/gallery/targets endpoints
"""
from __future__ import annotations

import asyncio
import importlib
import json

import httpx
import pytest

from gallery_store import manifest, store
from gallery_store.model import empty_manifest, empty_set, STATUSES


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

def _complete_set_data(set_id: str = "robot-01") -> dict:
    s = empty_set("Robot 1")
    for status in STATUSES:
        s["slots"][status]["photo"] = {
            "path": f"{set_id}/{status}.png", "sha256": "a" * 64, "bytes": 10,
            "width": 480, "height": 480, "media_type": "image/png",
            "imported_at": "2026-06-20T00:00:00Z",
        }
    return s


@pytest.fixture()
def menv(tmp_path, monkeypatch):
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
    })
    base["sets"]["robot-01"] = _complete_set_data("robot-01")
    manifest.write(base, expected_revision=None, bump=False)
    return data, library


def _request(method, path, **kwargs):
    app = importlib.import_module("app").app

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(go())


# ---------------------------------------------------------------------------
# Unit-level tests for store functions
# ---------------------------------------------------------------------------

class TestCreateTargetV2:
    def test_creates_with_slug_id(self, menv):
        result = store.create_target_v2("New Bot", "robot-01", expected_revision=0)
        assert result["ok"] is True
        assert result["target_id"] == "new-bot"
        assert result["label"] == "New Bot"

    def test_collision_appends_suffix(self, menv):
        store.create_target_v2("New Bot", "robot-01", expected_revision=0)
        result = store.create_target_v2("New Bot", "robot-01", expected_revision=0)
        assert result["target_id"] == "new-bot-2"

    def test_requires_existing_complete_set(self, menv):
        from gallery_store.store import GalleryError
        # "empty-set" has no photos
        data = manifest.read()
        data["sets"]["empty-set"] = empty_set("Empty Set")
        manifest.write(data, expected_revision=None, bump=False)
        with pytest.raises(GalleryError, match="incomplete"):
            store.create_target_v2("Bad Bot", "empty-set", expected_revision=0)

    def test_label_required(self, menv):
        from gallery_store.store import GalleryError
        with pytest.raises(GalleryError, match="label"):
            store.create_target_v2("", "robot-01", expected_revision=0)

    def test_label_length_bounded(self, menv):
        from gallery_store.store import GalleryError
        with pytest.raises(GalleryError):
            store.create_target_v2("x" * 81, "robot-01", expected_revision=0)

    def test_staged_target_invisible_until_committed(self, menv):
        store.create_target_v2("Staged Bot", "robot-01", expected_revision=0)
        saved = manifest.read()
        # Not yet in saved manifest
        assert "staged-bot" not in saved["bot_targets"]
        # But in pending
        pending = manifest.read_pending()
        assert pending and "staged-bot" in pending["bot_targets"]

    def test_revision_conflict_rejected(self, menv):
        from gallery_store.model import RevisionConflict
        with pytest.raises(RevisionConflict):
            store.create_target_v2("X Bot", "robot-01", expected_revision=99)


class TestStageTargetRenameV2:
    def test_rename_preserves_target_id(self, menv):
        result = store.stage_target_rename_v2("codex", "Azure Bot Renamed", expected_revision=0)
        assert result["ok"] is True
        assert result["target_id"] == "codex"
        assert result["label"] == "Azure Bot Renamed"
        # ID stays the same in pending
        pending = manifest.read_pending()
        assert pending and "codex" in pending["bot_targets"]
        assert pending["bot_targets"]["codex"]["label"] == "Azure Bot Renamed"

    def test_rename_nonexistent_target_rejected(self, menv):
        from gallery_store.store import GalleryError
        with pytest.raises(GalleryError):
            store.stage_target_rename_v2("nonexistent", "X", expected_revision=0)


class TestStageTargetDeleteV2:
    def test_unbound_deletion_succeeds(self, menv):
        # claude is not bound
        result = store.stage_target_delete_v2("claude", expected_revision=0, bound_pane_ids=set())
        assert result["ok"] is True
        assert result["target_id"] == "claude"
        pending = manifest.read_pending()
        assert pending and "claude" not in pending["bot_targets"]

    def test_last_target_deletion_refused(self, menv):
        """Cannot delete when only one target would remain after deletion."""
        from gallery_store.store import GalleryError
        # Remove claude first, then try to remove codex
        store.stage_target_delete_v2("claude", expected_revision=0, bound_pane_ids=set())
        store.commit_targets_v2(expected_revision=0)
        with pytest.raises(GalleryError, match="last"):
            store.stage_target_delete_v2("codex", expected_revision=1, bound_pane_ids=set())

    def test_bound_target_deletion_refused(self, menv):
        from gallery_store.store import GalleryError
        with pytest.raises(GalleryError, match="binding"):
            store.stage_target_delete_v2("codex", expected_revision=0,
                                          bound_pane_ids={"codex"})

    def test_deletion_does_not_delete_media_set(self, menv):
        store.stage_target_delete_v2("claude", expected_revision=0, bound_pane_ids=set())
        store.commit_targets_v2(expected_revision=0)
        saved = manifest.read()
        # Media set must still be there
        assert "robot-01" in saved["sets"]

    def test_nonexistent_target_rejected(self, menv):
        from gallery_store.store import GalleryError
        with pytest.raises(GalleryError):
            store.stage_target_delete_v2("nonexistent", expected_revision=0, bound_pane_ids=set())


class TestCommitTargetsV2:
    def test_commit_persists_target(self, menv):
        store.create_target_v2("Committed Bot", "robot-01", expected_revision=0)
        result = store.commit_targets_v2(expected_revision=0)
        assert result["ok"] is True
        saved = manifest.read()
        assert "committed-bot" in saved["bot_targets"]

    def test_nothing_staged_raises(self, menv):
        from gallery_store.store import GalleryError
        with pytest.raises(GalleryError, match="staged"):
            store.commit_targets_v2(expected_revision=0)

    def test_revision_conflict_rejected(self, menv):
        from gallery_store.model import RevisionConflict
        store.create_target_v2("X Bot", "robot-01", expected_revision=0)
        with pytest.raises(RevisionConflict):
            store.commit_targets_v2(expected_revision=99)


# ---------------------------------------------------------------------------
# API endpoint tests
# ---------------------------------------------------------------------------

class TestTargetsAPI:
    def test_create_target_endpoint(self, menv):
        r = _request("POST", "/api/gallery/targets",
                     json={"label": "API Bot", "set_id": "robot-01", "revision": 0})
        assert r.status_code == 200
        d = r.json()
        assert d["ok"] and d["target_id"] == "api-bot"

    def test_create_then_commit(self, menv):
        _request("POST", "/api/gallery/targets",
                 json={"label": "API Bot", "set_id": "robot-01", "revision": 0})
        r = _request("POST", "/api/gallery/targets/commit", json={"revision": 0})
        assert r.status_code == 200
        assert r.json()["ok"] is True
        saved = manifest.read()
        assert "api-bot" in saved["bot_targets"]

    def test_patch_rename(self, menv):
        r = _request("PATCH", "/api/gallery/targets/codex",
                     json={"label": "Azure Bot v2", "revision": 0})
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_delete_endpoint_stages(self, menv, monkeypatch):
        from operator_settings import store as op_store
        monkeypatch.setattr(op_store, "effective_gallery_settings",
                             lambda: {"revision": 0, "terminal_bindings": {}})
        r = _request("DELETE", "/api/gallery/targets/claude", json={"revision": 0})
        assert r.status_code == 200
        assert r.json()["ok"] is True
        # staged, not yet committed
        pending = manifest.read_pending()
        assert pending and "claude" not in pending["bot_targets"]

    def test_delete_bound_target_returns_400(self, menv, monkeypatch):
        from operator_settings import store as op_store
        monkeypatch.setattr(op_store, "effective_gallery_settings",
                             lambda: {"revision": 0, "terminal_bindings": {"codex": "somepane"}})
        r = _request("DELETE", "/api/gallery/targets/codex", json={"revision": 0})
        assert r.status_code == 400

    def test_commit_endpoint(self, menv):
        _request("POST", "/api/gallery/targets",
                 json={"label": "Final Bot", "set_id": "robot-01", "revision": 0})
        r = _request("POST", "/api/gallery/targets/commit", json={"revision": 0})
        assert r.status_code == 200
        d = r.json()
        assert d["ok"] and "final-bot" in d["bot_targets"]

    def test_manifest_conflict_returns_409(self, menv):
        r = _request("POST", "/api/gallery/targets",
                     json={"label": "Bot", "set_id": "robot-01", "revision": 99})
        assert r.status_code == 409

    def test_assignments_commit_is_compatibility_alias(self, menv):
        """The old /api/gallery/assignments/commit endpoint still works."""
        # Stage an assignment
        _request("POST", "/api/gallery/assignments/stage",
                 json={"target_id": "codex", "set_id": "robot-01", "revision": 0})
        r = _request("POST", "/api/gallery/assignments/commit", json={"revision": 0})
        assert r.status_code == 200
        assert r.json()["ok"] is True


# ---------------------------------------------------------------------------
# Regression tests for GPT auditor findings
# ---------------------------------------------------------------------------

class TestRegressionFixes:
    """Regression coverage for all six auditor findings."""

    def test_find1_commit_targets_does_not_persist_inbox_id(self, menv):
        """Finding 1: commit_targets_v2 must NEVER write _inbox_id into the saved manifest."""
        import copy as _copy
        saved = manifest.read()
        pending_data = _copy.deepcopy(saved)
        # Stage a new target alongside an un-materialized media edit
        pending_data["bot_targets"]["staged-bot"] = {"label": "Staged Bot", "set_id": None}
        pending_data["sets"]["robot-01"]["slots"]["working"]["photo"] = {
            "sha256": "b" * 64, "bytes": 200, "width": 480, "height": 480,
            "media_type": "image/png", "imported_at": "2026-06-21T00:00:00Z",
            "path": "robot-01/working.png",
            "_inbox_id": "media-abc123",  # un-materialized — must NOT reach saved manifest
        }
        manifest.stage(pending_data, expected_revision=0)

        result = store.commit_targets_v2(expected_revision=0)
        assert result["ok"] is True
        assert "staged-bot" in result["bot_targets"]

        # Saved manifest must not carry _inbox_id in any slot
        committed = manifest.read()
        working_photo = committed["sets"]["robot-01"]["slots"]["working"]["photo"]
        assert "_inbox_id" not in working_photo
        # The slot retains the original asset hash from the fixture (not the modified one)
        assert working_photo["sha256"] == "a" * 64

    def test_find1_pending_media_restaged_after_commit_targets(self, menv):
        """Finding 1: pending media edits survive commit_targets_v2 as a new pending."""
        import copy as _copy
        saved = manifest.read()
        pending_data = _copy.deepcopy(saved)
        pending_data["bot_targets"]["new-bot"] = {"label": "New Bot", "set_id": None}
        # Inject a media edit that references the inbox (not yet materialized)
        pending_data["sets"]["robot-01"]["slots"]["idle"]["photo"] = {
            "sha256": "c" * 64, "bytes": 300, "width": 480, "height": 480,
            "media_type": "image/png", "imported_at": "2026-06-21T00:00:00Z",
            "path": "robot-01/idle.png",
            "_inbox_id": "media-pending123",
        }
        manifest.stage(pending_data, expected_revision=0)

        store.commit_targets_v2(expected_revision=0)

        # A new pending must exist and carry the un-materialized media edit
        new_pending = manifest.read_pending()
        assert new_pending is not None
        idle_photo = new_pending["sets"]["robot-01"]["slots"]["idle"]["photo"]
        assert idle_photo.get("_inbox_id") == "media-pending123"

    def test_find3_staged_target_absent_from_saved_bot_targets(self, menv):
        """Finding 3: a staged (uncommitted) target appears in bot_targets but not saved_bot_targets."""
        store.create_target_v2("Staged Only", "robot-01", expected_revision=0)
        r = _request("GET", "/api/gallery/state")
        assert r.status_code == 200
        d = r.json()
        # Preview (pending) includes the staged target
        assert "staged-only" in d["bot_targets"]
        # Saved does NOT include the staged target — selector must be disabled for it
        assert "staged-only" not in d["saved_bot_targets"]

    def test_find4_target_add_form_hidden_css_rule_exists(self):
        """Finding 4: .target-add-form[hidden]{display:none} must exist in app.css."""
        import re
        from pathlib import Path
        css_path = Path(__file__).resolve().parents[1] / "static" / "app.css"
        css = css_path.read_text(encoding="utf-8")
        assert ".target-add-form[hidden]" in css, \
            ".target-add-form[hidden] rule missing from app.css"
        assert re.search(
            r"\.target-add-form\[hidden\]\s*\{[^}]*display\s*:\s*none",
            css,
        ), "display:none not found inside .target-add-form[hidden] rule"


class TestHoloChatAvatarGallery:
    def test_catalog_loads_lumencore_assets_and_targets(self):
        from head_animator import heads as head_catalog

        import os
        if not os.path.isdir(os.path.join(head_catalog.HEADS, "lumencore")):
            pytest.skip("the LumenCore head is sold separately and is not installed in this tree")

        catalog = head_catalog.load_head_catalog(["lumencore"])

        assert catalog["section_title"] == "HoloChat Avatars"
        assert [target["label"] for target in catalog["targets"]] == [
            "CLI/coding-agent target",
            "Local-LLM target",
        ]
        assert len(catalog["heads"]) == 1
        lumencore = catalog["heads"][0]
        assert lumencore["id"] == "lumencore"
        assert lumencore["name"] == "LumenCore"
        assert {target["id"] for target in lumencore["selectable_for"]} == {"cli", "local_llm"}
        assert all(target["selectable"] is True for target in lumencore["selectable_for"])
        assert lumencore["assets"]["model"]["label"] == "Default head"   # de-jargoned (2026-07-16 ruling)
        assert lumencore["assets"]["model"]["file"] == "model.glb"
        assert lumencore["assets"]["model"]["exists"] is True
        assert lumencore["assets"]["sleeping"]["file"] == "sleeping.glb"
        assert lumencore["assets"]["sleeping"]["exists"] is True

    def test_target_head_assignment_swaps_defaults(self, tmp_path, monkeypatch):
        from head_animator import heads as head_catalog

        heads_root = tmp_path / "heads"
        heads_root.mkdir()
        for slug in ("lumencore", "sagenode", "placeholder-1"):
            folder = heads_root / slug
            folder.mkdir()
            (folder / "head.json").write_text(json.dumps({
                "name": slug,
                "slug": slug,
                "created": "2026-07-02",
                "model": "model.glb",
                "sleeping": "sleeping.glb",
                "preview": "preview.png",
                "default_status": "idle",
                "placeholder": slug.startswith("placeholder"),
            }), encoding="utf-8")
        monkeypatch.setattr(head_catalog, "HEADS", str(heads_root))
        monkeypatch.setattr(head_catalog, "TARGET_ASSIGNMENTS_FILE", str(heads_root / "target_assignments.json"))

        catalog = head_catalog.set_target_head("cli", "placeholder-1")
        assert catalog["assignments"]["cli"] == "placeholder-1"
        assert catalog["assignments"]["local_llm"] == "sagenode"

        catalog = head_catalog.set_target_head("local_llm", "placeholder-1")
        assert catalog["assignments"]["local_llm"] == "placeholder-1"
        assert catalog["assignments"]["cli"] == "sagenode"

    def test_gcg_gallery_heads_endpoint_includes_holochat_avatar_catalog(self, menv, monkeypatch, tmp_path):
        from head_animator import heads as head_catalog

        import os
        if not all(os.path.isdir(os.path.join(head_catalog.HEADS, h)) for h in ("lumencore", "sagenode")):
            pytest.skip("the LumenCore and SageNode heads are sold separately and not installed here")

        # the shipped defaults, not the operator's own pick: choosing a head in the gallery must not fail this
        monkeypatch.setattr(head_catalog, "TARGET_ASSIGNMENTS_FILE", str(tmp_path / "target_assignments.json"))

        response = _request("GET", "/api/gcg-gallery/heads")
        assert response.status_code == 200
        catalog = response.json()

        assert catalog["section_title"] == "HoloChat Avatars"
        assert catalog["assignments"]["cli"] == "lumencore"
        assert catalog["assignments"]["local_llm"] == "sagenode"
        lumencore = next(head for head in catalog["heads"] if head["id"] == "lumencore")
        assert lumencore["directory"] == "head_animator/heads/lumencore"
        assert lumencore["assets"]["model"]["exists"] is True
        assert lumencore["assets"]["sleeping"]["exists"] is True
        placeholders = [head for head in catalog["heads"] if head.get("placeholder")]
        assert {head["id"] for head in placeholders} >= {"placeholder-1", "placeholder-2"}

    def test_gcg_gallery_page_bootstraps_holochat_avatar_renderer(self, menv):
        response = _request("GET", "/gcg-gallery")
        assert response.status_code == 200
        body = response.text
        assert "window.Observatory.startGcgGallery" in body
        assert "gcg-deck" in body
        assert ">HGC Gallery<" in body

    def test_cli_gallery_page_does_not_bootstrap_holochat_avatar_renderer(self, menv):
        response = _request("GET", "/gallery")
        assert response.status_code == 200
        body = response.text
        assert "window.Observatory.startGallery" in body
        assert "startGcgGallery" not in body

    def test_gcg_gallery_swap_cannot_make_a_head_look_vanished(self):
        """The swap keeps the shelved head visible and preserves its own preview."""
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        js = (root / "static" / "app.js").read_text(encoding="utf-8")

        # replacing an existing preview asks first, and names the real way to change a slot's head
        assert "own preview image?" in js
        assert 'press \\"Set as … default\\" on that head\'s card' in js
        # the swap says where the head that left the slot went
        assert "moved to Swap Placeholders below" in js
        # real heads are listed before the empty placeholder slots
        assert "Number(!!a.placeholder) - Number(!!b.placeholder)" in js

    def test_holochat_avatar_static_contract_exists(self):
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        js = (root / "static" / "app.js").read_text(encoding="utf-8")
        css = (root / "static" / "app.css").read_text(encoding="utf-8")

        assert "startGcgGallery" in js
        assert "/api/gcg-gallery/heads" in js
        # de-jargoned card face (2026-07-16 ruling): insert buttons take their text from the
        # server's asset labels ("Default head"/"Sleeping head") — "mesh" never reaches the user,
        # and the selected-head FACT badge replaced the "Selectable for …" capability chips.
        assert "Insert default mesh" not in js and "Insert sleeping mesh" not in js
        assert "Insert preview image" in js
        assert "Selected as coding agent" in js
        assert "Selectable for " not in js
        assert "Leading Heads" in js
        assert "Swap Placeholders" in js
        assert "Set as " in js
        assert " default" in js
        assert "/api/gcg-gallery/targets/" in js
        assert "CLI/coding-agent head" in js
        assert "Local-LLM head" in js
        assert "Swap with " in js
        assert "holochat-avatar-section" in js
        assert ".holochat-avatar-section" in css
        assert ".gcg-preview-drop" in css
        assert ".gcg-leading-grid" in css
        assert ".gcg-placeholder-grid" in css
        assert ".avatar-asset-chip.ready" in css

    def test_gcg_gallery_is_full_space_hero_split(self):
        """Hologram Hero Split: full-bleed gallery + 2-column cards with a real chamber."""
        import re
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        js = (root / "static" / "app.js").read_text(encoding="utf-8")
        css = (root / "static" / "app.css").read_text(encoding="utf-8")

        rule = re.search(r"\.gcg-gallery\s*\{([^}]*)\}", css)
        assert rule, ".gcg-gallery rule missing from app.css"
        body = rule.group(1)
        assert re.search(r"max-width:\s*none", body), ".gcg-gallery must drop the 1280px cap"
        assert not re.search(r"max-width:\s*1280px", body), ".gcg-gallery still capped at 1280px"
        assert re.search(r"width:\s*100%", body), ".gcg-gallery must be full width"

        # The card must be a 2-column hero split (portrait chamber | telemetry deck).
        card = re.search(r"\.holochat-avatar-card\.gcg-card\s*\{([^}]*)\}", css)
        assert card, ".holochat-avatar-card.gcg-card rule missing"
        assert re.search(r"grid-template-columns:\s*268px\s+minmax\(0,\s*1fr\)", card.group(1))
        assert re.search(r"\.holochat-avatar-card\.gcg-placeholder-card\s*\{[^}]*grid-template-columns:\s*188px\s+minmax\(0,\s*1fr\)", css)

        # headCard builds the split: attributes, chamber left, .gcg-card-body right.
        head_card = js[js.index("function headCard(avatar, options)"):]
        head_card = head_card[:head_card.index("function emptyPlaceholder")]
        assert 'card.setAttribute("data-head", headId(avatar))' in head_card
        assert 'card.setAttribute("data-slot", options.target.id)' in head_card
        assert 'card.appendChild(previewDrop(avatar))' in head_card
        assert 'const body = el("div", "gcg-card-body")' in head_card
        assert "card.appendChild(body)" in head_card
        # every right-column block hangs off body, never directly off card
        assert 'body.appendChild(head)' in head_card
        assert 'body.appendChild(meta)' in head_card
        assert 'body.appendChild(assets)' in head_card
        assert 'body.appendChild(footer)' in head_card

    def test_gcg_gallery_does_not_leak_shared_rules_into_cli_gallery(self):
        """HGC-only styling must stay scoped: the CLI Gallery toolbar owns its own status rules."""
        import re
        from pathlib import Path

        css = (Path(__file__).resolve().parents[1] / "static" / "app.css").read_text(encoding="utf-8")

        # Every Hero-Split status rule is scoped to the HGC deck; an unscoped .gal-v2-status
        # override would change /gallery's toolbar geometry (controls shift when :empty hides).
        assert ".gcg-gallery .gal-v2-status" in css
        assert ".gcg-gallery .gal-v2-status:empty" in css
        assert ".gcg-gallery .gal-v2-status.bad" in css
        assert not re.search(r"^\s*\.gal-v2-status\s*\{[^}]*padding\s*:", css, re.M), "unscoped .gal-v2-status pill rule leaked"

        # Long head names must wrap inside their own card, not paint across neighbours.
        title_strong = re.search(r"\.gcg-gallery \.avatar-title strong\s*\{([^}]*)\}", css)
        assert title_strong, ".gcg-gallery .avatar-title strong rule missing"
        assert "overflow-wrap: anywhere" in title_strong.group(1)

        # The deck scrolls inside a fixed height: the HGC toolbar must not flex-shrink below
        # its 32px controls (vertical clipping below the 760px breakpoint).
        toolbar = re.search(r"\.gallery-v2-toolbar\.gcg-toolbar\s*\{([^}]*)\}", css)
        assert toolbar, ".gallery-v2-toolbar.gcg-toolbar rule missing"
        assert re.search(r"flex:\s*none", toolbar.group(1))
        assert re.search(r"min-height:\s*48px", toolbar.group(1))

    def test_gcg_gallery_geometry_and_aura_in_a_real_browser(self, tmp_path):
        """The cascade decides these, so they are read off a real browser, not the source text."""
        import json
        import re
        import shutil
        import subprocess
        from pathlib import Path

        chrome = shutil.which("google-chrome") or shutil.which("chromium")
        if not chrome:
            pytest.skip("requires a Chrome/Chromium binary")
        css = Path(__file__).resolve().parents[1] / "static" / "app.css"

        def card(key, classes, attrs="", zone="gcg-preview-drop", pill=True):
            button = '<button class="mini-btn gcg-preview-pick">Insert preview image</button>' if pill else ""
            return (f'<article id="{key}" class="holochat-avatar-card gcg-card {classes}" {attrs}>'
                    f'<div class="{zone}">{button}</div><div class="gcg-card-body">body</div></article>')

        leading, spare = "gcg-leading-card", "gcg-placeholder-card"
        page = f"""<!doctype html><html><head><link rel="stylesheet" href="{css.as_uri()}"></head><body>
<div class="holo-deck gcg-gallery">
  <div class="gallery-v2-toolbar gcg-toolbar">
    <span class="gal-v2-status" id="status"></span><button class="btn" id="refresh">Refresh</button>
    <span class="gcg-voice-rule">Engine: kokoro (chosen in Settings or the Station) — each head picks ONE voice of that engine below; no pick = the engine default. <a class="gcg-voice-link" id="link">Settings → HologramChat</a></span>
  </div>
  {card("lumencore_in_llm", leading, 'data-head="lumencore" data-slot="local_llm"')}
  {card("sagenode_in_cli", leading, 'data-head="sagenode" data-slot="cli"')}
  {card("custom_in_llm", leading, 'data-head="custom" data-slot="local_llm"')}
  {card("custom_in_cli", leading, 'data-head="custom" data-slot="cli"')}
  {card("no_head_leading", leading + " gcg-empty-placeholder", 'data-placeholder="true" data-slot="local_llm"',
        "gcg-preview-drop gcg-placeholder-drop", False)}
  {card("spare", spare, 'data-head="custom"')}
  {card("empty_spare", spare + " gcg-empty-placeholder", 'data-placeholder="true"',
        "gcg-preview-drop gcg-placeholder-drop", False)}
</div>
<pre id="out"></pre>
<script>
  const box = (e) => e.getBoundingClientRect();
  const toolbar = () => ({{refresh: box(document.getElementById("refresh")).x, link: box(document.getElementById("link")).x}});
  const out = {{innerWidth: innerWidth, cards: {{}}, pills: [], rest: toolbar()}};
  document.getElementById("status").textContent = "saved Custom Head as local_llm default";
  out.notice = toolbar();
  out.statusX = box(document.getElementById("status")).x;
  out.toolbarBackground = getComputedStyle(document.querySelector(".gcg-toolbar")).backgroundImage;
  document.querySelectorAll(".gcg-card").forEach((c) => {{
    const z = box(c.querySelector(".gcg-preview-drop")), r = box(c);
    out.cards[c.id] = {{accent: getComputedStyle(c).getPropertyValue("--card-accent").trim(),
      w: z.width, h: z.height, centred: Math.abs((z.left + z.right) - (r.left + r.right)) < 1}};
  }});
  document.querySelectorAll(".gcg-preview-pick").forEach((p) => {{
    const range = document.createRange(); range.selectNodeContents(p);
    out.pills.push(range.getClientRects().length);
  }});
  document.getElementById("out").textContent = JSON.stringify(out);
</script></body></html>"""
        fixture = tmp_path / "fixture.html"
        fixture.write_text(page, encoding="utf-8")

        def measure(width):
            run = subprocess.run(
                [chrome, "--headless=new", "--disable-gpu", "--no-sandbox", "--hide-scrollbars",
                 f"--user-data-dir={tmp_path / ('profile%d' % width)}", f"--window-size={width},900",
                 "--dump-dom", fixture.as_uri()],
                capture_output=True, text=True, encoding="utf-8", timeout=120)
            found = re.search(r'<pre id="out">(.*?)</pre>', run.stdout, re.S)
            assert found and found.group(1), f"no measurement from Chrome: {run.stderr[-400:]}"
            result = json.loads(found.group(1).replace("&amp;", "&"))
            assert result["innerWidth"] == width, "the browser did not take the requested width"
            return result

        for width in (1920, 1200):
            got = measure(width)
            cards = got["cards"]
            # A head's signature follows it into any slot; a slot colours only heads without one.
            assert cards["lumencore_in_llm"]["accent"] == "#38bdf8", width
            assert cards["sagenode_in_cli"]["accent"] == "#f59e0b", width
            assert cards["custom_in_llm"]["accent"] == "#f59e0b", width
            assert cards["custom_in_cli"]["accent"] == "#38bdf8", width
            assert cards["empty_spare"]["accent"] == "#64748b", width
            # The chamber keeps its specified size in both layouts, no-head leading card included.
            for key in ("lumencore_in_llm", "no_head_leading"):
                assert (cards[key]["w"], cards[key]["h"]) == (268, 268), (width, key)
            for key in ("spare", "empty_spare"):
                assert (cards[key]["w"], cards[key]["h"]) == (188, 214), (width, key)
            if width == 1200:
                assert all(c["centred"] for c in cards.values()), "single-column chamber must be centred"
            # The pill is one line of text; the notice sits right of Refresh and moves nothing.
            assert got["pills"] and set(got["pills"]) == {1}, (width, got["pills"])
            assert got["notice"] == got["rest"], (width, got["rest"], got["notice"])
            assert got["statusX"] > got["rest"]["refresh"], width
            # Sticky over scrolling cards: the fill must be opaque.
            assert got["toolbarBackground"].startswith("linear-gradient"), width
            assert "rgba" not in got["toolbarBackground"], width
