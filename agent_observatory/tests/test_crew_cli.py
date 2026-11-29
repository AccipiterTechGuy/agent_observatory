"""test_crew_cli — the crewctl CLI helpers (arg parsing, goal precedence, runtime
validation) and the spawn-per-role create() mode (fresh agents from runtimes, not
pre-assigned panes). The spawn is monkeypatched so no real ptyd/agent is needed."""
from __future__ import annotations

import types

import pytest

from observatory import actions, config
from crew import cli, manifest
from crew.service import CrewRegistry
from crew.models import DONE  # noqa: F401  (kept for symmetry with other crew tests)


# ---- arg parsing ------------------------------------------------------------
def test_parser_start_required_preset():
    p = cli.build_parser()
    with pytest.raises(SystemExit):
        p.parse_args(["start"])  # --preset is required
    ns = p.parse_args(["start", "--preset", "s1", "--goal", "do it"])
    assert ns.preset == "s1" and ns.goal == "do it"


def test_role_runtime_parse():
    assert cli._parse_role_runtime("CO=claude,AU=codex") == {"CO": "claude", "AU": "codex"}
    assert cli._parse_role_runtime("co=claude") == {"CO": "claude"}
    assert cli._parse_role_runtime("") == {}
    with pytest.raises(SystemExit):
        cli._parse_role_runtime("CO")  # missing '='


def test_briefing_parse():
    assert cli._parse_briefings(["CO=plan.md"]) == {"CO": {"mode": "file", "file": "plan.md"}}
    with pytest.raises(SystemExit):
        cli._parse_briefings(["CObroken"])


# ---- goal precedence --------------------------------------------------------
def _ns(**kw):
    base = {"goal": None, "goal_file": None}
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_goal_inline_wins(tmp_path):
    f = tmp_path / "crew_goal.md"
    f.write_text("from file", encoding="utf-8")
    assert cli._resolve_goal(_ns(goal="inline", goal_file=str(f))) == "inline"


def test_goal_from_file(tmp_path):
    f = tmp_path / "g.md"
    f.write_text("  build a worm game\n", encoding="utf-8")
    assert cli._resolve_goal(_ns(goal_file=str(f))) == "build a worm game"


def test_goal_missing_file_dies(tmp_path):
    with pytest.raises(SystemExit):
        cli._resolve_goal(_ns(goal_file=str(tmp_path / "nope.md")))


def test_goal_empty_file_dies(tmp_path):
    f = tmp_path / "e.md"
    f.write_text("   \n", encoding="utf-8")
    with pytest.raises(SystemExit):
        cli._resolve_goal(_ns(goal_file=str(f)))


# ---- spawn-per-role create() ------------------------------------------------
@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    """Redirect the crew store to a tmp dir. MANDATORY for any test that calls
    CrewRegistry().create().

    Without it, create() persists through manifest.crew_dir() into the operator's REAL crew
    store, and the crew shows up FOREVER on the live /crew page as a FORMING crew that never
    joins ("missing: coder, auditor") — one per test, per run, with an Abort button the
    operator has to click. Three tests here did exactly that, and reap_me / dirty_one /
    merged_one accumulated in the live UI for days. Take crew_root, never bare tmp_path.

    The store was only HALF the leak. ``create(target_repo=None)`` falls back to
    ``config.AGENT_SPAWN_CWD``, which lives INSIDE this repo — so ``workspace.prepare`` ran
    ``git rev-parse --show-toplevel`` from there, found the checkout the tests are running in,
    and did a real ``git worktree add -b crew/<id>`` in it. reap_me / dirty_one / merged_one came
    back as WORKTREES + BRANCHES this time, one set per suite run, in whatever tree you happened
    to be working in (they are gitignored, so nothing ever complained). None of these tests wants
    that workspace — the reaper ones build their own tmp repo and overwrite ``ws_plan`` with it.
    So point the spawn cwd at a dir that is in NO git repo: prepare() then finds no root and
    falls back to a plain workspace dir inside the tmp crew store, exactly as it does for a
    non-repo target.
    """
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    spawn_cwd = tmp_path / "spawn_cwd"          # tmp_path is not inside a git repo
    spawn_cwd.mkdir()
    monkeypatch.setattr(config, "AGENT_SPAWN_CWD", str(spawn_cwd))
    return tmp_path


