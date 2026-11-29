"""api.gallery — the Gallery editor's WRITE surface, unified.

Moved verbatim out of ``app.py`` (A2, architecture refactor), where these ~25
routes lived split across two distant clusters (``~4243-4464`` and
``~5356-5615``) purely by append-order. Mount with::

    from api.gallery import gallery_router, _gallery_holochat_avatars
    app.include_router(gallery_router)

This module has ZERO app-local state refs (no ``_board``/``_pane_state``/
``templates``/``_tasks``): every handler only calls into ``gallery_store``/
``operator_settings`` (sibling packages, never scanned by the read-only
self-check) and ``observatory.holo_terminal``, exactly as the routes did
in app.py. NONE of these handlers performs a filesystem mutation itself —
lazy imports so a missing/broken gallery_store can never abort startup.
"""
from __future__ import annotations

import asyncio
import logging
import os

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from observatory import holo_terminal
from runtime.security_headers import inert_file_headers

log = logging.getLogger("agent_observatory")

gallery_router = APIRouter()


async def _gallery_holochat_avatars() -> dict:
    try:
        from head_animator import heads as head_catalog
        return await asyncio.to_thread(head_catalog.load_head_catalog)
    except Exception as exc:  # noqa: BLE001
        log.warning("HoloChat avatar catalog failed (%s)", exc)
        return {
            "ok": False,
            "section_title": "HoloChat Avatars",
            "catalog_root": "head_animator/heads",
            "targets": [],
            "heads": [],
            "errors": [{"error": str(exc)}],
        }


@gallery_router.get("/api/gallery/state")
async def api_gallery_state():
    """Schema-v2 media sets, target assignments, pending preview, and inbox."""
    try:
        from gallery_store import store as gstore
        state = await asyncio.to_thread(gstore.describe_v2)
        return JSONResponse(state)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/gallery/state failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc), "sets": {},
                             "bot_targets": {}, "inbox": []},
                            status_code=200)


def _finished_photos() -> dict:
    """``{kind: {photo_url, target_id, fallback_from}}`` — every spawnable agent kind's
    LOCKED·FINISHED gallery PHOTO, read-only.

    Reuses the ONE existing per-agent media lookup (``gallery_store.target_id_for_runtime`` ->
    ``resolved_media(target, "finished")``, the same pair ``/api/terminals`` and the crew roster
    resolve a live pane's avatar with) — never a second avatar pipeline, and never a second copy
    of the asset paths. The kind list is derived from the spawn-button table
    (``config.AGENT_ARGV`` minus the shell/editor entries), so a new ``+ Agent`` button appears
    here automatically. ``photo_url`` is ``None`` when that kind's target has no finished photo —
    the caller shows its neutral placeholder, never a broken image."""
    from observatory import config
    from gallery_store import store as gstore
    shells = set(getattr(config, "_SHELL_ARGV", {}) or {})
    kinds = [k for k in getattr(config, "AGENT_ARGV", {}) if k not in shells]
    out: dict = {}
    for kind in kinds:
        try:
            target_id = gstore.target_id_for_runtime(kind, kind)
            media = gstore.resolved_media(target_id, "finished")
            out[kind] = {"photo_url": media.get("photo_url"), "target_id": target_id,
                         "fallback_from": media.get("fallback_from")}
        except Exception as exc:  # noqa: BLE001 — one broken target never blanks the rest
            log.warning("finished photo for %s failed (%s)", kind, exc)
            out[kind] = {"photo_url": None, "target_id": None, "fallback_from": None}
    return out


@gallery_router.get("/api/gallery/finished_photos")
async def api_gallery_finished_photos():
    """Read-only: each agent kind's LOCKED·FINISHED photo url, for a STATIC row thumbnail
    (the Closed Sessions list). ``{ok, kinds: [...], photos: {kind: {photo_url, target_id,
    fallback_from}}}``. Photos only — no video/animation is resolved here."""
    try:
        photos = await asyncio.to_thread(_finished_photos)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/gallery/finished_photos failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc), "kinds": [], "photos": {}},
                            status_code=200)
    return JSONResponse({"ok": True, "kinds": list(photos), "photos": photos})


