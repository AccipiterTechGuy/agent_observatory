"""The live-crew index (train card: obs idle-CPU nro 1) — `crew/manifest.py`'s
`write_live_index`/`read_live_index`/`rebuild_live_index`, and their hook into
`write_crew_md`, which must never let a live crew go unlisted."""
from __future__ import annotations

from pathlib import Path

import pytest

from observatory import config
from crew import manifest
from crew.models import CrewState, CrewMember


def _crew(crew_id: str, status: str, tmp: Path) -> CrewState:
    return CrewState(
        crew_id=crew_id,
        engine="A",
        preset="S1",
        goal="g",
        order=["CO"],
        members={"CO": CrewMember(role="CO", pane_id=f"pane-{crew_id}", name="claude")},
        status=status,
        workspace=str(tmp / "ws"),
    )


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    return tmp_path


def test_write_crew_md_adds_live_crew_to_index(crew_root):
    st = _crew("2026-07-21_0001", "running", crew_root)
    manifest.init_crew(st)
    assert manifest.read_live_index() == ["2026-07-21_0001"]


@pytest.mark.parametrize("status", ["forming", "running", "blocked"])
def test_every_live_status_is_indexed(crew_root, status):
    st = _crew("2026-07-21_0001", status, crew_root)
    manifest.init_crew(st)
    assert manifest.read_live_index() == ["2026-07-21_0001"]


@pytest.mark.parametrize("status", ["done", "aborted"])
def test_finished_status_is_removed_from_index(crew_root, status):
    st = _crew("2026-07-21_0001", "running", crew_root)
    manifest.init_crew(st)
    assert manifest.read_live_index() == ["2026-07-21_0001"]
    st.status = status
    with manifest.with_lock(st.crew_id):
        manifest.write_crew_md(st)
    assert manifest.read_live_index() == []


def test_index_holds_multiple_live_crews(crew_root):
    a = _crew("2026-07-21_0001", "running", crew_root)
    b = _crew("2026-07-21_0002", "blocked", crew_root)
    manifest.init_crew(a)
    manifest.init_crew(b)
    assert manifest.read_live_index() == ["2026-07-21_0001", "2026-07-21_0002"]


def test_read_live_index_missing_file_returns_none(crew_root):
    """None (not []) is the signal a caller must fall back to a full scan on."""
    assert manifest.read_live_index() is None


def test_read_live_index_corrupt_file_returns_none(crew_root):
    crew_root_dir = crew_root / "crew_runs"
    crew_root_dir.mkdir(parents=True, exist_ok=True)
    (crew_root_dir / ".live_index.json").write_text("{not json", encoding="utf-8")
    assert manifest.read_live_index() is None


def test_rebuild_live_index_from_disk(crew_root):
    """Startup rebuild: a crew.md written before an index existed (or after a crash wiped it)
    must still be picked up by a full-scan rebuild."""
    live = _crew("2026-07-21_0001", "running", crew_root)
    dead = _crew("2026-07-21_0002", "done", crew_root)
    manifest.init_crew(live)
    manifest.init_crew(dead)
    # Simulate a crashed/never-written index.
    (crew_root / "crew_runs" / ".live_index.json").unlink()
    assert manifest.read_live_index() is None
    ids, ghosts = manifest.rebuild_live_index()
    assert ids == ["2026-07-21_0001"]
    assert ghosts == 0
    assert manifest.read_live_index() == ["2026-07-21_0001"]


# --- GHOST-RECONCILE (train card: crew GHOST-RECONCILE nro 1) ----------------------------------
# A crew whose engine died mid-run (obs restart/crash) without writing a terminal status stays
# LIVE forever unless checked against ptyd ground truth. ptyd OUTLIVES an obs restart, so a
# genuinely-live crew's panes are still there; a crew whose recorded panes are ALL gone is dead.

