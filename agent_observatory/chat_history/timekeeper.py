"""chat_history/timekeeper.py — the ONE local-timestamp helper for chat history.

Every chat-history write stamps the LOCAL wall-clock time WITH its timezone, so a
transcript is readable months later without having to guess the zone it was written in.

  * ``now_local()``       — an aware ``datetime`` in the system local zone.
  * ``now_local_iso()``   — ISO-8601 with the UTC offset (frontmatter ``created_at``).
  * ``now_local_label()`` — the human heading form ``2026-06-16 10:15:30 Europe/Athens``.

Stdlib only. ``tz_name`` resolves the IANA zone (``Europe/Athens``) best-effort and
degrades to the abbreviation / numeric offset so a heading is never zone-less.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path


def now_local() -> datetime:
    """Local wall-clock time as an aware ``datetime`` (tzinfo = system local zone)."""
    return datetime.now().astimezone()


def now_local_iso(now: datetime | None = None) -> str:
    """ISO-8601 timestamp with offset, e.g. ``2026-06-16T10:15:30+03:00``."""
    return (now or now_local()).isoformat(timespec="seconds")


def tz_name(now: datetime | None = None) -> str:
    """Best-effort IANA zone name (``Europe/Athens``); abbrev/offset as fallback.

    Tries, in order: a slash-bearing ``$TZ``; ``/etc/timezone`` (Debian/Mint); the
    ``/etc/localtime`` symlink target under ``zoneinfo/``; finally the datetime's own
    abbreviation (``EEST``) or numeric offset. Never raises — a heading must always carry
    *some* zone token, and exactly ONE: ``code_history.store._HEADING_RE`` reads the zone as a
    single ``\\S+``. Windows has none of the three files and its abbreviation is the display
    name (``Coordinated Universal Time``), and a code heading carrying it never matched
    — so a whitespace-bearing abbreviation becomes the offset form ``datetime.timezone``
    names a fixed zone with (``UTC`` / ``UTC+03:00``).
    """
    tz = os.environ.get("TZ")
    if tz and "/" in tz:
        return tz
    try:
        txt = Path("/etc/timezone").read_text(encoding="utf-8").strip()
        if txt:
            return txt
    except OSError:
        pass
    try:
        target = os.readlink("/etc/localtime")
        marker = "zoneinfo/"
        if marker in target:
            return target.split(marker, 1)[1]
    except OSError:
        pass
    n = now or now_local()
    abbrev = n.tzname()
    if abbrev and len(abbrev.split()) > 1:
        offset = n.utcoffset()
        return timezone(offset).tzname(None) if offset is not None else "UTC"
    return abbrev or n.strftime("%z") or "UTC"


def now_local_label(now: datetime | None = None) -> str:
    """Human heading form: ``2026-06-16 10:15:30 Europe/Athens``."""
    n = now or now_local()
    return f"{n.strftime('%Y-%m-%d %H:%M:%S')} {tz_name(n)}"