@gallery_router.get("/api/gallery/holochat-avatars")
async def api_gallery_holochat_avatars():
    """Read-only HoloChat avatar catalog for the Gallery page."""
    return JSONResponse(await _gallery_holochat_avatars())


@gallery_router.post("/api/gallery/inbox")
async def api_gallery_inbox_add(request: Request, name: str = ""):
    """Add a dropped/downloaded file to the inbox. Body is the RAW file bytes
    (dependency-free upload); ``?name=`` carries the original filename."""
    try:
        from gallery_store import store as gstore
        from api.upload_body import read_capped
        # cap the READ at the limit for this file type (12 MB PNG / 40 MB video), not after it
        limit = gstore.PHOTO_MAX_BYTES if name.lower().endswith(".png") else gstore.VIDEO_MAX_BYTES
        data = await read_capped(request, limit)
        res = await asyncio.to_thread(gstore.inbox_add_v2, data, name)
        return JSONResponse(res)
    except Exception as exc:  # noqa: BLE001  (validation errors -> 400)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@gallery_router.delete("/api/gallery/inbox/{name:path}")
async def api_gallery_inbox_delete(name: str):
    try:
        from gallery_store import store as gstore
        fn = gstore.inbox_delete_v2 if name.startswith("media-") else gstore.inbox_delete
        return JSONResponse(await asyncio.to_thread(fn, name))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@gallery_router.get("/api/gallery/inbox/{inbox_id}/content")
async def api_gallery_inbox_content(inbox_id: str):
    """Preview validated inbox media without exposing the data directory as static."""
    try:
        from gallery_store import store as gstore
        path, media_type = await asyncio.to_thread(gstore.inbox_content_v2, inbox_id)
        # a dropped/downloaded file served from the dashboard origin: inert, like every other
        # operator/agent file (runtime/security_headers.py — security audit 2026-11-14, item 1)
        return FileResponse(path, media_type=media_type,
                            headers={"Cache-Control": "no-store", **inert_file_headers(media_type)})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)


@gallery_router.post("/api/gallery/sets")
async def api_gallery_create_set(request: Request):
    try:
        from gallery_store import store as gstore
        b = await request.json()
        return JSONResponse(await asyncio.to_thread(
            gstore.create_set_v2, b.get("label", ""), int(b.get("revision", -1))))
    except Exception as exc:  # noqa: BLE001
        status = 409 if exc.__class__.__name__ == "RevisionConflict" else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


@gallery_router.post("/api/gallery/sets/{set_id}/stage")
async def api_gallery_set_stage(set_id: str, request: Request):
    try:
        from gallery_store import store as gstore
        b = await request.json()
        if b.get("source_set_id"):
            result = await asyncio.to_thread(
                gstore.stage_slot_copy_v2, set_id, b.get("status", ""), b.get("kind", ""),
                b.get("source_set_id", ""), b.get("source_status", ""),
                int(b.get("revision", -1)))
        else:
            result = await asyncio.to_thread(
                gstore.stage_slot_v2, set_id, b.get("status", ""), b.get("kind", ""),
                b.get("inbox_id", ""), int(b.get("revision", -1)))
        return JSONResponse(result)
    except Exception as exc:  # noqa: BLE001
        status = 409 if exc.__class__.__name__ == "RevisionConflict" else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


@gallery_router.post("/api/gallery/sets/{set_id}/commit")
async def api_gallery_set_commit(set_id: str, request: Request):
    try:
        from gallery_store import store as gstore
        b = await request.json()
        return JSONResponse(await asyncio.to_thread(
            gstore.commit_set_v2, set_id, int(b.get("revision", -1))))
    except Exception as exc:  # noqa: BLE001
        status = 409 if exc.__class__.__name__ == "RevisionConflict" else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


