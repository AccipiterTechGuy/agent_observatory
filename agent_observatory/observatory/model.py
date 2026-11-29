"""Data model for agent_observatory + PURE status-column derivation.

A `UnitOfWork` is the single card the Board renders — it covers a Workflow run
(kind="workflow"). Nothing here does I/O; `snapshot.build_snapshot()` assembles these
from the parsers in normalize.py + holo_terminal.py.

`derive_status_workflow` is a pure function (easy to golden-test) that maps parsed
facts onto exactly one of the five Board columns.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Optional

# The five Board columns (status_col values).
RUNNING = "running"
AWAITING_AUDIT = "awaiting_audit"
NEEDS_FIX = "needs_fix"
DONE = "done"
STALE = "stale"

# Verdict kinds parsed from log.md (^[-anchored lines only).
VERDICT_KINDS = ("PASS", "NEEDS_FIX", "FAIL", "BLOCKER", "QUESTION", "ESCALATE")


@dataclass
class WorkflowAgent:
    agentId: str
    label: str            # best-effort, from first user message in agent-<id>.jsonl (NOT on disk as 'label')
    status: str           # "running" | "done"
    msgs: int             # line count of agent-<id>.jsonl
    last_ts: Optional[str]


@dataclass
class UnitOfWork:
    id: str               # wf_id (workflow)
    kind: str             # "workflow"
    goal: str
    status_col: str       # one of the five columns above
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    agents: list = field(default_factory=list)   # workflow: list[WorkflowAgent]
    # workflow roll-up (cheap counts for the Board card)
    agents_running: int = 0
    agents_done: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


# --- time helpers ------------------------------------------------------------

def parse_iso(ts: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp (with offset or trailing Z) to an aware datetime.
    Returns None on empty/garbage rather than raising — callers treat None as 'unknown'."""
    if not ts:
        return None
    s = ts.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# --- status derivation (PURE) ------------------------------------------------

def derive_status_workflow(*, started_ids: set, result_ids: set) -> str:
    """Workflow column: RUNNING while any started agent has no matching result; else DONE.
    An empty journal (no started events) is treated as DONE (nothing in flight)."""
    if started_ids - result_ids:
        return RUNNING
    return DONE
