"""Durable delivery verdicts for human PTY submissions.

The input ledger proves that a message and Enter crossed the PTY boundary.  It does not prove
that the child TUI accepted the message as a provider turn.  This sidecar keeps that second
verdict without changing the human-readable Markdown turn or inventing a Conversation role.

One atomic JSON list is keyed by ``(pane_id, session_started_at)`` in its filename.  Every list
item is keyed by ``input_seq`` and intentionally contains only the five fields from the delivery
contract.  Provider alignment may upgrade ``failed`` to ``accepted_late`` for that exact sequence;
it can never create a row or select one by prompt text.
"""
from __future__ import annotations

import json
import re
import threading

from . import store
from . import timekeeper


_DIR = "_delivery_status"
_STATES = frozenset(("accepted", "failed", "accepted_late"))
_FNAME_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_LOCK = threading.RLock()


def _fname_part(value) -> str:
    return _FNAME_SAFE_RE.sub("_", str(value or "")).strip("_") or "unknown"


def _path(pane_id: str, session_started_at):
    return store._safe(
        _DIR, f"{_fname_part(pane_id)}__{_fname_part(session_started_at)}.json")


def _read_path(path) -> list:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(raw, list):
        return []
    out = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        seq = row.get("input_seq")
        state = row.get("state")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1 or state not in _STATES:
            continue
        out.append({
            "input_seq": seq,
            "source": str(row.get("source") or ""),
            "state": state,
            "reason": str(row.get("reason") or ""),
            "observed_at": str(row.get("observed_at") or ""),
        })
    return sorted(out, key=lambda row: row["input_seq"])


def read(pane_id: str, session_started_at) -> list:
    """Every valid verdict row for one exact PTY session instance.  Never raises."""
    if not pane_id or session_started_at in (None, ""):
        return []
    with _LOCK:
        return _read_path(_path(str(pane_id), session_started_at))


def stat(pane_id: str, session_started_at):
    """A cheap change signature for session-log response caching."""
    if not pane_id or session_started_at in (None, ""):
        return None
    try:
        st = _path(str(pane_id), session_started_at).stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def record(pane_id: str, session_started_at, input_seq: int, *, source: str,
           state: str, reason: str, observed_at=None) -> dict:
    """Atomically insert or replace one sequence's verdict.

    ``accepted_late`` is transition-only: callers must use :func:`mark_accepted_late`, which
    requires an existing failed row.  A repeated route write cannot downgrade an already-late
    acceptance.
    """
    if not pane_id or session_started_at in (None, ""):
        return {"ok": False, "error": "delivery identity required"}
    if not isinstance(input_seq, int) or isinstance(input_seq, bool) or input_seq < 1:
        return {"ok": False, "error": "positive input_seq required"}
    if state not in _STATES or state == "accepted_late":
        return {"ok": False, "error": "invalid route delivery state"}
    path = _path(str(pane_id), session_started_at)
    with _LOCK:
        rows = _read_path(path)
        previous = next((row for row in rows if row["input_seq"] == input_seq), None)
        if previous and previous["state"] == "accepted_late":
            return {"ok": True, "changed": False, "row": previous}
        row = {
            "input_seq": input_seq,
            "source": str(source or ""),
            "state": state,
            "reason": str(reason or ""),
            "observed_at": str(observed_at or timekeeper.now_local_iso()),
        }
        rows = [item for item in rows if item["input_seq"] != input_seq]
        rows.append(row)
        rows.sort(key=lambda item: item["input_seq"])
        store._atomic_write_json(path, rows)
        return {"ok": True, "changed": previous != row, "row": row}


def mark_accepted_late(pane_id: str, session_started_at, input_seq: int, *, source: str,
                       observed_at=None) -> dict:
    """Upgrade the exact failed sequence after identity-bearing provider alignment.

    Absence, an already accepted send, a source mismatch, and every malformed identity are no-ops.
    The coordinator therefore cannot authorize a turn from prompt similarity alone.
    """
    if not pane_id or session_started_at in (None, ""):
        return {"ok": False, "changed": False, "error": "delivery identity required"}
    if not isinstance(input_seq, int) or isinstance(input_seq, bool) or input_seq < 1:
        return {"ok": False, "changed": False, "error": "positive input_seq required"}
    path = _path(str(pane_id), session_started_at)
    with _LOCK:
        rows = _read_path(path)
        previous = next((row for row in rows if row["input_seq"] == input_seq), None)
        if previous is None or previous["state"] != "failed" \
                or previous["source"] != str(source or ""):
            return {"ok": True, "changed": False, "row": previous}
        row = {
            "input_seq": input_seq,
            "source": previous["source"],
            "state": "accepted_late",
            "reason": "provider_prompt_aligned",
            "observed_at": str(observed_at or timekeeper.now_local_iso()),
        }
        rows = [item for item in rows if item["input_seq"] != input_seq]
        rows.append(row)
        rows.sort(key=lambda item: item["input_seq"])
        store._atomic_write_json(path, rows)
        return {"ok": True, "changed": True, "row": row}


def rows_for_chat(chat_id: str) -> list:
    """Verdicts for the exact pane/session identity stamped into a chat's frontmatter."""
    try:
        fm = store._frontmatter_head(chat_id)
    except Exception:
        return []
    return read(fm.get("pane_id") or "", fm.get("session_started_at"))


def stat_for_chat(chat_id: str):
    try:
        fm = store._frontmatter_head(chat_id)
    except Exception:
        return None
    return stat(fm.get("pane_id") or "", fm.get("session_started_at"))


def annotate_turns(turns: list, rows: list) -> list:
    """Copy turn metadata and attach a matching verdict by ``(source, input_seq)``."""
    by_key = {(row.get("source"), row.get("input_seq")): row for row in (rows or [])
              if isinstance(row, dict)}
    out = []
    for turn in turns or []:
        item = dict(turn)
        row = by_key.get((item.get("source"), item.get("input_seq")))
        if row is not None:
            item["delivery"] = dict(row)
        out.append(item)
    return out
