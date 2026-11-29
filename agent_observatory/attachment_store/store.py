"""The private image-attachment store behind screenshot paste/drop (Live composer + Station).

WHERE. ``$OBSERVATORY_ATTACHMENTS_DIR`` if set, else the OS's own per-user data directory +
``agent-observatory/attachments`` — operator data, outside every checkout:

    Linux    ``$XDG_DATA_HOME`` or ``~/.local/share``
    macOS    ``$XDG_DATA_HOME`` if exported, else ``~/Library/Application Support``
    Windows  ``%LOCALAPPDATA%`` (else ``~/AppData/Local``) — local, never the roaming profile

A root that resolves inside a git work tree is refused outright, so a misconfigured root can never
put a screenshot into ``git status``. Layout, one directory per pane and ptyd session incarnation::

    <root>/<pane_id>/<incarnation>/<attachment_id>.<png|jpg|webp>   the bytes as uploaded
    <root>/<pane_id>/<incarnation>/<attachment_id>.thumb.png        a ≤320 px preview
    <root>/<pane_id>/<incarnation>/<attachment_id>.json             the manifest

Directories are 0700 and files 0600. On Windows ``chmod`` only toggles read-only, so privacy there
rests on the per-user ``%LOCALAPPDATA%`` ACL (owner + SYSTEM + Administrators by default). File
names are generated (24 random hex); the operator's file name is kept only as a display string
inside the manifest, never as a path.

WHAT IS ACCEPTED. PNG, JPEG and static WebP, recognised by magic bytes AND by the decoder agreeing
with them; ≤ 5 MiB, ≤ 16 megapixels and ≤ 8192 px on the longest edge, checked from the header
BEFORE any pixel is decoded; then a full decode, so a truncated or corrupt file is refused rather
than stored. Animation (APNG, animated WebP) is refused. Everything else — SVG, HTML, GIF, video —
fails the magic check.

LIFECYCLE. ``staged`` (uploaded, in a draft) → ``sending`` (claimed by exactly one send, under a
lock, so a double Enter cannot type the same images twice) → ``sent`` (bytes crossed the PTY) or
back to ``staged`` (refused before any write). ``sweep`` deletes a staged upload after 24 h and a
sent one after ``settings.retention_days()`` (7 | 30 | 90, default 30; read on every sweep, so a
change on /settings applies without a restart). ``clear_sent`` deletes every ``sent`` image now.
Nothing here is tied to a pane closing: a closed pane's images stay until the sweep.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path

from common import atomic

from attachment_store import settings as _settings

log = logging.getLogger("agent_observatory")

MAX_BYTES = 5 * 1024 * 1024
MAX_PIXELS = 16_000_000
MAX_EDGE = 8192
#: THE one safety ceiling on images in a message — the same for every agent, not shown in Settings
#: and not adjustable. It only stops an accidental folder drop; it is not a CLI limit. A CLI that
#: failed the 20-image test carries its own ``max_images`` in image_adapters.json.
MAX_PER_TURN = 20
#: One upload request carries a handful of files (the clients send one each), bounded on its own.
MAX_FILES_PER_REQUEST = 4
MAX_REQUEST_BYTES = MAX_FILES_PER_REQUEST * MAX_BYTES + 256 * 1024
#: A pane's staged (unsent) uploads — room for two full drafts, bounded against a loop.
MAX_STAGED_PER_PANE = 40
STAGED_TTL_S = 24 * 3600
SWEEP_EVERY_S = 600
THUMB_EDGE = 320

_ID_RE = re.compile(r"^[0-9a-f]{24}$")
_PANE_RE = re.compile(r"^[A-Za-z0-9_.%:-]{1,80}$")
_EXT = {"png": "png", "jpeg": "jpg", "webp": "webp"}
_MIME = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}

_lock = threading.RLock()
#: bounded decode: at most two images are being decoded at any moment
_decode_slots = threading.BoundedSemaphore(2)
_last_sweep = 0.0


class AttachmentError(ValueError):
    """A refused upload or claim; ``status`` is the HTTP status the route answers with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ root


def data_home(os_name: str | None = None) -> Path:
    """The per-user data directory of this OS (the table in the module docstring)."""
    if os_name is None:
        from observatory.platform import current_os
        os_name = current_os()
    home = Path(os.path.expanduser("~"))
    if os_name == "windows":
        local = os.environ.get("LOCALAPPDATA", "").strip()
        return Path(local) if local else home / "AppData" / "Local"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg)
    if os_name == "darwin":
        return home / "Library" / "Application Support"
    return home / ".local" / "share"


