"""The Crew page's "Choose your crew" roster never offers a pane the train drives itself.

Operator report 2026-11-04: the roster listed the live train's CO and AU panes as free robots.
"""
from __future__ import annotations

import asyncio

import pytest

import crew
from api import crew as crew_api
from conveyor_engine import pane_info
from conveyor_engine.calibration import scratch_path
from crew import service


class _Registry:
    def __init__(self, robots):
        self._robots = robots

    def roster(self):
        return [dict(robot) for robot in self._robots]


@pytest.fixture
def roster_ids(monkeypatch):
    """The pane ids the real route returns for these roster rows and registered train panes."""
    def run(robots, registered=None):
        monkeypatch.setattr(crew, "get_registry", lambda: _Registry(robots))
        monkeypatch.setattr(pane_info, "pane_train_info", lambda **_: registered or {})
        return [robot["pane_id"] for robot in asyncio.run(crew_api.api_crew_roster())["robots"]]
    return run


def _robot(pane_id, cwd="/srv/project", **extra):
    return {"pane_id": pane_id, "command": "claude", "agent_kind": "claude", "cwd": cwd, **extra}


def test_a_pane_registered_to_a_run_is_hidden_wherever_it_sits(roster_ids):
    # any status: a shipped run's panes stay open until the delayed auto-close
    registered = {"train1": {"run_id": "2026-11-04_0003", "status": "shipped", "role": "CO"}}
    assert roster_ids([_robot("train1"), _robot("free1")], registered) == ["free1"]


def test_a_pane_in_a_train_worktree_is_hidden_after_its_run_aged_out(roster_ids):
    cwd = "/home/op/repo/.train-worktrees/2026-10-24_0008"
    assert roster_ids([_robot("old-train", cwd=cwd), _robot("free1")]) == ["free1"]


def test_a_train_scratch_pane_is_hidden(roster_ids):
    assert roster_ids([_robot("preflight", cwd=scratch_path()), _robot("free1")]) == ["free1"]


def test_ordinary_and_crew_panes_stay_on_the_roster(roster_ids):
    robots = [_robot("free1"), _robot("no-cwd", cwd=None),
              _robot("crew1", cwd="/home/op/repo/.crew-worktrees/c1", claimed=True),
              _robot("lookalike", cwd="/home/op/not.train-worktrees-really/x")]
    assert roster_ids(robots) == ["free1", "no-cwd", "crew1", "lookalike"]


def test_the_registry_row_carries_the_cwd_the_filter_reads(monkeypatch):
    """Without this field the worktree and scratch signals would silently never fire."""
    registry = service.CrewRegistry()
    monkeypatch.setattr(service.holo_terminal, "list_panes_rich",
                        lambda: [_robot("p1", cwd="/srv/somewhere")])
    monkeypatch.setattr(service.holo_terminal, "pane_pid", lambda pane_id: None)
    monkeypatch.setattr(registry, "_operator_panes", lambda: set())
    assert registry.roster()[0]["cwd"] == "/srv/somewhere"


def test_scratch_path_is_where_scratch_panes_run_and_does_not_create_it(monkeypatch, tmp_path):
    from conveyor_engine.calibration import _scratch_dir

    target = tmp_path / "scratch"
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_TMP", str(target))
    assert scratch_path() == str(target)
    assert not target.exists()
    assert _scratch_dir() == str(target)
    assert target.is_dir()
