"""Settings → Agent spawn commands: per-CLI spawn-argv overrides (train card).

Pins the card's contracts:
  * resolver — override respected / absent falls back / shlex error refused (old value
    kept) / reset returns the default;
  * the THREE consumer seams spawn with an override — the interactive + button
    (``actions.spawn_agent_pane``), the crew seam (``actions.spawn_crew_agent`` /
    ``config.crew_runtime_argv``) and the conveyor's spawn (``DryRunTransport``) —
    monkeypatched capture, no real CLIs;
  * crew and crew train read the SAME autonomous entry — one override changes both;
  * API round-trip — POST /api/settings persists ONLY overridden entries, GET shows
    effective + default, reset removes the key;
  * defaults pin — with an empty settings store, all 8 CLIs × 2 lanes resolve
    byte-identical to the AGENT_ARGV / CREW_RUNTIMES tables (and a quoted path with
    spaces survives the round trip).
"""
from __future__ import annotations

import asyncio
import importlib

import pytest
import yaml

from conveyor_engine import panes
from observatory import actions, config
from operator_settings import store


@pytest.fixture()
def settings_file(tmp_path, monkeypatch):
    """Point the operator-settings store at an empty tmp file (absent == all defaults)."""
    path = tmp_path / "operator_settings.yaml"
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(path))
    return path


@pytest.fixture()
def capture_spawn(monkeypatch):
    """Capture the (argv, cwd, env, label) handed to the ptyd transport, without spawning."""
    seen = {}

    def fake_spawn(argv, cwd, env=None, label=None, cols=120, rows=34):
        seen.update(argv=list(argv), cwd=cwd, env=dict(env or {}), label=label)
        return {"id": "fake-sid"}

    monkeypatch.setattr(actions.ptyd_client, "spawn", fake_spawn)
    return seen


def _resolved(kind: str, name: str) -> list:
    """Expected RESOLVED argv with no override: the table entry through resolve_agent_bin."""
    table = config.AGENT_ARGV if kind == "interactive" else config.CREW_RUNTIMES
    argv = list(table[name])
    return [config.resolve_agent_bin(argv[0], runtime=name), *argv[1:]]


# ---- defaults pin: empty store ⇒ byte-identical to the config tables ------------------

def test_defaults_pin_all_agents_both_lanes(settings_file):
    for name in store.SPAWN_COMMAND_AGENTS:
        assert name in config.AGENT_ARGV, f"{name} missing from AGENT_ARGV"
        assert name in config.CREW_RUNTIMES, f"{name} missing from CREW_RUNTIMES"
        # the declared resolver (UI prefill / dry-run) …
        assert config.spawn_argv("interactive", name) == list(config.AGENT_ARGV[name])
        assert config.spawn_argv("autonomous", name) == list(config.CREW_RUNTIMES[name])
        assert store.spawn_argv("interactive", name) == list(config.AGENT_ARGV[name])
        assert store.spawn_argv("autonomous", name) == list(config.CREW_RUNTIMES[name])
        # … and the two RESOLVED exec seams …
        assert config.agent_argv(name) == _resolved("interactive", name)
        assert config.crew_runtime_argv(name) == _resolved("autonomous", name)
        # … and the conveyor's dry-run spawn record.
        transport = panes.DryRunTransport()
        transport.spawn(role="coder", runtime=name, cwd="/some/worktree")
        assert transport.records[0]["argv"] == list(config.CREW_RUNTIMES[name])


def test_shells_and_local_runtime_not_flag_surfaces(settings_file):
    # The shell entries and the `local` wavefront runtime take NO override — the store
    # refuses them, and their spawn resolution is byte-identical to the tables.
    for surface in ("bash", "python", "top", "vim"):
        assert config.agent_argv(surface) == _resolved("interactive", surface)
        with pytest.raises(ValueError):
            store.save_spawn_command("interactive", surface, "anything --x")
    assert config.crew_runtime_argv("local") == _resolved("autonomous", "local")
    with pytest.raises(ValueError):
        store.save_spawn_command("autonomous", "local", "wavefront --headless --yes")
    with pytest.raises(ValueError):
        store.save_spawn_command("interactive", "gemini", "gemini")
    with pytest.raises(ValueError):
        store.save_spawn_command("nope", "claude", "claude")


