"""Train card: crew GHOST-RECONCILE — the HTTP surface (nro 2).

* ``GET /api/crew/live_count`` — the O(1) badge read for the /train bar, beside ⟳ Restart obs.
* ``POST /api/train/unstick`` — now ALSO reconciles crew ghosts in the same request (nro 2a),
  best-effort: a crew-side hiccup must never fail the run-lock unstick this button exists for.

The reconcile logic itself (the two safety guards, SAFE-KEEP, idempotency) is proven at the
manifest layer in ``test_crew_live_index.py``; this file only proves the HTTP wiring — the
route exists, reads/writes the RIGHT tmp roots, and degrades safely when ptyd is unreachable.
"""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from crew import manifest
from crew.models import CrewState, CrewMember
from observatory import config


def _crew(crew_id: str, status: str, tmp) -> CrewState:
    return CrewState(
        crew_id=crew_id, engine="A", preset="S1", goal="g", order=["CO"],
        members={"CO": CrewMember(role="CO", pane_id=f"pane-{crew_id}", name="claude")},
        status=status, workspace=str(tmp / "ws"),
    )


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Crew writes land under a throwaway root; train writes under a throwaway train_runs root
    (empty — no runs to orphan, only the crew-ghost-reconcile side is under test here)."""
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    import app as appmod
    return TestClient(appmod.app)      # not entered as a context manager → no lifespan tasks


# --------------------------------------------------------------------- GET /api/crew/live_count

def test_live_count_reports_the_index_length_and_ids(client, tmp_path):
    manifest.write_live_index(["2026-07-21_0001", "2026-07-21_0002"])
    d = client.get("/api/crew/live_count").json()
    assert d["live"] == 2
    assert d["ids"] == ["2026-07-21_0001", "2026-07-21_0002"]


def test_live_count_is_zero_not_null_when_no_crew_is_live(client, tmp_path):
    (tmp_path / "crew_runs").mkdir(parents=True, exist_ok=True)
    manifest.write_live_index([])
    d = client.get("/api/crew/live_count").json()
    assert d["live"] == 0
    assert d["ids"] == []


def test_live_count_is_null_when_the_index_is_missing(client):
    """The UI shows a plain "—" on null, never a false zero."""
    d = client.get("/api/crew/live_count").json()
    assert d["live"] is None


def test_live_count_route_is_not_swallowed_by_the_crew_id_route(client):
    """/api/crew/{crew_id} would happily match "live_count" as a crew id — order matters."""
    d = client.get("/api/crew/live_count").json()
    assert "live" in d and "error" not in d


# ------------------------------------------------------------------------- POST /api/train/unstick

def test_unstick_reconciles_a_crew_ghost_and_reports_the_count(client, tmp_path, monkeypatch):
    from crew import manifest as _manifest
    ghost = _crew("2026-07-21_0001", "running", tmp_path)
    _manifest.init_crew(ghost)
    assert _manifest.read_live_index() == ["2026-07-21_0001"]

    from observatory import ptyd_client
    monkeypatch.setattr(ptyd_client, "list_sessions_checked", lambda: [])  # ptyd up, nothing alive

    r = client.post("/api/train/unstick")
    d = r.json()
    assert d["ok"] is True
    assert d["crew_ghosts_reconciled"] == 1
    assert _manifest.read_live_index() == []
    assert _manifest.read_crew_md("2026-07-21_0001").status == "aborted"


def test_unstick_reconciles_nothing_and_still_succeeds_when_ptyd_is_down(client, tmp_path, monkeypatch):
    """GUARD 1 at the HTTP layer: ptyd unreachable must never reconcile a live crew, and the
    run-lock unstick this button exists for must succeed regardless."""
    from crew import manifest as _manifest
    live = _crew("2026-07-21_0001", "running", tmp_path)
    _manifest.init_crew(live)

    from observatory import ptyd_client
    monkeypatch.setattr(ptyd_client, "list_sessions_checked", lambda: None)  # ptyd unreachable

    r = client.post("/api/train/unstick")
    d = r.json()
    assert d["ok"] is True
    assert d["crew_ghosts_reconciled"] == 0
    assert _manifest.read_live_index() == ["2026-07-21_0001"]
    assert _manifest.read_crew_md("2026-07-21_0001").status == "running"


def test_unstick_survives_a_crew_reconcile_exception(client, tmp_path, monkeypatch):
    """Best-effort: a crew-side hiccup must never fail the run-lock unstick."""
    from crew import manifest as _manifest

    def _boom(**kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(_manifest, "rebuild_live_index", _boom)
    r = client.post("/api/train/unstick")
    d = r.json()
    assert d["ok"] is True
    assert d["crew_ghosts_reconciled"] == 0
