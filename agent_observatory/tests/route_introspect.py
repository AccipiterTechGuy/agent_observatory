"""The app's EFFECTIVE route set, independent of how the framework represents included routers.

Several harnesses assert on ``app.app.routes`` — "is /talk registered?", "is the route table
unchanged?". That worked while ``include_router`` copied each child route into the parent's list.
Starlette 1.3 / FastAPI 0.138 changed the representation: an included router now stays in
``app.routes`` as a single ``_IncludedRouter`` wrapper holding the real routes on
``original_router``. The routes still SERVE correctly — only their in-memory shape changed — but a
harness that reads ``r.path`` off the wrapper sees a router with no ``path`` and concludes the route
has vanished.

This module flattens that back to the set the harnesses mean: every concrete route the app will
actually match, wherever the framework happens to be storing it. It is deliberately duck-typed rather
than version-sniffing, so it keeps working on both the older flat representation (nothing to unwrap)
and any future re-shuffle that still exposes a nested router.

``Mount`` sub-applications are NOT descended into: a mount is one entry in the route table by design
(the baseline records it as such), and its children belong to the mounted app, not this one.
"""
from __future__ import annotations

from typing import Any, Iterator


def _child_router(route: Any):
    """The nested router a wrapper stands for, or None if this is a concrete route."""
    for attr in ("original_router", "router"):
        nested = getattr(route, attr, None)
        # A concrete Route has no `.routes`; a wrapper/router does. Guard against self-reference.
        if nested is not None and nested is not route and hasattr(nested, "routes"):
            return nested
    return None


def iter_effective_routes(app: Any, *, _seen: set[int] | None = None) -> Iterator[Any]:
    """Yield every concrete route of ``app``, unwrapping included-router containers."""
    _seen = set() if _seen is None else _seen
    for route in getattr(app, "routes", []) or []:
        if id(route) in _seen:
            continue
        _seen.add(id(route))
        # A concrete route carries a path; unwrap only things that do not.
        if getattr(route, "path", None) is not None:
            yield route
            continue
        nested = _child_router(route)
        if nested is None:
            yield route          # unknown shape — surface it rather than silently dropping it
            continue
        yield from iter_effective_routes(nested, _seen=_seen)


def effective_routes(app: Any) -> list:
    """Every concrete route of ``app`` as a list (see :func:`iter_effective_routes`)."""
    return list(iter_effective_routes(app))


def route_paths(app: Any) -> set:
    """The set of registered paths — what "is this route registered?" assertions want."""
    return {getattr(r, "path", None) for r in iter_effective_routes(app)}


def route_triples(app: Any) -> list:
    """``(sorted methods, path, name)`` for every route, sorted — the route-manifest baseline shape."""
    return sorted(
        (sorted(getattr(r, "methods", None) or []), getattr(r, "path", ""), getattr(r, "name", ""))
        for r in iter_effective_routes(app)
    )
