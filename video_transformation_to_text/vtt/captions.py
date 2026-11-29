"""Reuse a platform's EXISTING captions (manual or auto) instead of running STT.

yt-dlp's metadata probe already lists available subtitle tracks (with direct URLs)
under `subtitles` (human) and `automatic_captions` (machine) — no media download and
no GPU needed. We pick the best track, fetch it, and parse it into objects sharing
the vtt Segment shape so the existing writers work unchanged.

This is an opt-in fast path (`--captions-first`); STT remains the reliable default and
the fallback whenever no usable captions exist.
"""
from __future__ import annotations

import json
import re
import urllib.request

from .util import log


class Seg:
    """The shared vtt Segment shape for our writers. Deliberately has no real
    .words / .avg_logprob — the writers read those via getattr and degrade gracefully."""
    __slots__ = ("start", "end", "text", "words", "avg_logprob", "no_speech_prob")

    def __init__(self, start: float, end: float, text: str) -> None:
        self.start = start
        self.end = end
        self.text = text
        self.words = None
        self.avg_logprob = None
        self.no_speech_prob = None


class CaptionsInfo:
    """The shared vtt info shape for write_transcript()."""

    def __init__(self, language, duration=None) -> None:
        self.language = language
        self.language_probability = None
        self.duration = duration


def _get(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


# Prefer clean structured formats over the rolling-overlap VTT auto-captions.
_FMT_PREF = ("json3", "srv3", "srv2", "srv1", "vtt", "ttml")


def _pick(tracks_by_lang: dict, langs: list) -> tuple | None:
    """tracks_by_lang: {lang: [{ext,url,...}, ...]}. Return (lang, fmt_dict) or None."""
    if not tracks_by_lang:
        return None
    order = list(langs) + [l for l in tracks_by_lang if l not in langs]
    for lang in order:
        fmts = tracks_by_lang.get(lang)
        if not fmts:                                     # "en" should match "en-US" etc.
            alt = next((l for l in tracks_by_lang if l.split("-")[0] == lang), None)
            if not alt:
                continue
            lang, fmts = alt, tracks_by_lang[alt]
        for pref in _FMT_PREF:
            for f in fmts:
                if f.get("ext") == pref and f.get("url"):
                    return lang, f
    return None


def fetch_captions(raw: dict, langs: list) -> tuple | None:
    """Return (segments, info, kind) where kind is 'manual'/'auto', or None if nothing usable."""
    pick = _pick(raw.get("subtitles") or {}, langs)
    kind = "manual"
    if not pick:
        pick = _pick(raw.get("automatic_captions") or {}, langs)
        kind = "auto"
    if not pick:
        return None

    lang, fmt = pick
    try:
        data = _get(fmt["url"])
    except Exception as exc:
        log(f"captions download failed: {exc}")
        return None

    ext = fmt.get("ext")
    segs = _parse_json3(data) if ext in ("json3", "srv3", "srv2", "srv1") else _parse_vtt(data)
    segs = _dedup(segs)
    if not segs:
        return None

    dur = segs[-1].end
    log(f"using {kind} captions [{lang}/{ext}]: {len(segs)} cues")
    return segs, CaptionsInfo(lang.split("-")[0], dur), kind


def _parse_json3(data: str) -> list:
    try:
        obj = json.loads(data)
    except Exception:
        return []
    out = []
    for ev in obj.get("events", []):
        segs = ev.get("segs")
        if not segs:
            continue
        text = "".join(s.get("utf8", "") for s in segs).replace("\n", " ").strip()
        if not text:
            continue
        start = (ev.get("tStartMs") or 0) / 1000.0
        dms = ev.get("dDurationMs")
        end = start + (dms / 1000.0 if dms else 0.0)
        out.append(Seg(start, end, text))
    return out


_VTT_TS = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[.,](\d{3})")


def _ts(m) -> float:
    h, mi, s, ms = (int(x) for x in m.groups())
    return h * 3600 + mi * 60 + s + ms / 1000.0


def _parse_vtt(data: str) -> list:
    out = []
    for block in re.split(r"\n\s*\n", data):
        if "-->" not in block:
            continue
        lines = [l for l in block.splitlines() if l.strip() and not l.strip().startswith("WEBVTT")]
        ti = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if ti is None:
            continue
        stamps = list(_VTT_TS.finditer(lines[ti]))
        if len(stamps) < 2:
            continue
        start, end = _ts(stamps[0]), _ts(stamps[1])
        # cue text is ONLY the lines AFTER the timestamp line — never the optional
        # cue-identifier line that precedes it (else "1 first cue" instead of "first cue")
        text = " ".join(lines[ti + 1:])
        text = re.sub(r"<[^>]+>", "", text)                 # strip <c>/<00:00:00.000> inline tags
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            out.append(Seg(start, end, text))
    return out


def _dedup(segs) -> list:
    """Collapse the rolling-overlap duplication common in auto-captions."""
    out = []
    for s in segs:
        if out:
            prev = out[-1]
            if s.text == prev.text:                         # exact repeat -> extend
                prev.end = s.end
                continue
            if prev.text and s.text.startswith(prev.text):  # rolling continuation -> replace
                out[-1] = s
                continue
        out.append(s)
    return out
