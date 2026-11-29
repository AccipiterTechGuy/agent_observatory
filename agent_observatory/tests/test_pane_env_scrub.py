"""
The observatory must not ship the SUITE's own service env into a pane it spawns.

`actions._agent_env()` hands the spawner's `os.environ` to ptyd — and this process is
started by start_suite.sh, which exports the LIVE ports into it (PTYD_PORT=8032,
PTYD_BASE, OBSERVATORY_PORT=8031, VTT_PORT, STT_PORT). So every pane was born holding
production's ports as its defaults: a crew agent started a throwaway ptyd inside its
pane, that daemon read the inherited PTYD_PORT=8032, bound PRODUCTION's port, and its
teardown killed the real daemon (2026-07-13, run 0014).

ptyd enforces the same rule for every caller at its spawn endpoint (see
pty_terminal/tests/test_pane_env_scrub.py); these tests pin the OBSERVATORY side — the
payload never carries them in the first place, on EVERY spawn path.

Monkeypatches only the transport (`ptyd_client.spawn`), like test_ha_s_b.py does.
"""
from __future__ import annotations

import os

import pytest

from observatory import actions, config

# What start_suite.sh / restart_ptyd.sh really export into this process.
SUITE_SERVICE_ENV = {
    "PTYD_PORT": "8032",
    "PTYD_BASE": "http://127.0.0.1:8032",
    "PTYD_WS_BASE": "ws://127.0.0.1:8032",
    "PTYD_HOST": "127.0.0.1",
    "PTYD_MAX_SESSIONS": "32",
    "OBSERVATORY_PORT": "8031",
    "OBSERVATORY_HOST": "127.0.0.1",
    "VTT_PORT": "8077",
    "STT_PORT": "8078",
    # …plus the LIVE data stores .suite.local.env exports (a worktree pane must not read
    # or write production's audit/briefing dirs any more than it may bind its port).
    "OBSERVATORY_AUDIT_ROOT": "/home/user/agent_early_build/audit",
    "OBSERVATORY_SESSIONS_DIR": "/home/user/agent_early_build/audit/sessions",
    "OBSERVATORY_CREW_BRIEFINGS_DIR": "/home/user/agent_early_build/crew_briefings",
}
# A pane is still a WORKSPACE: these must survive (PATH carries the nvm bootstrap the
# codex/opencode spawns depend on; ANTHROPIC_* is the agent CLI's own auth).
PANE_MUST_KEEP = {
    "ANTHROPIC_API_KEY": "sk-ant-test",
    "CLAUDE_CONFIG_DIR": "/home/user/.claude",
}


def _home_var() -> str:
    """The variable a pane's tools find the user's home by: ``HOME`` on Linux/macOS,
    ``USERPROFILE`` on Windows (whose own ``expanduser`` ignores HOME, and which sets no HOME
    unless a POSIX layer such as Git Bash adds one)."""
    from observatory.platform import current_os
    return "USERPROFILE" if current_os() == "windows" else "HOME"


def _assert_still_a_workspace(env) -> None:
    """What the scrub guarantees on EVERY OS: the user's home variable and the whole PATH
    (``os.pathsep``-separated: ``;`` on Windows, where entries hold ``C:\\`` drive colons) ride
    into the pane unchanged — the service vars are the only thing taken out."""
    home = _home_var()
    assert env.get(home) and env[home] == os.environ[home], f"{home} must survive"
    assert env.get("PATH") and env["PATH"] == os.environ["PATH"]      # nvm bootstrap intact
    assert env["PATH"].split(os.pathsep) == os.environ["PATH"].split(os.pathsep)