@gallery_router.post("/api/gallery/assignments/stage")
async def api_gallery_assignment_stage(request: Request):
    try:
        from gallery_store import store as gstore
        b = await request.json()
        return JSONResponse(await asyncio.to_thread(
            gstore.stage_assignment_v2, b.get("target_id", ""), b.get("set_id", ""),
            int(b.get("revision", -1))))
    except Exception as exc:  # noqa: BLE001
        status = 409 if exc.__class__.__name__ == "RevisionConflict" else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


def _referenced_targets() -> set:
    """Target ids a terminal binding or a runtime chip points at (read-only)."""
    from operator_settings import store as _ops
    gallery = _ops.effective_gallery_settings()
    return set(gallery["terminal_bindings"]) | set((gallery.get("runtime_map") or {}).values())


@gallery_router.post("/api/gallery/assignments/commit")
async def api_gallery_assignment_commit(request: Request):
    try:
        from gallery_store import store as gstore
        b = await request.json()
        return JSONResponse(await asyncio.to_thread(
            gstore.commit_assignments_v2, int(b.get("revision", -1)), _referenced_targets))
    except Exception as exc:  # noqa: BLE001
        status = 409 if exc.__class__.__name__ == "RevisionConflict" else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


@gallery_router.post("/api/gallery/sets/{set_id}/discard")
async def api_gallery_set_discard(set_id: str, request: Request):
    """Discard the staged changes of one media set only (the per-set Cancel)."""
    try:
        from gallery_store import store as gstore
        b = await request.json()
        return JSONResponse(await asyncio.to_thread(
            gstore.discard_set_v2, set_id, int(b.get("revision", -1))))
    except Exception as exc:  # noqa: BLE001
        status = 409 if exc.__class__.__name__ == "RevisionConflict" else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


@gallery_router.post("/api/gallery/discard-all")
async def api_gallery_discard_all():
    try:
        from gallery_store import store as gstore
        return JSONResponse(await asyncio.to_thread(gstore.discard_v2))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@gallery_router.post("/api/gallery/import/scan")
async def api_gallery_import_scan():
    try:
        from gallery_store import importer
        return JSONResponse(await asyncio.to_thread(importer.scan_source, importer.SOURCE_ROOT))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@gallery_router.post("/api/gallery/import/commit")
async def api_gallery_import_commit(request: Request):
    try:
        from gallery_store import importer
        b = await request.json()
        selections = b.get("pair_selections") if isinstance(b, dict) else None
        result = await asyncio.to_thread(
            importer.import_media_sets, importer.SOURCE_ROOT,
            approve_audio_strip=bool(b.get("approve_audio_strip", False)),
            pair_selections=selections,
        )
        return JSONResponse(result)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@gallery_router.post("/api/gallery/stage")
async def api_gallery_stage(request: Request):
    """Stage an inbox item for a slot (pending; live slot unchanged until save)."""
    try:
        from gallery_store import store as gstore
        b = await request.json()
        res = await asyncio.to_thread(
            gstore.stage, b.get("provider", ""), b.get("state", ""),
            b.get("kind", ""), b.get("source", ""))
        return JSONResponse(res)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@gallery_router.post("/api/gallery/commit")
async def api_gallery_commit(request: Request):
    """SAVE one staged slot — the only call that changes what the Gallery shows."""
    try:
        from gallery_store import store as gstore
        b = await request.json()
        res = await asyncio.to_thread(
            gstore.commit, b.get("provider", ""), b.get("state", ""), b.get("kind", ""))
        return JSONResponse(res)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@gallery_router.post("/api/gallery/commit_all")
async def api_gallery_commit_all():
    try:
        from gallery_store import store as gstore
        return JSONResponse(await asyncio.to_thread(gstore.commit_all))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@gallery_router.post("/api/gallery/discard")
async def api_gallery_discard(request: Request):
    try:
        from gallery_store import store as gstore
        b = await request.json()
        if b.get("provider"):
            res = await asyncio.to_thread(
                gstore.discard, b.get("provider", ""), b.get("state", ""), b.get("kind", ""))
        else:
            res = await asyncio.to_thread(gstore.discard_v2)
        return JSONResponse(res)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@gallery_router.post("/api/gallery/export")
