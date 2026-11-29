"""Rolling in-memory log of the last N ``/speak`` requests — voice-out observability.

WHY: /talk drives TWO independent voice channels (§G-S4: the coding-agent lane and the local-LLM
lane) and a Settings engine/voice pick rides on EVERY request, so "which voice actually spoke,
saying what, and when" was unanswerable from the outside — an operator hearing two voices at once
could only guess which lane, which engine, which text. This ring makes every synthesis request
visible: what was REQUESTED (engine/voice/lane), what actually RAN (post-fallback truth — the same
value the page reads from ``X-TTS-Engine``), the text it spoke, and the synth WINDOW (start + ms)
so overlapping speech is readable straight off the log.

Pure stdlib + thread-safe, and deliberately NOT inside ``stt_sidecar`` so it stays importable (and
unit-testable) where the sidecar's fastapi / python-multipart deps are absent. In-memory only:
nothing is written to disk and the ring is capped, so it can never grow without bound.
"""
from __future__ import annotations

import threading
import time
from collections import deque

RING_MAX = 50            # keep the last N requests — a long reply is a handful, so 50 spans a session
TEXT_HEAD_CHARS = 80     # enough of the text to tell two stories apart WITHOUT logging whole replies

_lock = threading.Lock()
_ring: deque[dict] = deque(maxlen=RING_MAX)
_seq = 0                 # monotonic request counter — lets a caller snapshot "everything after N"


def record(
    started: float | None = None,
    requested_engine: str = "",
    ran_engine: str = "",
    voice: str = "",
    lane: str = "",
    text: str = "",
    status: int = 200,
    error: str = "",
) -> dict:
    """Append one /speak request to the ring and return the stored entry.

    ``started`` is the epoch time the request ARRIVED (not now) — with ``ms`` (filled here from the
    elapsed time) it gives the synth window, which is what makes overlapping speech visible. Every
    field is normalized to a plain JSON type so the entry can be returned straight from the route.
    """
    global _seq
    now = time.time()
    t0 = float(started) if started else now
    text = text if isinstance(text, str) else ""
    entry = {
        "ts": round(t0, 3),                              # request start (epoch seconds)
        "iso": time.strftime("%H:%M:%S", time.localtime(t0)) + ".%03d" % int((t0 % 1) * 1000),
        "ms": max(0, int((now - t0) * 1000)),            # synth duration -> [ts, ts+ms] is the busy window
        "requested_engine": str(requested_engine or ""),  # what the page ASKED for (the Settings pick)
        "ran_engine": str(ran_engine or ""),              # what actually SYNTHESIZED (post-fallback truth)
        "voice": str(voice or ""),
        "lane": str(lane or ""),                          # which /talk channel spoke: agent | local
        "chars": len(text),
        "text_head": text[:TEXT_HEAD_CHARS],
        "status": int(status),
        "error": str(error or ""),
    }
    with _lock:
        _seq += 1
        entry["seq"] = _seq
        _ring.append(entry)
    return entry


def entries() -> list[dict]:
    """The ring, OLDEST first — read it top-to-bottom as the sequence of speech that happened."""
    with _lock:
        return list(_ring)


def clear() -> None:
    """Drop every entry (tests; the seq counter keeps running so snapshots stay meaningful)."""
    with _lock:
        _ring.clear()
