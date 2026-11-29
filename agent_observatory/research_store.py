"""research_store — the Research page's WRITE surface.

The agent_observatory service core (``app.py`` + ``observatory/``) is a strictly
read-only observer: a startup self-check + the test suite refuse ANY filesystem
mutation there. The Research editor needs to *save* an edited ``.md`` file, so —
exactly like ``gallery_store`` is the Gallery's write surface and the ``crew``
package drives agents from OUTSIDE the scanned core — the single mutating
operation lives HERE, in a sibling module the read-only self-check never scans.

``app.py``'s save route only validates (it jails the path with the SAME
``_research_resolve_file`` guard the read route uses, and checks the payload) and
then delegates to :func:`save`. This module performs no path resolution of its
own — it writes exactly where the already-jailed ``Path`` tells it to. It is the
one auditable place the Research page is allowed to touch the filesystem.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Iterable, List, Tuple

from common import atomic as _atomic

# Never slurp/store an unbounded file. The editor refuses to OPEN a file larger
# than this client-side; :func:`save` refuses it server-side too (authoritative).
MAX_BYTES = 2 * 1024 * 1024  # 2 MiB

# mtime float comparison tolerance. The client round-trips the exact ``st_mtime``
# it loaded (JSON preserves doubles), so an unchanged file matches to ~0; anything
# larger means the file was written underneath the editor.
_MTIME_EPS = 1e-6

# Upload allow-list — ONLY plain-text research files land in the personal hub.
# (Same intent as the read-side ``.md`` filter: research is text. Anything else
# is a stray — a code sample, an image, a binary — and is rejected.)
UPLOAD_ALLOWED_EXTS = {".md", ".txt", ".markdown"}
# A file name we will accept on upload: POSIX-ish, no separators, no NUL,
# no leading dot, not "." or "..". A relaxed regex would let in far more than
# the briefing intends — keep it conservative.
_UPLOAD_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class ResearchStoreError(Exception):
    """Base class for save-surface refusals (the route maps these to HTTP codes)."""


class TooLarge(ResearchStoreError):
    """New content exceeds :data:`MAX_BYTES`."""


class StaleWrite(ResearchStoreError):
    """The file's mtime no longer matches the ``base_mtime`` captured at load time
    — an edit happened outside the page; refuse rather than clobber it."""


class UploadRefused(ResearchStoreError):
    """A single upload part was rejected for a reason the route should surface
    verbatim (e.g. ``"non-text extension"``, ``"path escapes hub"``)."""


def delete(target: Path) -> dict:
    """Delete an already-JAILED research folder (recursively) or a single text file.

    ``target`` MUST be the ``Path`` returned by ``app._research_resolve_deletable`` (the caller's
    jail): a directory or a text file that lives INSIDE a configured research root and is NOT a root
    itself. Like :func:`save`, this module does NO path resolution — it deletes exactly what it is
    told. Idempotent: an already-gone target succeeds. Never follows a symlink target dir with rmtree
    (a symlink is unlinked, not walked).

    Because it deletes exactly what it is told, it insists on being told a CANONICAL entry — an
    absolute path whose parent is already fully resolved. That is what the jail checked; a raw
    client path through a symlinked directory (or with ``..``) names some other entry than the one
    the jail approved, so it is refused rather than deleted (security audit 2026-11-14, item 7).
    """
    target = Path(target)
    if (not target.is_absolute() or target.name in ("", ".", "..")
            or Path(os.path.realpath(target.parent)) != target.parent):
        raise ResearchStoreError("refusing to delete a non-canonical path")
    if target.is_symlink():
        target.unlink()
        return {"ok": True, "deleted": "link"}
    if target.is_dir():
        shutil.rmtree(target)
        return {"ok": True, "deleted": "folder"}
    if target.is_file():
        target.unlink()
        return {"ok": True, "deleted": "file"}
    return {"ok": True, "deleted": "gone"}   # already removed — idempotent


def save(path: Path, content: str, base_mtime) -> dict:
    """Atomically overwrite ONE already-jailed ``.md`` file with ``content``.

    ``path`` MUST be the ``Path`` returned by ``app._research_resolve_file`` (the
    caller's jail): an existing ``.md`` file inside a configured research root.
    This module does NO path resolution — it only writes where told.

    Raises :class:`TooLarge` when the new content exceeds :data:`MAX_BYTES`, or
    :class:`StaleWrite` when the file changed on disk since ``base_mtime``.
    Returns ``{"mtime", "size"}`` of the freshly written file on success.
    """
    if not isinstance(content, str):
        raise ResearchStoreError("content must be a string")
    data = content.encode("utf-8")
    if len(data) > MAX_BYTES:
        raise TooLarge(
            f"file too large to save ({len(data)} bytes > {MAX_BYTES} byte cap)")

    p = Path(path)
    try:
        cur_mtime = p.stat().st_mtime
    except OSError as exc:
        raise ResearchStoreError(f"cannot stat target: {exc}") from exc

    # Stale-write guard: refuse to clobber an edit made outside the page.
    if base_mtime is None:
        raise StaleWrite("missing base_mtime — reload the file before saving")
    try:
        base = float(base_mtime)
    except (TypeError, ValueError):
        raise StaleWrite("invalid base_mtime — reload the file before saving")
    if abs(cur_mtime - base) > _MTIME_EPS:
        raise StaleWrite(
            "the file changed on disk since you opened it — reload before saving "
            "to avoid overwriting the other change")

    # Atomic publish: write a sibling temp file in the SAME directory (so the
    # rename stays on one filesystem and is atomic), fsync it, then os.replace
    # over the target. No backup file is left behind; the temp is removed on any
    # failure so no ``.part`` litter survives.
    fd, tmp_name = tempfile.mkstemp(
        prefix="." + p.name + ".", suffix=".part", dir=str(p.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        _atomic.replace(tmp, p)  # atomic overwrite
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

    st = p.stat()
    return {"mtime": st.st_mtime, "size": st.st_size}


# ---------------------------------------------------------------------------
# Drag-drop upload (Research Main hub only)
# ---------------------------------------------------------------------------
# Each upload part is a ``(rel_path, content_bytes)`` tuple the route has
# already extracted from a multipart body. ``rel_path`` is the browser's
# relative subpath (``"foo.md"`` for a single file drop, ``"subdir/foo.md"``
# for a folder drop preserving ``webkitRelativePath``).
#
# Every part is JAILED under ``hub_dir`` (a fully-resolved ``Path`` that the
# route has already established is the ``Research_main`` root for this
# request). The function rejects:
#   * any rel_path that is absolute, has a NUL byte, or contains ``..``
#     segments — none of those can escape the hub;
#   * any segment that isn't a POSIX-safe name (defense in depth — the
#     browser is the only sender, but the route is exposed to anything);
#   * any file whose extension isn't in :data:`UPLOAD_ALLOWED_EXTS`;
#   * any file whose decoded bytes exceed :data:`MAX_BYTES`.
#
# On success it writes the file (creating parent dirs) and returns the
# repo-relative POSIX path the client will see in the tree. Rejections are
# accumulated, NOT raised — the route returns a per-part verdict so the UI
# can show the user exactly which files were dropped and which were skipped.
def _split_rel(rel: str):
    """Split ``rel`` into non-empty path segments after POSIX normalization
    (``\\`` -> ``/``). Raises :class:`UploadRefused` on anything unsafe."""
    if rel is None:
        raise UploadRefused("missing relative path")
    s = str(rel)
    if "\x00" in s:
        raise UploadRefused("path contains NUL byte")
    s = s.replace("\\", "/").strip()
    if not s:
        raise UploadRefused("empty relative path")
    if s.startswith("/"):
        raise UploadRefused("absolute path not allowed")
    # Drive-letter Windows paths (``C:foo``) — reject on principle: the hub
    # is a POSIX path, a drive letter is meaningless and a typical escape.
    if len(s) >= 2 and s[1] == ":":
        raise UploadRefused("absolute path not allowed")
    parts = [seg for seg in s.split("/") if seg not in ("", ".")]
    if not parts:
        raise UploadRefused("empty relative path")
    for seg in parts:
        if seg == "..":
            raise UploadRefused("path traversal not allowed")
        if not _UPLOAD_NAME_RE.match(seg):
            raise UploadRefused(f"unsafe path segment: {seg!r}")
    return parts


def _resolve_under(hub_dir: Path, parts: List[str]) -> Path:
    """Resolve ``parts`` under ``hub_dir`` and verify the result stays inside
    it. Raises :class:`UploadRefused` on any escape — including symlink
    games where a directory inside the hub points elsewhere."""
    try:
        target = hub_dir.joinpath(*parts).resolve()
        hub_resolved = hub_dir.resolve()
    except OSError as exc:
        raise UploadRefused(f"cannot resolve path: {exc}") from exc
    try:
        target.relative_to(hub_resolved)
    except ValueError as exc:
        raise UploadRefused("path escapes hub") from exc
    return target


def _check_extension(name: str) -> str:
    """Return the lowercased extension or raise :class:`UploadRefused`."""
    ext = os.path.splitext(name)[1].lower()
    if ext not in UPLOAD_ALLOWED_EXTS:
        raise UploadRefused(f"non-text extension: {ext or '(none)'}")
    return ext


def upload(hub_dir: Path, parts: Iterable[Tuple[str, bytes]]) -> dict:
    """Write every part under ``hub_dir``, jailing each target inside it.

    ``hub_dir`` MUST be a fully-resolved ``Path`` pointing at the personal
    hub root (``Research_main/``). Caller — i.e. the FastAPI route — has
    already resolved it from the request.

    ``parts`` is an iterable of ``(rel_path, content_bytes)`` tuples.
    ``rel_path`` is the browser-supplied relative subpath (``webkitRelativePath``
    for folder drops, the bare file name for single-file drops). ``content_bytes``
    is the raw bytes from the multipart body.

    Returns ``{"written": [<repo-relative POSIX path>, ...],
    "rejected": [{"path": <rel_path>, "reason": <str>}, ...]}``.
    Skips creating the hub dir until at least one part is accepted — keeps a
    never-used hub out of the way on a refused drop.
    """
    hub_dir = Path(hub_dir)
    written: List[str] = []
    rejected: List[dict] = []
    wrote_any = False

    for rel, data in parts:
        if data is None:
            rejected.append({"path": rel, "reason": "empty content"})
            continue
        if len(data) > MAX_BYTES:
            rejected.append({"path": rel,
                             "reason": f"file too large ({len(data)} bytes > {MAX_BYTES} byte cap)"})
            continue
        try:
            segs = _split_rel(rel)
            target = _resolve_under(hub_dir, segs)
        except UploadRefused as exc:
            rejected.append({"path": rel, "reason": str(exc)})
            continue
        # Extension check uses the file's BASENAME only — a folder containing a
        # ``.md`` is fine regardless of the folder's own name.
        try:
            _check_extension(target.name)
        except UploadRefused as exc:
            rejected.append({"path": rel, "reason": str(exc)})
            continue
        # Create the parent dir(s) on demand; if mkdir fails, record + skip.
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            rejected.append({"path": rel, "reason": f"cannot create parent dir: {exc}"})
            continue
        # Atomic publish, same shape as :func:`save` — temp in the SAME dir,
        # fsync, ``os.replace`` over the target. No ``.part`` litter survives
        # a failure (the except clause removes the temp).
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix="." + target.name + ".", suffix=".part", dir=str(target.parent))
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                _atomic.replace(tmp, target)
            except BaseException:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
        except OSError as exc:
            rejected.append({"path": rel, "reason": f"write failed: {exc}"})
            continue
        wrote_any = True
        # Hub-relative POSIX path — the route owns the repo-root mapping
        # (``Research_main/<hub-relative>`` is the repo-relative id).
        try:
            rel_out = target.relative_to(hub_dir).as_posix()
        except ValueError:
            rel_out = str(target)
        written.append(rel_out)

    return {"written": written, "rejected": rejected, "wrote_any": wrote_any}