async def api_gallery_export(request: Request):
    """Copy a live slot's current media back into the inbox (slot -> Downloads)."""
    try:
        from gallery_store import store as gstore
        b = await request.json()
        res = await asyncio.to_thread(
            gstore.export_to_inbox, b.get("provider", ""), b.get("state", ""),
            b.get("kind", ""))
        return JSONResponse(res)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@gallery_router.get("/api/gallery/bindings")
async def api_gallery_bindings_get():
    """Return current terminal bindings, live terminals enriched with resolution, and stale IDs."""
    def _build():
        from gallery_store import store as gstore
        from operator_settings import store as _ops
        try:
            gallery = _ops.effective_gallery_settings()
        except Exception:
            gallery = {"revision": 0, "terminal_bindings": {}, "runtime_map": {}}
        bindings = gallery["terminal_bindings"]
        revision = gallery["revision"]
        runtime_map = gallery.get("runtime_map", {})
        try:
            # list_panes_rich keeps EXITED panes on purpose (dead=True); a dead pane is not a live
            # target — leaving it in made it selectable, accepted on save and never marked stale.
            panes = [p for p in holo_terminal.list_panes_rich() if not p.get("dead")]
        except Exception:
            panes = []
        live_pane_ids = {p.get("pane_id") or p.get("addr") for p in panes if p.get("pane_id") or p.get("addr")}
        # Build terminal list for UI selection
        terminals = []
        for p in panes:
            pid = p.get("pane_id") or p.get("addr") or ""
            if not pid:
                continue
            target_id, source = gstore.target_for_terminal(
                pid, p.get("command", ""), p.get("agent_kind", ""), bindings)
            explicit_target = next((tid for tid, bpid in bindings.items() if bpid == pid), None)
            cwd = p.get("cwd") or p.get("current_path") or ""
            cwd_base = os.path.basename(cwd.rstrip("/")) if cwd else ""
            terminals.append({
                "pane_id": pid,
                "command": p.get("command", ""),
                "agent_kind": p.get("agent_kind", ""),
                "label": p.get("label") or p.get("command", ""),
                "cwd": cwd,
                "cwd_base": cwd_base,
                "alive": True,
                "explicit_target_id": explicit_target,
                "resolved_target_id": target_id,
                "resolution_source": source,
            })
        # Stale bindings: bound pane IDs that are not in live_pane_ids
        stale = []
        for target_id, pane_id in bindings.items():
            if pane_id not in live_pane_ids:
                stale.append({"target_id": target_id, "pane_id": pane_id})
        return {
            "ok": True,
            "revision": revision,
            "bindings": bindings,
            "runtime_map": runtime_map,
            "terminals": terminals,
            "stale": stale,
        }
    try:
        return JSONResponse(await asyncio.to_thread(_build))
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/gallery/bindings GET failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@gallery_router.put("/api/gallery/bindings")
async def api_gallery_bindings_put(request: Request):
    """Save terminal bindings to operator_settings.yaml.

    Validates: revision, target IDs exist in saved manifest, syntactic safety,
    no duplicate pane IDs, every new pane ID is currently live, stale unchanged bindings allowed.
    """
    def _validate_and_save(body):
        from gallery_store import store as gstore
        from gallery_store import manifest as gmanifest
        from operator_settings import store as _ops
        if not isinstance(body, dict):
            raise ValueError("request body must be a JSON object")
        # Reject unexpected fields — this route must never be a generic settings sink
        _ALLOWED_KEYS = {"revision", "bindings"}
        unknown = set(body) - _ALLOWED_KEYS
        if unknown:
            raise ValueError(
                f"unexpected fields in request body: {sorted(unknown)!r}; "
                "PUT /api/gallery/bindings only accepts 'revision' and 'bindings'")
        revision = body.get("revision")
        if not isinstance(revision, int) or isinstance(revision, bool):
            raise ValueError("revision must be an integer")
        new_bindings = body.get("bindings")
        if new_bindings is None:
            new_bindings = {}
        if not isinstance(new_bindings, dict):
            raise ValueError("bindings must be a mapping")
        # Load the SAVED manifest (not pending) to verify target IDs
        saved_manifest = gmanifest.read(create=True)
        known_targets = set(saved_manifest["bot_targets"])
        # Load current bindings to allow stale pass-through
        current_gallery = _ops.effective_gallery_settings()
        current_bindings = current_gallery["terminal_bindings"]
        # Get live pane IDs
        try:
            panes = [p for p in holo_terminal.list_panes_rich() if not p.get("dead")]
            live_pane_ids = {p.get("pane_id") or p.get("addr")
                             for p in panes if (p.get("pane_id") or p.get("addr"))}
        except Exception:
            live_pane_ids = set()
        seen_panes: set = set()
        clean: dict = {}
        for target_id, pane_id in new_bindings.items():
            # validate target exists in saved manifest. An UNCHANGED binding to a target that has
            # since been removed is dropped instead: the page always re-sends the whole mapping, so
            # one stale entry used to make every later save fail (GAL-02).
            if target_id not in known_targets:
                if current_bindings.get(target_id) == pane_id:
                    continue
                raise ValueError(f"target {target_id!r} does not exist in the saved manifest")
            if pane_id in seen_panes:
                raise ValueError(f"duplicate pane_id {pane_id!r}")
            seen_panes.add(pane_id)
            # A pane ID that was already bound (stale) may remain unchanged
            is_stale_unchanged = (current_bindings.get(target_id) == pane_id
                                   and pane_id not in live_pane_ids)
            if not is_stale_unchanged and pane_id not in live_pane_ids:
                raise ValueError(
                    f"pane_id {pane_id!r} is not currently live; "
                    "only pre-existing stale bindings may be kept")
            clean[target_id] = pane_id
        result = _ops.save_gallery_settings(clean, revision)
        return {
            "ok": True,
            "revision": result["revision"],
            "bindings": result["terminal_bindings"],
            "path": str(_ops.settings_path()),
        }
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    try:
        result = await asyncio.to_thread(_locked_validate_and_save, _validate_and_save, body)
        return JSONResponse(result)
    except Exception as exc:  # noqa: BLE001
        from operator_settings.store import GalleryRevisionConflict
        status = 409 if isinstance(exc, GalleryRevisionConflict) else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


