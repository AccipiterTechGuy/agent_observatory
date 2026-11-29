"""gallery_store.store — robust, sandboxed media operations for the Gallery editor.

Layout it manages (all under ``static/holo/``):

    static/holo/agents/<provider>/<state>.png         ← the SPRITE for a bot mode
    static/holo/agents/<provider>/anim/<state>.webm   ← the CLIP for a bot mode
    static/holo/_inbox/<name>                          ← legacy compatibility inbox
    static/holo/_staging/<provider>__<state>__<kind>.<ext>  ← PENDING (not live yet)
    static/holo/_backups/<provider>__<state>__<kind>.<ts>.<ext>  ← prev slot media

Design rules (the "robust file system, only accepted by save"):
  * Every destination path is rebuilt from an allowlist (provider/state/kind),
    never from caller text, then re-checked with ``relative_to(HOLO_ROOT)`` so a
    traversal attempt can never escape the holo tree.
  * Uploads are validated by EXTENSION *and* by MAGIC BYTES (a renamed ``.exe``
    is rejected) and by SIZE before a single byte is persisted.
  * A drop never changes what the Gallery shows. It lands in the inbox; assigning
    it to a slot only *stages* it; the live file changes ONLY on ``commit`` (Save).
  * ``commit`` backs up the current slot file, then ``os.replace`` — atomic, so a
    crash mid-save can never leave a half-written clip live.
  * Staging is fully disk-backed (the pending set is just the contents of
    ``_staging/``), so a server restart never loses or corrupts pending edits.
  * Inbox names are sanitised AND trademark-scrubbed (no "claude"/"chatgpt"/… in
    a stored filename) so saved media stays TOS-friendly.

This module is NOT scanned by the observer's read-only self-check (it is a
sibling of ``observatory/``), which is the whole point: it is the one place the
Gallery may write.
"""
from __future__ import annotations

import os
import re
import time
import copy
import hashlib
import json
import shutil
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import functools

from common import atomic as _atomic
from . import manifest as manifest_store
from .model import (
    MEDIA_KINDS,
    STATUSES as V2_STATUSES,
    ManifestError,
    RevisionConflict,
    empty_set,
    resolve_slot,
    validate_id,
)

# --------------------------------------------------------------------------- paths
_PKG_ROOT = Path(__file__).resolve().parent.parent          # agent_observatory/
HOLO_ROOT = (_PKG_ROOT / "static" / "holo").resolve()
AGENTS_ROOT = HOLO_ROOT / "agents"
INBOX_DIR = HOLO_ROOT / "_inbox"
STAGING_DIR = HOLO_ROOT / "_staging"
BACKUP_DIR = HOLO_ROOT / "_backups"
DATA_ROOT = _PKG_ROOT / "gallery_store" / "data"
V2_INBOX_DIR = DATA_ROOT / "inbox"
V2_STAGING_DIR = DATA_ROOT / "staging"
PHOTO_MAX_BYTES = 12 * 1024 * 1024
VIDEO_MAX_BYTES = 40 * 1024 * 1024

# --------------------------------------------------------------------------- model
# Editable bot providers — keyed by the on-disk folder leaf under agents/. The
# trademarked display name lives ONLY in the frontend (and is TOS-scrubbed there);
# here we use neutral folder leaves that already exist on disk.
PROVIDERS: Dict[str, str] = {
    "codex": "agents/codex",
    "claude": "agents/claude",
    "local": "agents/local",
}
STATES = ("working", "waiting", "idle", "longidle", "finished")
KINDS = ("clip", "sprite")

# kind -> (extension, subpath template under the provider folder, magic byte prefixes)
_EXT = {"clip": "webm", "sprite": "png"}
_MAGIC = {
    # WebM / Matroska EBML header.
    "webm": (b"\x1a\x45\xdf\xa3",),
    # PNG signature.
    "png": (b"\x89PNG\r\n\x1a\n",),
}
# Generous ceilings (existing assets: sprites ~300 KB, clips up to ~2.4 MB).
_MAX_BYTES = {"clip": 40 * 1024 * 1024, "sprite": 12 * 1024 * 1024}

# Accepted inbox extensions (a file is a clip or a sprite by extension).
_EXT_TO_KIND = {"webm": "clip", "png": "sprite"}

# Trademarked tokens we never let into a stored filename (case-insensitive). The
# replacement keeps the name readable without carrying a brand. Order matters:
# longer tokens first so "chatgpt" wins before "gpt".
_TRADEMARK_TOKENS = ("chatgpt", "claude", "anthropic", "openai", "copilot",
                     "gemini", "gpt", "codex")


class GalleryError(ValueError):
    """A caller/validation error (bad provider, format, size, traversal …)."""


# --------------------------------------------------------------------------- helpers
def _ensure_dirs() -> None:
    for d in (INBOX_DIR, STAGING_DIR, BACKUP_DIR):
        os.makedirs(d, exist_ok=True)


def _clamp(path: Path) -> Path:
    """Resolve ``path`` and assert it stays inside HOLO_ROOT (anti-traversal)."""
    p = path.resolve()
    try:
        p.relative_to(HOLO_ROOT)
    except ValueError as exc:
        raise GalleryError("path escapes the gallery media root") from exc
    return p


def _check_slot(provider: str, state: str, kind: str) -> None:
    if provider not in PROVIDERS:
        raise GalleryError(f"unknown provider {provider!r}")
    if state not in STATES:
        raise GalleryError(f"unknown state {state!r}")
    if kind not in KINDS:
        raise GalleryError(f"unknown kind {kind!r}")


