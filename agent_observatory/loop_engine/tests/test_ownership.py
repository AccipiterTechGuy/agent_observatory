"""Registry-based ownership — the AUTHORITATIVE half of the guard (rework #2, 2026-07-18).

The card excludes panes owned by a live crew/train run "cwd under .crew-worktrees/.train-worktrees,
OR registered role panes of a live run". Only the cwd half shipped first, so a registered role pane
running somewhere else — a sandbox/arena/local workspace — was still auto-enrolled and nudgeable.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from loop_engine import enrollment, ownership
from loop_engine.models import EngineConfig, PaneSnapshot
from runtime import space_hub


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """No test here may read the REAL crew manifest or train_runs.

    The train side is pointed at tmp_path; the crew side is stubbed to "no crews" by default and
    re-stubbed explicitly by the crew tests below. CREW_RUNS_DIR is also pointed at an empty
    tmp dir so `manifest.read_live_index()` sees no index file (never the real, 196-crew,
    on-disk one) — its natural "missing" answer is what makes `_crew_owned`'s real implementation
    fall back to `list_states()`, i.e. the FakeRegistry the crew tests below install.
    """
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    from observatory import config as _config
    monkeypatch.setattr(_config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    monkeypatch.setattr(space_hub, "SPACE_HUB_STATUS", tmp_path / "space_hub" / "status.json")
    monkeypatch.setattr(ownership, "_crew_owned", lambda: {})
    ownership.reset_cache()
    yield
    ownership.reset_cache()


_REAL_CREW_OWNED = ownership._crew_owned      # captured before the autouse fixture stubs it


@pytest.fixture
def crew_states(monkeypatch):
    """Run the REAL crew resolver over a scripted registry (the train half stays isolated)."""
    def install(*states):
        class FakeRegistry:
            def list_states(self):
                return list(states)
        import crew
        monkeypatch.setattr(crew, "get_registry", lambda: FakeRegistry())
        monkeypatch.setattr(ownership, "_crew_owned", _REAL_CREW_OWNED)
        ownership.reset_cache()
    return install


def _write_run(tmp_path, run_id: str, status: str, panes: dict):
    d = tmp_path / "train_runs" / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "run.json").write_text(json.dumps(
        {"run_id": run_id, "status": status, "panes": panes,
         "card_slug": "x", "workspace": "/tmp/x"}), encoding="utf-8")


def _write_space_top(tmp_path, data: dict):
    root = tmp_path / "space_hub"
    root.mkdir(parents=True, exist_ok=True)
    (root / "status.json").write_text(json.dumps(data), encoding="utf-8")


def _write_space_run(tmp_path, run_id: str, nodes):
    run_dir = tmp_path / "space_hub" / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "status.json").write_text(json.dumps({"nodes": nodes}), encoding="utf-8")


def _space_pointer(run_id: str, state: str = "live", *, run_dir: str | None = None):
    return {"run": {"id": run_id, "dir": run_dir or f"runs/{run_id}", "state": state}}


# ── train runs ────────────────────────────────────────────────────────────────────────────────────
def test_running_train_run_owns_its_role_panes(tmp_path):
    _write_run(tmp_path, "2026-07-18_0099", "running", {"CO": "role1", "AU": "role2"})
    ownership.reset_cache()
    assert ownership.owned_pane_ids() == {"role1": "train", "role2": "train"}


@pytest.mark.parametrize("status", ["shipped", "done", "aborted", "orphaned", ""])
def test_finished_train_run_releases_its_panes(tmp_path, status):
    """A run that is no longer driving its panes hands them back to the engine."""
    _write_run(tmp_path, "2026-07-18_0099", status, {"CO": "role1"})
    ownership.reset_cache()
    assert ownership.owned_pane_ids() == {}


def test_registered_role_pane_outside_any_worktree_is_not_auto_enrolled(tmp_path):
    """THE REWORK #2 DEFECT: cwd is not under a worktree root, so only the registry can catch it."""
    _write_run(tmp_path, "2026-07-18_0099", "running", {"CO": "role1"})
    ownership.reset_cache()
    pane = PaneSnapshot(pane_id="role1", visual_state="idle", cwd="/tmp/arena-role1",
                        owned_by=ownership.owned_pane_ids().get("role1", ""))
    assert enrollment.owner_of(pane) == "train"
    cfg = EngineConfig(enabled=True, auto_enroll=True)
    assert enrollment.watched_ids([pane], cfg) == []
    # ...and the explicit override still works, visibly (card req 8)
    explicit = EngineConfig(enabled=True, auto_enroll=True, enrolled_panes=frozenset({"role1"}))
    assert enrollment.watched_ids([pane], explicit) == ["role1"]