def _locked_validate_and_save(fn, body):
    """Check targets against the saved manifest and save the YAML as one step: a target commit
    cannot remove a target between the check and the save (GAL-02). Lock order is always the
    manifest lock, then operator_settings' own lock inside the save."""
    from gallery_store import manifest as gmanifest
    with gmanifest.MANIFEST_LOCK:
        return fn(body)


@gallery_router.put("/api/gallery/runtime-map")
async def api_gallery_runtime_map_put(request: Request):
    """Save which runtimes auto-target each bot card (machine-local YAML, not the manifest)."""
    def _validate_and_save(body):
        from operator_settings import store as _ops
        from gallery_store import manifest as gmanifest
        if not isinstance(body, dict):
            raise ValueError("request body must be a JSON object")
        _ALLOWED_KEYS = {"revision", "runtime_map"}
        unknown = set(body) - _ALLOWED_KEYS
        if unknown:
            raise ValueError(
                f"unexpected fields: {sorted(unknown)!r}; "
                "PUT /api/gallery/runtime-map only accepts 'revision' and 'runtime_map'")
        revision = body.get("revision")
        if not isinstance(revision, int) or isinstance(revision, bool):
            raise ValueError("revision must be an integer")
        runtime_map = body.get("runtime_map")
        if runtime_map is None:
            runtime_map = {}
        if not isinstance(runtime_map, dict):
            raise ValueError("runtime_map must be a mapping")
        known_targets = set(gmanifest.read(create=True)["bot_targets"])
        current_map = _ops.effective_gallery_settings().get("runtime_map") or {}
        clean_map = {}
        for runtime, target_id in runtime_map.items():
            if target_id not in known_targets:
                # an unchanged entry for a removed target is dropped, not fatal (GAL-02)
                if current_map.get(runtime) == target_id:
                    continue
                raise ValueError(f"target {target_id!r} does not exist in the saved manifest")
            clean_map[runtime] = target_id
        result = _ops.save_runtime_map(clean_map, revision)
        return {"ok": True, "revision": result["revision"], "runtime_map": result["runtime_map"]}
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    try:
        result = await asyncio.to_thread(_locked_validate_and_save, _validate_and_save, body)
        return JSONResponse(result)
    except Exception as exc:  # noqa: BLE001
        from operator_settings.store import GalleryRevisionConflict
        status = 409 if isinstance(exc, GalleryRevisionConflict) else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


