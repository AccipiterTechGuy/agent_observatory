"""CREWUI-13: the crew write routes check their input and the crew's state — a wrong JSON type is a
400 (not a 500), an id outside the crew-id alphabet is a plain 404, a null/list/huge nudge text is
refused instead of typed into a pane as "None", and a finished crew (whose panes were released for
reuse) is never nudged or re-briefed."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import app as app_mod
from crew import manifest as crew_manifest
from crew.models import ABORTED, DONE, RUNNING, CrewMember, CrewState
from observatory import config as obs_config


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(obs_config, "CREW_RUNS_DIR", str(tmp_path / "crew_runs"))
    return TestClient(app_mod.app)   # no lifespan


def _crew(crew_id, status):
    state = CrewState(crew_id=crew_id, engine="A", preset="S5", goal="test crew", order=["CO"],
                      members={"CO": CrewMember(role="CO", pane_id="zzpane000001")}, status=status)
    crew_manifest.init_crew(state)
    crew_manifest.write_crew_md(state)


@pytest.mark.parametrize("body", [[], 5, {"preset": 5, "goal": "x"}, {"preset": "S5", "engine": 5},
                                  {"preset": "S5", "assignments": ["x"]}, {"preset": "S5", "briefings": "x"}])
def test_create_rejects_wrong_types_with_400(client, body):
    assert client.post("/api/crew", json=body).status_code == 400


@pytest.mark.parametrize("path", ["/api/crew/a%20b", "/api/crew/a%20b/abort", "/api/crew/a%20b/close"])
def test_an_unsafe_crew_id_is_a_404_not_a_500(client, path):
    r = client.get(path) if path.count("/") == 3 else client.post(path)
    assert r.status_code == 404


@pytest.mark.parametrize("body,status", [
    ({"role": "CO", "text": None}, 400), ({"role": "CO", "text": ["a"]}, 400),
    ({"role": 5, "text": "x"}, 400), ({"role": "CO", "text": "   "}, 400),
    ({"role": "CO", "text": "x" * 20001}, 413),
])
def test_nudge_refuses_bad_text_before_touching_a_pane(client, body, status):
    _crew("zz-run", RUNNING)
    assert client.post("/api/crew/zz-run/nudge", json=body).status_code == status


@pytest.mark.parametrize("status", [DONE, ABORTED])
def test_a_finished_crew_is_never_nudged_or_rebriefed(client, status):
    _crew("zz-fin", status)
    r = client.post("/api/crew/zz-fin/nudge", json={"role": "CO", "text": "hello"})
    assert r.status_code == 400 and status in r.json()["error"]
    r = client.post("/api/crew/zz-fin/send_pair")
    assert r.status_code == 400 and status in r.json()["error"]


# ---- CREWENG-06: aborting a finished crew must not destroy its (uncommitted) result
@pytest.mark.parametrize("status", [DONE, ABORTED])
def test_abort_refuses_a_finished_crew_and_never_tears_its_worktree_down(client, monkeypatch, status):
    from types import SimpleNamespace
    from crew import get_registry, workspace
    _crew("zz-done", status)
    calls = []
    monkeypatch.setattr(workspace, "teardown", lambda *a, **k: calls.append((a, k)))
    reg = get_registry()
    state = crew_manifest.read_crew_md("zz-done")
    monkeypatch.setitem(reg.crews, "zz-done", SimpleNamespace(state=state, task=None, ws_plan=object()))
    r = client.post("/api/crew/zz-done/abort")
    assert r.status_code == 400 and status in r.json()["error"]
    assert calls == []                                            # the worktree was not touched
    assert crew_manifest.read_crew_md("zz-done").status == status  # DONE stays DONE


def test_abort_still_stops_a_running_crew(client, monkeypatch):
    from types import SimpleNamespace
    from crew import get_registry, workspace
    _crew("zz-live", RUNNING)
    calls = []
    monkeypatch.setattr(workspace, "teardown", lambda *a, **k: calls.append(k))
    reg = get_registry()
    state = crew_manifest.read_crew_md("zz-live")
    monkeypatch.setitem(reg.crews, "zz-live", SimpleNamespace(state=state, task=None, ws_plan=object()))
    r = client.post("/api/crew/zz-live/abort")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert crew_manifest.read_crew_md("zz-live").status == ABORTED
    assert calls and calls[0].get("force") is True
