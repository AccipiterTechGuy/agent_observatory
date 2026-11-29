"""run_progress — READ-ONLY unified Crew/Train/Space Hub run surface.

``GET /api/run-progress`` normalizes the three orchestration sources into
one stable row shape for the desktop pet's status bubble.  This module is
strictly read-only (runtime/guard.py scans ``api/**`` and refuses to boot
if an api file ever writes): Crew state comes from the crew registry,
Train runs from ``train_history``/``conveyor_engine.runs``, and Space Hub
from its on-disk ``meta.json``/``status.json`` files.  No loopback HTTP.

TRUTH RULES (enforced here):
  * pane states (working/finished/idle/...) NEVER finish a run — only the
    sources' explicit orchestration states do;
  * crew terminal success is exactly status ``done``; ``blocked`` and
    ``aborted`` are not success;
  * train terminal success is exactly run status ``shipped``; ``blocked``,
    ``aborted`` and ``orphaned`` are not success ("passed" is a Space Hub
    LANE status, never a run outcome);
  * Space Hub is over only when ``runs/<id>/meta.json`` records an
    ``outcome``: ``done`` -> completed, ``blocked`` -> blocked (never a
    checkmark), ``stopped`` -> ended, ``needs_operator`` -> needs_input.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter
from fastapi.responses import JSONResponse

run_progress_router = APIRouter()

#: Terminal rows older than this are history, not "recent events".
RECENT_WINDOW_S = 24 * 3600.0
#: Scan bound for Space Hub run dirs (newest first).
_HUB_SCAN_LIMIT = 15
#: Detail/title truncation for bubble-friendly text.
_MAX_TEXT = 90

_STATE_VOCABULARY = (
    "active", "needs_input", "blocked", "completed",
    "shipped", "failed", "ended",
)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _space_hub_root() -> str:
    override = os.environ.get("SPACE_HUB_DIR")
    if override:
        return override
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "space_hub",
    )


def _parse_ts(value) -> Optional[float]:
    """Best-effort ISO-8601 (or epoch) -> epoch seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _clip(text, limit: int = _MAX_TEXT) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _row(source, run_id, title, state, phase, completed, total,
         detail, updated_at, terminal_at) -> dict:
    return {
        "source": source,
        "run_id": str(run_id),
        "title": _clip(title),
        "state": state,
        "phase": _clip(phase, 48),
        "completed_units": max(0, int(completed or 0)),
        "total_units": max(0, int(total or 0)),
        "detail": _clip(detail),
        "updated_at": updated_at,
        "terminal_at": terminal_at,
    }


# ---------------------------------------------------------------------------
# Crew
# ---------------------------------------------------------------------------

_CREW_STATE_MAP = {
    "forming": "needs_input",   # crew is assembling; operator spawns the crew
    "running": "active",
    "blocked": "blocked",       # crew explicitly paused for its operator
    "done": "completed",        # the ONLY crew terminal-success state
    "aborted": "failed",
}


def crew_rows() -> list:
    """Normalize crew registry states.  Lazy import; never writes."""
    from crew import get_registry  # lazy: keep api import cost low

    rows = []
    for st in get_registry().list_states():
        status = str(getattr(st, "status", "") or "").strip()
        state = _CREW_STATE_MAP.get(status)
        if state is None:
            # Unknown status: report active-with-detail, never invent truth.
            state = "active"
        members = getattr(st, "members", None) or {}
        total = len(members)
        briefed = sum(1 for m in members.values()
                      if getattr(m, "briefed", False))
        terminal = state in ("completed", "failed")
        if state == "completed":
            done_units = total
        elif state == "active":
            done_units = briefed      # assembly progress: roles aboard+briefed
        else:
            done_units = 0
        turn = getattr(st, "current_turn", None)
        phase = status + (f" • turn {turn}" if turn else "")
        rows.append(_row(
            "crew", st.crew_id,
            getattr(st, "goal", "") or st.crew_id,
            state, phase, done_units, total,
            f"crew status: {status or 'unknown'}",
            getattr(st, "updated_at", None),
            getattr(st, "updated_at", None) if terminal else None,
        ))
    return rows


# ---------------------------------------------------------------------------
# Crew Train
# ---------------------------------------------------------------------------

_TRAIN_STATE_MAP = {
    "departing": "active",
    "running": "active",
    "in_progress": "active",
    "on_rails": "active",
    "blocked": "blocked",       # explicit blocker — never a checkmark
    "shipped": "shipped",       # the ONLY train terminal-success state
    "aborted": "failed",
    "orphaned": "failed",
}


