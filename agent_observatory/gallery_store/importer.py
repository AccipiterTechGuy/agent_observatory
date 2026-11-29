"""Validated source scanning, managed import, and reversible legacy-video archive."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageStat

from . import manifest
from .model import STATUSES, ManifestError, empty_manifest, empty_set, validate_manifest

SOURCE_ROOT = Path(os.environ.get(
    "OBSERVATORY_GALLERY_SOURCE",
    str(Path.home() / "Downloads" / "480x480_photos and videos"),
)).resolve()
EXCLUDED_NAME = "Do not use "
PHOTO_MAX_BYTES = 12 * 1024 * 1024
VIDEO_MAX_BYTES = 40 * 1024 * 1024
VIDEO_MAX_SECONDS = 10.0
VIDEO_MIN_SECONDS = 0.25
VIDEO_SUFFIXES = {".mp4", ".webm", ".mkv", ".mov"}

# Security audit 2026-11-14, item 7. ffprobe/ffmpeg pick a demuxer by SNIFFING the content unless
# told otherwise, so a "video" can be a playlist or script that makes ffmpeg open other files or
# URLs it names — an ``ffconcat`` text file named ``.mov``/``.mkv`` was probed as the 480x480
# video it points at, and an HLS playlist named ``.mp4`` only had to contain "ftyp" somewhere in
# its first 16 bytes. Every ffprobe/ffmpeg run on gallery media therefore pins the demuxer for the
# file's suffix (``-f``) and allows the ``file`` protocol only, and the header is checked first.
VIDEO_DEMUXERS = {".mp4": "mp4", ".mov": "mov", ".webm": "webm", ".mkv": "matroska"}
_EBML_MAGIC = b"\x1a\x45\xdf\xa3"
_FTYP_MAX = 4096                     # real ftyp boxes are ~20-40 bytes (a few compatible brands)
_BRAND_RE = re.compile(rb"[0-9A-Za-z][\x20-\x7e]{3}")    # "isom", "mp42", "qt  ", "M4V ", "3gp4"
# Top-level atoms a pre-ftyp (QuickTime 7-era) .mov may start with.
_QT_LEGACY_ATOMS = {b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"}


def _iso_bmff_ok(head: bytes, total: int, *, quicktime: bool) -> bool:
    """A real ISO-BMFF start: a first box whose 32-bit size fits the file, typed ``ftyp`` at
    offset 4, with room for major brand + minor version and a printable major brand. A ``.mov``
    may instead open with a classic QuickTime top-level atom."""
    if len(head) < 16:
        return False
    size = int.from_bytes(head[:4], "big")
    kind = head[4:8]
    if kind == b"ftyp":
        return (16 <= size <= min(total, _FTYP_MAX) and (size - 16) % 4 == 0
                and _BRAND_RE.fullmatch(head[8:12]) is not None)
    if quicktime and kind in _QT_LEGACY_ATOMS:
        return size in (0, 1) or 8 <= size <= total
    return False


def video_header_error(head: bytes, total: int, suffix: str) -> str | None:
    """Why ``head`` (the first 16+ bytes of a ``total``-byte file) is not the container its
    ``suffix`` claims — or None when it is. Runs before any ffprobe/ffmpeg."""
    suffix = suffix.lower()
    if suffix in (".mp4", ".mov"):
        if not _iso_bmff_ok(head, total, quicktime=suffix == ".mov"):
            return f"{suffix[1:].upper()} signature invalid"
        return None
    if suffix in (".webm", ".mkv"):
        return None if head.startswith(_EBML_MAGIC) else f"{suffix[1:].upper()} signature invalid"
    return f"unsupported video type {suffix or '(none)'}"


def _input_args(path: Path) -> list[str]:
    """``-f <demuxer> -protocol_whitelist file -i``-side options for an untrusted input."""
    fmt = VIDEO_DEMUXERS.get(path.suffix.lower())
    if fmt is None:
        raise ManifestError(f"unsupported video type {path.suffix or '(none)'}")
    return ["-f", fmt, "-protocol_whitelist", "file"]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _contained(path: Path, root: Path) -> Path:
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root.resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise ManifestError(f"path is outside configured source root: {path}") from exc
    return resolved


def is_excluded(path: Path, source_root: Path = SOURCE_ROOT) -> bool:
    """True only for the exact trailing-space subtree, checked after resolution."""
    resolved = _contained(path, source_root)
    excluded = (source_root.resolve() / EXCLUDED_NAME).resolve()
    try:
        resolved.relative_to(excluded)
        return True
    except ValueError:
        return False


def normalize_status(filename: str) -> str | None:
    token = Path(filename).stem.lower()
    token = re.sub(r"^(?:vid|video)[_ -]+", "", token)
    token = re.sub(r"[_ -]+(?:vid|video)$", "", token)
    token = re.sub(r"[_ -]+v\d+$", "", token)
    token = re.sub(r"[^a-z]+", "_", token).strip("_")
    aliases = {
        "finnish": "finished",
        "finish": "finished",
        "longidle": "long_idle",
        "long_idle": "long_idle",
    }
    token = aliases.get(token, token)
    return token if token in STATUSES else None


def _probe_png(path: Path) -> dict:
    size = path.stat().st_size
    if size <= 0 or size > PHOTO_MAX_BYTES:
        raise ManifestError(f"PNG size outside limit: {size}")
    if path.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
        raise ManifestError("PNG signature invalid")
    try:
        with Image.open(path) as image:
            # Image.open only parses the header: refuse a wrong size BEFORE load() allocates
            # width*height*channels (a 445 KB 12000x12000 PNG cost ~550 MB — GAL-05).
            width, height = image.size
            mode = image.mode
            fmt = image.format
            if fmt == "PNG" and (width, height) == (480, 480) and mode in ("RGB", "RGBA"):
                image.load()
    except Exception as exc:
        raise ManifestError(f"PNG decode failed: {exc}") from exc
    if fmt != "PNG" or (width, height) != (480, 480) or mode not in ("RGB", "RGBA"):
        raise ManifestError(f"PNG must be decoded 480x480 RGB/RGBA, got {width}x{height} {mode}")
    return {"bytes": size, "width": width, "height": height, "mode": mode,
            "media_type": "image/png", "sha256": sha256_file(path)}


def _ffprobe(path: Path) -> dict:
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", *_input_args(path),
             "-show_streams", "-show_format", "-of", "json", str(path)],
            check=True, capture_output=True, text=True, timeout=20,
         encoding="utf-8")
        return json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise ManifestError(f"video probe failed: {exc}") from exc


def _probe_video(path: Path) -> dict:
    size = path.stat().st_size
    if size <= 0 or size > VIDEO_MAX_BYTES:
        raise ManifestError(f"video size outside limit: {size}")
    with path.open("rb") as fh:
        head = fh.read(16)
    problem = video_header_error(head, size, path.suffix)
    if problem:
        raise ManifestError(problem)
    info = _ffprobe(path)
    streams = info.get("streams") or []
    videos = [s for s in streams if s.get("codec_type") == "video"]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    unsafe = [s for s in streams if s.get("codec_type") not in ("video", "audio")]
    if len(videos) != 1 or len(audio) > 1 or unsafe:
        raise ManifestError("video must contain one video stream, at most one audio stream, and no extras")
    video = videos[0]
    width, height = int(video.get("width", 0)), int(video.get("height", 0))
    try:
        duration = float((info.get("format") or {}).get("duration") or video.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    if (width, height) != (480, 480):
        raise ManifestError(f"video must be 480x480, got {width}x{height}")
    if not VIDEO_MIN_SECONDS <= duration <= VIDEO_MAX_SECONDS:
        raise ManifestError(f"video duration outside limit: {duration:.3f}s")
    return {"bytes": size, "width": width, "height": height, "duration_s": round(duration, 3),
            "codec": video.get("codec_name"), "has_audio": bool(audio),
            "media_type": "video/mp4" if path.suffix.lower() == ".mp4" else "video/webm",
            "sha256": sha256_file(path)}


def _first_frame(path: Path) -> Image.Image:
    try:
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", *_input_args(path), "-i", str(path),
             "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"],
            check=True, capture_output=True, timeout=25,
        )
        with Image.open(io.BytesIO(proc.stdout)) as image:
            return image.convert("RGB").copy()
    except Exception as exc:
        raise ManifestError(f"first-frame decode failed: {exc}") from exc


def frame_similarity(photo: Path, video: Path) -> float:
    with Image.open(photo) as still:
        a = still.convert("RGB")
    b = _first_frame(video)
    if a.size != b.size:
        return 0.0
    rms = sum(ImageStat.Stat(ImageChops.difference(a, b)).rms) / 3.0
    return round(max(0.0, 1.0 - rms / 255.0), 5)


def scan_source(source_root: Path = SOURCE_ROOT, *, score_frames: bool = True) -> dict:
    root = source_root.resolve(strict=True)
    sets: dict[str, dict] = {}
    excluded: list[str] = []
    errors: list[dict] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if is_excluded(path, root):
            excluded.append(rel)
            continue
        match = re.fullmatch(r"Robot\s+(\d+)", path.relative_to(root).parts[0], re.I)
        if not match or path.suffix.lower() not in ({".png"} | VIDEO_SUFFIXES):
            continue
        robot_n = int(match.group(1))
        set_id = f"robot-{robot_n:02d}"
        entry = sets.setdefault(set_id, {"label": f"Robot {robot_n}", "photos": [], "videos": [], "candidates": {}})
        status = normalize_status(path.name)
        if status is None:
            errors.append({"path": rel, "error": "unrecognized status filename"})
            continue
        try:
            meta = _probe_png(path) if path.suffix.lower() == ".png" else _probe_video(path)
        except ManifestError as exc:
            errors.append({"path": rel, "error": str(exc)})
            continue
        item = {"path": rel, "status": status, **meta}
        entry["photos" if path.suffix.lower() == ".png" else "videos"].append(item)

    for set_id, entry in sets.items():
        for status in STATUSES:
            photos = [p for p in entry["photos"] if p["status"] == status]
            videos = [v for v in entry["videos"] if v["status"] == status]
            candidate: dict[str, Any] = {"photos": photos, "videos": videos, "decision": "approved"}
            if not photos and status == "thinking" and set_id == "robot-07":
                candidate.update(decision="missing", fallback_from="idle")
            elif not photos and status == "exited":
                candidate.update(decision="missing", fallback_from="long_idle")
            elif not photos:
                candidate["decision"] = "missing"
            if len(videos) > 1 or (set_id == "robot-03" and status in ("working", "finished")):
                candidate["decision"] = "manual_review"
            if set_id == "robot-04" and status == "idle":
                candidate["decision"] = "manual_review"
            if any(video.get("has_audio") for video in videos):
                candidate["decision"] = "manual_review"
                candidate.setdefault("warnings", []).append("source contains audio; canonical import strips it")
            if photos and videos and score_frames:
                scores = []
                for photo in photos:
                    for video in videos:
                        try:
                            score = frame_similarity(root / photo["path"], root / video["path"])
                        except ManifestError as exc:
                            errors.append({"path": video["path"], "error": str(exc)})
                            score = None
                        scores.append({"photo": photo["path"], "video": video["path"], "score": score})
                candidate["scores"] = scores
            entry["candidates"][status] = candidate
        entry["photo_count"] = len(entry["photos"])
        entry["video_count"] = len(entry["videos"])
    return {
        "ok": not errors,
        "source_root": str(root),
        "excluded_root": str(root / EXCLUDED_NAME),
        "excluded": excluded,
        "sets": dict(sorted(sets.items())),
        "errors": errors,
        "generated_at": _utc_now(),
    }


def _legacy_videos(holo_root: Path, library_root: Path) -> list[Path]:
    out = []
    library = library_root.resolve()
    for path in sorted(holo_root.resolve().rglob("*")):
        if not path.is_file() or path.suffix.lower() not in VIDEO_SUFFIXES:
            continue
        try:
            path.resolve().relative_to(library)
            continue
        except ValueError:
            out.append(path)
    return out


def archive_legacy_videos(*, holo_root: Path | None = None, data_root: Path | None = None,
                          commit: bool = False, timestamp: str | None = None) -> dict:
    holo_root = Path(holo_root or (manifest.PKG_ROOT / "static" / "holo"))
    data_root = Path(data_root or manifest.DATA_ROOT)
    timestamp = timestamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_root = data_root / "archive" / f"legacy-videos-{timestamp}"
    files = _legacy_videos(holo_root, holo_root / "library")
    entries = [{"path": p.relative_to(holo_root).as_posix(), "sha256": sha256_file(p),
                "bytes": p.stat().st_size, "archived_at": _utc_now()} for p in files]
    result = {"ok": True, "dry_run": not commit, "count": len(entries),
              "archive_root": str(archive_root), "files": entries}
    if not commit:
        return result
    if archive_root.exists():
        raise ManifestError(f"archive already exists: {archive_root}")
    archive_root.mkdir(parents=True)
    moved: list[tuple[Path, Path]] = []
    try:
        for entry, src in zip(entries, files):
            dest = archive_root / entry["path"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, dest)
            moved.append((src, dest))
        (archive_root / "inventory.json").write_text(
            json.dumps({"schema_version": 1, "holo_root": str(holo_root.resolve()),
                        "created_at": _utc_now(), "files": entries}, indent=2) + "\n",
            encoding="utf-8",
        )
    except Exception:
        for src, dest in reversed(moved):
            src.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                os.replace(dest, src)
        shutil.rmtree(archive_root, ignore_errors=True)
        raise
    if _legacy_videos(holo_root, holo_root / "library"):
        raise ManifestError("legacy videos remain active after archive")
    return result


def rollback_archive(inventory_path: Path, holo_root: Path | None = None) -> dict:
    inventory_path = inventory_path.resolve(strict=True)
    data = json.loads(inventory_path.read_text(encoding="utf-8"))
    recorded_root = Path(data["holo_root"]).resolve()
    # Worktree-safety: the restore target is THIS checkout's static/holo (default), or an explicit
    # override for tests — always re-resolved against manifest.PKG_ROOT, NEVER the absolute snapshot
    # baked into the inventory. Refuse if that snapshot doesn't match the target, so a stale root
    # (a since-deleted .crew-worktrees/<id>/…/static/holo) OR a foreign one that still exists on
    # disk (another checkout's static/holo) can't silently drive a wrong-target restore + phantom
    # dest.parent.mkdir below.
    target_root = (
        Path(holo_root).resolve() if holo_root is not None
        else (manifest.PKG_ROOT / "static" / "holo").resolve()
    )
    if recorded_root != target_root:
        raise ManifestError(
            f"inventory holo_root {recorded_root} does not match this checkout's restore target "
            f"{target_root}; refusing to restore to a stale/foreign path"
        )
    holo_root = target_root
    archive_root = inventory_path.parent
    restored = []
    for entry in data.get("files") or []:
        rel = Path(entry["path"])
        if rel.is_absolute() or ".." in rel.parts:
            raise ManifestError(f"unsafe inventory path: {rel}")
        src = (archive_root / rel).resolve()
        dest = (holo_root / rel).resolve()
        src.relative_to(archive_root)
        dest.relative_to(holo_root)
        if sha256_file(src) != entry["sha256"]:
            raise ManifestError(f"archive hash mismatch: {rel}")
        if dest.exists():
            raise ManifestError(f"refusing to overwrite active path: {rel}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dest)
        restored.append(rel.as_posix())
    return {"ok": True, "restored": restored, "count": len(restored)}


def _select(items: list[dict], *, preferred_name: str | None = None) -> dict | None:
    if not items:
        return None
    if preferred_name:
        matches = [item for item in items if Path(item["path"]).name == preferred_name]
        if len(matches) != 1:
            raise ManifestError(f"manual selection {preferred_name!r} did not match exactly once")
        return matches[0]
    ranked = sorted(items, key=lambda item: (
        bool(re.search(r"[_ -]v\d+\.", item["path"], re.I)),
        len(Path(item["path"]).name),
        item["path"],
    ))
    if len({item["sha256"] for item in items}) > 1:
        raise ManifestError(
            f"multiple distinct candidates require manual selection: {[i['path'] for i in items]}")
    return ranked[0]


def _asset_record(path: Path, relative_path: str, imported_at: str, media_type: str,
                  *, duration_s: float | None = None, similarity: float | None = None) -> dict:
    info = _probe_png(path) if media_type == "image/png" else _probe_video(path)
    out = {
        "path": relative_path,
        "sha256": info["sha256"],
        "bytes": info["bytes"],
        "width": info["width"],
        "height": info["height"],
        "media_type": media_type,
        "imported_at": imported_at,
    }
    if duration_s is not None:
        out["duration_s"] = duration_s
    if similarity is not None:
        out["first_frame_similarity"] = similarity
    return out


def _transcode_webm(source: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    src_args = _input_args(source)
    dest_args = _input_args(dest)
    cmd = [
        "ffmpeg", "-y", "-v", "error", *src_args, "-i", str(source), "-map", "0:v:0", "-an",
        "-map_metadata", "-1", "-vf", "scale=480:480:flags=lanczos", "-r", "24",
        "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "32", "-deadline", "good",
        "-cpu-used", "2", "-row-mt", "0", "-threads", "1", "-pix_fmt", "yuv420p",
        "-fflags", "+bitexact", "-flags:v", "+bitexact", str(dest),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
        subprocess.run(
            ["ffmpeg", "-v", "error", *dest_args, "-i", str(dest), "-f", "null", "-"],
            check=True, capture_output=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ManifestError(f"video conversion failed for {source.name}: {exc}") from exc


def import_media_sets(source_root: Path = SOURCE_ROOT, *, approve_audio_strip: bool = False,
                      pair_selections: dict[str, dict] | None = None,
                      target_assignments: dict[str, str | None] | None = None) -> dict:
    """Copy/transcode the seven sets and atomically publish the schema-v2 manifest."""
    root = source_root.resolve(strict=True)
    report = scan_source(root, score_frames=True)
    if not report["ok"]:
        raise ManifestError(f"source scan has {len(report['errors'])} validation errors")
    pair_selections = pair_selections or {}
    videos = [video for media_set in report["sets"].values() for video in media_set["videos"]]
    if any(video.get("has_audio") for video in videos) and not approve_audio_strip:
        raise ManifestError("source videos contain audio; explicit approve_audio_strip is required")
    # These slots have two candidate videos in the original source, so they need a human pick —
    # but only when the source actually holds that set (robot-03/04 are sold separately and are
    # absent from the public tree).
    required = {
        slot for slot in ("robot-03/working", "robot-03/finished", "robot-04/idle")
        if slot.split("/", 1)[0] in report["sets"]
    }
    missing = required - set(pair_selections)
    if missing:
        raise ManifestError(f"manual pair selections required: {sorted(missing)}")

    imported_at = _utc_now()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    imports_root = manifest.DATA_ROOT / "imports"
    imports_root.mkdir(parents=True, exist_ok=True)
    report_path = imports_root / f"import-{run_id}-report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    work_root = Path(tempfile.mkdtemp(prefix=f"import-{run_id}-", dir=imports_root))
    published: list[Path] = []
    try:
        targets = {
            "codex": {"label": "Azure Bot", "set_id": "robot-01"},
            "claude": {"label": "Ember Bot", "set_id": "robot-02"},
            # robot-01/02 are the two sets the public tree ships; the rest are sold separately.
            "local": {"label": "Slate Bot", "set_id": "robot-01"},
        }
        if target_assignments:
            for target_id, set_id in target_assignments.items():
                if target_id in targets:
                    targets[target_id]["set_id"] = set_id
                else:
                    targets[target_id] = {
                        "label": target_id.replace("_", " ").title(), "set_id": set_id}
        data = empty_manifest(targets)
        for set_id, entry in report["sets"].items():
            media_set = empty_set(entry["label"], f"import-{run_id}")
            out_dir = work_root / set_id
            for status in STATUSES:
                candidate = entry["candidates"][status]
                selection = pair_selections.get(f"{set_id}/{status}", {})
                photo = _select(candidate["photos"], preferred_name=selection.get("photo"))
                video = _select(candidate["videos"], preferred_name=selection.get("video"))
                slot = media_set["slots"][status]
                if photo:
                    src = root / photo["path"]
                    dest = out_dir / f"{status}.png"
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, dest)
                    slot["photo"] = _asset_record(
                        dest, f"{set_id}/{status}.png", imported_at, "image/png")
                if video:
                    src = root / video["path"]
                    dest = out_dir / "videos" / f"{status}.webm"
                    _transcode_webm(src, dest)
                    similarity = frame_similarity(out_dir / f"{status}.png", dest) if photo else None
                    probed = _probe_video(dest)
                    if probed.get("has_audio"):
                        raise ManifestError(
                            f"canonical output unexpectedly has audio: {set_id}/{status}")
                    slot["video"] = _asset_record(
                        dest, f"{set_id}/videos/{status}.webm", imported_at, "video/webm",
                        duration_s=probed["duration_s"], similarity=similarity)
                if candidate.get("fallback_from"):
                    slot["fallback_from"] = candidate["fallback_from"]
            data["sets"][set_id] = media_set

        validate_manifest(data, work_root)
        from .model import resolve_slot
        for set_id in data["sets"]:
            for status in STATUSES:
                resolve_slot(data, set_id, status)

        manifest.LIBRARY_ROOT.mkdir(parents=True, exist_ok=True)
        for set_id in data["sets"]:
            dest = manifest.LIBRARY_ROOT / set_id
            if dest.exists():
                raise ManifestError(f"managed set already exists: {set_id}")
            os.replace(work_root / set_id, dest)
            published.append(dest)
        validate_manifest(data, manifest.LIBRARY_ROOT)
        committed = manifest.write(data, expected_revision=None)
        return {"ok": True, "sets": list(committed["sets"]),
                "revision": committed["revision"], "report": str(report_path),
                "imported_at": imported_at}
    except Exception:
        for path in reversed(published):
            shutil.rmtree(path, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    scan = sub.add_parser("scan")
    scan.add_argument("--source", type=Path, default=SOURCE_ROOT)
    scan.add_argument("--no-score", action="store_true")
    archive = sub.add_parser("archive")
    archive.add_argument("--commit", action="store_true")
    rollback = sub.add_parser("rollback")
    rollback.add_argument("inventory", type=Path)
    imp = sub.add_parser("import")
    imp.add_argument("--source", type=Path, default=SOURCE_ROOT)
    imp.add_argument("--approve-audio-strip", action="store_true")
    imp.add_argument("--approve-robot3", action="store_true")
    imp.add_argument("--robot4-idle", choices=("idle.mp4", "idle_vid.mp4"))
    args = parser.parse_args(argv)
    if args.command == "scan":
        result = scan_source(args.source, score_frames=not args.no_score)
    elif args.command == "archive":
        result = archive_legacy_videos(commit=args.commit)
    elif args.command == "import":
        selections = {}
        if args.approve_robot3:
            selections.update({
                "robot-03/working": {
                    "photo": "working.png", "video": "working_vid.mp4"},
                "robot-03/finished": {
                    "photo": "finnish.png", "video": "finnish_vid.mp4"},
            })
        if args.robot4_idle:
            selections["robot-04/idle"] = {
                "photo": "idle.png", "video": args.robot4_idle}
        result = import_media_sets(
            args.source,
            approve_audio_strip=args.approve_audio_strip,
            pair_selections=selections,
        )
    else:
        result = rollback_archive(args.inventory)
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