def test_ghost_crew_with_no_live_panes_is_reconciled_to_aborted(crew_root):
    ghost = _crew("2026-07-21_0001", "running", crew_root)  # pane_id="pane-2026-07-21_0001"
    manifest.init_crew(ghost)
    ids, ghosts = manifest.rebuild_live_index(live_pane_ids=set())  # ptyd: nothing alive
    assert ids == []
    assert ghosts == 1
    assert manifest.read_live_index() == []
    st = manifest.read_crew_md("2026-07-21_0001")
    assert st.status == "aborted"


def test_live_crew_with_a_pane_still_in_ptyd_is_never_reconciled(crew_root):
    """SAFE-KEEP: a genuinely-live crew (its pane IS in ptyd's set) survives untouched."""
    live = _crew("2026-07-21_0001", "running", crew_root)
    manifest.init_crew(live)
    ids, ghosts = manifest.rebuild_live_index(live_pane_ids={"pane-2026-07-21_0001"})
    assert ids == ["2026-07-21_0001"]
    assert ghosts == 0
    assert manifest.read_live_index() == ["2026-07-21_0001"]
    st = manifest.read_crew_md("2026-07-21_0001")
    assert st.status == "running"


def test_ptyd_down_reconciles_nothing(crew_root):
    """GUARD 1: live_pane_ids=None (ptyd unreachable) must never reconcile a live crew, even
    though ptyd has no panes for it — an unknown state is never read as "confirmed dead"."""
    live = _crew("2026-07-21_0001", "running", crew_root)
    manifest.init_crew(live)
    ids, ghosts = manifest.rebuild_live_index(live_pane_ids=None)
    assert ids == ["2026-07-21_0001"]
    assert ghosts == 0
    st = manifest.read_crew_md("2026-07-21_0001")
    assert st.status == "running"


def test_live_crew_with_no_recorded_panes_is_never_reconciled(crew_root):
    """GUARD 2: a live crew mid-spawn (no pane recorded yet) is not a ghost — its panes simply
    have not been created yet."""
    st = CrewState(
        crew_id="2026-07-21_0001", engine="A", preset="S1", goal="g", order=["CO"],
        members={"CO": CrewMember(role="CO", pane_id="", name="")},
        status="forming", workspace=str(crew_root / "ws"),
    )
    manifest.init_crew(st)
    ids, ghosts = manifest.rebuild_live_index(live_pane_ids=set())
    assert ids == ["2026-07-21_0001"]
    assert ghosts == 0
    assert manifest.read_crew_md("2026-07-21_0001").status == "forming"


def test_already_terminal_crew_is_untouched_by_reconcile(crew_root):
    dead = _crew("2026-07-21_0002", "done", crew_root)
    manifest.init_crew(dead)
    ids, ghosts = manifest.rebuild_live_index(live_pane_ids=set())
    assert ids == []
    assert ghosts == 0
    assert manifest.read_crew_md("2026-07-21_0002").status == "done"


def test_rebuild_live_index_is_idempotent(crew_root):
    ghost = _crew("2026-07-21_0001", "running", crew_root)
    live = _crew("2026-07-21_0002", "blocked", crew_root)
    manifest.init_crew(ghost)
    manifest.init_crew(live)
    live_ids = {"pane-2026-07-21_0002"}
    first = manifest.rebuild_live_index(live_pane_ids=live_ids)
    second = manifest.rebuild_live_index(live_pane_ids=live_ids)
    assert first == (["2026-07-21_0002"], 1)
    assert second == (["2026-07-21_0002"], 0)  # already-aborted ghost: not re-counted
    assert manifest.read_live_index() == ["2026-07-21_0002"]


def test_stale_index_entry_is_not_pruned_by_a_read(crew_root):
    """A dead crew id lingering in the index (e.g. a crash right after the status flipped, before
    the index write landed) is left in place by a plain read — the ownership layer's status
    filter is what makes it harmless, not the index itself. Proven here at the manifest layer."""
    st = _crew("2026-07-21_0001", "running", crew_root)
    manifest.init_crew(st)
    manifest.write_live_index(["2026-07-21_0001", "2026-07-21_9999"])
    assert manifest.read_live_index() == ["2026-07-21_0001", "2026-07-21_9999"]
