"""HA-T-S-B — the LOCAL-ONLY pinning proof (SANDBOX_PLAN §B / §6).

The safety claim of the whole sandbox is meaningless without this: it PINS that claude/codex
crew spawns are byte-identical to today, and that ONLY `local` (the one sandbox:True runtime)
diverges into the jail. Monkeypatches ONLY the transport (`ptyd_client.spawn`) — exactly as
`tests/test_crew_cli.py` does — and captures `(argv, cwd, env, label)` for each runtime.

If a future edit widens the jail to a non-local runtime, or mutates the shared `_agent_env()`,
or changes the claude/codex argv/cwd, THIS test goes red.
"""
from __future__ import annotations

from pathlib import Path

import pytest

import app
from observatory import actions, config


@pytest.fixture()
def capture_spawn(monkeypatch):
    """Capture the (argv, cwd, env, label) handed to the ptyd transport, without spawning."""
    seen = {}

    def fake_spawn(argv, cwd, env=None, label=None, cols=120, rows=34):
        seen.update(argv=list(argv), cwd=cwd, env=dict(env or {}), label=label)
        return {"id": "fake-sid"}

    monkeypatch.setattr(actions.ptyd_client, "spawn", fake_spawn)
    return seen


# ---- (a) PINNING: claude/codex argv + cwd + env + label byte-identical to today ----------

@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_ha_s_b_pins_unjailed_runtime(runtime, capture_spawn):
    """claude/codex spawn the EXACT three statements they run today: argv = the allowlist
    entry, cwd = the worktree, env = `_agent_env()`, label = the runtime name."""
    worktree = "/some/worktree"
    res = actions.spawn_crew_agent(runtime, worktree)
    assert res["ok"], res
    # The pre-change contract, asserted literally (CREW_RUNTIMES + _agent_env are unchanged).
    # argv is the allowlist entry with argv[0] resolved for THIS OS (`crew_runtime_argv`): a bare
    # `codex` cannot be spawned on Windows, where the CLI is a .cmd shim. Same entry, same flags,
    # same cwd/env/label — only the executable is now the one this machine can actually exec.
    assert capture_spawn["argv"] == config.crew_runtime_argv(runtime)
    assert capture_spawn["argv"][1:] == list(config.CREW_RUNTIMES[runtime])[1:]   # flags untouched
    assert capture_spawn["cwd"] == worktree
    assert capture_spawn["env"] == actions._agent_env()
    assert capture_spawn["label"] == runtime
    assert capture_spawn["argv"][0] != "bwrap"   # never jailed


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_ha_s_b_box_is_inert_for_unjailed(runtime, capture_spawn):
    """A non-empty box= is IGNORED for claude/codex — that IS the LOCAL-ONLY guarantee."""
    worktree = "/some/worktree"
    res = actions.spawn_crew_agent(runtime, worktree, box="/some/arena/box", crew_id="x")
    assert res["ok"], res
    assert capture_spawn["argv"] == config.crew_runtime_argv(runtime)
    assert capture_spawn["cwd"] == worktree          # the worktree, NOT the box
    assert capture_spawn["env"] == actions._agent_env()


def test_qwen_crew_spawn_is_unjailed_yolo(capture_spawn):
    """Qwen crews run autonomously in the crew worktree using the fixed --yolo argv."""
    worktree = "/some/worktree"
    res = actions.spawn_crew_agent("qwen", worktree, box="/ignored/arena")
    assert res["ok"], res
    assert capture_spawn["argv"] == config.crew_runtime_argv("qwen")
    assert Path(capture_spawn["argv"][0]).name.startswith("qwen")   # the qwen binary, OS-resolved
    assert capture_spawn["argv"][1:] == ["--yolo"]                  # …and the autonomous flag
    assert capture_spawn["cwd"] == worktree
    assert capture_spawn["env"] == actions._agent_env()
    assert capture_spawn["label"] == "qwen"
    assert capture_spawn["argv"][0] != "bwrap"


def test_antigravity_crew_spawn_is_unjailed_autonomous(capture_spawn):
    """Antigravity crews run in the worktree with tool permissions pre-approved."""
    worktree = "/some/worktree"
    res = actions.spawn_crew_agent("antigravity", worktree, box="/ignored/arena")
    assert res["ok"], res
    assert capture_spawn["argv"] == config.crew_runtime_argv("antigravity")
    assert Path(capture_spawn["argv"][0]).name.startswith("agy")     # the agy binary, OS-resolved
    assert capture_spawn["argv"][1:] == ["--dangerously-skip-permissions"]
    assert capture_spawn["cwd"] == worktree
    assert capture_spawn["env"] == actions._agent_env()
    assert capture_spawn["label"] == "antigravity"
    assert capture_spawn["argv"][0] != "bwrap"


# ---- (c) LOCAL diverges: argv[0]==bwrap, cwd is the box, env is the jail env --------------

