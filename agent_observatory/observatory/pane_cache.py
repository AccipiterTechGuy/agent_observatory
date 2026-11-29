"""Cheap per-pane change-signal cache gate (docs/archive/OBS_PERF_GATE_PLAN.md).

ptyd's session list hands us a FREE change signal per pane WITHOUT a capture:

  * ``last_activity`` — unix ts of the last PTY write (moves on EVERY write, incl. spinner frames)
  * ``ring_bytes``    — bytes currently in the ring (PINS at the 2 MB ring cap once full, so it is a
                        weak belt-and-suspenders term only — NOT monotonic-total)

Define ``sig = (last_activity, ring_bytes)``. If ``sig`` is unchanged since the last call for a pane,
the terminal produced no new output ⇒ its captured screen / transcript are identical ⇒ serve the
cached payload and skip the expensive ``capture()`` + parse. ``last_activity`` is the load-bearing
signal (it catches every write, so a cache hit can never serve stale output even when ``ring_bytes``
is pinned). The signal comes from the cheap metadata-only session list, so the gate costs ~nothing.

NB: callers that compute a TIME-dependent result (e.g. ``/api/terminals`` state, which times out
PROCESSING→IDLE via the grace cap) must cache the captured TAIL and RE-DERIVE state every call — NOT
cache the final enriched payload — or a silent pane's state would freeze. ``/api/session_log`` has no
time component, so it may cache the whole payload.
"""
from __future__ import annotations

from typing import Optional, Tuple

from . import ptyd_client


def pane_sig(target) -> Optional[Tuple[float, int]]:
    """(last_activity, ring_bytes) for ``target`` from ptyd's cheap session list (NO capture).

    Returns None if the pane is not live or ptyd is unreachable — the caller then treats it as a
    cache miss (compute fresh), so a vanished/unknown pane never serves stale."""
    sid = str(target)
    try:
        for s in ptyd_client.list_sessions():
            if str(s.get("id") or "") == sid:
                return (float(s.get("last_activity") or 0.0), int(s.get("ring_bytes") or 0))
    except Exception:  # noqa: BLE001 — ptyd down ⇒ no signal ⇒ caller recomputes
        return None
    return None


class SigCache:
    """A bounded dict cache keyed by ``(pane_id, sig, …)``.

    Mirrors the ``_norm_ws_cache`` cap-and-clear pattern in app.py: it clears wholesale once it
    reaches ``cap`` so it can never grow unbounded across pane churn. ``prune(live_keys)`` drops
    entries for panes that are no longer live (ptyd ids are never reused, so a vanished id is simply
    pruned — no stale-serve risk)."""

    def __init__(self, cap: int = 4096):
        self._d: dict = {}
        self._cap = int(cap)

    def get(self, key):
        return self._d.get(key)

    def put(self, key, value) -> None:
        if len(self._d) >= self._cap:
            self._d.clear()
        self._d[key] = value

    def prune(self, live_keys) -> int:
        """Drop cache entries whose pane_id (key[0]) is no longer in ``live_keys``. Returns the count."""
        live = {str(k) for k in (live_keys or [])}
        stale = [k for k in self._d if str(k[0]) not in live]
        for k in stale:
            self._d.pop(k, None)
        return len(stale)

    def clear(self) -> None:
        self._d.clear()

    def __len__(self) -> int:
        return len(self._d)


# Module-level cache for /api/session_log payloads (the whole (lines, source, path) tuple — that
# endpoint has no time component, so a full-payload gate is correct here).
SESSIONLOG = SigCache(cap=4096)
