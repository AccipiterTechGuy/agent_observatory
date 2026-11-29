"""Snapshot assembly + diff for agent_observatory.

`build_snapshot()` is the one function the background poller calls each tick. It
walks every Workflow journal under the projects root and turns each into a
`model.UnitOfWork` keyed by id.

Everything here is READ-ONLY: it only calls the PURE parsers in `normalize.py`.
No file is ever opened for write (the read-only invariant lives in those modules
plus the per-unit work below).

`diff(old, new)` produces the small `{type, id, payload}` deltas the WebSocket
broadcasts: an `upsert` for every new-or-changed unit (compared by `to_dict()`)
and a `remove` for every id that vanished.

Hard rule: a parse/file error for ONE unit must never crash the snapshot —
each unit is built inside its own try/except, and a failing unit is simply skipped
(logged) so the rest of the board still renders.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from . import config
from . import model
from . import normalize

log = logging.getLogger("observatory.snapshot")


# --- helpers -----------------------------------------------------------------

def _now(now):
    """Normalize the caller-supplied `now` to an aware datetime (UTC default)."""
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now
    # A string ISO timestamp is tolerated (degrade rather than crash).
    parsed = model.parse_iso(str(now))
    return parsed or datetime.now(timezone.utc)


# --- workflows ---------------------------------------------------------------

def _build_workflow(wf_dir, *, now):
    """Build one workflow UnitOfWork from a `wf_*` journal directory, or None.

    Uses the journal's started/result agentId sets to derive RUNNING/DONE and the
    running/done counts. The goal is a best-effort label from the first agent's
    first user message, falling back to the wf id.
    """
    jidx = normalize.index_journal(wf_dir)
    started = jidx.get("started") or set()
    result = jidx.get("result") or set()
    wf_id = (jidx.get("wf_id") or "").strip() or wf_dir.name

    status_col = model.derive_status_workflow(started_ids=started, result_ids=result)

    # Per-agent roll-up. Each agent is RUNNING until its agentId lands in `result`.
    # `started | result` covers agents that may appear only on one side.
    agent_ids = set(started) | set(result)
    agents = []
    first_label = None
    for aid in sorted(agent_ids):
        agent_path = wf_dir / f"agent-{aid}.jsonl"
        label = ""
        msgs = 0
        last_ts = None
        try:
            info = normalize.tail_agent_jsonl(agent_path)
            label = info.get("label") or ""
            msgs = info.get("msgs") or 0
            last_ts = info.get("last_ts")
        except Exception:  # noqa: BLE001 — degrade this agent, keep the rest
            log.exception("workflow %s: tail_agent_jsonl failed for %s", wf_id, aid)
        astatus = model.DONE if aid in result else model.RUNNING
        agents.append(
            model.WorkflowAgent(
                agentId=aid,
                label=label,
                status=astatus,
                msgs=msgs,
                last_ts=last_ts,
            )
        )
        if first_label is None and label:
            first_label = label

    agents_running = sum(1 for a in agents if a.status == model.RUNNING)
    agents_done = sum(1 for a in agents if a.status == model.DONE)

    return model.UnitOfWork(
        id=wf_id,
        kind="workflow",
        goal=first_label or wf_id,
        status_col=status_col,
        created_at=None,
        updated_at=None,
        agents=agents,
        agents_running=agents_running,
        agents_done=agents_done,
    )


# --- public API --------------------------------------------------------------

def build_snapshot(*, now=None) -> dict:
    """Assemble the board. RETIRED — returns an empty board.

    Fully-terminal-driven (HISTORY_SPLIT_PLAN.md): the legacy workflow board parsed Claude Code's
    on-disk journals under ~/.claude/projects — an agent-folder read with no terminal equivalent — so
    it is retired. The observatory's live view is the terminal/pane mirror + the screen-derived chat /
    code / tool history, none of which use this snapshot. Returns ``{}`` (zero agent-folder reads).
    The workflow-journal parsers (``normalize.discover_workflows`` / ``_build_workflow``) remain in
    the tree, uncalled, for an operator who explicitly opts the board back in.
    """
    return {}


def diff(old: dict, new: dict) -> list:
    """Compute the upsert/remove deltas between two snapshots.

    Returns a list of:
      {"type": "upsert", "id": <id>, "payload": unit.to_dict()}  for every id in
          `new` that is absent from `old` OR whose `to_dict()` changed, and
      {"type": "remove", "id": <id>}  for every id present in `old` but not `new`.

    Comparison is by `to_dict()` so any model change (status, counts, …) surfaces
    as an upsert without needing per-field bookkeeping.
    """
    deltas: list = []
    old = old or {}
    new = new or {}

    # New + changed units -> upsert.
    for uid, unit in new.items():
        try:
            new_payload = unit.to_dict()
        except Exception:  # noqa: BLE001 — a unit that can't serialize is skipped
            log.exception("diff: to_dict failed for new unit %s", uid)
            continue
        prev = old.get(uid)
        if prev is None:
            deltas.append({"type": "upsert", "id": uid, "payload": new_payload})
            continue
        try:
            prev_payload = prev.to_dict()
        except Exception:  # noqa: BLE001 — treat unserializable prev as changed
            log.exception("diff: to_dict failed for old unit %s", uid)
            prev_payload = None
        if prev_payload != new_payload:
            deltas.append({"type": "upsert", "id": uid, "payload": new_payload})

    # Vanished units -> remove.
    for uid in old:
        if uid not in new:
            deltas.append({"type": "remove", "id": uid})

    return deltas
