"""api.workflows — the workflow units of the board.

Moved verbatim out of ``app.py`` (A8, architecture refactor), which re-exports
``_find_unit`` so that name stays reachable under its original ``app.<name>``
spelling. Mount with::

    from api.workflows import workflows_router
    app.include_router(workflows_router)

The one category here is a WORKFLOW unit: a board unit whose ``kind`` is
``"workflow"`` (as opposed to the ``"pair"`` units the Live page renders), listed by
``GET /api/workflows`` and detailed — with its agents flattened to dicts — by
``GET /api/workflows/{unit_id}``.

Strictly READ-ONLY, and read-only in the strong sense: both handlers only look at
``runtime.state._board``, which the poller owns and refreshes. Nothing here touches
ptyd, the filesystem, or a subprocess. Degrade, never crash: a unit whose
``to_dict()`` raises is skipped rather than failing the whole listing, and an
unknown/non-workflow id answers ``{"unit": null, "agents": []}`` — not a 404 —
exactly as it did in app.py.
"""
from __future__ import annotations

import logging
from typing import List

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from runtime.state import _board

log = logging.getLogger("agent_observatory")

workflows_router = APIRouter()


# ---------------------------------------------------------------------------
# Helpers for the detail routes
# ---------------------------------------------------------------------------
def _find_unit(unit_id: str):
    """Return the held UnitOfWork for an id, or None."""
    return _board.units.get(unit_id)


@workflows_router.get("/api/workflows")
async def api_workflows():
    """Workflow units only (kind == 'workflow'): {units:[...]}."""
    units: List[dict] = []
    try:
        for unit in _board.units.values():
            if getattr(unit, "kind", None) != "workflow":
                continue
            try:
                units.append(unit.to_dict())
            except Exception:
                continue
    except Exception as exc:
        log.warning("/api/workflows failed (%s)", exc)
        units = []
    return JSONResponse({"units": units})


@workflows_router.get("/api/workflows/{unit_id}")
async def api_workflow_detail(unit_id: str):
    """Detail for one workflow unit: {unit, agents:[...]}."""
    unit = _find_unit(unit_id)
    unit_dict = None
    agents: List[dict] = []
    if unit is not None and getattr(unit, "kind", None) == "workflow":
        try:
            unit_dict = unit.to_dict()
        except Exception:
            unit_dict = None
        try:
            raw_agents = getattr(unit, "agents", []) or []
            for a in raw_agents:
                # agents may be WorkflowAgent dataclasses or already-dicts
                if hasattr(a, "__dict__") and not isinstance(a, dict):
                    try:
                        from dataclasses import asdict as _asdict

                        agents.append(_asdict(a))
                    except Exception:
                        agents.append(getattr(a, "__dict__", {}))
                elif isinstance(a, dict):
                    agents.append(a)
        except Exception:
            agents = []
    return JSONResponse({"unit": unit_dict, "agents": agents})
