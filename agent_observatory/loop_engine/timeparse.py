"""Duration + reset-time parsing for the wait-* actions. Pure, stdlib-only.

Two shapes appear in CLI output:
  * a **relative** duration — "retry in 30s", "Resets in 4h13m", "118h22m23s";
  * a **clock** reset — "limit resets at 17:10 UTC", "resets at 5:10pm".

``safety_buffer_minutes`` is always ADDED to a parsed reset (never subtracted) so the engine retries
AFTER the limit has actually cleared (CLI_ERROR_PATTERNS.md → reset-timing discipline).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

# <number><unit> chunks: 1h30m, 118h22m23s, 45m, 30s, 2d. Whitespace between chunks is tolerated.
_DURATION_CHUNK_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}

# Clock times: "17:10", "5:10pm", "5pm", with optional am/pm and an optional trailing tz — a named
# zone (UTC/GMT/Z) and/or a numeric offset ("GMT-3", "UTC+5:30", "+05:30"), each optionally in parens.
_CLOCK_RE = re.compile(
    r"\b(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?\b"
    r"(?:\s*\(?\s*(?P<tzname>UTC|GMT|Z))?"
    r"(?:\s*(?P<off>[+-]\d{1,2}(?::?\d{2})?))?\)?"
    # An IANA zone name — Claude Code prints its reset this way:
    #   "You have hit your session limit, resets 10:50pm Europe/Athens"
    # Requires the slash, so an ordinary following word can never be mistaken for a zone.
    r"(?:\s*\(?\s*(?P<iana>[A-Za-z]{2,}(?:/[A-Za-z_+\-]+){1,2})\)?)?",
    re.IGNORECASE,
)
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_WEEKDAYS = {
    "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
}
_MONTH_NAME = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_DATE_DMY_RE = re.compile(
    rf"\b(?P<day>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<month>{_MONTH_NAME})(?:\s+(?P<year>\d{{4}}))?\b",
    re.IGNORECASE,
)
_DATE_MDY_RE = re.compile(
    rf"\b(?P<month>{_MONTH_NAME})\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(?P<year>\d{{4}}))?\b",
    re.IGNORECASE,
)
_WEEKDAY_RE = re.compile(
    r"\b(?P<weekday>mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|"
    r"fri(?:day)?|sat(?:urday)?|sun(?:day)?)\b",
    re.IGNORECASE,
)


def _offset_tz(off: str) -> Optional[timezone]:
    """Build a timezone from a numeric offset string like '-3', '+5:30', '+0530'.

    Degrades to None — never raises — for anything that is not a real UTC offset, so the caller falls
    back down its zone ladder (named zone ▸ UTC ▸ local) instead of the tick dying. ``timezone()``
    accepts only a strictly-±24h delta, and a screen digit-run that merely LOOKS like an offset
    ("-28", "+9900") used to reach it and raise ValueError: two loop_engine ticks died that way on
    2026-07-29 (``offset must be a timedelta strictly between -24h and +24h``).
    """
    sign = -1 if off[:1] == "-" else 1
    body = off[1:] if off[:1] in "+-" else off
    if ":" in body:
        oh, om = body.split(":", 1)
    elif len(body) > 2:
        oh, om = body[:-2], body[-2:]
    else:
        oh, om = body, "0"
    try:
        delta = sign * timedelta(hours=int(oh), minutes=int(om or 0))
    except (ValueError, OverflowError):      # non-numeric or absurd digit-run
        return None
    if abs(delta) >= timedelta(hours=24):    # not a UTC offset at all
        return None
    return timezone(delta)


def _named_zone(name: str):
    """Resolve an IANA zone name ("Europe/Athens") to a tzinfo, or None if it is not a real zone.

    Degrades to None (caller then assumes the local zone) rather than raising — a CLI that prints an
    unknown zone must not break the tick. zoneinfo needs no third-party data on Linux.
    """
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    except ImportError:  # pragma: no cover — stdlib since 3.9
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _template_regex(pat: str) -> str:
    rx = re.escape(pat)
    replacements = {
        # In templates, require either HH:MM or an am/pm suffix. A bare number is too ambiguous when
        # {long_date} precedes {time}: "Jul 19, 2026 10:27 AM" must not treat the day "19" as the time.
        "{time}": r"(?:\d{1,2}:\d{2}\s*(?:am|pm)?|\d{1,2}\s*(?:am|pm))",
        "{timezone}": r"[\w/:+\-]+",
        "{day}": r"\w+",
        "{date}": r"[\w\s,/-]+?",
        "{long_date}": r"[\w\s,/-]+?",
    }
    for token, repl in replacements.items():
        rx = rx.replace(re.escape(token), repl)
    return rx


def _locate_clock_region(text: str, patterns: tuple[str, ...]) -> Optional[str]:
    """Restrict clock parsing to the region a reset_time_pattern template matches, so an unrelated
    earlier timestamp in the tail can't win. Returns the matched span, or None."""
    for pat in patterns:
        rx = _template_regex(pat)
        m = re.search(rx, text, re.IGNORECASE)
        if m:
            return m.group(0)
    return None


def _date_matches(region: str) -> list[re.Match[str]]:
    return list(_DATE_DMY_RE.finditer(region)) + list(_DATE_MDY_RE.finditer(region))