@gallery_router.post("/api/gallery/targets")
async def api_gallery_targets_create(request: Request):
    """Stage creation of a new bot target with a generated slug ID."""
    try:
        from gallery_store import store as gstore
        b = await request.json()
        result = await asyncio.to_thread(
            gstore.create_target_v2,
            b.get("label", ""), b.get("set_id", ""), int(b.get("revision", -1)))
        return JSONResponse(result)
    except Exception as exc:  # noqa: BLE001
        status = 409 if exc.__class__.__name__ == "RevisionConflict" else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


@gallery_router.patch("/api/gallery/targets/{target_id}")
async def api_gallery_targets_patch(target_id: str, request: Request):
    """Stage a label rename or set assignment for an existing target."""
    try:
        from gallery_store import store as gstore
        b = await request.json()
        revision = int(b.get("revision", -1))
        results = []
        if "label" in b:
            results.append(await asyncio.to_thread(
                gstore.stage_target_rename_v2, target_id, b["label"], revision))
            if "set_id" in b:
                from gallery_store import manifest as gmanifest
                pending = gmanifest.read_pending()
                if pending:
                    revision = pending["revision"]
        if "set_id" in b:
            results.append(await asyncio.to_thread(
                gstore.stage_target_set_v2, target_id, b["set_id"], revision))
        if not results:
            return JSONResponse({"ok": False, "error": "no fields to update"}, status_code=400)
        return JSONResponse(results[-1])
    except Exception as exc:  # noqa: BLE001
        status = 409 if exc.__class__.__name__ == "RevisionConflict" else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


@gallery_router.delete("/api/gallery/targets/{target_id}")
async def api_gallery_targets_delete(target_id: str, request: Request):
    """Stage deletion of a bot target (refused if it has a YAML terminal binding)."""
    try:
        b = await request.json()
    except Exception:
        b = {}
    revision = int(b.get("revision", -1)) if isinstance(b, dict) else -1

    def _delete():
        from gallery_store import store as gstore
        from operator_settings import store as _ops
        gallery = _ops.effective_gallery_settings()
        bound_targets = set(gallery["terminal_bindings"].keys())
        return gstore.stage_target_delete_v2(target_id, revision, bound_targets,
                                             gallery.get("runtime_map") or {})

    try:
        result = await asyncio.to_thread(_delete)
        return JSONResponse(result)
    except Exception as exc:  # noqa: BLE001
        status = 409 if exc.__class__.__name__ == "RevisionConflict" else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


@gallery_router.post("/api/gallery/targets/commit")
async def api_gallery_targets_commit(request: Request):
    """Commit all staged target changes (creates, renames, deletions, set assignments)."""
    try:
        from gallery_store import store as gstore
        b = await request.json()
        # the references are read INSIDE the store's manifest lock (callable), not before it
        result = await asyncio.to_thread(
            gstore.commit_targets_v2, int(b.get("revision", -1)), _referenced_targets)
        return JSONResponse(result)
    except Exception as exc:  # noqa: BLE001
        status = 409 if exc.__class__.__name__ == "RevisionConflict" else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)