# ── Space Hub runs ────────────────────────────────────────────────────────────────────────────────
def test_live_space_hub_run_owns_node_panes_outside_any_worktree(tmp_path):
    _write_space_top(tmp_path, {"DEFAULT_07": _space_pointer("run-a")})
    _write_space_run(tmp_path, "run-a", {
        "R1": {"pane_id": "space-r1"},
        "PLAN": {"pane_id": "space-plan"},
        "waiting": {"pane_id": ""},
    })

    got = ownership.owned_pane_ids()
    assert got == {"space-r1": "space", "space-plan": "space"}
    pane = PaneSnapshot(
        pane_id="space-r1",
        visual_state="idle",
        cwd="/srv/example/agent_observatory_clone/worm_game",
        owned_by=got["space-r1"],
    )
    assert enrollment.owner_of(pane) == "space"
    assert enrollment.is_owned(pane) is True
    assert enrollment.watched_ids(
        [pane], EngineConfig(enabled=True, auto_enroll=True)
    ) == []


def test_ended_space_hub_run_releases_its_panes(tmp_path):
    _write_space_top(tmp_path, {"DEFAULT_07": _space_pointer("run-a", "ended")})
    _write_space_run(tmp_path, "run-a", {"R1": {"pane_id": "released"}})

    assert ownership.owned_pane_ids() == {}


def test_concurrent_live_space_hub_loadouts_all_own_their_panes(tmp_path):
    _write_space_top(tmp_path, {
        "DEFAULT_01": _space_pointer("run-a"),
        "DEFAULT_07": _space_pointer("run-b"),
    })
    _write_space_run(tmp_path, "run-a", {"01": {"pane_id": "space-a"}})
    _write_space_run(tmp_path, "run-b", {"R1": {"pane_id": "space-b"}})

    assert ownership.owned_pane_ids() == {
        "space-a": "space",
        "space-b": "space",
    }


def test_absent_space_hub_is_a_quiet_no_op(tmp_path, caplog):
    assert not (tmp_path / "space_hub").exists()

    assert space_hub.space_hub_live_pane_ids() == []
    assert ownership.owned_pane_ids() == {}
    assert [record for record in caplog.records if record.levelno >= 30] == []


def test_malformed_space_hub_inputs_degrade_to_partial_map(tmp_path):
    _write_space_top(tmp_path, {
        "GOOD": _space_pointer("good"),
        "TRUNCATED": _space_pointer("truncated"),
        "NO_NODES": _space_pointer("no-nodes"),
        "OUTSIDE": _space_pointer("outside", run_dir="../outside"),
        "DANGLING": _space_pointer("missing"),
        "ENDED": _space_pointer("ended", "ended"),
        "NOT_A_LOADOUT": ["malformed"],
    })
    _write_space_run(tmp_path, "good", {
        "R1": {"pane_id": "good-pane"},
        "R2": {},
        "R3": "not a node map",
    })
    truncated = tmp_path / "space_hub" / "runs" / "truncated"
    truncated.mkdir(parents=True)
    (truncated / "status.json").write_text("{not json", encoding="utf-8")
    no_nodes = tmp_path / "space_hub" / "runs" / "no-nodes"
    no_nodes.mkdir(parents=True)
    (no_nodes / "status.json").write_text(json.dumps({"outcome": "running"}), encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "status.json").write_text(
        json.dumps({"nodes": {"X": {"pane_id": "escaped"}}}), encoding="utf-8"
    )
    _write_space_run(tmp_path, "ended", {"R1": {"pane_id": "released"}})

    assert ownership.owned_pane_ids() == {"good-pane": "space"}


def test_malformed_top_level_space_status_degrades_to_empty(tmp_path):
    root = tmp_path / "space_hub"
    root.mkdir()
    (root / "status.json").write_text("{truncated", encoding="utf-8")

    assert space_hub.space_hub_live_pane_ids() == []
    assert ownership.owned_pane_ids() == {}


