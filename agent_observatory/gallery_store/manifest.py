"""Atomic persistence and pending-edit support for Gallery schema-v2 manifests."""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from pathlib import Path

from common import atomic as _atomic

from .model import ManifestError, RevisionConflict, empty_manifest, validate_manifest

PKG_ROOT = Path(__file__).resolve().parent.parent
DATA_ROOT = PKG_ROOT / "gallery_store" / "data"
LIBRARY_ROOT = PKG_ROOT / "static" / "holo" / "library"
MANIFEST_PATH = DATA_ROOT / "gallery_manifest.json"
PENDING_PATH = DATA_ROOT / "gallery_manifest.pending.json"

DEFAULT_TARGETS = {
    "codex": {"label": "Azure Bot", "set_id": None},
    "claude": {"label": "Ember Bot", "set_id": None},
    "local": {"label": "Slate Bot", "set_id": None},
}


def _atomic_json_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, indent=2, sort_keys=False, ensure_ascii=True) + "\n"
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        _atomic.replace(name, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


# Validated-manifest cache, keyed by the file's (mtime, size). read() is on the hot path —
# /api/terminals resolves media for every pane on every poll, each call re-reading and re-VALIDATING
# the whole manifest. validate_manifest runs validate_relative_path on ~all assets, and that does two
# pathlib .resolve() filesystem walks per asset (~hundreds of stat syscalls per read). Under multiple
# tabs that hammered the FS + GIL and starved every other request (the "qwen 30s render"). The
# manifest only changes when it is written, so memoize the validated result by (mtime, size) and
# hand back a deep copy (callers may mutate). A write() changes the mtime, so the cache self-invalidates.
_READ_CACHE: dict = {}


def read(path: Path | None = None, *, create: bool = False) -> dict:
    path = Path(path or MANIFEST_PATH)
    if not path.exists():
        data = empty_manifest(DEFAULT_TARGETS)
        if create:
            write(data, path=path, expected_revision=None, bump=False)
        return data
    cache_key = None
    try:
        st = path.stat()
        cache_key = (str(path), st.st_mtime_ns, st.st_size)
        cached = _READ_CACHE.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)
    except OSError:
        cache_key = None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"cannot read manifest {path}: {exc}") from exc
    validated = validate_manifest(data, LIBRARY_ROOT)
    if cache_key is not None:
        _READ_CACHE.clear()                  # only ever cache the current file version
        _READ_CACHE[cache_key] = copy.deepcopy(validated)
    return validated


#: Every read-modify-write of the saved / pending manifest runs under this lock (GAL-03): the
#: routes run in worker threads, and an unlocked check-then-write let parallel stage calls lose
#: edits and two same-revision commits both report success. Re-entrant — the store's mutators
#: hold it across their whole read → validate → write, and these helpers take it again.
MANIFEST_LOCK = threading.RLock()


def write(data: dict, *, path: Path | None = None, expected_revision: int | None = None,
          bump: bool = True) -> dict:
    with MANIFEST_LOCK:
        return _write(data, path=path, expected_revision=expected_revision, bump=bump)


def _write(data: dict, *, path: Path | None = None, expected_revision: int | None = None,
           bump: bool = True) -> dict:
    path = Path(path or MANIFEST_PATH)
    out = copy.deepcopy(data)
    current_revision = None
    if path.exists():
        current_revision = read(path).get("revision", 0)
    if expected_revision is not None and current_revision != expected_revision:
        raise RevisionConflict(
            f"stale revision {expected_revision}; current revision is {current_revision}")
    if bump:
        out["revision"] = (current_revision if current_revision is not None else out.get("revision", 0)) + 1
    validate_manifest(out, LIBRARY_ROOT)
    _atomic_json_write(path, out)
    return out


def read_pending() -> dict | None:
    if not PENDING_PATH.exists():
        return None
    try:
        return read(PENDING_PATH)
    except ManifestError:
        # A corrupt pending preview is never allowed to poison the saved manifest.
        return None


def stage(data: dict, *, expected_revision: int) -> dict:
    with MANIFEST_LOCK:
        return _stage(data, expected_revision=expected_revision)


def _stage(data: dict, *, expected_revision: int) -> dict:
    saved = read()
    if saved["revision"] != expected_revision:
        raise RevisionConflict(
            f"stale revision {expected_revision}; current revision is {saved['revision']}")
    out = copy.deepcopy(data)
    out["revision"] = expected_revision
    validate_manifest(out, LIBRARY_ROOT)
    _atomic_json_write(PENDING_PATH, out)
    return out


def commit_pending(*, expected_revision: int) -> dict:
    with MANIFEST_LOCK:
        return _commit_pending(expected_revision=expected_revision)


def _commit_pending(*, expected_revision: int) -> dict:
    pending = read_pending()
    if pending is None:
        raise ManifestError("nothing staged")
    saved = read()
    if saved["revision"] != expected_revision or pending["revision"] != expected_revision:
        raise RevisionConflict(
            f"stale revision {expected_revision}; current revision is {saved['revision']}")
    committed = write(pending, expected_revision=expected_revision)
    try:
        PENDING_PATH.unlink()
    except FileNotFoundError:
        pass
    return committed


def discard_pending() -> dict:
    with MANIFEST_LOCK:
        try:
            PENDING_PATH.unlink()
        except FileNotFoundError:
            pass
        return read()