def slot_path(provider: str, state: str, kind: str) -> Path:
    """Absolute, clamped path of a LIVE slot file (may not exist yet)."""
    _check_slot(provider, state, kind)
    folder = PROVIDERS[provider]
    if kind == "clip":
        rel = f"{folder}/anim/{state}.webm"
    else:
        rel = f"{folder}/{state}.png"
    return _clamp(HOLO_ROOT / rel)


def slot_url(provider: str, state: str, kind: str) -> str:
    p = slot_path(provider, state, kind)
    return "/static/holo/" + str(p.relative_to(HOLO_ROOT)).replace(os.sep, "/")


def _staging_name(provider: str, state: str, kind: str) -> str:
    return f"{provider}__{state}__{kind}.{_EXT[kind]}"


def _validate_blob(data: bytes, kind: str) -> None:
    ext = _EXT[kind]
    limit = _MAX_BYTES[kind]
    if not data:
        raise GalleryError("empty file")
    if len(data) > limit:
        raise GalleryError(
            f"{kind} too large: {len(data)} bytes (max {limit})")
    if not any(data.startswith(sig) for sig in _MAGIC[ext]):
        raise GalleryError(
            f"content is not a valid .{ext} file (magic-byte check failed)")


def _tos_scrub(stem: str) -> str:
    """Replace trademarked tokens in a filename stem with a neutral word."""
    out = stem
    for tok in _TRADEMARK_TOKENS:
        out = re.sub(re.escape(tok), "bot", out, flags=re.IGNORECASE)
    return out


def sanitize_name(raw: str) -> tuple[str, str]:
    """Return ``(stem, ext)`` for a safe, trademark-free inbox filename.

    Strips any directory part, lowercases the extension, keeps only
    ``[A-Za-z0-9._-]`` in the stem, scrubs trademark tokens, and rejects an
    unsupported media type.
    """
    base = os.path.basename(raw or "")
    stem, dot, ext = base.rpartition(".")
    if not dot:
        raise GalleryError("file has no extension")
    ext = ext.lower()
    if ext not in _EXT_TO_KIND:
        raise GalleryError(
            f"unsupported type .{ext} — Gallery accepts .webm clips and .png sprites")
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-._") or "media"
    stem = _tos_scrub(stem)[:80] or "media"
    return stem, ext


def _unique(dirpath: Path, stem: str, ext: str) -> Path:
    """A non-colliding ``dirpath/stem.ext`` (adds -1, -2, … if needed)."""
    cand = dirpath / f"{stem}.{ext}"
    n = 1
    while cand.exists():
        cand = dirpath / f"{stem}-{n}.{ext}"
        n += 1
    return cand


def _kind_of(path: Path) -> Optional[str]:
    return _EXT_TO_KIND.get(path.suffix.lower().lstrip("."))


# --------------------------------------------------------------------------- inbox
def inbox_add(data: bytes, filename: str) -> dict:
    """Validate + store an uploaded file in the legacy compatibility inbox.

    Returns ``{ok, name, kind, url, size}``. Raises GalleryError on bad type,
    bad magic bytes, or oversize — nothing is written when it raises.
    """
    _ensure_dirs()
    stem, ext = sanitize_name(filename)
    kind = _EXT_TO_KIND[ext]
    _validate_blob(data, kind)
    dest = _unique(INBOX_DIR, stem, ext)
    dest = _clamp(dest)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with open(tmp, "wb") as fh:
        fh.write(data)
    _atomic.replace(tmp, dest)          # atomic publish into the inbox
    return {"ok": True, "name": dest.name, "kind": kind,
            "url": _rel_url(dest), "size": len(data)}


def inbox_list() -> List[dict]:
    """All inbox items, newest first: ``[{name, kind, url, size, mtime}]``."""
    _ensure_dirs()
    items: List[dict] = []
    try:
        for entry in os.scandir(INBOX_DIR):
            if not entry.is_file() or entry.name.startswith(".") or entry.name.endswith(".part"):
                continue
            kind = _kind_of(Path(entry.name))
            if kind is None:
                continue
            st = entry.stat()
            items.append({"name": entry.name, "kind": kind,
                          "url": _rel_url(Path(entry.path)),
                          "size": st.st_size, "mtime": st.st_mtime})
    except OSError:
        return []
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def inbox_delete(name: str) -> dict:
    """Delete one inbox file (basename only; clamped)."""
    safe = os.path.basename(name or "")
    if not safe or safe.startswith("."):
        raise GalleryError("bad name")
    p = _clamp(INBOX_DIR / safe)
    if not p.is_file():
        raise GalleryError("no such inbox item")
    os.remove(p)
    return {"ok": True, "name": safe}


# --------------------------------------------------------------------------- staging
def stage(provider: str, state: str, kind: str, source_name: str) -> dict:
    """Stage an inbox item for a slot WITHOUT changing the live slot.

    ``source_name`` is an inbox filename. Its kind must match ``kind``. Returns
    the pending descriptor. Re-staging the same slot overwrites the prior pending
    file (last drop wins).
    """
    _check_slot(provider, state, kind)
    _ensure_dirs()
    safe = os.path.basename(source_name or "")
    src = _clamp(INBOX_DIR / safe)
    if not src.is_file():
        raise GalleryError("source not in inbox")
    if _kind_of(src) != kind:
        raise GalleryError(
            f"a {_kind_of(src)} cannot fill the {kind} slot")
    data = src.read_bytes()
    _validate_blob(data, kind)                     # re-validate at stage time
    dest = _clamp(STAGING_DIR / _staging_name(provider, state, kind))
    tmp = dest.with_suffix(dest.suffix + ".part")
    with open(tmp, "wb") as fh:
        fh.write(data)
    _atomic.replace(tmp, dest)
    return {"ok": True, **_pending_descriptor(dest)}


