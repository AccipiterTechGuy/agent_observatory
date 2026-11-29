"""Resilient asset downloads for the transactional installer.

Every fetch is checksum-aware, resumable and offline-honest.  A valid cached file
is reused without touching the network; a corrupted partial is discarded and
retried with bounded backoff; an offline host fails with an explicit message
instead of a stack trace.  The active file is only replaced once the fully
downloaded ``.partial`` has passed verification — Content-Length when the server
declares one, checksum when published (never a torn or truncated write).
"""

from __future__ import annotations

import hashlib
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable


class DownloadError(RuntimeError):
    """A required asset could not be obtained."""


class OfflineError(DownloadError):
    """No network and no valid cached copy of a required asset."""


def sha256_file(path: Path, *, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def _valid_cache(dest: Path, sha256: str | None) -> bool:
    if not dest.is_file() or dest.stat().st_size == 0:
        return False
    if sha256 is None:
        # No published checksum: a non-empty cached file is the best we can trust.
        return True
    return sha256_file(dest).lower() == sha256.lower()


def _open(url: str, *, offset: int, timeout: float):
    request = urllib.request.Request(url)
    if offset:
        request.add_header("Range", f"bytes={offset}-")
    return urllib.request.urlopen(request, timeout=timeout)


def download_file(
    url: str,
    dest: Path,
    *,
    sha256: str | None = None,
    offline: bool = False,
    retries: int = 3,
    backoff: float = 0.5,
    timeout: float = 30.0,
    chunk: int = 1 << 16,
    opener: Callable[..., object] | None = None,
    progress: Callable[[int, int | None], None] | None = None,
) -> Path:
    """Fetch ``url`` into ``dest``, verifying ``sha256`` when a checksum is known.

    Reuses a valid cached file, resumes an interrupted ``.partial`` where the
    server supports byte ranges, cleans up corrupted partials, and retries
    transient failures with bounded exponential backoff.  Raises
    :class:`OfflineError` when ``offline`` is set and no valid cache exists, and
    :class:`DownloadError` when every attempt fails.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if _valid_cache(dest, sha256):
        return dest

    if offline:
        raise OfflineError(
            f"offline: {url} is required but no valid cached copy exists at {dest}. "
            f"Re-run the installer with network access, or place a verified file there."
        )

    fetch = opener or _open
    partial = dest.with_name(dest.name + ".partial")
    last_error: Exception | None = None

    for attempt in range(1, retries + 1):
        offset = partial.stat().st_size if partial.is_file() else 0
        try:
            response = fetch(url, offset=offset, timeout=timeout)
            status = getattr(response, "status", 200)
            # A 200 to a ranged request means the server ignored the range:
            # start over rather than corrupting the file by appending.
            resuming = offset > 0 and status == 206
            mode = "ab" if resuming else "wb"
            if not resuming and partial.exists():
                partial.unlink()
            total_header = response.headers.get("Content-Length") if hasattr(response, "headers") else None
            total = (int(total_header) + (offset if resuming else 0)) if total_header else None
            written = offset if resuming else 0
            with response, partial.open(mode) as handle:
                while True:
                    block = response.read(chunk)
                    if not block:
                        break
                    handle.write(block)
                    written += len(block)
                    if progress:
                        progress(written, total)
            if sha256 is None and total is not None and written != total:
                # A server that closes the stream early must not promote a truncated
                # file — on a CHECKSUMLESS asset nothing downstream would catch it.
                # The partial is KEPT so the retry can resume instead of starting over.
                # When a checksum IS published it alone governs (the stronger check):
                # a header that lies about the length must not veto a payload the
                # SHA-256 proves complete.
                raise DownloadError(
                    f"length mismatch for {url}: got {written} bytes, "
                    f"Content-Length promised {total}"
                )
            if sha256 is not None:
                actual = sha256_file(partial)
                if actual.lower() != sha256.lower():
                    partial.unlink(missing_ok=True)
                    raise DownloadError(
                        f"checksum mismatch for {url}: expected {sha256}, got {actual}"
                    )
            partial.replace(dest)
            return dest
        except (OSError, urllib.error.URLError, DownloadError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(backoff * (2 ** (attempt - 1)))

    # Leave no torn artifact behind; keep the previous good dest if one existed.
    if partial.exists() and (sha256 is not None):
        partial.unlink(missing_ok=True)
    raise DownloadError(f"failed to download {url} after {retries} attempts: {last_error}")
