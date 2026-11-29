"""service.create() research branch — family rules, dynamic order, mint, rollback
(R1 spec §14 step 4). Registry exercised with faked roster/spawn; manifest + workspace real
against tmp roots."""
from __future__ import annotations

from pathlib import Path

import pytest

from observatory import config
from crew import manifest, research_workspace as rw
from crew.service import CrewRegistry, _dynamic_research_order, _validate_research_kinds
from crew import presets


@pytest.fixture
def reg(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    monkeypatch.setattr(config, "RESEARCH_MAIN_DIR", tmp_path / "Research_main")
    # …and the spawn cwd. create(target_repo=None) falls back to it, and it lives INSIDE this repo:
    # workspace.prepare then finds the checkout the tests are running in and does a real
    # `git worktree add -b crew/<id>` in it — which is how test_create_non_research_presets_unchanged
    # ("S1 still takes the PLAIN workspace path") was quietly leaving a crew worktree + branch behind
    # on every run. A tmp dir is in no git repo, so prepare() falls back to the plain dir it means.
    spawn_cwd = tmp_path / "spawn_cwd"
    spawn_cwd.mkdir()
    monkeypatch.setattr(config, "AGENT_SPAWN_CWD", str(spawn_cwd))
    r = CrewRegistry()
    kinds = {"%1": "claude", "%2": "codex", "%3": "opencode", "%4": "claude",
             "%5": "claude", "%9": "shell"}
    monkeypatch.setattr(r, "_agent_kind_for", lambda pid: kinds.get(pid))
    return r


# --- helpers under test directly ----------------------------------------------

def test_dynamic_order_derivation():
    order, err = _dynamic_research_order(
        {"RS#2": "x", "SY": "y", "RS#1": "z", "RS#3": "w"})
    assert not err and order == ["RS#1", "RS#2", "RS#3", "SY"]
    assert _dynamic_research_order({"RS#1": "a", "RS#3": "b", "SY": "c"})[1]   # gap
    assert _dynamic_research_order({"RS#1": "a", "SY": "b"})[1]                # n<2
    assert _dynamic_research_order({"RS#1": "a", "RS#2": "b"})[1]              # no SY
    assert _dynamic_research_order({"RS#1": "a", "RS#2": "b", "SY": "c", "CO": "d"})[1]


def test_family_rules():
    r1 = presets.get("R1")
    r2 = presets.get("R2")
    ok = {"RS#1": "claude", "RS#2": "codex"}
    assert _validate_research_kinds(r1, ["RS#1", "RS#2"], ok) == ""
    assert "DIFFERENT family" in _validate_research_kinds(
        r1, ["RS#1", "RS#2"], {"RS#1": "claude", "RS#2": "claude"})
    assert "AI runtime" in _validate_research_kinds(
        r1, ["RS#1", "RS#2"], {"RS#1": "claude", "RS#2": "shell"})
    swarm = ["RS#1", "RS#2", "RS#3", "SY"]
    assert _validate_research_kinds(r2, swarm, {
        "RS#1": "claude", "RS#2": "claude", "RS#3": "codex", "SY": "claude"}) == ""
    assert ">=2 distinct" in _validate_research_kinds(r2, swarm, {
        "RS#1": "claude", "RS#2": "claude", "RS#3": "claude", "SY": "codex"})  # SY exempt


# --- create() end-to-end (UI assignments mode) ---------------------------------

def test_create_r1_mints_session(reg):
    res = reg.create(preset="R1", goal="Compare reconnect strategies",
                     assignments={"RS#1": "%1", "RS#2": "%2"})
    assert res["ok"], res
    st = res["state"]
    assert st["engine"] == "R" and st["order"] == ["RS#1", "RS#2"]
    sess = Path(res["workspace"])
    assert sess.parent == Path(config.RESEARCH_MAIN_DIR)
    assert (sess / "1_claude").is_dir() and (sess / "2_codex").is_dir()
    assert (sess / "synthesis").is_dir()
    parsed = rw.parse_status(rw.status_path(sess).read_text(encoding="utf-8"))
    assert parsed and set(parsed["rows"]) == {"1", "2", "S"}
    assert res["worktree"] is False and res["branch"] == ""
    # crew_runs artifacts exist as for every crew; research briefing content used
    cd = manifest.crew_dir(st["crew_id"])
    brief = (cd / "briefing_rs#1.md").read_text(encoding="utf-8")
    assert "## Phase 1 — research" in brief and "1_claude" in brief


def test_create_r1_refuses_same_family(reg):
    res = reg.create(preset="R1", goal="t", assignments={"RS#1": "%1", "RS#2": "%4"})
    assert not res["ok"] and "DIFFERENT family" in res["error"]
    assert not any(Path(config.RESEARCH_MAIN_DIR).iterdir()) \
        if Path(config.RESEARCH_MAIN_DIR).exists() else True   # nothing minted


def test_create_r1_refuses_shell_pane(reg):
    res = reg.create(preset="R1", goal="t", assignments={"RS#1": "%1", "RS#2": "%9"})
    assert not res["ok"] and "AI runtime" in res["error"]


def test_create_r2_dynamic_order_from_assignments(reg):
    res = reg.create(preset="R2", goal="Swarm topic",
                     assignments={"RS#1": "%1", "RS#2": "%2", "RS#3": "%3", "SY": "%4"})
    assert res["ok"], res
    assert res["state"]["order"] == ["RS#1", "RS#2", "RS#3", "SY"]
    sess = Path(res["workspace"])
    for f in ("1_claude", "2_codex", "3_opencode", "synthesis"):
        assert (sess / f).is_dir()
    parsed = rw.parse_status(rw.status_path(sess).read_text(encoding="utf-8"))
    assert set(parsed["rows"]) == {"1", "2", "3", "S"}
    assert parsed["header"]["SLOTS"] == "3"
    # SY brief is the dedicated synthesizer variant
    cd = manifest.crew_dir(res["state"]["crew_id"])
    assert "WAIT" in (cd / "briefing_synthesizer.md").read_text(encoding="utf-8")


def test_create_r2_single_family_refused(reg):
    res = reg.create(preset="R2", goal="t",
                     assignments={"RS#1": "%1", "RS#2": "%4", "SY": "%2"})
    assert not res["ok"] and ">=2 distinct" in res["error"]


def test_create_failure_rolls_back_scaffold(reg, monkeypatch):
    # force a failure AFTER the session dir is minted (manifest init blows up)
    monkeypatch.setattr(manifest, "init_crew",
                        lambda st: (_ for _ in ()).throw(RuntimeError("boom")))
    res = reg.create(preset="R1", goal="rollback topic",
                     assignments={"RS#1": "%1", "RS#2": "%2"})
    assert not res["ok"]
    root = Path(config.RESEARCH_MAIN_DIR)
    leftovers = list(root.iterdir()) if root.exists() else []
    assert leftovers == [], f"scaffold not rolled back: {leftovers}"


def test_create_non_research_presets_unchanged(reg, tmp_path):
    # S1 still takes the plain workspace path (no Research_main involvement)
    res = reg.create(preset="S1", goal="code goal",
                     assignments={"CO": "%1", "AU": "%2"})
    assert res["ok"], res
    assert "Research_main" not in res["workspace"]