def test_no_override_spawn_byte_identical(settings_file, capture_spawn):
    res = actions.spawn_agent_pane("codex", cwd="/some/worktree")
    assert res["ok"], res
    assert capture_spawn["argv"] == _resolved("interactive", "codex")
    assert capture_spawn["env"] == actions._agent_env()   # env path untouched
    res = actions.spawn_crew_agent("codex", "/some/worktree")
    assert res["ok"], res
    assert capture_spawn["argv"] == _resolved("autonomous", "codex")
    assert capture_spawn["env"] == actions._agent_env()


# ---- resolver: override respected / absent falls back / refused / reset ---------------

def test_override_respected_and_absent_falls_back(settings_file):
    store.save_spawn_command("interactive", "claude", "claude --permission-mode acceptEdits")
    assert store.spawn_command_override_argv("interactive", "claude") == [
        "claude", "--permission-mode", "acceptEdits"]
    assert store.spawn_argv("interactive", "claude") == [
        "claude", "--permission-mode", "acceptEdits"]
    # a lane/agent WITHOUT an override still falls back to the code default
    assert store.spawn_command_override_argv("autonomous", "claude") == []
    assert store.spawn_argv("autonomous", "claude") == list(config.CREW_RUNTIMES["claude"])
    assert store.spawn_argv("interactive", "kimi") == list(config.AGENT_ARGV["kimi"])


def test_invalid_override_refused_and_old_value_kept(settings_file):
    store.save_spawn_command("interactive", "kimi", "kimi --auto")
    for bad in ("", "   ", "kimi --unclosed'", "''"):
        with pytest.raises(ValueError):
            store.save_spawn_command("interactive", "kimi", bad)
        # the refused write changed NOTHING — the previous override survives
        assert store.spawn_command_override_argv("interactive", "kimi") == ["kimi", "--auto"]
    with pytest.raises(ValueError):
        store.save_spawn_command("interactive", "kimi", 123)  # non-string


def test_reset_returns_default(settings_file):
    store.save_spawn_command("autonomous", "kimi", "kimi --auto --experimental")
    assert config.crew_runtime_argv("kimi")[1:] == ["--auto", "--experimental"]
    view = store.reset_spawn_command("autonomous", "kimi")
    assert view["autonomous"]["kimi"]["overridden"] is False
    assert store.spawn_command_override_argv("autonomous", "kimi") == []
    assert config.crew_runtime_argv("kimi") == _resolved("autonomous", "kimi")


def test_quoted_path_with_spaces_round_trips(settings_file):
    cmd = '"/opt/my cli/claude wrapper" --note "arg with spaces"'
    view = store.save_spawn_command("autonomous", "claude", cmd)
    row = view["autonomous"]["claude"]
    assert row["effective"] == cmd
    assert row["default"] == "claude --dangerously-skip-permissions"
    assert row["overridden"] is True
    assert row["bin_differs"] is True       # wrapper basename differs from `claude`
    parsed = ["/opt/my cli/claude wrapper", "--note", "arg with spaces"]
    assert store.spawn_command_override_argv("autonomous", "claude") == parsed
    assert store.spawn_argv("autonomous", "claude") == parsed
    assert config.spawn_argv("autonomous", "claude") == parsed


def test_effective_view_shape_and_bin_differs(settings_file):
    view = store.effective_spawn_commands()
    assert set(view) == {"interactive", "autonomous"}
    for lane in view.values():
        assert list(lane) == list(store.SPAWN_COMMAND_AGENTS)
        for row in lane.values():
            assert set(row) == {"effective", "default", "overridden", "bin_differs"}
            assert row["overridden"] is False and row["bin_differs"] is False
            assert row["effective"] == row["default"]
    # a full path to the SAME binary name warns NOT; a renamed wrapper warns
    store.save_spawn_command("interactive", "claude", "/usr/local/bin/claude --x")
    assert store.effective_spawn_commands()["interactive"]["claude"]["bin_differs"] is False
    store.save_spawn_command("interactive", "claude", "/usr/local/bin/claude-safe --x")
    assert store.effective_spawn_commands()["interactive"]["claude"]["bin_differs"] is True


# ---- the three consumer seams spawn with an override -----------------------------------

