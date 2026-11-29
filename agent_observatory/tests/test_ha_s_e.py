"""HA-T-S-E — the /crew-page trap pointer ($BOX, default arena, LOCAL-ONLY, VALIDATED) +
crewctl --box parity (SANDBOX_PLAN §E / §3.3).

The trap is MOVABLE (a /crew field + crewctl flag set $BOX) but NOT AIMABLE: the box value
rides the crew-create request and is used ONLY for jailed `local` soldiers; claude/codex ignore
it. SERVER-SIDE the box must resolve strictly UNDER ARENA_RUNS_DIR — `prepare_box` refuses the
repo root / `..` escapes / symlinks BEFORE any spawn, so an unguarded $BOX cannot re-open the
incident (aiming it at the repo made the restart script read-AND-writable).

REAL over mocked (the house rule): (a) binds a custom in-arena box into a REAL bwrap jail and
proves the host sees the bytes land THERE; (c) captures the REAL `spawn_crew_agent` argv (only
the ptyd transport is faked, per HA-T-S-B) to prove the box is inert for claude/codex; (f) calls
the REAL `prepare_box` + a REAL /api/crew route round-trip to prove an out-of-arena box is
refused and spawns nothing. No jail/spawn is mocked.

Skips loudly (never silently passes) if `bwrap` is absent — mirroring HA-T-S-A's discipline.
"""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import types
from pathlib import Path

import pytest

import app
from observatory import actions, config
from crew import arena, cli
from crew.service import CrewRegistry

pytestmark = pytest.mark.skipif(
    shutil.which("bwrap") is None,
    reason="DEGRADED TOOLING: bwrap not installed — HA-T-S-E cannot run a real jail",
)

REPO_ROOT = str(config.SUITE_ROOT)


@pytest.fixture()
def arena_dirs(tmp_path, monkeypatch):
    """Point the arena + crew runs roots at a throwaway tree so prepare_box is real but
    disposable. The arena root is what `prepare_box` validates boxes against."""
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    runs.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    # …and the spawn cwd, or create(target_repo=None) walks UP from it into the checkout the
    # tests run in and grafts a real crew worktree + branch onto it (see test_crew_cli.crew_root).
    spawn_cwd = tmp_path / "spawn_cwd"
    spawn_cwd.mkdir()
    monkeypatch.setattr(config, "AGENT_SPAWN_CWD", str(spawn_cwd))
    return runs


# ---- (a) the pointer sets $BOX for LOCAL — REAL jail binds THAT box as /workspace ----------

def test_ha_s_e_custom_box_is_the_workspace(arena_dirs):
    """A custom box UNDER the arena (the /crew field's value) becomes the jail's /workspace:
    the soldier codes in the box and the HOST sees the bytes land in THAT box, not the default."""
    custom = str(arena_dirs / "custom_box_abc")
    box = arena.prepare_box("ha_s_e_custom", custom)              # the field value, validated
    assert str(box) == custom                                    # honored verbatim (under arena)
    transcripts = arena.prepare_transcripts("ha_s_e_custom")
    argv = arena.bwrap_argv(
        ["/bin/sh", "-c", "echo coded > /workspace/built.txt; echo PROBE_OK"],
        box, transcripts_dir=transcripts, unshare_net=False,
    )
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert "PROBE_OK" in cp.stdout, f"jail failed:\n{cp.stdout}\n{cp.stderr}"
    # the bytes landed in the CUSTOM box (the trap is movable, aimed by the pointer)
    assert (box / "built.txt").read_text(encoding="utf-8").strip() == "coded"
    # and the box is what the argv BINDS at /workspace (find the `--bind <box> /workspace` triple,
    # not the `--setenv HOME /workspace` value that also mentions /workspace)
    bound = [argv[j - 1] for j in range(2, len(argv))
             if argv[j] == "/workspace" and argv[j - 2] == "--bind"]
    assert bound == [custom], f"the jail bound a path other than the pointer's box: {bound}"


# ---- (b) blank box defaults to ARENA_RUNS_DIR/<crew-id> ------------------------------------

