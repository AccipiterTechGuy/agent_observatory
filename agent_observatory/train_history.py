"""train_history — READ-ONLY sibling for browsing finished/live train runs (T3a).

# TRAIN-MODULE: 🗄 CREW TRAIN HISTORY — the evidence viewer that must exist BEFORE
# T4b may auto-close panes (see agent_observatory/docs/archive/CREW_TRAIN_PLAN.md).

A run leaves ``train_runs/<run_id>/`` (``log.md`` + ``run.json``) behind after its panes
are gone. There was no way to browse a finished run — this module is the read surface
``app.py``'s ``/api/train/history`` routes delegate to, mirroring the ``recorder/store.py``
list pattern (§7e) for pane recordings.

⚖ SEPARATION CONTRACT: this module only READS ``conveyor_engine.runs`` (run-dir shapes),
``observatory.normalize`` (the log parser) and ``train_store`` (title lookup, best-effort) —
all allowed shared surfaces. It performs NO writes, no pane/ptyd calls, and never imports
``crew``. ``conveyor_engine/`` itself is untouched by this bite.
"""
from __future__ import annotations

from typing import Optional

from conveyor_engine import runs as train_runs
from observatory import normalize

#: Gate roles whose ``DECISION:``/etc. lines count as the run's verdict tail (mirrors
#: ``conveyor_engine.loop.GATE_ROLES`` translated to their log tokens).
_GATE_TOKENS = frozenset({"auditor", "supervisor"})


class InvalidRunId(Exception):
    """``run_id`` failed the strict run-dir pattern — never touch the filesystem for it."""


def _validate_run_id(run_id: str) -> str:
    rid = str(run_id or "").strip()
    if not rid or not train_runs._RUN_ID_RE.match(rid):  # noqa: SLF001 (same codebase, sensing.py precedent)
        raise InvalidRunId(f"invalid run_id: {run_id!r}")
    return rid


def _read_log_text(run_id: str) -> str:
    try:
        # errors="replace": one undecodable byte (an agent's byte-truncated em dash) must not
        # blank the whole run log (TRAINENG-03).
        return train_runs.log_path(run_id).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _verdict_tail(entries: list) -> Optional[dict]:
    """The last gate-role (auditor/supervisor) verdict-bearing entry, or None."""
    for e in reversed(entries):
        if e["role"] not in _GATE_TOKENS:
            continue
        kind = normalize._verdict_kind(e["text"])  # noqa: SLF001 (same codebase, sensing.py precedent)
        if kind is not None:
            return {"kind": kind, "role": e["role"], "ts": e["ts"], "text": e["text"]}
    return None


def _terminal_state(status: str, entries: list) -> str:
    """'shipped' / 'blocked' straight from ``run.json``'s status; else infer from the
    log's last system line, else 'unknown' (a run mid-flight has neither yet)."""
    if status in ("shipped", "blocked"):
        return status
    system_entries = [e for e in entries if e["role"] == "system"]
    if not system_entries:
        return "unknown"
    text = system_entries[-1]["text"].lower()
    if "shipped" in text:
        return "shipped"
    if "blocked" in text or "blocker" in text:
        return "blocked"
    return "unknown"


def _title_for(card_slug: str) -> Optional[str]:
    """Best-effort title from the LIVE board card, if it still exists there."""
    if not card_slug:
        return None
    try:
        import train_store
        card = train_store.read_card(card_slug)
    except Exception:  # noqa: BLE001 — a title lookup must never break the history page
        card = None
    return (card or {}).get("title") or None


def run_meta(run_id: str) -> Optional[dict]:
    """One run's list-row meta (also the basis of the detail view's ``meta``).

    Returns ``None`` if the run dir doesn't exist. Degrades to safe defaults on any
    unreadable/corrupt artifact — a bad run dir must never crash the page."""
    rid = _validate_run_id(run_id)
    try:
        d = train_runs.run_dir(rid)
    except ValueError as exc:
        raise InvalidRunId(str(exc)) from exc
    if not d.is_dir():
        return None

    run_json = train_runs.read_run(rid) or {}
    log_text = _read_log_text(rid)
    idx = normalize.index_log_md(train_runs.log_path(rid), verdict_roles=_GATE_TOKENS)
    entries = idx["entries"]

    card_slug = run_json.get("card_slug") or ""
    status = run_json.get("status") or ""
    pane_session_ids = run_json.get("pane_session_ids") or []

    return {
        "run_id": rid,
        "card_slug": card_slug,
        "title": _title_for(card_slug),
        "status": status,
        "terminal_state": _terminal_state(status, entries),
        "created_at": run_json.get("created_at"),
        "updated_at": run_json.get("updated_at"),
        "verdict_tail": _verdict_tail(entries),
        "entry_count": idx["count"],
        "pane_session_ids": pane_session_ids if isinstance(pane_session_ids, list) else [],
        "has_log": bool(log_text),
    }


def list_runs() -> list:
    """Every run dir's meta, newest-first (run ids sort lexically by date+seq)."""
    try:
        root = train_runs._runs_root()  # noqa: SLF001 (same codebase, sensing.py precedent)
        names = [p.name for p in root.iterdir()
                 if p.is_dir() and train_runs._RUN_ID_RE.match(p.name)]  # noqa: SLF001
    except OSError:
        return []
    rows = []
    for name in names:
        try:
            meta = run_meta(name)
        except InvalidRunId:
            continue
        if meta is not None:
            rows.append(meta)
    rows.sort(key=lambda r: r["run_id"], reverse=True)
    return rows


def latest_run_for_card(card_slug: str) -> Optional[dict]:
    """The newest run's meta whose ``card_slug`` matches, or ``None`` if it has none.

    Used by the /talk ``get_train_card`` read tool (and any other single-card lookup)
    to explain WHY a shipped/blocked card landed there — ``list_runs()`` is already
    newest-first, so the first match is the latest run."""
    slug = str(card_slug or "").strip()
    if not slug:
        return None
    for meta in list_runs():
        if meta.get("card_slug") == slug:
            return meta
    return None


def get_run(run_id: str) -> Optional[dict]:
    """Meta + full log text + raw run.json for the detail view. ``None`` if missing."""
    rid = _validate_run_id(run_id)
    meta = run_meta(rid)
    if meta is None:
        return None
    return {
        "run_id": rid,
        "meta": meta,
        "log_text": _read_log_text(rid),
        "run_json": train_runs.read_run(rid) or {},
    }