def test_interactive_button_spawn_uses_override(settings_file, capture_spawn):
    store.save_spawn_command("interactive", "claude", "claude --permission-mode acceptEdits")
    res = actions.spawn_agent_pane("claude", cwd="/some/worktree")
    assert res["ok"], res
    assert capture_spawn["argv"] == [
        config.resolve_agent_bin("claude", runtime="claude"),
        "--permission-mode", "acceptEdits"]
    assert capture_spawn["env"] == actions._agent_env()   # overrides change ARGV only


def test_crew_and_crew_train_share_one_autonomous_override(settings_file, capture_spawn):
    """ONE autonomous override must change BOTH the crew spawn and the conveyor (crew
    train) spawn — the two engines can never drift onto different argvs."""
    store.save_spawn_command(
        "autonomous", "claude", "claude --dangerously-skip-permissions --custom-flag")
    # the CREW spawn seam …
    res = actions.spawn_crew_agent("claude", "/some/worktree")
    assert res["ok"], res
    assert capture_spawn["argv"] == [
        config.resolve_agent_bin("claude", runtime="claude"),
        "--dangerously-skip-permissions", "--custom-flag"]
    assert config.crew_runtime_argv("claude")[1:] == [
        "--dangerously-skip-permissions", "--custom-flag"]
    # … and the CONVEYOR (crew train) spawn see the SAME entry (declared form for dry-run)
    transport = panes.DryRunTransport()
    transport.spawn(role="coder", runtime="claude", cwd="/some/worktree")
    rec = [r for r in transport.records if r["kind"] == "spawn"][0]
    assert rec["argv"] == ["claude", "--dangerously-skip-permissions", "--custom-flag"]
    assert rec["argv"][1:] == capture_spawn["argv"][1:]


# ---- API round-trip ---------------------------------------------------------------------

def _app():
    return importlib.import_module("app")


def _request(method, path, json=None):
    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")
    appmod = _app()

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.request(method, path, json=json)

    return asyncio.run(_go())


def test_api_round_trip(settings_file):
    r = _request("POST", "/api/settings", json={
        "spawn_command": {"kind": "interactive", "name": "claude",
                          "command": "claude --permission-mode acceptEdits"}})
    assert r.status_code == 200, r.text
    # the YAML holds ONLY the overridden entry — no other agent, no other lane
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    assert raw["spawn_commands"] == {
        "interactive": {"claude": "claude --permission-mode acceptEdits"}}

    g = _request("GET", "/api/settings")
    assert g.status_code == 200, g.text
    rows = g.json()["spawn_commands"]
    assert rows["interactive"]["claude"] == {
        "effective": "claude --permission-mode acceptEdits",
        "default": "claude",
        "overridden": True,
        "bin_differs": False,
    }
    # untouched rows still show the code default as both effective and default
    assert rows["interactive"]["kimi"] == {
        "effective": "kimi --auto", "default": "kimi --auto",
        "overridden": False, "bin_differs": False,
    }
    assert rows["autonomous"]["claude"]["effective"] == "claude --dangerously-skip-permissions"

    r = _request("POST", "/api/settings", json={
        "spawn_command": {"kind": "interactive", "name": "claude", "reset": True}})
    assert r.status_code == 200, r.text
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    assert raw["spawn_commands"] == {}     # reset removed the key
    g = _request("GET", "/api/settings")
    assert g.json()["spawn_commands"]["interactive"]["claude"]["overridden"] is False


def test_api_invalid_command_400_and_keeps_old_value(settings_file):
    r = _request("POST", "/api/settings", json={
        "spawn_command": {"kind": "interactive", "name": "claude", "command": "claude --ok"}})
    assert r.status_code == 200, r.text
    r = _request("POST", "/api/settings", json={
        "spawn_command": {"kind": "interactive", "name": "claude",
                          "command": "claude --unclosed'"}})
    assert r.status_code == 400, r.text
    assert r.json()["ok"] is False and r.json()["error"]
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    assert raw["spawn_commands"]["interactive"]["claude"] == "claude --ok"
    # an unknown agent is a 400 too, and writes nothing new
    r = _request("POST", "/api/settings", json={
        "spawn_command": {"kind": "autonomous", "name": "local", "command": "wavefront --yes"}})
    assert r.status_code == 400, r.text
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    assert "local" not in raw["spawn_commands"].get("autonomous", {})