def pending_list() -> List[dict]:
    """Every staged (not-yet-saved) slot change, parsed from ``_staging/``."""
    _ensure_dirs()
    out: List[dict] = []
    try:
        for entry in os.scandir(STAGING_DIR):
            if not entry.is_file() or entry.name.endswith(".part"):
                continue
            desc = _parse_staging(Path(entry.path))
            if desc:
                out.append(desc)
    except OSError:
        return []
    out.sort(key=lambda d: (d["provider"], d["state"], d["kind"]))
    return out


def discard(provider: str, state: str, kind: str) -> dict:
    """Drop a pending change (delete the staged file). Live slot untouched."""
    _check_slot(provider, state, kind)
    p = _clamp(STAGING_DIR / _staging_name(provider, state, kind))
    if p.is_file():
        os.remove(p)
    return {"ok": True, "provider": provider, "state": state, "kind": kind}


def commit(provider: str, state: str, kind: str) -> dict:
    """SAVE: atomically replace the live slot from its staged file, backing up
    the previous slot file. The only operation that changes what the Gallery shows.
    """
    _check_slot(provider, state, kind)
    staged = _clamp(STAGING_DIR / _staging_name(provider, state, kind))
    if not staged.is_file():
        raise GalleryError("nothing staged for this slot")
    dest = slot_path(provider, state, kind)
    os.makedirs(dest.parent, exist_ok=True)
    backup = None
    if dest.exists():
        _ensure_dirs()
        ts = int(time.time())
        bname = f"{provider}__{state}__{kind}.{ts}.{_EXT[kind]}"
        bdest = _clamp(BACKUP_DIR / bname)
        _atomic.replace(dest, bdest)         # move current live -> backup (atomic)
        backup = bdest.name
    _atomic.replace(staged, dest)            # move staged -> live (atomic)
    return {"ok": True, "provider": provider, "state": state, "kind": kind,
            "url": slot_url(provider, state, kind), "backup": backup}


def commit_all() -> dict:
    """Save every pending change. Returns ``{ok, committed:[...], errors:[...]}``."""
    committed, errors = [], []
    for d in pending_list():
        try:
            committed.append(commit(d["provider"], d["state"], d["kind"]))
        except GalleryError as exc:
            errors.append({"slot": d, "error": str(exc)})
    return {"ok": not errors, "committed": committed, "errors": errors}


def export_to_inbox(provider: str, state: str, kind: str) -> dict:
    """Copy a LIVE slot's current media back into the inbox ("other way around").

    The inbox copy is named from a neutral codename (never the trademark) so a
    saved file stays TOS-friendly.
    """
    src = slot_path(provider, state, kind)
    if not src.is_file():
        raise GalleryError("slot has no media to export")
    _ensure_dirs()
    data = src.read_bytes()
    ext = _EXT[kind]
    stem = _tos_scrub(f"{provider}-{state}-{kind}")
    dest = _clamp(_unique(INBOX_DIR, stem, ext))
    tmp = dest.with_suffix(dest.suffix + ".part")
    with open(tmp, "wb") as fh:
        fh.write(data)
    _atomic.replace(tmp, dest)
    return {"ok": True, "name": dest.name, "kind": kind, "url": _rel_url(dest)}


