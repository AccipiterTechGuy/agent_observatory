"""Pane Recorder — observatory-owned per-pane transcripts (SPEC_PANE_RECORDER.md).

The observatory records every pane's rendered-capture DELTAS to disk so the History view
never depends on the agent's own (fragile) transcript files. All filesystem writes live in
`store.py` (this is a sibling of the read-only observatory/ package, like crew/).

Public API (re-exported from store): the poller wiring calls `sync`; the /api/session_log
fallback + the recordings endpoints call `tail_lines` / `has` / `list_recordings` /
`get_recording`. `seal` and `infer_crew_id` are exported for tests / explicit close.
"""
from __future__ import annotations

from .store import (   # noqa: F401
    sync,
    tail_lines,
    has,
    list_recordings,
    get_recording,
    seal,
    infer_crew_id,
)

__all__ = [
    "sync",
    "tail_lines",
    "has",
    "list_recordings",
    "get_recording",
    "seal",
    "infer_crew_id",
]