def root() -> Path:
    env = os.environ.get("OBSERVATORY_ATTACHMENTS_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return data_home() / "agent-observatory" / "attachments"


def _inside_git_checkout(path: Path) -> bool:
    p = path.resolve()
    for parent in (p, *p.parents):
        if (parent / ".git").exists():
            return True
    return False


def _ensure_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _checked_root() -> Path:
    r = root()
    _ensure_dir(r)
    if _inside_git_checkout(r):
        raise AttachmentError(
            f"the attachment store {r} is inside a git checkout — refusing to save screenshots "
            "there; set OBSERVATORY_ATTACHMENTS_DIR to a folder outside every repository",
            status=500)
    return r


def _safe_component(value: str, what: str) -> str:
    value = str(value or "")
    if not _PANE_RE.match(value) or value in (".", ".."):
        raise AttachmentError(f"bad {what}", status=400)
    return value


def _write_private(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + f".tmp{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        atomic.replace(tmp, path)   # retried while a reader holds it open (Windows)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_manifest(path: Path, manifest: dict) -> None:
    _write_private(path, json.dumps(manifest, indent=1, sort_keys=True).encode())


def _read_manifest(path: Path) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


# ------------------------------------------------------------------ validation


def sniff(data: bytes) -> str:
    """The format the MAGIC BYTES claim: ``png`` / ``jpeg`` / ``webp``, or ``""``."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return ""


def validate(data: bytes) -> dict:
    """Validate one upload; returns ``{fmt, width, height}`` or raises AttachmentError.

    Header limits are checked BEFORE the pixels are decoded (a decompression bomb is refused on
    its declared size), then the full decode proves the file is intact."""
    if not data:
        raise AttachmentError("empty file", status=400)
    if len(data) > MAX_BYTES:
        raise AttachmentError(f"image too large ({len(data)} bytes; max {MAX_BYTES})", status=413)
    fmt = sniff(data)
    if not fmt:
        raise AttachmentError("not a PNG, JPEG or WebP image (only screenshots and photos "
                              "in those formats can be attached)", status=415)
    from PIL import Image
    with _decode_slots:
        try:
            img = Image.open(io.BytesIO(data))
        except Exception as exc:  # noqa: BLE001 — any decoder refusal is a bad file
            raise AttachmentError(f"unreadable image ({exc.__class__.__name__})", status=422)
        with img:
            decoded = str(img.format or "").lower()
            if decoded != fmt:
                raise AttachmentError(f"file contents ({decoded or 'unknown'}) do not match its "
                                      f"{fmt.upper()} signature", status=415)
            w, h = img.size
            if w <= 0 or h <= 0:
                raise AttachmentError("image has no pixels", status=422)
            if max(w, h) > MAX_EDGE:
                raise AttachmentError(f"image is {w}×{h}; the longest edge may be at most "
                                      f"{MAX_EDGE} px", status=413)
            if w * h > MAX_PIXELS:
                raise AttachmentError(f"image is {w}×{h} ({w * h / 1e6:.1f} MP); max "
                                      f"{MAX_PIXELS / 1e6:.0f} MP", status=413)
            if getattr(img, "is_animated", False) or int(getattr(img, "n_frames", 1) or 1) > 1:
                raise AttachmentError("animated images cannot be attached", status=415)
            try:
                img.load()
            except Exception as exc:  # noqa: BLE001 — truncated / corrupt pixel data
                raise AttachmentError(f"corrupt image data ({exc.__class__.__name__})",
                                      status=422)
            thumb = img.copy()
    thumb.thumbnail((THUMB_EDGE, THUMB_EDGE))
    if thumb.mode not in ("RGB", "RGBA"):
        thumb = thumb.convert("RGBA")
    buf = io.BytesIO()
    thumb.save(buf, "PNG", optimize=True)
    return {"fmt": fmt, "width": w, "height": h, "thumb": buf.getvalue()}


def _display_name(name: str) -> str:
    """The operator's file name, for the chip label ONLY — never a path component."""
    base = os.path.basename(str(name or "").replace("\\", "/"))
    base = "".join(ch for ch in base if ch.isprintable() and ch not in "\r\n\t")
    return base[:80]


# ------------------------------------------------------------------ public API


def save(pane_id: str, incarnation: str, data: bytes, *, name: str = "",
         surface: str = "", gesture: str = "") -> dict:
    """Validate and store one image for ``pane_id``. Never touches a PTY."""
    pane_id = _safe_component(pane_id, "pane id")
    incarnation = _safe_component(incarnation or "0", "session")
    info = validate(data)
    maybe_sweep()
    r = _checked_root()
    with _lock:
        if staged_count(pane_id) >= MAX_STAGED_PER_PANE:
            raise AttachmentError("too many unsent images for this terminal — send or remove "
                                  "some first", status=429)
        d = r / pane_id
        _ensure_dir(d)
        d = d / incarnation
        _ensure_dir(d)
        att_id = secrets.token_hex(12)
        ext = _EXT[info["fmt"]]
        _write_private(d / f"{att_id}.{ext}", data)
        _write_private(d / f"{att_id}.thumb.png", info["thumb"])
        manifest = {
            "id": att_id, "pane_id": pane_id, "incarnation": incarnation,
            "state": "staged", "created_at": time.time(), "sent_at": None, "input_seq": None,
            "mime": _MIME[info["fmt"]], "ext": ext, "bytes": len(data),
            "width": info["width"], "height": info["height"],
            "sha256": hashlib.sha256(data).hexdigest(),
            "name": _display_name(name),
            "surface": surface if surface in ("live", "station") else "",
            "gesture": gesture if gesture in ("paste", "drop", "picker") else "",
        }
        _write_manifest(d / f"{att_id}.json", manifest)
    return public(manifest)


def public(manifest: dict) -> dict:
    """What a client may see of an attachment (no path)."""
    return {k: manifest.get(k) for k in ("id", "pane_id", "state", "mime", "bytes", "width",
                                          "height", "name")}


def _manifest_path(att_id: str) -> Path | None:
    if not _ID_RE.match(str(att_id or "")):
        return None
    r = root()
    if not r.is_dir():
        return None
    hits = list(r.glob(f"*/*/{att_id}.json"))
    return hits[0] if len(hits) == 1 else None


def get(att_id: str) -> dict | None:
    """The manifest for ``att_id`` (with its private ``_dir``), or None."""
    path = _manifest_path(att_id)
    if path is None:
        return None
    m = _read_manifest(path)
    if not m or m.get("id") != att_id:
        return None
    m["_dir"] = str(path.parent)
    return m


def thumbnail(att_id: str, pane_id: str) -> bytes | None:
    """The preview PNG, only to a caller naming the OWNING pane (else None → 404)."""
    m = get(att_id)
    if not m or str(m.get("pane_id")) != str(pane_id or ""):
        return None
    try:
        with open(Path(m["_dir"]) / f"{att_id}.thumb.png", "rb") as fh:
            return fh.read()
    except OSError:
        return None


def staged_count(pane_id: str) -> int:
    d = root() / pane_id
    if not d.is_dir():
        return 0
    n = 0
    for mp in d.glob("*/*.json"):
        m = _read_manifest(mp)
        if m and m.get("state") in ("staged", "sending"):
            n += 1
    return n


def claim(pane_id: str, ids: list) -> list[str]:
    """Move ``ids`` (in order) from ``staged`` to ``sending`` for ONE send and return their
    absolute paths. All-or-nothing, under the store lock: an id that is unknown, belongs to
    another pane, or is already sending/sent refuses the whole claim (a double Enter, a stale
    draft), and nothing changes state."""
    if not isinstance(ids, list) or not ids:
        raise AttachmentError("attachment_ids must be a non-empty list", status=400)
    if len(ids) > MAX_PER_TURN:
        raise AttachmentError(f"at most {MAX_PER_TURN} images per message", status=400)
    if len(set(map(str, ids))) != len(ids):
        raise AttachmentError("an image is listed twice", status=400)
    with _lock:
        found = []
        for att_id in ids:
            m = get(str(att_id)) if isinstance(att_id, str) else None
            if not m or str(m.get("pane_id")) != str(pane_id):
                raise AttachmentError("an attached image is not known for this terminal "
                                      "(expired or from another terminal) — remove it and "
                                      "attach it again", status=409)
            if m.get("state") != "staged":
                raise AttachmentError("these images were already sent (or are being sent) — "
                                      "nothing was typed again", status=409)
            path = Path(m["_dir"]) / f"{m['id']}.{m['ext']}"
            if not path.is_file():
                raise AttachmentError("an attached image file is missing — remove it and "
                                      "attach it again", status=409)
            found.append((m, path))
        for m, _ in found:
            _set_state(m, state="sending", claimed_at=time.time())
        return [str(p) for _, p in found]


def _set_state(m: dict, **fields) -> None:
    d = Path(m["_dir"])
    clean = {k: v for k, v in m.items() if k != "_dir"}
    clean.update(fields)
    _write_manifest(d / f"{m['id']}.json", clean)


def release(ids: list) -> None:
    """A claimed send was refused before any byte reached the PTY: back to ``staged``."""
    with _lock:
        for att_id in ids or []:
            m = get(str(att_id))
            if m and m.get("state") == "sending":
                _set_state(m, state="staged", claimed_at=None)


def mark_sent(ids: list, *, input_seq=None, delivered_unverified: bool = False) -> None:
    """Bytes crossed the PTY: the images belong to that turn and are never typed again."""
    with _lock:
        for att_id in ids or []:
            m = get(str(att_id))
            if m and m.get("state") == "sending":
                _set_state(m, state="sent", sent_at=time.time(),
                           input_seq=input_seq if isinstance(input_seq, int) else None,
                           delivery_unverified=bool(delivered_unverified))


def discard(att_id: str, pane_id: str) -> bool:
    """Delete a STAGED upload the operator removed from the draft (sent ones are kept)."""
    with _lock:
        m = get(att_id)
        if not m or str(m.get("pane_id")) != str(pane_id) or m.get("state") != "staged":
            return False
        return _delete_files(Path(m["_dir"]), att_id)[1]


def _delete_files(d: Path, att_id: str) -> tuple[int, bool]:
    """Delete one image's files; ``(bytes actually freed, every file is gone)``. The manifest goes
    LAST, so an image whose picture could not be removed still has its record and is retried by
    the next sweep or Clear instead of being forgotten."""
    freed, ok = 0, True
    files = sorted(d.glob(f"{att_id}.*"), key=lambda p: p.suffix == ".json")
    for p in files:
        try:
            size = p.stat().st_size
            p.unlink()
            freed += size
        except OSError:
            ok = False
            if p.suffix != ".json":
                break              # keep the manifest: the image is still on disk
    return freed, ok and not list(d.glob(f"{att_id}.*"))


def limits() -> dict:
    """The numbers a client needs to pre-check a file (the server enforces every one again)."""
    return {"max_bytes": MAX_BYTES, "max_pixels": MAX_PIXELS, "max_edge": MAX_EDGE,
            "max_per_turn": MAX_PER_TURN, "max_request_bytes": MAX_REQUEST_BYTES,
            "types": ["image/png", "image/jpeg", "image/webp"]}


def save_batch(pane_id: str, incarnation: str, files: list, *, surface: str = "",
               gesture: str = "") -> list[dict]:
    """Store ``files`` (``[(name, bytes)]``) for one pane's draft — ALL or NOTHING: every file is
    validated before any is stored, and a failure while storing removes what was already saved."""
    if len(files) > MAX_FILES_PER_REQUEST:
        raise AttachmentError(f"at most {MAX_FILES_PER_REQUEST} images per upload request "
                              f"(send them one at a time)", status=400)
    for i, (name, data) in enumerate(files):
        try:
            validate(data)
        except AttachmentError as exc:
            raise AttachmentError(f"{name or f'image {i + 1}'}: {exc}", status=exc.status)
    saved: list[dict] = []
    for name, data in files:
        try:
            saved.append(save(pane_id, incarnation, data, name=name, surface=surface,
                              gesture=gesture))
        except AttachmentError:
            for done in saved:
                discard(done["id"], pane_id)
            raise
    return saved


def maybe_sweep() -> None:
    global _last_sweep
    now = time.time()
    if now - _last_sweep < SWEEP_EVERY_S:
        return
    _last_sweep = now
    try:
        sweep(now=now)
    except Exception as exc:  # noqa: BLE001 — retention must never break an upload
        log.warning("attachment sweep failed (%s)", exc)


def sweep(now: float | None = None) -> dict:
    """Delete staged uploads older than 24 h and sent images past retention. A ``sending``
    claim older than an hour (a crashed send) counts as sent: it may have been typed."""
    now = time.time() if now is None else now
    keep_s = _settings.retention_days() * 24 * 3600
    r = root()
    out = {"staged": 0, "sent": 0}
    if not r.is_dir():
        return out
    with _lock:
        for mp in r.glob("*/*/*.json"):
            m = _read_manifest(mp)
            if not m or not _ID_RE.match(str(m.get("id") or "")):
                continue
            if r.resolve() not in mp.parent.resolve().parents:
                continue                       # a link out of the store: never ours to delete
            state = m.get("state")
            if state == "staged" and now - float(m.get("created_at") or 0) > STAGED_TTL_S:
                if _delete_files(mp.parent, m["id"])[1]:
                    out["staged"] += 1
            elif state in ("sent", "sending"):
                at = float(m.get("sent_at") or m.get("claimed_at") or m.get("created_at") or 0)
                if now - at > keep_s:
                    if _delete_files(mp.parent, m["id"])[1]:
                        out["sent"] += 1
        _prune_empty_dirs(r)
    return out


# ------------------------------------------------------------------ usage + clear


def _manifests() -> list[tuple[Path, dict]]:
    r = root()
    if not r.is_dir():
        return []
    out = []
    for mp in r.glob("*/*/*.json"):
        m = _read_manifest(mp)
        if m and _ID_RE.match(str(m.get("id") or "")):
            out.append((mp, m))
    return out


def _disk_bytes(d: Path, att_id: str) -> int:
    total = 0
    for p in d.glob(f"{att_id}.*"):
        try:
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def summary() -> dict:
    """What the store holds, for the Settings readout. Read-only.

    ``bytes`` is everything on disk for the images — the image files, their thumbnails and their
    manifests — not only the pictures. ``unsent`` is ``staged`` + ``sending`` (a draft in an open
    chat box, or a send in flight); ``terminals`` is how many panes have at least one image."""
    r = root()
    counts = {"staged": 0, "sending": 0, "sent": 0}
    total = sent_bytes = 0
    panes = set()
    for mp, m in _manifests():
        state = m.get("state")
        if state not in counts:
            continue
        counts[state] += 1
        size = _disk_bytes(mp.parent, m["id"])
        total += size
        if state == "sent":
            sent_bytes += size
        panes.add(str(m.get("pane_id") or mp.parent.parent.name))
    from observatory.platform import current_os
    # the REAL resolved folder (a link or a relative override shown as what it points at); resolve()
    # never creates anything
    return {"path": str(r.resolve()), "os": current_os(), "path_from_env": bool(os.environ.get("OBSERVATORY_ATTACHMENTS_DIR",
                                                                  "").strip()),
            "images": sum(counts.values()), "bytes": total, "terminals": len(panes),
            "sent": counts["sent"], "sent_bytes": sent_bytes,
            "unsent": counts["staged"] + counts["sending"],
            "retention_days": _settings.retention_days(),
            "staged_ttl_hours": STAGED_TTL_S // 3600}


def clear_sent() -> dict:
    """Delete every ``sent`` image now (the image, its thumbnail and its manifest). Never a
    ``staged`` or ``sending`` one, and never a file outside the store root. Returns what REALLY
    went: ``deleted`` images (every file gone), ``bytes`` actually freed, and ``failed`` images
    that could not be removed (still on disk, still counted as sent)."""
    r = root()
    out = {"deleted": 0, "bytes": 0, "failed": 0}
    if not r.is_dir():
        return out
    base = r.resolve()
    with _lock:
        for mp, m in _manifests():
            if m.get("state") != "sent":
                continue
            d = mp.parent
            if base not in d.resolve().parents:        # the root itself is never a target
                continue
            freed, ok = _delete_files(d, m["id"])
            out["bytes"] += freed
            out["deleted" if ok else "failed"] += 1
        _prune_empty_dirs(r)
    return out


def _real_dir(p: Path) -> bool:
    """A directory that is itself a directory — never a link to one."""
    return p.is_dir() and not p.is_symlink()


def _prune_empty_dirs(r: Path) -> None:
    """Remove empty ``<pane>/<incarnation>`` and ``<pane>`` folders. Links are never followed, so
    a symlinked pane folder cannot lead this out of the store."""
    for pane in sorted(r.iterdir(), reverse=True):
        if not _real_dir(pane):
            continue
        for inc in sorted(pane.iterdir(), reverse=True):
            if _real_dir(inc):
                try:
                    inc.rmdir()        # only succeeds when empty
                except OSError:
                    pass
        try:
            pane.rmdir()
        except OSError:
            pass