def _overlaps(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def _month_num(name: str) -> int:
    return _MONTHS[name[:3].lower()]


def _explicit_date(region: str, now_local: datetime) -> Optional[tuple[datetime, bool]]:
    """Return a local midnight date from "1 Jul" / "Jul 19th, 2026", plus has_explicit_year."""
    matches = _date_matches(region)
    if not matches:
        return None
    # Prefer the earliest date-like span in the localized reset region.
    m = min(matches, key=lambda match: match.start())
    year_raw = m.group("year")
    year = int(year_raw) if year_raw else now_local.year
    month = _month_num(m.group("month"))
    day = int(m.group("day"))
    try:
        return datetime(year, month, day, tzinfo=now_local.tzinfo), bool(year_raw)
    except ValueError:
        return None


def _weekday_date(region: str, now_local: datetime, hh: int, mm: int) -> Optional[datetime]:
    """Return the next local date named by "Mon" / "Monday", considering the reset time."""
    m = _WEEKDAY_RE.search(region)
    if not m:
        return None
    want = _WEEKDAYS[m.group("weekday")[:3].lower()]
    days = (want - now_local.weekday()) % 7
    candidate = (now_local + timedelta(days=days)).replace(hour=hh, minute=mm, second=0, microsecond=0)
    if candidate <= now_local:
        candidate += timedelta(days=7)
    return candidate.replace(hour=0, minute=0, second=0, microsecond=0)


def parse_duration(text: str) -> Optional[float]:
    """Total seconds from a relative-duration string, or None if no <num><unit> chunk is present.

    Sums every chunk so "1h30m" = 5400 and "118h22m23s" = 426143. A bare number with no unit returns
    None (we never guess a unit). Case-insensitive.
    """
    if not text:
        return None
    total = 0.0
    found = False
    for num, unit in _DURATION_CHUNK_RE.findall(text):
        total += int(num) * _UNIT_SECONDS[unit.lower()]
        found = True
    return total if found else None


def parse_relative_reset(text: str, patterns: tuple[str, ...] = ()) -> Optional[float]:
    """Seconds until a relative reset. If ``patterns`` (e.g. "Resets in {duration}") are given, the
    duration is taken from the matched region; otherwise the whole string is scanned for a duration.
    """
    if not text:
        return None
    if patterns:
        for pat in patterns:
            # Turn a "Resets in {duration}" template into a regex capturing the duration tail.
            rx = re.escape(pat).replace(re.escape("{duration}"), r"(.+)")
            m = re.search(rx, text, re.IGNORECASE)
            if m:
                secs = parse_duration(m.group(1))
                if secs is not None:
                    return secs
    return parse_duration(text)


def parse_clock_reset(text: str, patterns: tuple[str, ...] = (), *,
                      now: Optional[datetime] = None, tz: timezone = timezone.utc,
                      roll_past: bool = True) -> Optional[float]:
    """Seconds from ``now`` until the next occurrence of a clock time in ``text``.

    If ``patterns`` (reset_time templates like "resets at {time} ({timezone})") are given, the clock
    is read only from the region one matches — so an unrelated earlier timestamp can't win. A named
    zone / numeric offset in the text ("10:57 PM GMT-3") is honoured: the clock is interpreted in THAT
    zone, then converted, so "GMT-3" yields the full 3h57m, not 57m. Rolls to tomorrow if already past.

    ``roll_past`` controls that roll, and only the caller knows which is right:

      * True (default) — a bare banner in the tail says nothing about WHEN it was printed, so a clock
        that has already passed is read as tomorrow's. "resets 3:00am" seen at 11pm is 4 hours away.
      * False — the caller has independent proof the banner is CURRENT (Claude's limit panel is
        *blocking*: it is on screen right now, not scrolled history). A past clock then means the
        window has already cleared, so this returns 0.0 rather than stranding the pane for a day.
        Without it, "resets 5:50pm" read at 6:34pm armed a 23h15m wait on a limit that was over.
    """
    if not text:
        return None
    now = now or datetime.now(tz)
    if now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    region = _locate_clock_region(text, patterns) if patterns else text
    if region is None:
        return None
    date_spans = [m.span() for m in _date_matches(region)]
    m = next((match for match in _CLOCK_RE.finditer(region)
              if not any(_overlaps(match.span(), span) for span in date_spans)), None)
    if not m:
        return None
    hh = int(m.group("h"))
    mm = int(m.group("m") or 0)
    ap = (m.group("ap") or "").lower()
    if ap == "pm" and hh < 12:
        hh += 12
    elif ap == "am" and hh == 12:
        hh = 0
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    off, tzname, iana = m.group("off"), m.group("tzname"), m.group("iana")
    named = _named_zone(iana) if iana else None
    offset_tz = _offset_tz(off) if off else None
    if offset_tz is not None:
        target_tz = offset_tz
    elif named is not None:
        target_tz = named                   # e.g. Europe/Athens — resolved via zoneinfo
    elif tzname:
        target_tz = timezone.utc            # UTC / GMT / Z
    else:
        target_tz = now.tzinfo or tz        # no zone named → assume now's zone
    now_local = now.astimezone(target_tz)
    dated = _explicit_date(region, now_local)
    weekday = None if dated is not None else _weekday_date(region, now_local, hh, mm)
    if dated is not None:
        date_midnight, explicit_year = dated
        target = date_midnight.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now_local and not explicit_year:
            target = target.replace(year=target.year + 1)
    elif weekday is not None:
        target = weekday.replace(hour=hh, minute=mm, second=0, microsecond=0)
    else:
        target = now_local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now_local:
        if not roll_past:
            return 0.0
        target += timedelta(days=1)
    return (target - now_local).total_seconds()


def add_safety_buffer(seconds: float, buffer_minutes: int) -> float:
    """Add the safety buffer (minutes) to a parsed wait. Never subtracts; never negative."""
    return max(0.0, seconds) + max(0, int(buffer_minutes)) * 60