def test_create_spawn_mode_opens_no_panes_until_a_turn_comes(crew_root, monkeypatch):
    """LAZY SPAWN: create() spawns NOTHING. It records how to spawn each role, and the pane opens
    when that role's turn comes — a 2-role crew no longer parks an idle auditor for the whole
    coding phase."""
    spawned = []

    def fake_spawn(runtime, cwd=None, **_kw):
        pid = f"%fake{len(spawned)}"
        spawned.append((runtime, cwd, pid))
        return {"ok": True, "runtime": runtime, "pane_id": pid, "output": pid}

    monkeypatch.setattr(actions, "spawn_crew_agent", fake_spawn)
    reg = CrewRegistry()
    res = reg.create(preset="S1", goal="demo goal", runtime="claude", target_repo=None)
    assert res["ok"], res
    assert res.get("spawned") is True
    crew_id = res["crew_id"]

    assert spawned == [], "create() opened a pane before any role had a turn"
    st = manifest.read_crew_md(crew_id)
    assert st is not None
    assert all(st.members[c].pane_id == "" for c in st.order)     # every role PENDING
    assert all(st.members[c].pending for c in st.order)
    assert not reg.claimed_panes                                  # nothing to claim yet
    # ...but the crew knows exactly how to open each one when the time comes.
    assert set(st.spawn_plan) == set(st.order)
    assert all(p["runtime"] == "claude" for p in st.spawn_plan.values())
    assert all(p["cwd"] == res["workspace"] for p in st.spawn_plan.values())


def test_lazy_spawn_opens_one_pane_at_its_turn_and_briefs_it_once(crew_root, monkeypatch):
    """ensure_role() is the engine's door to a pane: it spawns that ONE role, claims and persists
    it, and delivers the bootstrap that carries its first turn (fresh=True) — exactly once."""
    import asyncio

    from crew import drive

    spawned = []
    briefs = []

    def fake_spawn(runtime, cwd=None, **_kw):
        pid = f"%fake{len(spawned)}"
        spawned.append(runtime)
        return {"ok": True, "pane_id": pid, "output": pid}

    async def fake_brief(pane_id, text):
        briefs.append((pane_id, text))
        return {"ok": True, "sent": True}

    monkeypatch.setattr(actions, "spawn_crew_agent", fake_spawn)
    monkeypatch.setattr(drive, "brief", fake_brief)
    monkeypatch.setattr(drive, "prepare_pane", lambda *a, **k: _aval({"ok": True, "ready": True}))
    monkeypatch.setattr(drive, "pane_exists", lambda pid: True)

    reg = CrewRegistry()
    res = reg.create(preset="S1", goal="g", spawn={"CO": "claude", "AU": "codex"},
                     target_repo=None)
    assert res["ok"], res
    runner = reg.crews[res["crew_id"]]

    # The coder's turn comes first — only the coder's pane opens.
    r = asyncio.run(reg.ensure_role(runner, "CO"))
    assert r["ok"] and r["fresh"] is True
    assert spawned == ["claude"], "opening the coder's pane also opened someone else's"
    assert r["pane_id"] in reg.claimed_panes
    assert manifest.read_crew_md(res["crew_id"]).members["CO"].pane_id == r["pane_id"]
    assert len(briefs) == 1 and "This wake IS your turn" in briefs[0][1]

    # Coming back to the coder mid-crew must not re-spawn or re-brief it, and must NOT report
    # fresh again (that would suppress the turn prompt for every later turn).
    r2 = asyncio.run(reg.ensure_role(runner, "CO"))
    assert r2["ok"] and r2["fresh"] is False
    assert spawned == ["claude"] and len(briefs) == 1

    # The auditor's pane opens only when ITS turn comes.
    r3 = asyncio.run(reg.ensure_role(runner, "AU"))
    assert r3["ok"] and r3["fresh"] is True
    assert spawned == ["claude", "codex"]
    assert len(briefs) == 2