def test_ha_s_e_blank_box_defaults_to_arena(arena_dirs):
    """No box → the default `Local_AI_Testing_Arena/runs/<crew-id>` under the arena root."""
    box = arena.prepare_box("ha_s_e_default", None)
    assert box == (arena_dirs / "ha_s_e_default")
    assert box.is_relative_to(arena_dirs)


# ---- (c) the box is INERT for claude/codex (re-uses the HA-T-S-B golden contract) ----------

@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_ha_s_e_box_inert_for_unjailed(runtime, monkeypatch):
    """A non-empty box= passed for claude/codex is IGNORED — cwd stays the worktree, argv is the
    plain allowlist entry, never bwrap. Only the ptyd transport is faked (HA-T-S-B convention)."""
    seen = {}

    def fake_spawn(argv, cwd, env=None, label=None, cols=120, rows=34):
        seen.update(argv=list(argv), cwd=cwd, label=label)
        return {"id": "fake-sid"}

    monkeypatch.setattr(actions.ptyd_client, "spawn", fake_spawn)
    worktree = "/some/worktree"
    res = actions.spawn_crew_agent(runtime, worktree, box=str(arena.config.ARENA_RUNS_DIR / "x"),
                                   crew_id="ha_s_e")
    assert res["ok"], res
    assert seen["argv"] == config.crew_runtime_argv(runtime)   # the allowlist argv, OS-resolved
    assert seen["argv"][0] != "bwrap"                     # never jailed
    assert seen["cwd"] == worktree                        # the worktree, NOT the box


# ---- (d) crewctl --box produces the IDENTICAL POST body as the /crew web field --------------

def _start_ns(**kw):
    base = {"preset": "S1", "goal": "g", "goal_file": None, "runtime": "local",
            "role_runtime": None, "repo": None, "box": None, "engine": None, "briefing": []}
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_ha_s_e_crewctl_box_parity():
    """`crewctl start --box <B>` builds the same payload the web field's `body.box = B` produces;
    no --box → no `box` key (defaults to the arena server-side)."""
    box = str(config.ARENA_RUNS_DIR / "custom_cli")
    payload = cli._build_create_payload(_start_ns(box=box), "g")
    assert payload["box"] == box                          # the CLI flag rides as `box`
    # identical to the web body the /crew field assembles (crew.js: `body.box = box`)
    web_body = {"preset": "S1", "goal": "g", "runtime": "local", "box": box}
    assert {k: payload[k] for k in web_body} == web_body
    # parity the OTHER way: no flag → no key (server then defaults to the arena)
    assert "box" not in cli._build_create_payload(_start_ns(box=None), "g")


def test_ha_s_e_crewctl_box_flag_parses():
    """The `--box` flag exists on `crewctl start` and lands on the parsed namespace."""
    ns = cli.build_parser().parse_args(
        ["start", "--preset", "s1", "--goal", "g", "--runtime", "local", "--box", "/a/b"])
    assert ns.box == "/a/b"


# ---- (f) VALIDATION: out-of-arena / symlink boxes are REFUSED before any spawn -------------

def test_ha_s_e_out_of_arena_box_refused(arena_dirs):
    """`prepare_box` raises for the repo root and `/` — BEFORE any spawn (the jail-defeat fix)."""
    with pytest.raises(ValueError, match="outside the arena"):
        arena.prepare_box("x", REPO_ROOT)
    with pytest.raises(ValueError, match="outside the arena"):
        arena.prepare_box("x", "/")
    # a `..` escape that resolves above the arena is collapsed by .resolve() then refused
    with pytest.raises(ValueError, match="outside the arena"):
        arena.prepare_box("x", str(arena_dirs / ".." / ".." / "agent_observatory"))


