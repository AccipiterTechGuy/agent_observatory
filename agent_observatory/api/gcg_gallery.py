"""api.gcg_gallery — the HologramChat/GCG avatar HEAD catalog and its assets.

Moved verbatim out of ``app.py`` (A8, architecture refactor), which re-exports
``_HEADS_DIR``, ``_HEAD_SLUG_RE`` and the ``_head_*``/``_safe_head_asset`` helpers so
those names stay reachable under their original ``app.<name>`` spelling. Mount with::

    from api.gcg_gallery import gcg_gallery_router
    app.include_router(gcg_gallery_router)

The one category here is a HEAD — a LumenCore avatar living in
``head_animator/heads/<slug>/`` as ``head.json`` plus its meshes and preview image:

  * ``GET  /api/gcg-gallery/heads``                         — the read-only catalog
  * ``POST /api/gcg-gallery/heads/{slug}/asset``            — upload a mesh / preview
  * ``POST /api/gcg-gallery/heads/{slug}/voice``            — assign its speaking voice
  * ``POST /api/gcg-gallery/targets/{target_id}/head/{slug}`` — a target's default head
  * ``GET  /api/talk/heads``                                — the same heads as /talk lanes
  * ``GET  /head_animator/{path:path}``                     — serve the head's own assets

/talk's head list rides along on purpose: it reads the SAME ``head.json`` files the
gallery writes, through the SAME ``_head_voice`` normalizer, which is exactly why
/talk and /gcg-gallery can never disagree about what a head is assigned. Splitting
them across two modules would duplicate that normalizer — the drift the plan's §0
category rule exists to prevent. The gcg-gallery PAGE (``GET /gcg-gallery``) is a
page route and lives in ``api/pages.py`` with its siblings.

This module is INSIDE the startup self-check's scanned set (``api/`` is scanned since
A1) and stays green: every filesystem MUTATION is delegated to ``head_animator.heads``
(a sibling package, never scanned), lazily imported inside each handler so a broken
head catalog can never abort startup. What is left here is reads — ``head.json``
parsing, ``iterdir`` and a ``FileResponse`` — plus the traversal clamp.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List

from fastapi import APIRouter, Body, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse

from api.gallery import _gallery_holochat_avatars
from runtime.security_headers import csp_for, inert_file_headers
from runtime.state import _HEAD_ANIMATOR_DIR

log = logging.getLogger("agent_observatory")

_HEADS_DIR = _HEAD_ANIMATOR_DIR / "heads"
# A head id is its folder name (head_animator.heads.head_folder): any safe single path segment, so a
# user-created "custom_head" folder is listed too instead of silently dropped.
_HEAD_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

gcg_gallery_router = APIRouter()


@gcg_gallery_router.get("/api/gcg-gallery/heads")
async def api_gcg_gallery_heads():
    """Read-only HologramChat/GCG avatar catalog."""
    return JSONResponse(await _gallery_holochat_avatars())


@gcg_gallery_router.post("/api/gcg-gallery/heads/{slug}/asset")
async def api_gcg_gallery_head_asset(slug: str, request: Request, kind: str = "", filename: str = ""):
    """Upload a GCG avatar mesh or preview image.

    The actual filesystem write is delegated to head_animator.heads so app.py
    preserves its read-only startup self-check.
    """
    try:
        from head_animator import heads as head_catalog
        from api.upload_body import read_capped
        limit = (head_catalog.MAX_PREVIEW_BYTES if kind == "preview"
                 else head_catalog.MAX_HEAD_FILE_BYTES)
        data = await read_capped(request, limit, what=f"{kind or 'asset'} upload")
        head = await asyncio.to_thread(head_catalog.upload_head_asset, slug, kind, data, filename)
        return JSONResponse({"ok": True, "head": head})
    except Exception as exc:  # noqa: BLE001
        log.warning("GCG head asset upload failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@gcg_gallery_router.post("/api/gcg-gallery/heads/{slug}/voice")
async def api_gcg_gallery_head_voice(slug: str, payload: Dict[str, Any] = Body(default={})):
    """Assign (or clear) a head's voice FOR ONE ENGINE: ``{"engine": kokoro|chatterbox, "id": ...}``
    (an empty ``id`` clears that engine's pick back to its default). The OTHER engine's pick is
    untouched — head.json carries a PER-ENGINE map, so switching Settings' engine and back never
    loses it.

    Chatterbox validates against the DISK custom-voice inventory (a clone is assignable whether or
    not its :8095 server is up); kokoro validates against the live sidecar /tts_catalog (its full
    installed voice list — it has no disk-clone mechanism of its own). An unknown/invalid pick
    comes back 400 WITH the valid list. The write itself is atomic and delegated to
    head_animator.heads, keeping app.py's read-only startup self-check intact.
    """
    try:
        from head_animator import heads as head_catalog
        engine = payload.get("engine") if isinstance(payload, dict) else ""
        voice_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(voice_id, str):
            # A missing / null / non-string id used to read as "" and CLEAR the stored voice with a
            # 200 (GCG-04). Only an explicit "" means "back to the engine's default".
            return JSONResponse(
                {"ok": False, "error": 'body.id must be a string ("" clears the pick)',
                 "engine": engine if isinstance(engine, str) else "", "valid": []},
                status_code=400)
        head = await asyncio.to_thread(head_catalog.set_head_voice, slug, engine, voice_id)
        return JSONResponse({"ok": True, "head": head, "catalog": await _gallery_holochat_avatars()})
    except Exception as exc:  # noqa: BLE001 — VoiceValidationError carries the valid list; the rest 400 bare
        log.warning("head voice assign failed (%s)", exc)
        return JSONResponse(
            {"ok": False, "error": str(exc), "engine": getattr(exc, "engine", ""),
             "valid": list(getattr(exc, "valid", []) or [])},
            status_code=400)


@gcg_gallery_router.post("/api/gcg-gallery/targets/{target_id}/head/{slug}")
async def api_gcg_gallery_target_head(target_id: str, slug: str):
    """Persist the leading/default HologramChat head for a target."""
    try:
        from head_animator import heads as head_catalog
        catalog = await asyncio.to_thread(head_catalog.set_target_head, target_id, slug)
        return JSONResponse({"ok": True, "catalog": catalog})
    except Exception as exc:  # noqa: BLE001
        log.warning("GCG target head swap failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


def _head_file_url(slug: str, filename: str) -> str:
    from urllib.parse import quote
    return f"/head_animator/heads/{slug}/{quote(filename)}"   # GCG-05: '#'/'?' must not cut the URL


def _clean_head_filename(value: Any, fallback: str = "") -> str:
    text = str(value or "").strip()
    if not text or "/" in text or "\\" in text or ".." in text:
        return fallback
    return text


def _head_voice(cfg: Dict[str, Any]) -> Dict[str, str]:
    """A head.json's voice as the PER-ENGINE map {"kokoro": id, "chatterbox": id} — one normalizer,
    shared with the gallery catalog, so /talk and /gcg-gallery can never disagree about what a
    head is assigned."""
    try:
        from head_animator import heads as head_catalog
        return head_catalog.normalize_voice(cfg.get("voice"))
    except Exception:
        return {}


# What ``/head_animator/{path}`` may serve — exactly what the avatar pages load (security audit
# 2026-11-14, item 7: the route served ANY file under head_animator/, Python source included).
#   * the meshes and pictures a head is made of (head_animator.heads accepts .glb/.gltf meshes and
#     .png/.jpg/.jpeg/.webp previews; .bin is a .gltf's external buffer) and its ``head.json``,
#     from anywhere below head_animator/. These are files someone else made (the gallery uploads
#     them), so each is served as an inert file: its own fixed type, nosniff, a sandbox CSP;
#   * the repository's own avatar PAGES and their scripts (.html/.js), only from the page folders
#     — never from heads/, where uploads land. The route sets their CSP itself on the 200 and the
#     304, by runtime/security_headers.py's own rule (``csp_for``): the HTML pages get their page
#     CSP, the scripts stay inert.
# Everything else (.py, .sh, .md, .txt, voice clips, dotfiles, …) is a 404.
_HEAD_ASSET_TYPES = {
    ".glb": "model/gltf-binary", ".gltf": "model/gltf+json", ".bin": "application/octet-stream",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
}
_HEAD_PAGE_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8"}
_HEAD_PAGE_DIRS = ("shell_lab", "versions")
_HEAD_PAGE_FILES = ("lumencore_avatar.html",)


def _head_asset_type(rel: str) -> "tuple[str, bool] | None":
    """(media type, is_page) for a path RELATIVE to head_animator/ (posix), or None = not served."""
    parts = rel.split("/")
    if any(part.startswith(".") for part in parts):
        return None
    name = parts[-1]
    suffix = Path(name).suffix.lower()
    if suffix in _HEAD_ASSET_TYPES:
        return _HEAD_ASSET_TYPES[suffix], False
    if name == "head.json":
        return "application/json", False
    if suffix in _HEAD_PAGE_TYPES and (rel in _HEAD_PAGE_FILES or parts[0] in _HEAD_PAGE_DIRS):
        return _HEAD_PAGE_TYPES[suffix], True
    return None


def _safe_head_asset(path: str) -> Path:
    base = _HEAD_ANIMATOR_DIR.resolve()
    try:
        target = (_HEAD_ANIMATOR_DIR / path).resolve()
    except (OSError, ValueError) as exc:          # NUL byte ("embedded null byte"), name too long
        raise HTTPException(404, "head asset not found") from exc
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise HTTPException(403, "forbidden") from exc
    try:
        found = target.is_file()
    except (OSError, ValueError):
        found = False
    if not found:
        raise HTTPException(404, f"head asset not found: {path}")
    return target


@gcg_gallery_router.get("/api/talk/heads")
async def api_talk_heads():
    """List selectable Local-LLM heads from head_animator/heads/.

    Read-only inventory for /talk. The per-head contract is head.json.model for
    the active/default mesh and head.json.sleeping for the long-idle/sleeping mesh.
    """
    heads: List[Dict[str, Any]] = []
    assignments: Dict[str, str] = {}
    try:
        from head_animator import heads as head_catalog
        assignments = await asyncio.to_thread(head_catalog.load_target_assignments)
    except Exception:
        assignments = {}
    if _HEADS_DIR.is_dir():
        for folder in sorted(p for p in _HEADS_DIR.iterdir() if p.is_dir()):
            slug = folder.name
            if not _HEAD_SLUG_RE.match(slug):
                continue
            cfg_path = folder / "head.json"
            if not cfg_path.is_file():
                continue
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            except Exception:
                cfg = {}
            if not isinstance(cfg, dict):   # a list/null/string head.json: treat as empty, keep listing
                cfg = {}
            model = _clean_head_filename(cfg.get("model"), "model.glb")
            sleeping = _clean_head_filename(cfg.get("sleeping"), "")
            model_path = folder / model
            sleeping_path = folder / sleeping if sleeping else None
            heads.append({
                "slug": slug,
                "name": str(cfg.get("name") or slug),
                "default_status": str(cfg.get("default_status") or "idle"),
                # This head's voice, PER ENGINE (head.json "voice"; normalize_voice upgrades legacy
                # shapes on read). The page picks the entry for whichever engine Settings has active
                # and rides it on /speak; an absent/empty entry speaks that engine's own default.
                "voices": _head_voice(cfg),
                "model": model,
                "sleeping": sleeping,
                "has_model": model_path.is_file(),
                "has_sleeping": bool(sleeping_path and sleeping_path.is_file()),
                "model_url": _head_file_url(slug, model),
                "sleeping_url": _head_file_url(slug, sleeping) if sleeping else "",
                "avatar_url": f"/head_animator/shell_lab/lumencore_avatar_v2.html?head={slug}",
            })
    return JSONResponse({"ok": True, "heads": heads, "assignments": assignments}, status_code=200)


@gcg_gallery_router.get("/head_animator/{path:path}")
async def head_animator_asset(path: str, request: Request):
    """Serve bundled LumenCore avatar assets under head_animator/ only.

    Conditional-request support matters here: a bare FileResponse IGNORES
    If-None-Match, so every browser revalidation re-downloaded the full
    40-55MB head meshes — the dominant "slow heads" cost on /talk. Answer a
    matching validator with an empty 304 (the browser then decodes straight
    from its disk cache); Cache-Control no-cache keeps heads always-fresh
    (revalidate every use — a 304 is ~free).

    Only the asset types the pages load are served (``_head_asset_type``); a head's files are
    served inert (fixed type, nosniff, sandbox CSP) — security audit 2026-11-14, items 1 + 7.

    The 304 carries the same CSP as the 200 (2026-11-21): a cache merges a 304's headers into
    the stored 200, and the header layer adds no CSP to a 304. So the route sets the CSP itself,
    by the header layer's own rule (``csp_for``): the HTML pages get their page CSP, the page
    scripts stay inert. A page's 304 carrying its page CSP also repairs a cached page an older
    build sandboxed — the floating head drew nothing."""
    target = _safe_head_asset(path)
    kind = _head_asset_type(target.relative_to(_HEAD_ANIMATOR_DIR.resolve()).as_posix())
    if kind is None:
        raise HTTPException(404, f"head asset not found: {path}")
    media_type, is_page = kind
    headers = ({"X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": csp_for(request.scope.get("path") or "", media_type)}
               if is_page else inert_file_headers(media_type))
    try:
        st = target.stat()
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
    except OSError:
        etag = ""
    if etag:
        inm = request.headers.get("if-none-match", "")
        if etag in {t.strip() for t in inm.split(",") if t.strip()}:
            return Response(status_code=304,
                            headers={"ETag": etag, "Cache-Control": "public, no-cache", **headers})
    resp = FileResponse(target, media_type=media_type, headers=headers)
    if etag:
        resp.headers["etag"] = etag
    resp.headers["cache-control"] = "public, no-cache"
    return resp