def _aval(value):
    """Wrap a value in an awaitable (for stubbing an async dependency)."""
    async def _f():
        return value
    return _f()


def test_create_placeholder_runtime_refused(crew_root, monkeypatch):
    # No runtime ships as a placeholder today (the plain `gemini` entry was removed — Antigravity
    # covers Gemini). Register a SYNTHETIC placeholder so this still exercises the refusal seam for
    # whenever a future not-yet-wired CLI is added.
    monkeypatch.setattr(config, "CREW_RUNTIMES",
                        {**config.CREW_RUNTIMES, "notwired": ["crew-runtime-not-configured", "notwired"]})
    monkeypatch.setattr(config, "CREW_RUNTIME_PLACEHOLDERS",
                        config.CREW_RUNTIME_PLACEHOLDERS | {"notwired"})
    called = []
    monkeypatch.setattr(actions, "spawn_crew_agent", lambda *a, **k: called.append(a) or {"ok": True})
    reg = CrewRegistry()
    res = reg.create(preset="S1", goal="g", runtime="notwired", target_repo=None)
    assert not res["ok"]
    assert "placeholder" in res["error"]
    assert not called  # refused BEFORE spawning anything


def test_create_unknown_runtime_refused(crew_root, monkeypatch):
    monkeypatch.setattr(actions, "spawn_crew_agent", lambda *a, **k: {"ok": True})
    reg = CrewRegistry()
    res = reg.create(preset="S1", goal="g", runtime="nope", target_repo=None)
    assert not res["ok"]
    assert "unknown runtime" in res["error"]


def test_close_panes_kills_and_frees(crew_root, monkeypatch):
    """close_panes() on a finished crew kills each member's pane and frees its id."""
    import asyncio

    spawned = []

    def fake_spawn(runtime, cwd=None, **_kw):
        pid = f"%c{len(spawned)}"
        spawned.append(pid)
        return {"ok": True, "pane_id": pid, "output": pid}

    monkeypatch.setattr(actions, "spawn_crew_agent", fake_spawn)
    reg = CrewRegistry()
    res = reg.create(preset="S1", goal="g", runtime="claude", target_repo=None)
    crew_id = res["crew_id"]

    killed = []
    monkeypatch.setattr(actions, "close_pane",
                        lambda pid: killed.append(pid) or {"ok": True, "closed": True})
    out = asyncio.run(reg.close_panes(crew_id))
    assert out["ok"]
    assert set(out["closed"]) == set(spawned)
    assert set(killed) == set(spawned)
    assert not (reg.claimed_panes & set(spawned))   # all freed


