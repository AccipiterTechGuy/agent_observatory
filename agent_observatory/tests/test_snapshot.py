"""Snapshot assembly tests.

`build_snapshot` walks the workflow journals under the projects root and returns a
dict of `model.UnitOfWork` without raising. `diff` produces the upsert/remove deltas
the WebSocket broadcasts.
"""
from __future__ import annotations

import importlib
from datetime import datetime, timezone

import pytest

import observatory.model as model


def _snapshot():
    try:
        return importlib.import_module("observatory.snapshot")
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"observatory.snapshot not importable yet: {exc}")


def test_build_snapshot_returns_dict_no_raise():
    """Over the REAL trees, build_snapshot returns a dict of UnitOfWork and never raises."""
    snap = _snapshot()
    board = snap.build_snapshot(now=datetime.now(timezone.utc))
    assert isinstance(board, dict)
    assert all(isinstance(u, model.UnitOfWork) for u in board.values())
    kinds = {u.kind for u in board.values()}
    assert kinds <= {"workflow"}


def test_diff_emits_upsert_and_remove():
    snap = _snapshot()
    a = model.UnitOfWork(id="x", kind="workflow", goal="g", status_col=model.RUNNING)
    b = model.UnitOfWork(id="x", kind="workflow", goal="g", status_col=model.DONE)  # changed
    c = model.UnitOfWork(id="y", kind="workflow", goal="g2", status_col=model.RUNNING)

    old = {"x": a, "y": c}
    new = {"x": b}                       # x changed, y removed
    deltas = snap.diff(old, new)
    kinds = {(d["type"], d["id"]) for d in deltas}
    assert ("upsert", "x") in kinds      # x changed -> upsert
    assert ("remove", "y") in kinds      # y gone -> remove

    # No change -> no delta.
    assert snap.diff({"x": b}, {"x": b}) == []