@pytest.fixture()
def suite_env(monkeypatch):
    """Make this process look like one started by start_suite.sh."""
    for k, v in {**SUITE_SERVICE_ENV, **PANE_MUST_KEEP}.items():
        monkeypatch.setenv(k, v)
    # Not vacuous: the leak really is in the env we're about to copy from.
    assert os.environ["PTYD_PORT"] == "8032"
    # …and the kimi self-update tests below are not vacuous either: every pane this suite runs
    # in was spawned by the observatory, so the AMBIENT env already carries the off-switch pair —
    # an assertion against dict(os.environ) would pass with the production setdefault DELETED.
    # Clear both so a passing test proves _agent_env() SUPPLIED them.
    monkeypatch.delenv("KIMI_CODE_NO_AUTO_UPDATE", raising=False)
    monkeypatch.delenv("KIMI_CLI_NO_AUTO_UPDATE", raising=False)
    assert "KIMI_CODE_NO_AUTO_UPDATE" not in os.environ
    assert "KIMI_CLI_NO_AUTO_UPDATE" not in os.environ
    return None


@pytest.fixture()
def capture_spawn(monkeypatch):
    """Capture the env handed to the ptyd transport, without spawning anything."""
    seen: dict = {}

    def fake_spawn(argv, cwd, env=None, label=None, cols=120, rows=34,
                   transcript_path=None):
        seen.update(argv=argv, cwd=cwd, env=env or {}, label=label)
        return {"id": "sess-test"}

    monkeypatch.setattr(actions.ptyd_client, "spawn", fake_spawn)
    return seen


def test_agent_env_drops_the_suite_service_vars(suite_env):
    env = actions._agent_env()
    for k in SUITE_SERVICE_ENV:
        assert k not in env, f"{k} would ride into the pane"
    # …and the pane is still a usable workspace.
    for k, v in PANE_MUST_KEEP.items():
        assert env[k] == v, f"{k} must survive — it is not a service port"
    _assert_still_a_workspace(env)
    assert env["TERM"] == "xterm-256color"


def test_agent_env_still_strips_the_claude_nesting_markers(suite_env, monkeypatch):
    """The older inherited-env fix (2026-06-12) must not regress."""
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "ancestor-session")
    env = actions._agent_env()
    assert "CLAUDECODE" not in env and "CLAUDE_CODE_SESSION_ID" not in env


@pytest.mark.parametrize("spawn", [
    lambda: actions.spawn_agent_pane("claude"),
    lambda: actions.spawn_crew_agent("claude", "/tmp"),
    lambda: actions.spawn_crew_agent("codex", "/tmp"),
    lambda: actions.spawn_local_agent(sorted(config.LOCAL_AGENT_VARIANTS)[0], "/tmp"),
    lambda: actions.spawn_local_lab_agent("some-model.gguf", "/tmp"),
    lambda: actions.spawn_shell_pane(),
])
def test_no_spawn_path_ships_service_env_to_ptyd(spawn, suite_env, capture_spawn):
    """EVERY pane-spawning path: the payload ptyd receives carries no service vars."""
    res = spawn()
    assert res["ok"], res
    env = capture_spawn["env"]
    leaked = sorted(k for k in env if config.is_pane_scrubbed_env_key(k))
    assert leaked == [], f"spawn payload leaked the suite's service env: {leaked}"
    _assert_still_a_workspace(env)


def test_wavefront_jail_env_has_no_service_vars(suite_env):
    """The jailed soldier's allowlist env, too (it is built independently)."""
    from crew import arena
    env = arena.wavefront_jail_env()
    leaked = sorted(k for k in env if config.is_pane_scrubbed_env_key(k))
    assert leaked == [], f"jail env leaked the suite's service env: {leaked}"


def test_in_pane_tooling_still_finds_the_suite_without_the_env(monkeypatch):
    """The scrub costs the in-pane tooling NOTHING: with the vars absent, crewctl and
    trainctl (which `bin/<role>` execs) still resolve the suite's real address. That is
    why they don't need the blanket inheritance — they carry the default themselves."""
    import importlib

    for var in ("OBSERVATORY_PORT", "OBSERVATORY_HOST", "CREWCTL_BASE", "TRAINCTL_BASE"):
        monkeypatch.delenv(var, raising=False)
    crew_cli = importlib.import_module("crew.cli")
    train_cli = importlib.import_module("train_cli")
    # V2 defaults: after scrub, control clients still resolve to this checkout's suite.
    assert crew_cli._base_url() == "http://127.0.0.1:8131"
    assert train_cli._base_url() == "http://127.0.0.1:8131"