def test_close_panes_reaps_worktree(crew_root, monkeypatch):
    """close_panes() REAPS the crew's worktree on disk — stops the leak.

    Integration: a real git repo + a real workspace prepared via workspace.prepare, then
    close_panes(crew_id) wipes both the panes AND the .crew-worktrees/<id>/ directory."""
    import asyncio
    import subprocess
    from pathlib import Path

    from crew import workspace as _ws

    # Set up a real git repo with one commit on master.
    repo = crew_root / "repo"
    repo.mkdir()
    r = subprocess.run(["git", "init", "--initial-branch=master"],
                       cwd=str(repo), check=True, capture_output=True, text=True, encoding="utf-8")
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=str(repo), check=True,
                   capture_output=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(repo), check=True,
                   capture_output=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True,
                   capture_output=True)
    # Make the real workspace we'll point the runner at.
    plan = _ws.prepare("reap_me", str(repo), base_ref="HEAD")
    (Path(plan.path) / "w.txt").write_text("committed work", encoding="utf-8")
    subprocess.run(["git", "add", "w.txt"], cwd=str(plan.path), check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-m", "crew work"], cwd=str(plan.path), check=True,
                   capture_output=True)
    assert Path(plan.path).is_dir()

    spawned = ["%a", "%b"]

    def fake_spawn(runtime, cwd=None, **_kw):
        return {"ok": True, "pane_id": spawned.pop(0), "output": "ok"}

    def fake_close(pid):
        return {"ok": True, "closed": True}

    monkeypatch.setattr(actions, "spawn_crew_agent", fake_spawn)
    monkeypatch.setattr(actions, "close_pane", fake_close)
    reg = CrewRegistry()
    reg._new_crew_id = lambda: "reap_me"   # match the prepared workspace's crew_id
    res = reg.create(preset="S1", goal="g", runtime="claude", target_repo=None)
    assert res["ok"], res
    assert res["crew_id"] == "reap_me"

    # Inject the real workspace plan into the runner (the in-test create() made a plain
    # dir — what we actually want to exercise is the close-path-of-code that reads
    # runner.ws_plan and calls workspace.teardown).
    runner = reg.crews["reap_me"]
    runner.ws_plan = plan
    st = runner.state
    st.workspace = plan.path
    st.branch = plan.branch
    st.repo_root = plan.repo_root

    out = asyncio.run(reg.close_panes("reap_me"))
    assert out["ok"], out
    assert out["worktree"] == "reaped"
    assert Path(plan.path).is_dir() is False     # the on-disk leak is gone
    # Branch still lives on (not merged, so close keeps it for review/merge)
    rb = subprocess.run(["git", "rev-parse", "--verify", "--quiet", plan.branch],
                        cwd=str(repo), capture_output=True, text=True, encoding="utf-8")
    assert rb.returncode == 0


def test_close_panes_skips_dirty_worktree(crew_root, monkeypatch):
    """A crew whose worktree has UNCOMMITTED changes must NOT be reaped on close —
    the leak stoppers never destroy unsaved work, only the `gc --force` path does."""
    import asyncio
    import subprocess
    from pathlib import Path

    from crew import workspace as _ws

    repo = crew_root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--initial-branch=master"], cwd=str(repo),
                   check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=str(repo), check=True,
                   capture_output=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(repo), check=True,
                   capture_output=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True,
                   capture_output=True)
    plan = _ws.prepare("dirty_one", str(repo), base_ref="HEAD")
    (Path(plan.path) / "WIP.md").write_text("half-done work", encoding="utf-8")    # uncommitted

    spawned = ["%a", "%b"]

    def fake_spawn(runtime, cwd=None, **_kw):
        return {"ok": True, "pane_id": spawned.pop(0), "output": "ok"}

    monkeypatch.setattr(actions, "spawn_crew_agent", fake_spawn)
    monkeypatch.setattr(actions, "close_pane", lambda pid: {"ok": True, "closed": True})
    reg = CrewRegistry()
    reg._new_crew_id = lambda: "dirty_one"
    res = reg.create(preset="S1", goal="g", runtime="claude", target_repo=None)
    assert res["ok"], res
    assert res["crew_id"] == "dirty_one"
    runner = reg.crews["dirty_one"]
    runner.ws_plan = plan
    runner.state.workspace = plan.path
    runner.state.branch = plan.branch
    runner.state.repo_root = plan.repo_root

    out = asyncio.run(reg.close_panes("dirty_one"))
    assert out["ok"]
    assert out["worktree"] == "skipped_dirty"
    assert Path(plan.path).is_dir() is True      # leak stopper refused
    _ws.teardown("dirty_one", plan, force=True)  # cleanup