def test_space_hub_reads_one_top_level_plus_one_file_per_live_loadout(
    tmp_path, monkeypatch
):
    _write_space_top(tmp_path, {
        "LIVE_A": _space_pointer("run-a"),
        "LIVE_B": _space_pointer("run-b"),
        "ENDED": _space_pointer("ended", "ended"),
    })
    _write_space_run(tmp_path, "run-a", {"01": {"pane_id": "space-a"}})
    _write_space_run(tmp_path, "run-b", {"R1": {"pane_id": "space-b"}})
    _write_space_run(tmp_path, "ended", {"01": {"pane_id": "released"}})
    _write_space_run(tmp_path, "historical-not-pointed-to", {"01": {"pane_id": "history"}})

    opened = []
    real_open = Path.open

    def counting_open(path, *args, **kwargs):
        opened.append(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    assert space_hub.space_hub_live_pane_ids() == ["space-a", "space-b"]
    assert opened == [
        tmp_path / "space_hub" / "status.json",
        tmp_path / "space_hub" / "runs" / "run-a" / "status.json",
        tmp_path / "space_hub" / "runs" / "run-b" / "status.json",
    ], "exactly 3 opens: 1 top-level + 2 live loadouts, never run history"


# ── crews ─────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("status, owned", [
    ("running", True), ("blocked", True), ("forming", True),
    ("done", False), ("aborted", False), ("", False),
])
def test_crew_ownership_follows_liveness(crew_states, status, owned):
    """A FINISHED crew releases its panes — which is why this cannot reuse pane_crew_info(), whose
    map deliberately keeps done crews so the Live page can still badge their panes."""
    crew_states({"crew_id": "c1", "status": status, "order": ["PL", "CO"],
                 "roles": {"PL": {"pane_id": "pl1"}, "CO": {"pane_id": "co1"}}})
    got = ownership.owned_pane_ids()
    assert (got == {"pl1": "crew", "co1": "crew"}) is owned, got


# ── live-crew index (nro 1) — exercises the REAL manifest + REAL _crew_owned end to end ────────────
from crew import manifest as _manifest              # noqa: E402 — grouped with the section it serves
from crew.models import CrewState, CrewMember        # noqa: E402


def _real_crew(crew_id: str, status: str, pane_id: str) -> CrewState:
    return CrewState(crew_id=crew_id, engine="A", preset="S1", goal="g", order=["CO"],
                     members={"CO": CrewMember(role="CO", pane_id=pane_id, name="claude")},
                     status=status)


def test_index_path_matches_full_scan_on_a_mixed_fixture(monkeypatch):
    """THE never-miss-a-live-crew pin: with a real on-disk index (live + dead crews mixed),
    _crew_owned's index-narrowed answer must be IDENTICAL to a full list_states() scan."""
    monkeypatch.setattr(ownership, "_crew_owned", _REAL_CREW_OWNED)
    live1 = _real_crew("2026-07-21_0001", "running", "pl1")
    live2 = _real_crew("2026-07-21_0002", "blocked", "pl2")
    dead1 = _real_crew("2026-07-21_0003", "done", "pl3")
    dead2 = _real_crew("2026-07-21_0004", "aborted", "pl4")
    for st in (live1, live2, dead1, dead2):
        _manifest.init_crew(st)
    assert _manifest.read_live_index() == ["2026-07-21_0001", "2026-07-21_0002"]

    ownership.reset_cache()
    via_index = ownership.owned_pane_ids()

    # The full-scan path, computed independently (bypassing the index entirely).
    from crew import get_registry
    full_scan_states = get_registry().list_states()
    monkeypatch.setattr(_manifest, "read_live_index", lambda: None)
    ownership.reset_cache()
    via_full_scan = ownership.owned_pane_ids()

    assert via_index == {"pl1": "crew", "pl2": "crew"}
    assert via_index == via_full_scan, "index path must be behavior-identical to a full scan"
    assert len(full_scan_states) == 4, "sanity: the full scan really saw all 4 crews"


def test_missing_index_falls_back_to_full_scan_never_empty(monkeypatch):
    monkeypatch.setattr(ownership, "_crew_owned", _REAL_CREW_OWNED)
    live = _real_crew("2026-07-21_0001", "running", "pl1")
    _manifest.init_crew(live)
    # Simulate a crashed/never-written index.
    _manifest._live_index_path().unlink()
    assert _manifest.read_live_index() is None
    ownership.reset_cache()
    assert ownership.owned_pane_ids() == {"pl1": "crew"}


def test_corrupt_index_falls_back_to_full_scan_never_empty(monkeypatch):
    monkeypatch.setattr(ownership, "_crew_owned", _REAL_CREW_OWNED)
    live = _real_crew("2026-07-21_0001", "running", "pl1")
    _manifest.init_crew(live)
    _manifest._live_index_path().write_text("{not json", encoding="utf-8")
    assert _manifest.read_live_index() is None
    ownership.reset_cache()
    assert ownership.owned_pane_ids() == {"pl1": "crew"}


def test_stale_index_entry_is_harmlessly_dropped(monkeypatch):
    """An id lingering in the index whose crew.md has since gone done/aborted must not be owned —
    the LIVE_CREW_STATUSES filter, not the index, is what makes a stale entry safe."""
    monkeypatch.setattr(ownership, "_crew_owned", _REAL_CREW_OWNED)
    st = _real_crew("2026-07-21_0001", "running", "pl1")
    _manifest.init_crew(st)
    st.status = "done"
    with _manifest.with_lock(st.crew_id):
        _manifest.write_crew_md(st)
    # Force a stale entry back into the index (as if the write raced a crash right after).
    _manifest.write_live_index(["2026-07-21_0001"])
    assert _manifest.read_live_index() == ["2026-07-21_0001"]
    ownership.reset_cache()
    assert ownership.owned_pane_ids() == {}


