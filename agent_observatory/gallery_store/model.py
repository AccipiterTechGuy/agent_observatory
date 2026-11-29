"""Schema-v2 constants and validation for managed Gallery media sets."""
from __future__ import annotations

import copy
import re
from pathlib import Path, PurePosixPath
from typing import Any

STATUSES = (
    "thinking",
    "working",
    "waiting",
    "idle",
    "long_idle",
    "finished",
    "exited",
)
MEDIA_KINDS = ("photo", "video")
SCHEMA_VERSION = 2

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MEDIA_TYPES = {"image/png", "video/webm"}



class ManifestError(ValueError):
    """The manifest or a caller-supplied model value is invalid."""


class RevisionConflict(ManifestError):
    """A write was based on a stale manifest revision."""


def validate_id(value: Any, label: str = "id") -> str:
    value = str(value or "")
    if not _ID_RE.fullmatch(value):
        raise ManifestError(f"invalid {label}: {value!r}")
    return value


def validate_relative_path(value: Any, library_root: Path) -> str:
    """Validate a POSIX manifest path and prove it resolves below ``library_root``."""
    if not isinstance(value, str) or not value:
        raise ManifestError("media path must be a non-empty string")
    p = PurePosixPath(value)
    if p.is_absolute() or ".." in p.parts or "." in p.parts or "\\" in value:
        raise ManifestError(f"unsafe media path: {value!r}")
    try:
        (library_root / Path(*p.parts)).resolve().relative_to(library_root.resolve())
    except (OSError, ValueError) as exc:
        raise ManifestError(f"media path escapes library: {value!r}") from exc
    return p.as_posix()


def _validate_asset(asset: Any, library_root: Path, expected_type: str) -> None:
    if asset is None:
        return
    if not isinstance(asset, dict):
        raise ManifestError("media asset must be an object or null")
    validate_relative_path(asset.get("path"), library_root)
    sha = asset.get("sha256")
    if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
        raise ManifestError("media asset sha256 must be 64 lowercase hex characters")
    size = asset.get("bytes")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise ManifestError("media asset bytes must be a positive integer")
    media_type = asset.get("media_type")
    if media_type not in _MEDIA_TYPES or media_type != expected_type:
        raise ManifestError(f"unexpected media type {media_type!r}")
    if asset.get("width") != 480 or asset.get("height") != 480:
        raise ManifestError("managed media must be 480x480")
    if not isinstance(asset.get("imported_at"), str) or not asset["imported_at"]:
        raise ManifestError("media asset imported_at is required")


def empty_slot() -> dict:
    return {"photo": None, "video": None}


def empty_set(label: str, source: str = "manual") -> dict:
    return {
        "label": str(label).strip() or "Untitled set",
        "source": str(source).strip() or "manual",
        "slots": {status: empty_slot() for status in STATUSES},
    }


def empty_manifest(bot_targets: dict | None = None) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": 0,
        "statuses": list(STATUSES),
        "sets": {},
        "bot_targets": copy.deepcopy(bot_targets or {}),
    }


def validate_manifest(data: Any, library_root: Path) -> dict:
    if not isinstance(data, dict):
        raise ManifestError("manifest must be a JSON object")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ManifestError(f"schema_version must be {SCHEMA_VERSION}")
    if data.get("statuses") != list(STATUSES):
        raise ManifestError("statuses must be the immutable canonical seven-state list")
    revision = data.get("revision", 0)
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        raise ManifestError("revision must be a non-negative integer")

    sets = data.get("sets")
    targets = data.get("bot_targets")
    if not isinstance(sets, dict) or not isinstance(targets, dict):
        raise ManifestError("sets and bot_targets must be objects")

    for set_id, media_set in sets.items():
        validate_id(set_id, "set id")
        if not isinstance(media_set, dict):
            raise ManifestError(f"set {set_id!r} must be an object")
        if not isinstance(media_set.get("label"), str) or not media_set["label"].strip():
            raise ManifestError(f"set {set_id!r} requires a label")
        if not isinstance(media_set.get("source"), str) or not media_set["source"].strip():
            raise ManifestError(f"set {set_id!r} requires a source")
        slots = media_set.get("slots")
        if not isinstance(slots, dict) or tuple(slots) != STATUSES:
            raise ManifestError(f"set {set_id!r} must contain exactly seven ordered slots")
        for status, slot in slots.items():
            if not isinstance(slot, dict):
                raise ManifestError(f"slot {set_id}/{status} must be an object")
            unknown = set(slot) - {"photo", "video", "fallback_from"}
            if unknown:
                raise ManifestError(f"unknown slot fields: {sorted(unknown)}")
            _validate_asset(slot.get("photo"), library_root, "image/png")
            _validate_asset(slot.get("video"), library_root, "video/webm")
            fallback = slot.get("fallback_from")
            if fallback is not None and fallback not in STATUSES:
                raise ManifestError(f"invalid fallback state {fallback!r}")
            if fallback == status:
                raise ManifestError("a slot cannot fall back to itself")
        for status in STATUSES:
            resolve_slot(data, set_id, status, require_photo=False)

    for target_id, target in targets.items():
        validate_id(target_id, "target id")
        if not isinstance(target, dict):
            raise ManifestError(f"target {target_id!r} must be an object")
        if not isinstance(target.get("label"), str) or not target["label"].strip():
            raise ManifestError(f"target {target_id!r} requires a label")
        set_id = target.get("set_id")
        if set_id is not None and set_id not in sets:
            raise ManifestError(f"target {target_id!r} references unknown set {set_id!r}")
    return data


def resolve_slot(data: dict, set_id: str, status: str, *, require_photo: bool = True) -> dict:
    """Resolve the photo fallback chain while leaving video state-specific."""
    validate_id(set_id, "set id")
    if status not in STATUSES:
        raise ManifestError(f"unknown status {status!r}")
    media_set = (data.get("sets") or {}).get(set_id)
    if media_set is None:
        raise ManifestError(f"unknown set {set_id!r}")
    original = media_set["slots"][status]
    photo = original.get("photo")
    fallback_from = None
    cursor = status
    seen = {status}
    while photo is None:
        nxt = media_set["slots"][cursor].get("fallback_from")
        if not nxt:
            break
        if nxt in seen:
            raise ManifestError(f"fallback loop in {set_id}/{status}")
        seen.add(nxt)
        cursor = nxt
        photo = media_set["slots"][cursor].get("photo")
        fallback_from = cursor
    if require_photo and photo is None:
        raise ManifestError(f"no photo or fallback for {set_id}/{status}")
    return {
        "photo": photo,
        "video": original.get("video"),
        "fallback_from": fallback_from,
    }