# --------------------------------------------------------------------------- state
def describe() -> dict:
    """The whole editor state for first paint: providers, slots, inbox, pending,
    plus the accepted-format / limit hints the UI shows the user."""
    pend = {(d["provider"], d["state"], d["kind"]): d for d in pending_list()}
    slots = []
    for provider in PROVIDERS:
        for state in STATES:
            for kind in KINDS:
                p = slot_path(provider, state, kind)
                key = (provider, state, kind)
                slots.append({
                    "provider": provider, "state": state, "kind": kind,
                    "exists": p.is_file(),
                    "url": slot_url(provider, state, kind),
                    "pending": pend.get(key) is not None,
                    "pending_url": pend[key]["url"] if key in pend else None,
                })
    return {
        "ok": True,
        "providers": list(PROVIDERS),
        "states": list(STATES),
        "kinds": list(KINDS),
        "slots": slots,
        "inbox": inbox_list(),
        "pending": pending_list(),
        "formats": {
            "clip": {"ext": "webm", "note": "WebM (VP9), 480×480, near-black "
                     "backdrop — screen-blended over the deck",
                     "max_mb": _MAX_BYTES["clip"] // (1024 * 1024)},
            "sprite": {"ext": "png", "note": "PNG, 480×480, transparent or "
                       "near-black background",
                       "max_mb": _MAX_BYTES["sprite"] // (1024 * 1024)},
        },
    }


# --------------------------------------------------------------------------- internal
def _rel_url(p: Path) -> str:
    return "/static/holo/" + str(_clamp(p).relative_to(HOLO_ROOT)).replace(os.sep, "/")


def _parse_staging(p: Path) -> Optional[dict]:
    stem = p.stem  # provider__state__kind
    parts = stem.split("__")
    if len(parts) != 3:
        return None
    provider, state, kind = parts
    if provider not in PROVIDERS or state not in STATES or kind not in KINDS:
        return None
    return _pending_descriptor(p)


def _pending_descriptor(p: Path) -> dict:
    provider, state, kind = p.stem.split("__")
    return {"provider": provider, "state": state, "kind": kind,
            "url": _rel_url(p), "mtime": p.stat().st_mtime}


# --------------------------------------------------------------------------- schema v2
def _v2_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _v2_dirs() -> None:
    V2_INBOX_DIR.mkdir(parents=True, exist_ok=True)
    V2_STAGING_DIR.mkdir(parents=True, exist_ok=True)


def _v2_meta_path(inbox_id: str) -> Path:
    validate_id(inbox_id, "inbox id")
    return V2_INBOX_DIR / f"{inbox_id}.json"


def _v2_load_item(inbox_id: str) -> dict:
    path = _v2_meta_path(inbox_id)
    try:
        item = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GalleryError("unknown inbox item") from exc
    stored_name = item.get("stored_name")
    if not isinstance(stored_name, str) or os.path.basename(stored_name) != stored_name:
        raise GalleryError("invalid inbox metadata path")
    media = (V2_INBOX_DIR / stored_name).resolve()
    try:
        media.relative_to(V2_INBOX_DIR.resolve())
    except ValueError as exc:
        raise GalleryError("inbox metadata path escapes data root") from exc
    if not media.is_file():
        raise GalleryError("inbox item bytes are missing")
    item["_path"] = media
    return item


def _v2_public_item(item: dict) -> dict:
    return {k: v for k, v in item.items() if not k.startswith("_")}


def inbox_list_v2() -> list[dict]:
    _v2_dirs()
    out = []
    for path in V2_INBOX_DIR.glob("*.json"):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
            item["preview_url"] = f"/api/gallery/inbox/{item['id']}/content"
            out.append(item)
        except (OSError, KeyError, json.JSONDecodeError):
            continue
    out.sort(key=lambda item: item.get("imported_at", ""), reverse=True)
    return out


def inbox_add_v2(data: bytes, filename: str) -> dict:
    """Validate a PNG/MP4/WebM fully and store canonical bytes outside static."""
    _v2_dirs()
    # Decoder/transcoder dependencies are lazy: GET state and terminal media resolution
    # stay available even if optional upload tooling is temporarily unavailable.
    from .importer import _probe_png, _probe_video, _transcode_webm, video_header_error
    base = os.path.basename(filename or "")
    suffix = Path(base).suffix.lower()
    if suffix not in (".png", ".mp4", ".webm"):
        raise GalleryError("Media Inbox accepts PNG photos and MP4/WebM videos")
    limit = PHOTO_MAX_BYTES if suffix == ".png" else VIDEO_MAX_BYTES
    if not data or len(data) > limit:
        raise GalleryError(f"upload size must be 1..{limit} bytes")
    if suffix == ".png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise GalleryError("PNG magic-byte check failed")
    # A real ISO-BMFF ftyp box / EBML header, not "ftyp" anywhere in the first 16 bytes (an HLS
    # playlist passed that) — security audit 2026-11-14, item 7. _probe_video re-checks the stored
    # copy and pins ffprobe/ffmpeg to the suffix's demuxer.
    if suffix in (".mp4", ".webm") and video_header_error(data[:16], len(data), suffix):
        raise GalleryError(f"{'MP4' if suffix == '.mp4' else 'WebM'} magic-byte check failed")

    inbox_id = f"media-{uuid.uuid4().hex}"
    work = Path(tempfile.mkdtemp(prefix=f"{inbox_id}-", dir=V2_STAGING_DIR))
    try:
        raw = work / f"source{suffix}"
        raw.write_bytes(data)
        if suffix == ".png":
            info = _probe_png(raw)
            canonical = raw
            kind = "photo"
            stored_name = f"{inbox_id}.png"
        else:
            _probe_video(raw)
            canonical = work / "canonical.webm"
            _transcode_webm(raw, canonical)
            info = _probe_video(canonical)
            if info.get("has_audio"):
                raise GalleryError("canonical video unexpectedly contains audio")
            kind = "video"
            stored_name = f"{inbox_id}.webm"
        dest = V2_INBOX_DIR / stored_name
        _atomic.replace(canonical, dest)
        item = {
            "id": inbox_id,
            "name": base[:160],
            "stored_name": stored_name,
            "kind": kind,
            "sha256": info["sha256"],
            "bytes": info["bytes"],
            "width": info["width"],
            "height": info["height"],
            "media_type": "image/png" if kind == "photo" else "video/webm",
            "duration_s": info.get("duration_s"),
            "imported_at": _v2_now(),
            "status": "ready",
            "preview_url": f"/api/gallery/inbox/{inbox_id}/content",
        }
        manifest_store._atomic_json_write(_v2_meta_path(inbox_id), item)
        return {"ok": True, **item}
    except Exception:
        for path in V2_INBOX_DIR.glob(f"{inbox_id}.*"):
            try:
                path.unlink()
            except OSError:
                pass
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)


def inbox_content_v2(inbox_id: str) -> tuple[Path, str]:
    item = _v2_load_item(inbox_id)
    return item["_path"], item["media_type"]


def inbox_delete_v2(inbox_id: str) -> dict:
    pending = manifest_store.read_pending()
    if pending and inbox_id in json.dumps(pending, sort_keys=True):
        raise GalleryError("inbox item is referenced by a pending edit")
    item = _v2_load_item(inbox_id)
    item["_path"].unlink()
    _v2_meta_path(inbox_id).unlink()
    return {"ok": True, "id": inbox_id}


def _asset_url(asset: dict | None) -> str | None:
    if not asset:
        return None
    if asset.get("_inbox_id"):
        return f"/api/gallery/inbox/{asset['_inbox_id']}/content"
    if asset.get("_copy_from"):
        return "/static/holo/library/" + asset["_copy_from"] + "?v=" + asset["sha256"][:12]
    return "/static/holo/library/" + asset["path"] + "?v=" + asset["sha256"][:12]


def _serialize_manifest(data: dict) -> dict:
    out = copy.deepcopy(data)
    for set_id, media_set in out["sets"].items():
        for status, slot in media_set["slots"].items():
            for kind in MEDIA_KINDS:
                if slot.get(kind):
                    slot[kind]["url"] = _asset_url(slot[kind])
            try:
                resolved = resolve_slot(data, set_id, status, require_photo=False)
                slot["resolved_photo_url"] = _asset_url(resolved["photo"])
                slot["resolved_fallback_from"] = resolved["fallback_from"]
            except ManifestError:
                slot["resolved_photo_url"] = None
                slot["resolved_fallback_from"] = None
    return out


def describe_v2() -> dict:
    saved = manifest_store.read(create=True)
    pending = manifest_store.read_pending()
    preview = pending or saved
    changed_sets = []
    if pending:
        changed_sets = sorted(
            set(saved["sets"]) ^ set(pending["sets"]) |
            {set_id for set_id in set(saved["sets"]) & set(pending["sets"])
             if saved["sets"][set_id] != pending["sets"][set_id]})
    legacy = describe()
    return {
        "ok": True,
        "schema_version": 2,
        "revision": saved["revision"],
        "statuses": list(V2_STATUSES),
        "sets": _serialize_manifest(preview)["sets"],
        "bot_targets": copy.deepcopy(preview["bot_targets"]),
        "saved_bot_targets": copy.deepcopy(saved["bot_targets"]),
        # Compatibility fields remain for one release; all new clients use
        # manifest_pending + schema-v2 sets/bot_targets.
        "providers": legacy["providers"],
        "states": legacy["states"],
        "kinds": legacy["kinds"],
        "slots": legacy["slots"],
        "pending": legacy["pending"],
        "manifest_pending": pending is not None,
        "changed_sets": changed_sets,
        "assignments_pending": bool(pending and pending["bot_targets"] != saved["bot_targets"]),
        "inbox": inbox_list_v2() + legacy["inbox"],
        "formats": {
            "photo": {"extensions": ["png"], "max_mb": PHOTO_MAX_BYTES // 1024 // 1024},
            "video": {"extensions": ["mp4", "webm"], "max_mb": VIDEO_MAX_BYTES // 1024 // 1024},
            "sprite": legacy["formats"]["sprite"],
            "clip": legacy["formats"]["clip"],
        },
    }


def _manifest_locked(fn):
    """Run a manifest mutation (read → validate → stage/write) as ONE step (GAL-03)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with manifest_store.MANIFEST_LOCK:
            return fn(*args, **kwargs)
    return wrapper


def _stage_base(expected_revision: int) -> dict:
    saved = manifest_store.read(create=True)
    if saved["revision"] != expected_revision:
        raise RevisionConflict(
            f"stale revision {expected_revision}; current revision is {saved['revision']}")
    pending = manifest_store.read_pending()
    if pending is not None and pending["revision"] != expected_revision:
        raise RevisionConflict("pending edits are based on a stale revision")
    return copy.deepcopy(pending or saved)


@_manifest_locked
def create_set_v2(label: str, expected_revision: int) -> dict:
    data = _stage_base(expected_revision)
    base = re.sub(r"[^a-z0-9]+", "-", str(label).strip().lower()).strip("-") or "media-set"
    set_id = base[:48]
    n = 2
    while set_id in data["sets"]:
        set_id = f"{base[:44]}-{n}"
        n += 1
    data["sets"][set_id] = empty_set(str(label), "manual")
    manifest_store.stage(data, expected_revision=expected_revision)
    return {"ok": True, "set_id": set_id, "revision": expected_revision}


@_manifest_locked
def stage_slot_v2(set_id: str, status: str, kind: str, inbox_id: str,
                  expected_revision: int) -> dict:
    data = _stage_base(expected_revision)
    validate_id(set_id, "set id")
    if set_id not in data["sets"]:
        raise GalleryError("unknown set")
    if status not in V2_STATUSES or kind not in MEDIA_KINDS:
        raise GalleryError("unknown status or media kind")
    item = _v2_load_item(inbox_id)
    if item["kind"] != kind:
        raise GalleryError(f"a {item['kind']} cannot fill a {kind} slot")
    ext = "png" if kind == "photo" else "webm"
    relative = f"{set_id}/{status}.{ext}" if kind == "photo" else f"{set_id}/videos/{status}.{ext}"
    asset = {key: item[key] for key in (
        "sha256", "bytes", "width", "height", "media_type", "imported_at")}
    if item.get("duration_s") is not None:
        asset["duration_s"] = item["duration_s"]
    asset.update({"path": relative, "_inbox_id": inbox_id})
    data["sets"][set_id]["slots"][status][kind] = asset
    manifest_store.stage(data, expected_revision=expected_revision)
    return {"ok": True, "set_id": set_id, "status": status, "kind": kind,
            "preview_url": _asset_url(asset), "revision": expected_revision}


@_manifest_locked
def stage_slot_copy_v2(set_id: str, status: str, kind: str, source_set_id: str,
                       source_status: str, expected_revision: int) -> dict:
    data = _stage_base(expected_revision)
    for value, label in ((set_id, "set id"), (source_set_id, "source set id")):
        validate_id(value, label)
    if set_id not in data["sets"] or source_set_id not in data["sets"]:
        raise GalleryError("unknown source or destination set")
    if status not in V2_STATUSES or source_status not in V2_STATUSES or kind not in MEDIA_KINDS:
        raise GalleryError("unknown status or media kind")
    source = data["sets"][source_set_id]["slots"][source_status].get(kind)
    if not source:
        raise GalleryError("source slot has no original asset of that kind")
    asset = copy.deepcopy(source)
    asset.pop("url", None)
    ext = "png" if kind == "photo" else "webm"
    # Copy from where the bytes REALLY are (GAL-09): a source that is itself only staged has no
    # library file yet — the copy stages the same inbox item; a source that is itself a staged copy
    # passes its own origin on. Only a saved source is copied from its library path.
    if source.get("_inbox_id"):
        asset.pop("_copy_from", None)
    elif source.get("_copy_from"):
        asset["_copy_from"] = source["_copy_from"]
    else:
        asset["_copy_from"] = source["path"]
    asset["path"] = (f"{set_id}/{status}.{ext}" if kind == "photo"
                     else f"{set_id}/videos/{status}.{ext}")
    data["sets"][set_id]["slots"][status][kind] = asset
    manifest_store.stage(data, expected_revision=expected_revision)
    return {"ok": True, "set_id": set_id, "status": status, "kind": kind,
            "revision": expected_revision}


@_manifest_locked
def stage_assignment_v2(target_id: str, set_id: str, expected_revision: int) -> dict:
    data = _stage_base(expected_revision)
    validate_id(target_id, "target id")
    validate_id(set_id, "set id")
    if target_id not in data["bot_targets"] or set_id not in data["sets"]:
        raise GalleryError("unknown target or set")
    for status in V2_STATUSES:
        try:
            resolve_slot(data, set_id, status)
        except ManifestError as exc:
            raise GalleryError(
                f"set {set_id!r} is incomplete at {status}: {exc}") from exc
    data["bot_targets"][target_id]["set_id"] = set_id
    manifest_store.stage(data, expected_revision=expected_revision)
    return {"ok": True, "target_id": target_id, "set_id": set_id,
            "revision": expected_revision}


def _materialize_set(media_set: dict) -> tuple[dict, list[tuple[Path, Path | None]]]:
    clean = copy.deepcopy(media_set)
    created: list[tuple[Path, Path | None]] = []
    try:
        for slot in clean["slots"].values():
            for kind in MEDIA_KINDS:
                asset = slot.get(kind)
                inbox_id = asset.pop("_inbox_id", None) if asset else None
                copy_from = asset.pop("_copy_from", None) if asset else None
                if not inbox_id and not copy_from:
                    continue
                source = (_v2_load_item(inbox_id)["_path"] if inbox_id else
                          (manifest_store.LIBRARY_ROOT / copy_from).resolve())
                if not source.exists():
                    # never surface a raw server path to the page (GAL-09)
                    raise GalleryError(
                        f"the media staged for {asset['path']} is no longer on disk — "
                        "stage that slot again")
                source.resolve().relative_to(
                    V2_INBOX_DIR.resolve() if inbox_id else manifest_store.LIBRARY_ROOT.resolve())
                dest = (manifest_store.LIBRARY_ROOT / asset["path"]).resolve()
                dest.relative_to(manifest_store.LIBRARY_ROOT.resolve())
                dest.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", dir=dest.parent)
                os.close(fd)
                tmp = Path(tmp_name)
                backup = None
                try:
                    shutil.copyfile(source, tmp)
                    if _sha256_path(tmp) != asset["sha256"]:
                        raise GalleryError("staged media hash changed")
                    if dest.exists():
                        backup = V2_STAGING_DIR / f"rollback-{uuid.uuid4().hex}-{dest.name}"
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        _atomic.replace(dest, backup)
                    try:
                        _atomic.replace(tmp, dest)
                    except Exception:
                        if backup and backup.exists():
                            _atomic.replace(backup, dest)
                        raise
                    created.append((dest, backup))
                finally:
                    try:
                        tmp.unlink()
                    except FileNotFoundError:
                        pass
    except Exception:
        for path, backup in reversed(created):
            try:
                path.unlink()
            except OSError:
                pass
            if backup and backup.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                _atomic.replace(backup, path)
        raise
    return clean, created


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _restage_residual(saved_before: dict, pending: dict, committed: dict,
                      *, skip_set: str | None = None, skip_assignments: bool = False) -> None:
    residual = copy.deepcopy(committed)
    changed = False
    for set_id, media_set in pending["sets"].items():
        if set_id != skip_set and media_set != saved_before["sets"].get(set_id):
            residual["sets"][set_id] = media_set
            changed = True
    if not skip_assignments and pending["bot_targets"] != saved_before["bot_targets"]:
        residual["bot_targets"] = pending["bot_targets"]
        changed = True
    manifest_store.discard_pending()
    if changed:
        manifest_store.stage(residual, expected_revision=committed["revision"])


@_manifest_locked
def commit_set_v2(set_id: str, expected_revision: int) -> dict:
    saved = manifest_store.read()
    pending = manifest_store.read_pending()
    if saved["revision"] != expected_revision:
        raise RevisionConflict("stale revision")
    if pending is None or set_id not in pending["sets"]:
        raise GalleryError("nothing staged for set")
    clean_set, created = _materialize_set(pending["sets"][set_id])
    try:
        data = copy.deepcopy(saved)
        data["sets"][set_id] = clean_set
        committed = manifest_store.write(data, expected_revision=expected_revision)
        _restage_residual(saved, pending, committed, skip_set=set_id)
        result = {"ok": True, "set_id": set_id, "revision": committed["revision"]}
    except Exception:
        for path, backup in reversed(created):
            try:
                path.unlink()
            except OSError:
                pass
            if backup and backup.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                _atomic.replace(backup, path)
        raise
    for _, backup in created:
        if backup:
            try:
                backup.unlink()
            except OSError:
                pass
    return result


def _refuse_removing_referenced(saved: dict, pending: dict, referenced) -> None:
    """A terminal binding / runtime chip made AFTER a delete was staged must still block it
    (GAL-02). ``referenced`` is a set of target ids, or a callable returning one — read here,
    under the manifest lock, so the check and the commit are one step."""
    refs = referenced() if callable(referenced) else referenced
    removed = set(saved["bot_targets"]) - set(pending["bot_targets"])
    still_used = sorted(removed & set(refs or ()))
    if still_used:
        raise GalleryError(
            f"cannot remove {', '.join(still_used)}: still bound to a terminal or a runtime chip")


@_manifest_locked
def commit_assignments_v2(expected_revision: int, referenced=None) -> dict:
    saved = manifest_store.read()
    pending = manifest_store.read_pending()
    if saved["revision"] != expected_revision:
        raise RevisionConflict("stale revision")
    if pending is None:
        raise GalleryError("nothing staged")
    _refuse_removing_referenced(saved, pending, referenced)
    data = copy.deepcopy(saved)
    data["bot_targets"] = copy.deepcopy(pending["bot_targets"])
    committed = manifest_store.write(data, expected_revision=expected_revision)
    _restage_residual(saved, pending, committed, skip_assignments=True)
    return {"ok": True, "revision": committed["revision"],
            "bot_targets": committed["bot_targets"]}


@_manifest_locked
def discard_set_v2(set_id: str, expected_revision: int) -> dict:
    """Discard the staged changes of ONE set, keeping every other staged edit (GAL-07 — the
    per-set Cancel used to throw away all pending sets and bot-target changes)."""
    validate_id(set_id, "set id")
    saved = manifest_store.read(create=True)
    if saved["revision"] != expected_revision:
        raise RevisionConflict(
            f"stale revision {expected_revision}; current revision is {saved['revision']}")
    pending = manifest_store.read_pending()
    if pending is None or pending["sets"].get(set_id) == saved["sets"].get(set_id):
        return {"ok": True, "set_id": set_id, "revision": saved["revision"], "changed": False}
    residual = copy.deepcopy(pending)
    if set_id in saved["sets"]:
        residual["sets"][set_id] = copy.deepcopy(saved["sets"][set_id])
    else:
        # a set that only exists in the pending edit: targets staged onto it go back to their
        # saved set; a NEW target staged onto it cannot exist without it
        for target_id, target in residual["bot_targets"].items():
            if target.get("set_id") != set_id:
                continue
            if target_id not in saved["bot_targets"]:
                raise GalleryError(
                    f"the new bot target {target_id!r} uses this set — use Cancel media changes "
                    "to drop both")
            target["set_id"] = saved["bot_targets"][target_id].get("set_id")
        residual["sets"].pop(set_id, None)
    same = ({k: v for k, v in residual.items() if k != "revision"}
            == {k: v for k, v in saved.items() if k != "revision"})
    if same:
        manifest_store.discard_pending()
    else:
        manifest_store.stage(residual, expected_revision=expected_revision)
    return {"ok": True, "set_id": set_id, "revision": saved["revision"], "changed": True}


@_manifest_locked
def discard_v2() -> dict:
    saved = manifest_store.discard_pending()
    return {"ok": True, "revision": saved["revision"]}


def resolved_media(target_id: str, status: str) -> dict:
    saved = manifest_store.read(create=True)
    target = saved["bot_targets"].get(target_id) or saved["bot_targets"].get("local")
    set_id = target.get("set_id") if target else None
    if not set_id:
        return {"photo_url": None, "video_url": None, "fallback_from": None,
                "set_id": None, "asset_revision": saved["revision"]}
    slot = resolve_slot(saved, set_id, status)
    return {"photo_url": _asset_url(slot["photo"]), "video_url": _asset_url(slot["video"]),
            "fallback_from": slot["fallback_from"], "set_id": set_id,
            "asset_revision": saved["revision"]}


def target_id_for_runtime(command: str, agent_kind: str = "") -> str:
    saved = manifest_store.read(create=True)
    known = saved["bot_targets"]
    cmd = os.path.basename(str(command or "")).lower()
    kind = str(agent_kind or "").lower()

    # 1. YAML runtime_map: machine-local, set via Gallery chips (highest priority).
    try:
        from operator_settings import store as _ops  # lazy to avoid circular import
        rm = _ops.effective_gallery_settings().get("runtime_map", {})
        for candidate in (kind, cmd):
            if candidate and candidate in rm and rm[candidate] in known:
                return rm[candidate]
    except Exception:
        pass

    # 2. Target ID matches command/kind (backward-compat: "codex" target → codex cmd).
    for candidate in (kind, cmd):
        if candidate and candidate in known:
            return candidate

    # 3. Heuristic fallback for well-known runtimes.
    joined = cmd + " " + kind
    if "codex" in joined or cmd == "node":
        return "codex" if "codex" in known else "local"
    if "claude" in joined:
        return "claude" if "claude" in known else "local"
    return "local" if "local" in known else next(iter(known), "local")


def _is_complete_set(data: dict, set_id: str) -> bool:
    """Return True if all seven statuses in the set have a resolvable photo."""
    from .model import STATUSES as _STATUSES, ManifestError as _ME
    for status in _STATUSES:
        try:
            resolve_slot(data, set_id, status, require_photo=True)
        except _ME:
            return False
    return True


@_manifest_locked
def create_target_v2(label: str, set_id: str, expected_revision: int) -> dict:
    """Stage a new bot target (slug generated from label, collision suffixes added)."""
    import re as _re
    label = str(label or "").strip()
    if not label:
        raise GalleryError("label is required")
    if len(label) > 80:
        raise GalleryError("label must be 80 characters or less")
    data = _stage_base(expected_revision)
    if set_id not in data["sets"]:
        raise GalleryError(f"unknown set {set_id!r}")
    if not _is_complete_set(data, set_id):
        raise GalleryError(f"set {set_id!r} is incomplete — assign all seven status photos first")
    base = _re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "target"
    target_id = base[:48]
    n = 2
    while target_id in data["bot_targets"]:
        target_id = f"{base[:44]}-{n}"
        n += 1
    data["bot_targets"][target_id] = {"label": label, "set_id": set_id}
    manifest_store.stage(data, expected_revision=expected_revision)
    return {"ok": True, "target_id": target_id, "label": label,
            "set_id": set_id, "revision": expected_revision}


@_manifest_locked
def stage_target_rename_v2(target_id: str, label: str, expected_revision: int) -> dict:
    """Stage a label rename for an existing target (ID is immutable)."""
    validate_id(target_id, "target id")
    label = str(label or "").strip()
    if not label:
        raise GalleryError("label is required")
    if len(label) > 80:
        raise GalleryError("label must be 80 characters or less")
    data = _stage_base(expected_revision)
    if target_id not in data["bot_targets"]:
        raise GalleryError(f"unknown target {target_id!r}")
    data["bot_targets"][target_id]["label"] = label
    manifest_store.stage(data, expected_revision=expected_revision)
    return {"ok": True, "target_id": target_id, "label": label,
            "revision": expected_revision}


@_manifest_locked
def stage_target_set_v2(target_id: str, set_id: str, expected_revision: int) -> dict:
    """Stage a media set assignment for a target (requires a complete set)."""
    validate_id(target_id, "target id")
    validate_id(set_id, "set id")
    data = _stage_base(expected_revision)
    if target_id not in data["bot_targets"]:
        raise GalleryError(f"unknown target {target_id!r}")
    if set_id not in data["sets"]:
        raise GalleryError(f"unknown set {set_id!r}")
    if not _is_complete_set(data, set_id):
        raise GalleryError(f"set {set_id!r} is incomplete — assign all seven status photos first")
    data["bot_targets"][target_id]["set_id"] = set_id
    manifest_store.stage(data, expected_revision=expected_revision)
    return {"ok": True, "target_id": target_id, "set_id": set_id,
            "revision": expected_revision}


@_manifest_locked
def stage_target_delete_v2(target_id: str, expected_revision: int,
                            bound_pane_ids: set[str] | None = None,
                            runtime_map: dict[str, str] | None = None) -> dict:
    """Stage a deletion of a target.

    Raises GalleryError if:
    - target does not exist;
    - it would remove the last target;
    - it has a YAML terminal binding (caller passes bound_pane_ids).
    """
    validate_id(target_id, "target id")
    data = _stage_base(expected_revision)
    if target_id not in data["bot_targets"]:
        raise GalleryError(f"unknown target {target_id!r}")
    if len(data["bot_targets"]) <= 1:
        raise GalleryError("cannot delete the last bot target")
    if bound_pane_ids and target_id in bound_pane_ids:
        raise GalleryError(
            f"target {target_id!r} has a terminal binding — clear the binding first")
    runtimes = sorted(r for r, t in (runtime_map or {}).items() if t == target_id)
    if runtimes:
        # A runtime chip pointing at a deleted target poisoned every later runtime-map save (GAL-02).
        raise GalleryError(
            f"target {target_id!r} is the auto-target for {', '.join(runtimes)} — "
            "untick those runtime chips first")
    del data["bot_targets"][target_id]
    manifest_store.stage(data, expected_revision=expected_revision)
    return {"ok": True, "target_id": target_id, "revision": expected_revision}


@_manifest_locked
def commit_targets_v2(expected_revision: int, referenced=None) -> dict:
    """Commit only staged bot_target changes and restage any pending media residuals.

    Mirrors commit_assignments_v2: it NEVER persists un-materialized media
    (_inbox_id / _copy_from metadata) into the saved manifest, and it preserves
    any pending media set changes so the operator can still save them separately.
    """
    saved = manifest_store.read()
    pending = manifest_store.read_pending()
    if saved["revision"] != expected_revision:
        raise RevisionConflict("stale revision")
    if pending is None:
        raise GalleryError("nothing staged")
    _refuse_removing_referenced(saved, pending, referenced)
    data = copy.deepcopy(saved)
    data["bot_targets"] = copy.deepcopy(pending["bot_targets"])
    committed = manifest_store.write(data, expected_revision=expected_revision)
    # Restage any pending media set edits that were not part of this commit.
    _restage_residual(saved, pending, committed, skip_assignments=True)
    return {"ok": True, "revision": committed["revision"],
            "bot_targets": committed["bot_targets"]}


def target_for_terminal(
    pane_id: str,
    command: str,
    agent_kind: str,
    bindings: dict[str, str],
) -> tuple[str, str]:
    """Resolve which bot target a terminal should use.

    Returns ``(target_id, resolution_source)`` where ``resolution_source`` is
    one of ``'explicit'``, ``'runtime'``, or ``'fallback'``.

    Priority:
    1. Explicit binding: a binding whose pane_id matches this terminal.
    2. Runtime mapping via ``target_id_for_runtime``.
    3. Defensive fallback to the first known target or 'local'.

    Bindings whose target no longer exists in the manifest are silently ignored.
    """
    saved = manifest_store.read(create=True)
    known_targets = saved["bot_targets"]

    # Explicit binding check — O(n) but bindings are tiny
    for target_id, bound_pane in bindings.items():
        if bound_pane == pane_id and target_id in known_targets:
            return target_id, "explicit"

    # Runtime mapping
    runtime_target = target_id_for_runtime(command, agent_kind)
    if runtime_target in known_targets:
        return runtime_target, "runtime"

    # Defensive fallback
    fallback = next(iter(known_targets), "local")
    return fallback, "fallback"
