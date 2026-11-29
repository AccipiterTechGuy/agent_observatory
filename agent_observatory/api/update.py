"""api.update — the frontend half of self-update (train card: observatory self-update).

An installed observatory previously had no update story: a clone stays on the commit it
was cloned at forever. This module exposes the two read/act surfaces described in the
card — ``GET /api/update/status`` (cheap, network-throttled, never blocks page load) and
``POST /api/update/run`` (BUTTON-ONLY — no auto-update, no scheduled pulls) — over the
safe-pull mechanic ``suite_control`` owns (:mod:`suite_control.gitpull` /
:mod:`suite_control.selfupdate`).

``suite_control`` lives one directory up from this package (a sibling of
``agent_observatory``, not a subpackage of it), so — the same trick ``api/system.py``'s
restart script path uses in reverse — the suite root is put on ``sys.path`` here. The
actual pull/deps/restart sequence never runs in THIS process: ``POST /api/update/run``
forks a fully detached ``suitectl.py update`` (see ``spawn_detached_update``) because its
last step restarts (kills) the very server answering the request.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import JSONResponse

log = logging.getLogger("agent_observatory")

_PKG_ROOT = Path(__file__).resolve().parent.parent   # agent_observatory/
_SUITE_ROOT = _PKG_ROOT.parent                        # repo root, sibling of agent_observatory/
if str(_SUITE_ROOT) not in sys.path:
    sys.path.insert(0, str(_SUITE_ROOT))

from suite_control import load_config          # noqa: E402  (needs the sys.path insert above)
from suite_control import gitpull, selfupdate   # noqa: E402

update_router = APIRouter()

_STATUS_MAX_AGE = 3600.0  # "refreshed at most hourly" (card §2)


def _root() -> Path:
    return load_config(_SUITE_ROOT).root


@update_router.get("/api/update/status")
async def api_update_status():
    """Current/remote commit, behind/ahead, dirty/diverged — never blocks on the network.

    Takes NO ``force``: a GET is never Origin-checked, so any web page could fire
    ``?force=true`` and run ``git fetch`` on every request (security audit 2026-11-14, item 5).
    The fetch stays inside gitpull's throttle — at most hourly, failed attempts spaced too, one
    in flight. Nothing in the suite sent ``force``; an unknown ``?force=`` is now ignored. The
    one forced fetch left is the update pipeline's own (POST /api/update/run → suitectl)."""
    try:
        status = await asyncio.to_thread(
            gitpull.cached_status, _root(), max_age=_STATUS_MAX_AGE)
    except gitpull.GitUnavailable as exc:
        return JSONResponse({"ok": True, "unknown": True, "error": str(exc)})
    except Exception as exc:  # never fail the header pill's poll
        log.warning("/api/update/status crashed (%s)", exc)
        return JSONResponse({"ok": True, "unknown": True, "error": str(exc)})
    payload = status.to_dict()
    payload["ok"] = True
    payload["unknown"] = (not status.fetch_ok) or status.remote_commit is None
    try:
        payload["progress"] = await asyncio.to_thread(selfupdate.read_progress, _root())
    except Exception:
        payload["progress"] = None
    return JSONResponse(payload)


@update_router.post("/api/update/run")
async def api_update_run():
    """Start the safe-update pipeline in a DETACHED helper — button-only, never scheduled."""
    try:
        root = _root()
        blocker = await asyncio.to_thread(selfupdate.idle_gate, root)
        if blocker:
            return JSONResponse({"ok": False, "error": blocker}, status_code=409)
        pid = await asyncio.to_thread(selfupdate.spawn_detached_update, root)
    except Exception as exc:  # never crash the server on an update request
        log.warning("/api/update/run crashed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    log.info("self-update requested; detached helper pid=%s", pid)
    return JSONResponse({"ok": True, "started": True, "pid": pid})
