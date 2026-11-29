"""In-RAM rolling transcript for panes with no resolvable agent transcript.

Used ONLY as the fallback feed for the History view — panes that are plain shells
or whose JSONL transcript could not be resolved (see observatory/transcript.py,
the PRIMARY feed). For agent panes the durable "local store" is the agent's own
JSONL on disk, which we read directly; we never duplicate it.

RAM-ONLY: the read-only startup self-check forbids the package writing any file, so
this accumulates in memory (bounded) and is rebuilt from live captures after a
restart. It is read-only — it only ingests capture text handed to it by the poller.

The accumulator turns repeated capture snapshots into a growing log by appending
only the genuinely NEW tail of each frame (longest-suffix overlap), so a repainted
grid is not re-appended. This recovers scrolling shell output; for a full-screen
TUI that repaints wholesale it is necessarily approximate (acknowledged — that is
exactly why agent panes use the transcript feed instead).
"""
from __future__ import annotations

from collections import deque

from . import config


def _delta(prev: str, cur: str) -> list:
    """The lines in `cur` that are new vs `prev`, via longest-suffix/prefix overlap.

    Finds the largest k where prev's last k lines equal cur's first k lines (the
    scrolled-through overlap) and returns only what comes after it. Identical frames
    -> [] (full overlap). No overlap -> the whole frame (wholesale repaint).
    """
    if not cur:
        return []
    cur_lines = cur.split("\n")
    if not prev:
        return cur_lines
    prev_lines = prev.split("\n")
    maxk = min(len(prev_lines), len(cur_lines))
    for k in range(maxk, 0, -1):
        if prev_lines[-k:] == cur_lines[:k]:
            return cur_lines[k:]
    return cur_lines


class SessionStore:
    def __init__(self) -> None:
        # key(str) -> {"lines": deque, "last_frame": str, "ts": float}
        self._store: dict = {}

    def ingest_capture(self, key, captured_text: str, now: float) -> int:
        """Append the new tail of a capture frame; returns lines added."""
        key = str(key)
        rec = self._store.get(key)
        if rec is None:
            rec = {"lines": deque(maxlen=config.SESSION_LOG_MAX_LINES),
                   "last_frame": "", "ts": now}
            self._store[key] = rec
            self._evict_over_cap(protect=key)
        added = _delta(rec["last_frame"], captured_text or "")
        for ln in added:
            rec["lines"].append(ln)
        rec["last_frame"] = captured_text or ""
        rec["ts"] = now
        return len(added)

    def has(self, key) -> bool:
        """True when ``key`` has an accumulator (and so a ``last_frame`` to compare against)."""
        return str(key) in self._store

    def touch(self, key, now: float) -> None:
        """What ``ingest_capture`` does with a frame identical to ``last_frame``: no new lines,
        only the timestamp moves. For the poller's activity gate, which skips the capture."""
        rec = self._store.get(str(key))
        if rec is not None:
            rec["ts"] = now

    def tail(self, key, n: int = None) -> list:
        rec = self._store.get(str(key))
        if not rec:
            return []
        lines = list(rec["lines"])
        return lines[-n:] if n else lines

    def text(self, key) -> str:
        return "\n".join(self.tail(key))

    def prune(self, live_keys) -> int:
        """Drop stores for panes no longer live; returns count evicted."""
        live = {str(k) for k in (live_keys or [])}
        stale = [k for k in self._store if k not in live]
        for k in stale:
            self._store.pop(k, None)
        return len(stale)

    def _evict_over_cap(self, *, protect=None) -> None:
        cap = getattr(config, "SESSION_STORE_KEYS_MAX", 256)
        while len(self._store) > cap:
            victims = sorted(self._store.items(), key=lambda kv: kv[1].get("ts", 0))
            for vkey, _ in victims:
                if vkey == protect:
                    continue
                del self._store[vkey]
                break
            else:
                break