def test_index_path_reads_only_the_live_ids(monkeypatch):
    """Performance pin: with the index present, read_crew_md must be called ONLY for the ids the
    index names — never for the dead crews sitting beside them on disk."""
    monkeypatch.setattr(ownership, "_crew_owned", _REAL_CREW_OWNED)
    live = _real_crew("2026-07-21_0001", "running", "pl1")
    dead = _real_crew("2026-07-21_0002", "done", "pl2")
    _manifest.init_crew(live)
    _manifest.init_crew(dead)
    assert _manifest.read_live_index() == ["2026-07-21_0001"]

    calls = []
    real_read = _manifest.read_crew_md

    def counting_read(crew_id):
        calls.append(crew_id)
        return real_read(crew_id)

    monkeypatch.setattr(_manifest, "read_crew_md", counting_read)
    ownership.reset_cache()
    got = ownership.owned_pane_ids()
    assert got == {"pl1": "crew"}
    assert calls == ["2026-07-21_0001"], "must read ONLY the live-indexed crew, not the dead one"


# ── robustness ────────────────────────────────────────────────────────────────────────────────────
def test_registry_failure_degrades_to_empty(monkeypatch):
    """A registry hiccup must never break a tick; the cwd signal still guards worktree panes."""
    def boom():
        raise RuntimeError("registry down")
    import crew
    monkeypatch.setattr(crew, "get_registry", boom)
    monkeypatch.setattr(ownership, "_crew_owned", _REAL_CREW_OWNED)
    ownership.reset_cache()
    assert ownership.owned_pane_ids() == {}
    # the structural signal is unaffected
    pane = PaneSnapshot(pane_id="p", cwd="/home/x/.crew-worktrees/2026-07-17_0002")
    assert enrollment.owner_of(pane) == "crew"


def test_result_is_ttl_cached(tmp_path):
    """Both callers are hot paths (every tick, every /api/terminals build)."""
    _write_run(tmp_path, "2026-07-18_0099", "running", {"CO": "role1"})
    ownership.reset_cache()
    first = ownership.owned_pane_ids(now=1000.0)
    _write_run(tmp_path, "2026-07-18_0099", "shipped", {"CO": "role1"})
    assert ownership.owned_pane_ids(now=1000.5) == first, "within the TTL the memo is reused"
    assert ownership.owned_pane_ids(now=1000.0 + ownership.CACHE_TTL_S + 0.1) == {}, "TTL expires"


def test_malformed_run_json_does_not_hide_the_others(tmp_path):
    _write_run(tmp_path, "2026-07-18_0098", "running", {"CO": "good1"})
    bad = tmp_path / "train_runs" / "2026-07-18_0099"
    bad.mkdir(parents=True, exist_ok=True)
    (bad / "run.json").write_text("{not json", encoding="utf-8")
    ownership.reset_cache()
    assert ownership.owned_pane_ids() == {"good1": "train"}


def test_gather_panes_stamps_owned_by(tmp_path, monkeypatch):
    """THE WIRING, as the auditor's repro exercises it: gather_panes must carry the registry signal.

    Constructing a PaneSnapshot by hand (as the test above does) proves the pure logic; only this
    proves the I/O shell actually fills owned_by. Before the fix it stayed "" and the pane was
    watched.
    """
    _write_run(tmp_path, "2026-07-18_0099", "running", {"CO": "role1"})
    ownership.reset_cache()

    from runtime import loops

    class FakePaneState:
        def visual_state(self, pane_id):
            return "idle"

    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich", lambda: [
        {"addr": "role1", "pane_id": "role1", "dead": False, "command": "local",
         "agent_kind": "local", "cwd": "/tmp/arena-role1"},
        {"addr": "plain1", "pane_id": "plain1", "dead": False, "command": "claude",
         "agent_kind": "claude", "cwd": "/home/user/agent_observatory_v1"},
    ])
    monkeypatch.setattr(loops, "_pane_state", FakePaneState())

    panes = {p.pane_id: p for p in loops.gather_panes()}
    assert panes["role1"].owned_by == "train", "gather_panes must stamp the registry signal"
    assert panes["plain1"].owned_by == ""
    assert enrollment.owner_of(panes["role1"]) == "train"
    assert enrollment.watched_ids(list(panes.values()),
                                  EngineConfig(enabled=True, auto_enroll=True)) == ["plain1"]
