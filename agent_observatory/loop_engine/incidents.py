"""Append-only incident log — one JSONL row per engine action (send / stop / wait / watch). Written
only when something happens (never per idle tick), so it is a faithful, low-volume audit trail of
everything the engine did to a pane.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Optional

from .decisions import Decision
from .state_store import state_dir

log = logging.getLogger(__name__)

# Verdicts worth an audit row: only the CONSEQUENTIAL outcomes — a real send, or a terminal stop.
# WAIT/WATCH are transient per-tick states (a pane can sit in WAIT for hours); logging them per tick
# would flood the file, so they are NOT logged — the eventual SEND or STOP is the audit-worthy event,
# and the pending wait is visible in state.json (next_retry_at).
_LOGGED = {"send", "key", "stop"}

# Schedule-lifecycle events. These are NOT verdicts — they ride along on whatever decision the tick
# produced — but they are the audit trail that makes a missed keep-going diagnosable: when was the
# retry armed and off what evidence, why was it cancelled, and did it eventually send.
# Defined in models.py (the pure core names them; this module only writes them) and re-exported here
# so callers can keep using ``incidents.EVENT_*``.
from .models import (EVENT_SCHEDULE_ARMED, EVENT_SCHEDULE_CANCELLED,  # noqa: F401 (re-export)
                     EVENT_SCHEDULE_DEFERRED, EVENT_SCHEDULE_FIRED)


def incidents_path():
    return state_dir() / "incidents.jsonl"


#: Result keys that hold a raw capture or a box's raw text — never written to the incident log
#: (the pop-up log saves the screen, redacted; the row keeps the verdict line and the excerpt).
_RAW_KEYS = frozenset({"screen_text", "draft", "pre_screen", "popup_screen", "popup_pre_screen",
                       "before"})


def _safe(value, key: str = ""):
    """``value`` as the incident log may keep it (card 2026-11-28, audit rework #6): every string
    redacted (credential-shaped values out), raw captures dropped — a ``screen`` holding several
    rows is a capture; a one-line ``screen`` is the pop-up's excerpt and stays (redacted)."""
    if isinstance(value, dict):
        return {k: _safe(v, k) for k, v in value.items()
                if k not in _RAW_KEYS and not (k == "screen" and isinstance(v, str) and "\n" in v)}
    if isinstance(value, (list, tuple)):
        return [_safe(v) for v in value]
    if isinstance(value, str):
        return _redact(value)
    return value


def _redact(text: str) -> str:
    try:
        from common.redact import redact
        return redact(text)
    except Exception:  # noqa: BLE001 — unredactable text is never written
        return "[redacted]"


def _write(row: dict) -> None:
    """Append one JSON row — sanitized (:func:`_safe`). Degrades silently — audit logging must
    never break a tick."""
    row = _safe(row)
    try:
        d = state_dir()
        d.mkdir(parents=True, exist_ok=True)
        with open(incidents_path(), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    except OSError as exc:
        log.warning("loop_engine: failed to append incident (%s)", exc)


def append_event(pane_id: str, event: str, *, now: Optional[float] = None,
                 payload: Optional[dict] = None) -> None:
    """Append one schedule-lifecycle audit row (armed / cancelled / deferred / fired)."""
    row = {"ts": now if now is not None else time.time(), "pane_id": pane_id,
           "verdict": "event", "event": event}
    row.update(payload or {})
    _write(row)


def append(decision: Decision, *, now: Optional[float] = None, command: str = "",
           extra: Optional[dict] = None) -> None:
    """Append one incident row for a notable decision, plus any schedule events riding on it.

    Degrades silently (never breaks a tick).
    """
    ts = now if now is not None else time.time()
    for event in (decision.audit or ()):          # always logged, whatever the verdict was
        payload = {k: v for k, v in event.items() if k != "event"}
        append_event(decision.pane_id, str(event.get("event") or "event"), now=ts, payload=payload)
    if decision.verdict.value not in _LOGGED:
        return
    ev = decision.evidence
    row = {
        "ts": ts,
        "pane_id": decision.pane_id,
        "command": command,
        "verdict": decision.verdict.value,
        "reason": decision.reason,
        "rule": decision.rule,
        "word": decision.word,
        "key": decision.key,
        "wait_until": decision.wait_until,
        # WHICH pattern fired and the exact line it fired on — the attribution the 2026-07-17
        # false positive lacked. Present on every rule-driven send/stop.
        "matched_pattern": ev.pattern if ev else None,
        "matched_line": ev.line[:300] if ev else None,
        "matched_line_no": ev.line_no if ev else None,
        "matched_text": (decision.matched_text or "")[-300:],
    }
    if extra:
        row.update(extra)
    _write(row)
