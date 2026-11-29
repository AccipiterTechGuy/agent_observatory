"""Owner tags a pane carries in its OWN environment — a producer-agnostic header-badge source.

Added 2026-11-11. The Terminal page's flow-owner badge (``.train`` span, ``setTrain`` in
``static/pty_grid.js``) prints ``<owner> <role>`` from two payload fields and knows no owner
vocabulary. The Crew Train fills them from its run registry (``conveyor_engine/pane_info``).
Any OTHER tool that spawns panes through ptyd can fill them without the observatory knowing
it exists, by setting these in the pane's environment at spawn:

    PANE_BADGE_OWNER    badge owner words        e.g. "Space Hub"
    PANE_BADGE_ROLE     role / node after it     e.g. "01"
    PANE_BADGE_RUN      run id (tooltip)         e.g. "2026-11-11_0003"
    PANE_BADGE_DETAIL   one tooltip line         e.g. "DEFAULT_01 · CODER"
    PANE_BADGE_POS / PANE_BADGE_TOTAL      optional "n of m" (tooltip)

The prefix is deliberately NOT `OBSERVATORY_`: ptyd strips every `OBSERVATORY_*` (and
`PTYD_*`, `VTT_*`, …) variable from a new pane's environment (`scrub_service_env` in
`pty_terminal/ptyd/daemon.py`), so tags under that prefix never reach the pane — the first
version shipped that way and every badge came back empty (2026-11-11).

Nothing is imported from, routed to, or written for the producer: this module only READS the
environment of a process the operator's own ptyd started (psutil, the same user). A pane whose
env cannot be read — gone, another user, an unsupported OS — simply has no badge.

    pane process env ──► tags_for(pid) ──► {owner, role, run, detail, pos, total} | None
                         (cached per pid + create time; a pid reused by a new process re-reads)

| symptom                          | check                                                   |
|----------------------------------|---------------------------------------------------------|
| a tagged pane shows no badge     | ``tags_for(<pid>)`` in a shell; is the env on the ROOT  |
|                                  | process ptyd reports (``GET /sessions`` → ``pid``)?     |
| badge shows on the wrong pane    | pid reuse — the cache keys on (pid, create_time)        |
| Crew Train pane shows hub badge  | cannot: train info wins in ``api/pane_live.py``         |
"""
from __future__ import annotations

from typing import Optional

PREFIX = "PANE_BADGE_"
_FIELDS = {"OWNER": "owner", "ROLE": "role", "RUN": "run", "DETAIL": "detail",
           "POS": "pos", "TOTAL": "total"}
_MAX_CACHE = 512
_cache: dict = {}   # pid -> (create_time, tags-or-None)


def _clean(value) -> str:
    return " ".join(str(value or "").split())[:80]


def parse(env: dict) -> Optional[dict]:
    """The tags in one environment mapping, or None when it carries no owner AND role."""
    if not isinstance(env, dict):
        return None
    tags = {name: _clean(env.get(PREFIX + key)) for key, name in _FIELDS.items()}
    if not tags["owner"] or not tags["role"]:
        return None
    for name in ("pos", "total"):
        tags[name] = int(tags[name]) if tags[name].isdigit() else None
    return tags


def tags_for(pid) -> Optional[dict]:
    """The owner tags of the process ``pid`` (a pane's root process), or None. Never raises."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    try:
        import psutil
        proc = psutil.Process(pid)
        created = proc.create_time()
        hit = _cache.get(pid)
        if hit is not None and hit[0] == created:
            return hit[1]
        tags = parse(proc.environ())
    except Exception:  # noqa: BLE001 — gone, denied, unsupported: no badge, never an error
        return None
    if len(_cache) >= _MAX_CACHE:
        _cache.clear()
    _cache[pid] = (created, tags)
    return tags


def reset_cache() -> None:
    _cache.clear()