def test_ptyd_client_defaults_to_the_suite_daemon_without_env():
    """config.PTYD_BASE is resolved at IMPORT, so prove the no-env default in a fresh
    interpreter with the whole service env stripped: it still points at suite ptyd."""
    import subprocess
    import sys
    from pathlib import Path

    pkg_root = Path(__file__).resolve().parent.parent
    env = {k: v for k, v in os.environ.items()
           if not config.is_pane_scrubbed_env_key(k)}     # a scrubbed pane's env
    out = subprocess.run(
        [sys.executable, "-c",
         "from observatory import config; print(config.PTYD_BASE)"],
        cwd=str(pkg_root), env=env, capture_output=True, text=True, timeout=60,
     encoding="utf-8")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "http://127.0.0.1:8132", out.stdout


def test_agent_env_strips_terminal_colour_poison(monkeypatch):
    """An obs (re)started from inside an agent pane inherits the agent tool-shell's NO_COLOR=1 /
    TERM=dumb (kimi SU deploy-restart, live 2026-07-24) — every pane then spawned rendered
    colourless in the live grid. The pane env seam must curate colour exactly like it curates the
    claude nesting markers: NO_COLOR (and its cousins) never reach a spawned CLI, and TERM is
    always the grid's xterm-256color."""
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("CLICOLOR_FORCE", "0")
    monkeypatch.setenv("FORCE_COLOR", "0")
    monkeypatch.setenv("TERM", "dumb")
    env = actions._agent_env()
    for poison in ("NO_COLOR", "CLICOLOR", "CLICOLOR_FORCE", "FORCE_COLOR"):
        assert poison not in env
    assert env["TERM"] == "xterm-256color"


def test_agent_env_disables_kimi_boot_self_update(suite_env):
    """Kimi Code (~/.kimi-code/bin/kimi) self-updated DURING a pane spawn (0.40.1 → 0.41.0,
    Space Hub run 2026-09-05_0002): the pane painted the updater and never reached a composer.
    `strings` on 0.41.0 shows isAutoUpdateDisabledByEnv reads KIMI_CODE_NO_AUTO_UPDATE with
    KIMI_CLI_NO_AUTO_UPDATE as the legacy alias — the pane env must carry BOTH."""
    env = actions._agent_env()
    assert env["KIMI_CODE_NO_AUTO_UPDATE"] == "1"
    assert env["KIMI_CLI_NO_AUTO_UPDATE"] == "1"


def test_agent_env_kimi_update_switches_are_setdefault(suite_env, monkeypatch):
    """An operator export still wins: the off-switches fill a blank, never overwrite."""
    monkeypatch.setenv("KIMI_CODE_NO_AUTO_UPDATE", "0")
    monkeypatch.setenv("KIMI_CLI_NO_AUTO_UPDATE", "0")
    env = actions._agent_env()
    assert env["KIMI_CODE_NO_AUTO_UPDATE"] == "0"
    assert env["KIMI_CLI_NO_AUTO_UPDATE"] == "0"


@pytest.mark.parametrize("spawn", [
    lambda: actions.spawn_agent_pane("kimi"),
    lambda: actions.spawn_crew_agent("kimi", "/tmp"),
])
def test_every_kimi_spawn_path_carries_the_update_off_switches(spawn, suite_env, capture_spawn):
    """Interactive AND autonomous kimi spawns: the payload ptyd receives carries the env pair."""
    res = spawn()
    assert res["ok"], res
    env = capture_spawn["env"]
    assert env.get("KIMI_CODE_NO_AUTO_UPDATE") == "1"
    assert env.get("KIMI_CLI_NO_AUTO_UPDATE") == "1"
