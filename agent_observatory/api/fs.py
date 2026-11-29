"""api.fs — the local image picker: browse $HOME, preview one image.

Moved verbatim out of ``app.py`` (A7, architecture refactor), which re-exports
``_HOME``, ``_IMAGE_EXTS`` and ``_safe_dir`` so those names stay reachable under
their original ``app.<name>`` spelling. Mount with::

    from api.fs import fs_router
    app.include_router(fs_router)

The one category here is READING the operator's own filesystem for the UI's photo
picker: ``GET /api/fs/list`` (folders + the newest image in a dir) and
``GET /api/fs/image`` (serve one image for the preview thumbnail). Both are
strictly read-only and both clamp every path to the ``$HOME`` tree — a request
can neither escape via ``..``/an absolute path nor be served a non-image.

``/api/fs/image`` hands back a file someone ELSE wrote (anything downloaded into
``$HOME``) from the dashboard origin, so it can never be allowed to run script
(security audit 2026-11-14, item 1: an ``.svg`` under ``$HOME`` was served as
``image/svg+xml`` with no CSP, and opened as a page its ``<script>`` ran as the
dashboard and passed ``LoopbackGuard``). Every answer carries
``runtime.security_headers.inert_file_headers``: ``default-src 'none';
style-src 'unsafe-inline'; sandbox`` + ``nosniff``, an explicit image type per
suffix (never the platform's mimetypes table), and an SVG is ``Content-Disposition:
attachment`` — a top-level navigation downloads it instead of rendering it. The
picker preview is an ``<img>``, which ignores both CSP and Content-Disposition, so
it keeps working for every suffix (an SVG ``<img>`` never runs script anyway).

NOTE for anyone patching ``_HOME`` in a test: the handlers read the MODULE-level
``_HOME`` at call time, so the binding that matters is ``api.fs._HOME`` (patching
``app._HOME`` rebinds only the re-export and the routes will not see it) —
tests/test_filepicker.py patches this module.

This module is INSIDE the startup self-check's scanned set (``api/`` is scanned
since A1) and stays green: it only scandirs, stats and serves files.
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse

from runtime.security_headers import inert_file_headers

log = logging.getLogger("agent_observatory")

fs_router = APIRouter()

# ---------------------------------------------------------------------------
# Local image picker (read-only): browse folders under $HOME and find the newest
# image, so the UI can drop a photo's PATH into a pane. No writes; loopback only.
# ---------------------------------------------------------------------------
_HOME = Path.home().resolve()
# Suffix -> the ONLY type it is served as (the preview never trusts mimetypes' guess).
_IMAGE_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".bmp": "image/bmp", ".svg": "image/svg+xml", ".heic": "image/heic",
}
_IMAGE_EXTS = set(_IMAGE_TYPES)


def _safe_dir(dir_param: str):
    """Resolve a browse dir, clamped to the $HOME tree; default ~/Downloads (or ~)."""
    if dir_param:
        try:
            p = Path(dir_param).expanduser()
        except RuntimeError:            # "~nosuchuser/..." — not a home we can resolve
            return None
    else:
        dl = _HOME / "Downloads"
        p = dl if dl.is_dir() else _HOME
    try:
        p = p.resolve()
        p.relative_to(_HOME)            # refuse anything outside HOME
    except (ValueError, OSError, RuntimeError):
        return None
    return p if p.is_dir() else None


@fs_router.get("/api/fs/list")
async def api_fs_list(dir: str = ""):
    """Folders + the NEWEST image inside `dir` (read-only). Powers the photo picker.

    Returns {ok, dir, parent, dirs:[{name,path}], latest:{name,path,mtime}|null}.
    Hidden entries skipped; everything clamped to the $HOME tree.
    """
    def _build():
        d = _safe_dir(dir)
        if d is None:
            return {"ok": False, "error": "directory not allowed", "dir": dir, "dirs": [], "latest": None}
        dirs, latest = [], None
        try:
            for entry in os.scandir(d):
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir():
                        dirs.append({"name": entry.name, "path": str(Path(entry.path))})
                    elif entry.is_file() and Path(entry.name).suffix.lower() in _IMAGE_EXTS:
                        m = entry.stat().st_mtime
                        if latest is None or m > latest["mtime"]:
                            latest = {"name": entry.name, "path": str(Path(entry.path)), "mtime": m}
                except OSError:
                    continue
        except OSError as exc:
            return {"ok": False, "error": str(exc), "dir": str(d), "dirs": [], "latest": None}
        dirs.sort(key=lambda x: x["name"].lower())
        parent = None
        if d != _HOME:
            cand = d.parent
            try:
                cand.relative_to(_HOME)
                parent = str(cand)
            except ValueError:
                parent = None
        return {"ok": True, "dir": str(d), "parent": parent, "dirs": dirs, "latest": latest}

    try:
        data = await asyncio.to_thread(_build)
    except Exception as exc:
        log.warning("/api/fs/list failed (%s)", exc)
        data = {"ok": False, "error": str(exc), "dir": dir, "dirs": [], "latest": None}
    return JSONResponse(data)


@fs_router.get("/api/fs/image")
async def api_fs_image(path: str = ""):
    """Serve a single image file for the picker PREVIEW (read-only, $HOME tree only)."""
    try:
        p = Path(path).expanduser().resolve()
        p.relative_to(_HOME)
    except (ValueError, OSError, RuntimeError):   # RuntimeError: "~nosuchuser/..." 
        return JSONResponse({"error": "not allowed"}, status_code=403, headers=inert_file_headers())
    media_type = _IMAGE_TYPES.get(p.suffix.lower())
    if media_type is None or not p.is_file():
        return JSONResponse({"error": "not an image"}, status_code=404, headers=inert_file_headers())
    return FileResponse(str(p), media_type=media_type,
                        headers=inert_file_headers(media_type, p.name))