def train_rows() -> list:
    """Normalize train runs via the read-only history surface."""
    import train_history  # lazy

    rows = []
    for meta in train_history.list_runs():
        status = str(meta.get("status", "") or "").strip()
        state = _TRAIN_STATE_MAP.get(status)
        if state is None:
            state = "active"    # mid-flight / unrecognized: stay non-terminal
        terminal = state in ("shipped", "failed")
        verdict = meta.get("verdict_tail") or {}
        detail = verdict.get("text") or f"train status: {status or 'unknown'}"
        run_id = meta.get("run_id")
        done_units = 0
        total_units = 0
        if terminal:
            run_json = {}
            try:
                from conveyor_engine import runs as train_runs
                run_json = train_runs.read_run(run_id) or {}
            except Exception:  # noqa: BLE001 - progress is best-effort
                run_json = {}
            roles = run_json.get("roles") or {}
            total_units = len(roles) if isinstance(roles, dict) else 0
            if state == "shipped":
                done_units = total_units
        rows.append(_row(
            "train", run_id,
            meta.get("title") or meta.get("card_slug") or run_id,
            state,
            meta.get("card_slug") or status,
            done_units, total_units,
            detail,
            meta.get("updated_at"),
            meta.get("updated_at") if terminal else None,
        ))
    return rows


# ---------------------------------------------------------------------------
# Space Hub
# ---------------------------------------------------------------------------

_HUB_OUTCOME_MAP = {
    "done": "completed",        # the ONLY hub terminal-success outcome
    "blocked": "blocked",       # never a checkmark
    "stopped": "ended",
    "needs_operator": "needs_input",
}


def _hub_run_row(run_id: str, hub_root: str) -> Optional[dict]:
    meta_path = os.path.join(hub_root, "runs", run_id, "meta.json")
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    outcome = str(meta.get("outcome", "") or "").strip()
    state = _HUB_OUTCOME_MAP.get(outcome)
    if state is None:
        state = "active"        # no terminal outcome recorded yet
    terminal = state not in ("active",)

    nodes = {}
    status_path = os.path.join(hub_root, "runs", run_id, "status.json")
    try:
        with open(status_path, "r", encoding="utf-8") as fh:
            status = json.load(fh)
        if isinstance(status, dict):
            raw_nodes = status.get("nodes")
            if isinstance(raw_nodes, dict):
                nodes = raw_nodes
    except (OSError, json.JSONDecodeError, ValueError):
        nodes = {}
    total_units = len(nodes)
    done_units = sum(
        1 for node in nodes.values()
        if isinstance(node, dict) and node.get("state") == "done"
    )
    if state == "completed":
        done_units = total_units
    elif state != "active":
        done_units = 0

    phase = ""
    if state == "active":
        for node_id, node in nodes.items():
            if isinstance(node, dict) and node.get("state") in (
                "running", "waiting", "failed",
            ):
                phase = str(node_id)
                break
    loadout = str(meta.get("loadout", "") or "")
    phase = f"{loadout} • {phase}" if phase else loadout

    updated = meta.get("ended") or meta.get("started")
    return _row(
        "hub", run_id,
        loadout or run_id,
        state, phase, done_units, total_units,
        meta.get("detail") or f"hub outcome: {outcome or 'running'}",
        updated,
        meta.get("ended") if terminal else None,
    )


def hub_rows(hub_root: Optional[str] = None) -> list:
    """Normalize Space Hub runs from meta.json (authoritative terminal truth)."""
    root = hub_root or _space_hub_root()
    runs_dir = os.path.join(root, "runs")
    try:
        names = sorted(
            (name for name in os.listdir(runs_dir)
             if os.path.isdir(os.path.join(runs_dir, name))),
            reverse=True,
        )[:_HUB_SCAN_LIMIT]
    except OSError:
        return []
    rows = []
    for run_id in names:
        row = _hub_run_row(run_id, root)
        if row is not None:
            rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Unified surface
# ---------------------------------------------------------------------------

def _recent(row: dict, now_ts: float) -> bool:
    """Active rows always pass; terminal rows must be recent events."""
    if row["state"] in ("active", "needs_input", "blocked"):
        return True
    ts = _parse_ts(row.get("terminal_at"))
    if ts is None:
        ts = _parse_ts(row.get("updated_at"))
    if ts is None:
        return True  # undated terminal row: keep (small bounded sources)
    return (now_ts - ts) <= RECENT_WINDOW_S


def build_run_progress() -> dict:
    """One unified, per-source-isolated snapshot.  Read-only."""
    now_ts = datetime.now(timezone.utc).timestamp()
    sources = {}
    rows = []
    for name, reader in (
        ("crew", crew_rows),
        ("train", train_rows),
        ("hub", hub_rows),
    ):
        try:
            source_rows = reader() or []
            sources[name] = {"available": True, "error": None}
        except Exception as exc:  # noqa: BLE001 - one source never breaks others
            source_rows = []
            sources[name] = {"available": False, "error": f"{type(exc).__name__}: {exc}"}
        for row in source_rows:
            if row.get("state") in _STATE_VOCABULARY and _recent(row, now_ts):
                rows.append(row)
    rows.sort(key=lambda r: (r["source"], r["run_id"]))
    return {
        "generated_at": _iso_now(),
        "sources": sources,
        "runs": rows,
    }


@run_progress_router.get("/api/run-progress")
async def api_run_progress():
    payload = await asyncio.to_thread(build_run_progress)
    return JSONResponse(payload)