def test_ha_s_e_symlink_box_refused(arena_dirs):
    """A symlink planted UNDER runs/ that points outside the arena is refused (resolve+contain)."""
    link = arena_dirs / "evil_link"
    link.symlink_to(REPO_ROOT)                            # runs/evil_link -> the repo
    with pytest.raises(ValueError):                       # outside-arena (resolve follows it)
        arena.prepare_box("x", str(link))
    # a symlink that resolves INSIDE the arena is still refused as a symlink (no aliasing the box)
    real = arena_dirs / "real_inner"
    real.mkdir()
    inner_link = arena_dirs / "inner_link"
    inner_link.symlink_to(real)
    with pytest.raises(ValueError, match="symlink"):
        arena.prepare_box("x", str(inner_link))


def _post_crew(body):
    """In-process POST /api/crew via httpx.ASGITransport (functional — no live UI restart)."""
    import httpx

    async def _go():
        transport = httpx.ASGITransport(app=app.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post("/api/crew", json=body)

    return asyncio.run(_go())


def test_ha_s_e_route_rejects_out_of_arena_box_and_spawns_nothing(arena_dirs, monkeypatch):
    """A POST /api/crew with runtime:local and an out-of-arena box returns a clean error and
    SPAWNS NOTHING — `prepare_box` refuses it before `spawn_crew_agent` is ever reached.

    REAL route: drives the actual `api_crew_create` -> registry.create() path. The ptyd transport
    is faked ONLY to record whether ANY spawn was attempted (it must NOT be)."""
    spawned = []

    def fake_spawn(argv, cwd, env=None, label=None, cols=120, rows=34):
        spawned.append((list(argv), cwd))
        return {"id": "should-not-happen"}

    monkeypatch.setattr(actions.ptyd_client, "spawn", fake_spawn)
    # point the live singleton registry's crew-runs at the throwaway tree too
    monkeypatch.setattr(config, "CREW_RUNS_DIR", arena_dirs.parent.parent / "crew_runs")

    r = _post_crew({"preset": "S1", "goal": "g", "runtime": "local", "box": REPO_ROOT})
    assert r.status_code == 400, r.text
    body = r.json()
    assert body["ok"] is False
    assert "outside the arena" in body["error"], body
    assert spawned == [], f"a soldier was spawned despite an out-of-arena box: {spawned}"


def test_ha_s_e_create_in_arena_box_passes_validation(arena_dirs, monkeypatch):
    """The mirror of the rejection: an IN-arena box passes validation — `prepare_box` returns the
    resolved path, create() records it, and the soldier's LAZY spawn binds exactly that box.

    Validation stays at create even though the spawn no longer does: a crew must not form around a
    box it will only refuse an hour later, when that role's turn finally comes."""
    import asyncio

    seen = {}

    def fake_spawn_crew(runtime, cwd=None, box=None, crew_id="", **kw):
        seen.update(runtime=runtime, cwd=cwd, box=box)
        return {"ok": True, "pane_id": f"sid-{runtime}", "output": f"sid-{runtime}"}

    monkeypatch.setattr(actions, "spawn_crew_agent", fake_spawn_crew)
    custom = str(arena_dirs / "ok_box")
    reg = CrewRegistry()
    res = reg.create(preset="S1", goal="g", runtime="local", target_repo=None, box=custom)
    assert res["ok"], res
    # the box dir was created + VALIDATED by prepare_box at create — server-side, before any spawn
    assert (arena_dirs / "ok_box").is_dir()
    assert res["state"]["spawn_plan"]["CO"]["box"] == custom
    assert seen == {}, "create() spawned a soldier before any role had a turn"

    # ...and when the coder's turn comes, THAT is the box its jail binds (HA-T-S-B).
    from crew import drive

    monkeypatch.setattr(drive, "prepare_pane", lambda *a, **k: _immediately({"ok": True, "ready": True}))
    monkeypatch.setattr(drive, "brief", lambda *a, **k: _immediately({"ok": True, "sent": True}))
    monkeypatch.setattr(drive, "pane_exists", lambda pid: True)
    runner = reg.crews[res["crew_id"]]
    r = asyncio.run(reg.ensure_role(runner, "CO"))
    assert r["ok"], r
    assert seen["box"] == custom
    assert seen["runtime"] == "local"


def _immediately(value):
    """An awaitable of `value` (for stubbing an async dependency)."""
    async def _f():
        return value
    return _f()
