"""Tests for GET /api/run-progress (read-only unified run surface)."""
from __future__ import annotations

import asyncio
import json
import types

import pytest


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------

def _member(briefed):
    return types.SimpleNamespace(briefed=briefed)


def _crew(crew_id, status, goal, members, current_turn=None, updated_at=None):
    return types.SimpleNamespace(
        crew_id=crew_id, status=status, goal=goal, members=members,
        current_turn=current_turn, updated_at=updated_at,
    )


@pytest.fixture()
def fake_crew(monkeypatch):
    import crew

    states = [
        _crew("crew-a", "running", "research the thing",
              {"PL": _member(True), "CO": _member(True), "RS": _member(False)},
              current_turn="CO", updated_at="2026-08-25T10:00:00"),
        _crew("crew-b", "done", "ship the thing",
              {"CO": _member(True)}, updated_at="2026-08-25T11:00:00"),
        _crew("crew-c", "blocked", "stuck crew",
              {"CO": _member(True)}, updated_at="2026-08-25T11:30:00"),
        _crew("crew-d", "forming", "fresh crew",
              {"CO": _member(False)}, updated_at="2026-08-25T11:45:00"),
    ]

    class FakeRegistry:
        def list_states(self):
            return list(states)

    monkeypatch.setattr(crew, "get_registry", lambda: FakeRegistry())
    return states


@pytest.fixture()
def fake_train(monkeypatch):
    import train_history
    import conveyor_engine.runs as train_runs

    rows = [
        {"run_id": "2026-08-25_0009", "card_slug": "audit-card",
         "title": "audit card", "status": "running",
         "terminal_state": "unknown", "created_at": None,
         "updated_at": "2026-08-25T12:00:00", "verdict_tail": None,
         "entry_count": 3, "pane_session_ids": [], "has_log": True},
        {"run_id": "2026-08-25_0008", "card_slug": "spec-card",
         "title": "spec card", "status": "shipped",
         "terminal_state": "shipped", "created_at": None,
         "updated_at": "2026-08-25T09:00:00",
         "verdict_tail": {"kind": "PASS", "role": "supervisor",
                          "ts": "...", "text": "DECISION: PASS shipped"},
         "entry_count": 9, "pane_session_ids": [], "has_log": True},
        {"run_id": "2026-08-25_0007", "card_slug": "stuck-card",
         "title": "stuck card", "status": "blocked",
         "terminal_state": "blocked", "created_at": None,
         "updated_at": "2026-08-25T08:00:00",
         "verdict_tail": {"kind": "NEEDS_FIX", "role": "auditor",
                          "ts": "...", "text": "DECISION: NEEDS_FIX lint"},
         "entry_count": 5, "pane_session_ids": [], "has_log": True},
        {"run_id": "2026-08-25_0006", "card_slug": "dead-card",
         "title": "dead card", "status": "aborted",
         "terminal_state": "unknown", "created_at": None,
         "updated_at": "2026-08-25T07:00:00", "verdict_tail": None,
         "entry_count": 1, "pane_session_ids": [], "has_log": True},
    ]
    monkeypatch.setattr(train_history, "list_runs", lambda: list(rows))
    monkeypatch.setattr(
        train_runs, "read_run",
        lambda rid: {"roles": {"SU": {}, "CO": {}, "AU": {}}}
        if rid == "2026-08-25_0008" else {"roles": {}},
    )
    return rows


