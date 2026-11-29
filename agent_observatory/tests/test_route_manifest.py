"""Route-manifest harness: freeze app.app.routes against a committed baseline.

Converts "did the split break/duplicate/lose a route?" from a review question
into a test failure. Catches the two mistakes an include_router split actually
makes: a router never mounted (routes vanish from the diff) and a prefix
applied twice (/api/api/...). Run BEFORE any card that moves routes out of
app.py, and update the baseline only when a route change is intentional.
"""
from __future__ import annotations

import json
from pathlib import Path

from route_introspect import route_triples

MANIFEST = Path(__file__).parent / "data" / "route_manifest.json"


def _current_routes():
    # The EFFECTIVE route set, not the raw container list: Starlette 1.3 / FastAPI 0.138 keep an
    # included router as a single wrapper in app.routes, which has no `.path` and used to make this
    # harness raise AttributeError even though every route still served correctly.
    import app
    return route_triples(app.app)


def test_route_set_unchanged():
    got = _current_routes()
    want = json.loads(MANIFEST.read_text(encoding="utf-8"))
    want = [(sorted(methods), path, name) for methods, path, name in want]
    assert got == want


def test_no_duplicated_prefix():
    got = _current_routes()
    doubled = [(methods, path, name) for methods, path, name in got if "/api/api/" in path]
    assert doubled == [], f"double-prefixed routes found: {doubled}"