def test_close_panes_deletes_merged_branch(crew_root, monkeypatch):
    """When the branch IS already merged into master, close_panes also deletes the branch
    — the work is in master, the branch is now redundant cruft."""
    import asyncio
    import subprocess
    from pathlib import Path

    from crew import workspace as _ws

    repo = crew_root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--initial-branch=master"], cwd=str(repo),
                   check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=str(repo), check=True,
                   capture_output=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(repo), check=True,
                   capture_output=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True,
                   capture_output=True)
    plan = _ws.prepare("merged_one", str(repo), base_ref="HEAD")
    (Path(plan.path) / "m.txt").write_text("merged work", encoding="utf-8")
    subprocess.run(["git", "add", "m.txt"], cwd=str(plan.path), check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-m", "merged_one work"], cwd=str(plan.path),
                   check=True, capture_output=True)
    # Merge into master — branch tip is now an ancestor of master.
    subprocess.run(["git", "merge", "--no-ff", plan.branch, "-m", "merge"],
                   cwd=str(repo), check=True, capture_output=True)

    spawned = ["%a", "%b"]

    def fake_spawn(runtime, cwd=None, **_kw):
        return {"ok": True, "pane_id": spawned.pop(0), "output": "ok"}

    monkeypatch.setattr(actions, "spawn_crew_agent", fake_spawn)
    monkeypatch.setattr(actions, "close_pane", lambda pid: {"ok": True, "closed": True})
    reg = CrewRegistry()
    reg._new_crew_id = lambda: "merged_one"
    res = reg.create(preset="S1", goal="g", runtime="claude", target_repo=None)
    assert res["ok"], res
    assert res["crew_id"] == "merged_one"
    runner = reg.crews["merged_one"]
    runner.ws_plan = plan
    runner.state.workspace = plan.path
    runner.state.branch = plan.branch
    runner.state.repo_root = plan.repo_root

    out = asyncio.run(reg.close_panes("merged_one"))
    assert out["ok"]
    assert out["worktree"] == "reaped"
    assert out["branch"] == "deleted_merged"
    assert Path(plan.path).is_dir() is False
    rb = subprocess.run(["git", "rev-parse", "--verify", "--quiet", plan.branch],
                        cwd=str(repo), capture_output=True, text=True, encoding="utf-8")
    assert rb.returncode != 0


def test_close_panes_refuses_running(crew_root, monkeypatch):
    """A still-running crew must be aborted first — close_panes refuses it."""
    import asyncio

    monkeypatch.setattr(actions, "spawn_crew_agent",
                        lambda rt, cwd=None, **_kw: {"ok": True, "pane_id": "%x", "output": "%x"})
    reg = CrewRegistry()
    res = reg.create(preset="S1", goal="g", runtime="claude", target_repo=None)
    crew_id = res["crew_id"]

    async def _never():
        await asyncio.sleep(60)

    async def _go():
        runner = reg.crews[crew_id]
        runner.task = asyncio.ensure_future(_never())
        try:
            return await reg.close_panes(crew_id)
        finally:
            runner.task.cancel()

    out = asyncio.run(_go())
    assert not out["ok"]
    assert "running" in out["error"]


def test_lazy_spawn_failure_leaks_nothing(crew_root, monkeypatch):
    """A spawn now happens at the role's TURN, so that is where a failed spawn must be handled:
    report it (the engine blocks the crew), and leave no pane claimed."""
    import asyncio

    from crew import drive

    monkeypatch.setattr(actions, "spawn_crew_agent",
                        lambda runtime, cwd=None, **_kw: {"ok": False, "error": "ptyd boom"})
    monkeypatch.setattr(drive, "pane_exists", lambda pid: True)
    reg = CrewRegistry()
    res = reg.create(preset="S1", goal="g", runtime="claude", target_repo=None)
    assert res["ok"], res                      # nothing was spawned, so nothing could fail yet
    runner = reg.crews[res["crew_id"]]

    r = asyncio.run(reg.ensure_role(runner, "CO"))
    assert not r["ok"]
    assert "ptyd boom" in r["error"]
    assert not reg.claimed_panes                                  # nothing claimed
    assert manifest.read_crew_md(res["crew_id"]).members["CO"].pane_id == ""
