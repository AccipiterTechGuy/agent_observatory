"""Acquire media via yt-dlp + detect the source platform."""
from __future__ import annotations

import re
import sys
from pathlib import Path

from .util import log


def platform_of(meta: dict) -> str:
    """Folder name for the source platform, from yt-dlp's extractor."""
    ex = (meta.get("extractor") or meta.get("extractor_key") or "other").lower()
    ex = ex.split(":")[0]                          # "youtube:tab" -> "youtube"
    ex = re.sub(r"[^a-z0-9]+", "_", ex).strip("_")
    if ex.startswith("youtube"):
        ex = "youtube"
    if ex in ("twitter", "x"):
        ex = "x_twitter"
    return ex or "other"


def _ydl(opts: dict):
    try:
        import yt_dlp
    except ImportError:
        sys.exit("[vtt] ERROR: yt-dlp is not installed in this environment.")
    return yt_dlp.YoutubeDL(opts)


def probe(url: str) -> dict:
    """Fetch metadata only (no media download) — used for skip-if-exists + sidecar."""
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True}
    with _ydl(opts) as ydl:
        meta = ydl.extract_info(url, download=False)
        if meta.get("entries"):
            meta = meta["entries"][0]
    return meta


def _normalize_comments(raw_comments, max_comments: int, sort: str) -> list:
    """Shrink yt-dlp's verbose comment dicts to the small {author,likes,text} shape
    write_info expects, drop textless entries, top-sort by likes, and truncate.

    Pure/no-network so it's unit-testable on its own."""
    items = []
    for c in (raw_comments or []):
        text = (c.get("text") or "").strip()
        if not text:
            continue
        items.append({"author": c.get("author"), "likes": c.get("like_count"), "text": text})
    if sort == "top":
        # stable sort keeps yt-dlp order among ties / missing like_count (treated as -1)
        items.sort(key=lambda x: x["likes"] if isinstance(x["likes"], int) else -1, reverse=True)
    return items[:max_comments]


def fetch_comments(url: str, max_comments: int, sort: str = "top") -> list:
    """Fetch up to `max_comments` top comments for `url`, normalized to the small
    {author, likes, text} shape. Bounded via yt-dlp extractor_args (caps total/parents,
    fetches no replies) so it stays small/fast. Returns [] on ANY failure — comment
    extraction must NEVER break a transcript."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "getcomments": True,
        "extractor_args": {
            "youtube": {
                # tail caps: max_total, max_parents("all"==no extra parent cap), max_replies(0)
                "max_comments": [str(max_comments), "all", "0"],
                "comment_sort": [sort],
            }
        },
    }
    try:
        with _ydl(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info.get("entries"):
                info = info["entries"][0]
        return _normalize_comments(info.get("comments"), max_comments, sort)
    except Exception as exc:
        log(f"comments fetch error (skipping): {exc}")
        return []


def download(url: str, tmpdir: Path, want_video: bool) -> tuple[Path, dict]:
    """Download best audio (default) or full progressive video (want_video)."""
    fmt = "best" if want_video else "bestaudio/best"   # single file -> no ffmpeg merge
    opts = {
        "format": fmt,
        "outtmpl": str(tmpdir / "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "noprogress": True,
    }
    log(f"downloading {'video+audio' if want_video else 'audio'}: {url}")
    with _ydl(opts) as ydl:
        meta = ydl.extract_info(url, download=True)
        if meta.get("entries"):
            meta = meta["entries"][0]
        downloads = meta.get("requested_downloads")
        filepath = downloads[0].get("filepath") if downloads else None
        path = Path(filepath) if filepath else Path(ydl.prepare_filename(meta))
    if not path.exists():
        sys.exit(f"[vtt] ERROR: download finished but file not found: {path}")
    log(f"downloaded: {path.name} ({path.stat().st_size/1e6:.1f} MB)")
    return path, meta