def _write_hub_run(tmp_path, run_id, meta, nodes=None, lanes=None):
    run_dir = tmp_path / "runs" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if nodes is not None:
        payload = {"run": run_id, "nodes": nodes}
        if lanes is not None:
            payload["lanes"] = lanes
        (run_dir / "status.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture()
def fake_hub(tmp_path, monkeypatch):
    monkeypatch.setenv("SPACE_HUB_DIR", str(tmp_path))
    _write_hub_run(tmp_path, "2026-08-24_0006", {
        "loadout": "DEFAULT_04", "run": "2026-08-24_0006",
        "started": "2026-08-25T06:00:00", "ended": "2026-08-25T07:00:00",
        "outcome": "done", "detail": "all gates passed",
    }, nodes={"PLAN": {"state": "done"}, "01": {"state": "done"},
              "02": {"state": "done"}})
    _write_hub_run(tmp_path, "2026-08-25_0001", {
        "loadout": "DEFAULT_07", "run": "2026-08-25_0001",
        "started": "2026-08-25T12:49:43", "ended": "2026-08-25T13:44:23",
        "outcome": "blocked",
        "detail": "turn timeout for PLAN (MASTER-PLANNER)",
    }, nodes={"R1": {"state": "done"}, "PLAN": {"state": "failed"},
              "01": {"state": "waiting"}},
       lanes={"branch:01": {"kind": "branch", "status": "passed"}})
    _write_hub_run(tmp_path, "2026-08-25_0002", {
        "loadout": "DEFAULT_01", "run": "2026-08-25_0002",
        "started": "2026-08-25T14:00:00",
        "detail": "in flight",
    }, nodes={"PLAN": {"state": "running"}, "01": {"state": "waiting"}})
    return tmp_path


@pytest.fixture()
def payload(fake_crew, fake_train, fake_hub, monkeypatch):
    import datetime as _dt
    import api.run_progress as run_progress

    # The fixture rows are dated 2026-08-25; pin "now" to that afternoon so
    # the 24 h recent-window keeps its terminal rows on any calendar day.
    pinned = _dt.datetime(2026, 8, 25, 16, 0, 0).astimezone()

    class _PinnedDatetime(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return pinned.astimezone(tz) if tz is not None else pinned.replace(tzinfo=None)

    monkeypatch.setattr(run_progress, "datetime", _PinnedDatetime)
    return run_progress.build_run_progress()


def by_source_and_id(payload, source, run_id):
    for row in payload["runs"]:
        if row["source"] == source and row["run_id"] == run_id:
            return row
    return None


# ---------------------------------------------------------------------------
# normalization
# ---------------------------------------------------------------------------

class TestCrewNormalization:
    def test_running_crew_is_active_with_briefed_progress(self, payload):
        row = by_source_and_id(payload, "crew", "crew-a")
        assert row["state"] == "active"
        assert row["completed_units"] == 2   # PL+CO briefed, RS pending
        assert row["total_units"] == 3
        assert "CO" in row["phase"]

    def test_crew_done_is_the_only_terminal_success(self, payload):
        row = by_source_and_id(payload, "crew", "crew-b")
        assert row["state"] == "completed"
        assert row["completed_units"] == row["total_units"] == 1
        assert row["terminal_at"]

    def test_crew_blocked_is_blocked_not_completed(self, payload):
        row = by_source_and_id(payload, "crew", "crew-c")
        assert row["state"] == "blocked"

    def test_crew_forming_maps_to_needs_input(self, payload):
        row = by_source_and_id(payload, "crew", "crew-d")
        assert row["state"] == "needs_input"


class TestTrainNormalization:
    def test_shipped_only_from_explicit_status(self, payload):
        row = by_source_and_id(payload, "train", "2026-08-25_0008")
        assert row["state"] == "shipped"
        assert row["completed_units"] == row["total_units"] == 3

    def test_blocked_stays_blocked_with_verdict(self, payload):
        row = by_source_and_id(payload, "train", "2026-08-25_0007")
        assert row["state"] == "blocked"
        assert "NEEDS_FIX" in row["detail"]

    def test_running_is_active(self, payload):
        row = by_source_and_id(payload, "train", "2026-08-25_0009")
        assert row["state"] == "active"

    def test_aborted_is_failed_never_completed(self, payload):
        row = by_source_and_id(payload, "train", "2026-08-25_0006")
        assert row["state"] == "failed"

    def test_train_passed_is_not_a_run_state(self, payload):
        # No train row may ever carry a "passed" state; the vocabulary is fixed.
        from api.run_progress import _STATE_VOCABULARY
        for row in payload["runs"]:
            assert row["state"] in _STATE_VOCABULARY
            assert row["state"] != "passed"


class TestHubNormalization:
    def test_done_means_completed(self, payload):
        row = by_source_and_id(payload, "hub", "2026-08-24_0006")
        assert row["state"] == "completed"
        assert row["completed_units"] == row["total_units"] == 3

    def test_blocked_does_not_mean_completed(self, payload):
        row = by_source_and_id(payload, "hub", "2026-08-25_0001")
        assert row["state"] == "blocked"
        assert row["completed_units"] == 0   # no checkmark for blockers
        assert "timeout" in row["detail"]

    def test_missing_outcome_is_active_with_running_phase(self, payload):
        row = by_source_and_id(payload, "hub", "2026-08-25_0002")
        assert row["state"] == "active"
        assert "PLAN" in row["phase"]

    def test_lane_passed_never_completes_a_run(self, payload):
        # 2026-08-25_0001 has a lane with status "passed" yet stays blocked.
        row = by_source_and_id(payload, "hub", "2026-08-25_0001")
        assert row["state"] == "blocked"


class TestTruthRules:
    def test_pane_states_never_appear_here(self, payload):
        # The endpoint never emits pane vocabulary; run states only.
        pane_words = {"working", "waiting", "thinking", "finished", "idle"}
        for row in payload["runs"]:
            assert row["state"] not in pane_words

    def test_hub_done_and_blocked_distinct(self, payload):
        done = by_source_and_id(payload, "hub", "2026-08-24_0006")
        blocked = by_source_and_id(payload, "hub", "2026-08-25_0001")
        assert done["state"] != blocked["state"]

    def test_train_passed_and_shipped_distinct(self, payload):
        # The hub lane "passed" status and the train "shipped" state are
        # different concepts and never collapse into one another.
        train_row = by_source_and_id(payload, "train", "2026-08-25_0008")
        hub_row = by_source_and_id(payload, "hub", "2026-08-25_0001")
        assert train_row["state"] == "shipped"
        assert hub_row["state"] == "blocked"

    def test_stable_source_run_id_identity(self, fake_crew, fake_train,
                                           fake_hub):
        from api.run_progress import build_run_progress

        first = build_run_progress()
        second = build_run_progress()
        ids1 = [(r["source"], r["run_id"]) for r in first["runs"]]
        ids2 = [(r["source"], r["run_id"]) for r in second["runs"]]
        assert ids1 == ids2


class TestIsolationAndEmptiness:
    def test_one_source_failure_does_not_break_others(
            self, fake_crew, fake_hub, monkeypatch):
        import train_history

        def boom():
            raise RuntimeError("train store offline")

        monkeypatch.setattr(train_history, "list_runs", boom)
        from api.run_progress import build_run_progress

        payload = build_run_progress()
        assert payload["sources"]["train"]["available"] is False
        assert "train store offline" in payload["sources"]["train"]["error"]
        assert payload["sources"]["crew"]["available"] is True
        assert payload["sources"]["hub"]["available"] is True
        assert any(r["source"] == "crew" for r in payload["runs"])
        assert any(r["source"] == "hub" for r in payload["runs"])
        assert not any(r["source"] == "train" for r in payload["runs"])

    def test_no_runs_empty_list(self, tmp_path, monkeypatch):
        import crew

        class EmptyRegistry:
            def list_states(self):
                return []

        monkeypatch.setattr(crew, "get_registry", lambda: EmptyRegistry())
        import train_history
        monkeypatch.setattr(train_history, "list_runs", lambda: [])
        monkeypatch.setenv("SPACE_HUB_DIR", str(tmp_path / "missing"))
        from api.run_progress import build_run_progress

        payload = build_run_progress()
        assert payload["runs"] == []
        assert all(src["available"] for src in payload["sources"].values())

    def test_old_terminal_runs_are_history_not_events(
            self, fake_crew, fake_train, tmp_path, monkeypatch):
        import datetime as _dt

        monkeypatch.setenv("SPACE_HUB_DIR", str(tmp_path / "missing"))
        # Make the shipped train row look 3 days old.
        import train_history
        rows = fake_train
        stale = [dict(r) for r in rows]
        for r in stale:
            if r["status"] in ("shipped", "blocked", "aborted"):
                ts = _dt.datetime.now().timestamp() - 3 * 86400
                r["updated_at"] = _dt.datetime.fromtimestamp(
                    ts).isoformat()
        monkeypatch.setattr(train_history, "list_runs", lambda: stale)
        from api.run_progress import build_run_progress

        payload = build_run_progress()
        train_states = {r["run_id"]: r["state"]
                        for r in payload["runs"] if r["source"] == "train"}
        assert "2026-08-25_0008" not in train_states   # shipped 3d ago: history
        assert train_states.get("2026-08-25_0009") == "active"


# ---------------------------------------------------------------------------
# route
# ---------------------------------------------------------------------------

def test_route_serves_unified_payload(fake_crew, fake_train, fake_hub):
    import httpx
    import app as appmod

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            return await client.get("/api/run-progress")

    response = asyncio.run(_go())
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"generated_at", "sources", "runs"}
    assert set(body["sources"]) == {"crew", "train", "hub"}
    sources_seen = {row["source"] for row in body["runs"]}
    assert sources_seen == {"crew", "train", "hub"}