def test_ha_s_b_local_is_jailed(capture_spawn, tmp_path, monkeypatch):
    """`local` (sandbox:True) is bwrap-wrapped at the box, NOT the worktree — and (HA-S-C) the
    jail is wrapped in a cgroup scope so `argv` is `systemd-run … -- bwrap …`."""
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    from crew import arena
    box = arena.prepare_box("ha_s_b_local", None)
    res = actions.spawn_crew_agent("local", "/some/worktree", box=str(box), crew_id="ha_s_b_local")
    assert res["ok"], res
    argv = capture_spawn["argv"]
    # (HA-S-C) the cgroup scope wraps the jail: systemd-run … -- bwrap …  The jail is STILL the
    # inner command (cgroup outside, jail inside — defense-in-depth, the jail is the real wall).
    assert argv[0] == "systemd-run", f"local spawn is not cgroup-wrapped: {argv[:4]}"
    assert "bwrap" in argv, "the bwrap jail is missing from the cgroup-wrapped argv"
    assert argv.index("--") < argv.index("bwrap"), "bwrap must be INSIDE the systemd-run scope"
    assert f"arena-ha_s_b_local.scope" in argv, "the per-crew cgroup scope name is missing"
    assert capture_spawn["cwd"] == str(box)          # the box, NOT the worktree
    assert "--unshare-net" in argv
    # the wavefront binary + /workspace bind are present in the argv
    assert config.CREW_RUNTIMES["local"][0] in capture_spawn["argv"]
    assert "/workspace" in capture_spawn["argv"]
    # clean env: no ANTHROPIC_* re-set via --setenv, HOME pinned to /workspace
    assert capture_spawn["env"].get("HOME") == "/workspace"
    assert not any(k.startswith("ANTHROPIC_") for k in capture_spawn["env"])


# ---- (d) the observatory AST self-check still PASSES (no fs-mutation crept into actions.py) -

def test_ha_s_b_ast_self_check_passes():
    """The §B wiring added NO forbidden mutation to app.py/observatory/** — the startup
    self-check (which would refuse to start an unsafe build) still passes."""
    # Raises RuntimeError if any runtime source performs a forbidden mutation.
    app._self_check_sources(app._PKG_ROOT)


# ---- (d) PROVIDER lane: the crew seam runs the SAME spawn plan as the + button ----------------
# Until 2026-10-02 only `spawn_agent_pane` asked `provider_session_registry.plan_spawn`, so a
# crew/train claude pane stayed on the screen parser whatever the operator setting said (live:
# both train panes of run 2026-10-01_0003 absent from provider_sessions.json). Under the default
# "screen" setting (what the tests above run under — conftest isolates the settings file) the
# argv is still byte-identical, so the pins stand; under "provider" the mint is appended and
# the pane→session mapping is recorded, exactly as test_provider_spawn_mint proves for the button.

def test_crew_claude_spawn_mints_a_session_under_provider(capture_spawn, tmp_path, monkeypatch):
    import uuid as _uuidlib
    from chat_history import provider_session_registry as psr
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "s.yaml"))
    from operator_settings import store as _settings
    _settings.save({"chat_history": {"transcript_source": "provider"}})
    res = actions.spawn_crew_agent("claude", "/some/worktree")
    assert res["ok"], res
    argv = capture_spawn["argv"]
    assert argv[:-2] == config.crew_runtime_argv("claude"), "allowlisted argv untouched ahead of the mint"
    assert argv[-2] == "--session-id"
    assert _uuidlib.UUID(argv[-1]).version == 4
    assert capture_spawn["cwd"] == "/some/worktree"
    rec = psr.lookup(res["pane_id"])
    assert rec is not None and rec["cli"] == "claude"
    assert rec["session_uuid"] == argv[-1]
    assert rec["requested_source"] == rec["effective_source"] == "provider"
    assert rec["cwd"] == "/some/worktree"


def test_crew_local_jail_never_consults_the_provider_plan(tmp_path, monkeypatch, capture_spawn):
    """The jailed branch is untouched: no plan call, no --session-id, no registry record."""
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "s.yaml"))
    from operator_settings import store as _settings
    _settings.save({"chat_history": {"transcript_source": "provider"}})
    called = []
    monkeypatch.setattr(actions, "_provider_spawn_plan", lambda *a, **k: called.append(a) or None)
    box = tmp_path / "box"; box.mkdir()
    monkeypatch.setattr(config, "ARENA_CGROUP", False)
    res = actions.spawn_crew_agent("local", "/some/worktree", box=str(box), crew_id="ha_s_b_prov")
    assert res["ok"], res
    assert called == []
    assert "--session-id" not in capture_spawn["argv"]


def test_crew_spawn_declares_orchestrator_prompt_authority(capture_spawn, tmp_path, monkeypatch):
    """The crew seam stamps the record; the `+` button never does (provider_coordinator
    takes the provider's own prompt record as the user turn only for a stamped pane)."""
    from chat_history import provider_session_registry as psr
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "s.yaml"))
    from operator_settings import store as _settings
    _settings.save({"chat_history": {"transcript_source": "provider"}})
    crew = actions.spawn_crew_agent("claude", "/some/worktree")
    assert psr.lookup(crew["pane_id"])["prompt_authority"] == "orchestrator"
