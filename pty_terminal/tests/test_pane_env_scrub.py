"""
A pane must NOT inherit the SUITE's service env (PTYD_PORT, OBSERVATORY_PORT, …).

The leak: start_suite.sh exports the live ports into every process it starts, so ptyd's
callers (the observatory hands us its whole os.environ) shipped PTYD_PORT=8032 /
PTYD_BASE / OBSERVATORY_PORT=8031 / VTT_PORT / STT_PORT into every pane. A crew agent
then started a "throwaway" ptyd inside its pane; that daemon read the inherited
PTYD_PORT=8032, tried to bind PRODUCTION's port, and its teardown killed the production
daemon (2026-07-13, run 0014 — the third ptyd kill of that night).

The fix is enforced at the ONE endpoint every pane is born through (POST /sessions),
AFTER the caller's env is merged, so no caller can plant them. These tests drive that
real endpoint and read the CHILD's own `env` output — not just the helper — and each
first shows the leaky input actually leaking, so nothing can pass vacuously.

Run: ./.venv/bin/python tests/test_pane_env_scrub.py   (or via pytest)
"""
import base64
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi.testclient import TestClient  # noqa: E402

from ptyd import daemon  # noqa: E402

# Exactly what start_suite.sh / restart_ptyd.sh export into the suite's processes —
# i.e. what a caller's os.environ really carries (see the live incident above).
SUITE_SERVICE_ENV = {
    "PTYD_PORT": "8032",
    "PTYD_BASE": "http://127.0.0.1:8032",
    "PTYD_HOST": "127.0.0.1",
    "PTYD_MAX_SESSIONS": "32",
    "OBSERVATORY_PORT": "8031",
    "VTT_PORT": "8077",
    "STT_PORT": "8078",
    # …and the data stores the launcher's .suite.local.env exports: production's audit +
    # briefing dirs. A worktree pane must not read or write those either.
    "OBSERVATORY_AUDIT_ROOT": "/home/user/agent_early_build/audit",
    "OBSERVATORY_SESSIONS_DIR": "/home/user/agent_early_build/audit/sessions",
    "OBSERVATORY_CREW_BRIEFINGS_DIR": "/home/user/agent_early_build/crew_briefings",
}
# The pane still has to be a usable workspace: these must SURVIVE the scrub. PATH carries
# the nvm bootstrap that the codex/opencode spawns depend on; ANTHROPIC_* is the agent
# CLI's own auth (the CLI would be dead without it).
PANE_MUST_KEEP = {
    "ANTHROPIC_API_KEY": "sk-ant-test",
    "CLAUDE_CONFIG_DIR": "/home/user/.claude",
}

# One shell that prints its own leaked vars, then a sentinel we can wait for.
_DUMP_ARGV = [
    "/bin/sh", "-c",
    "env | grep -E '^(PTYD_|OBSERVATORY_|VTT_|STT_|WEB_)' | sort; echo __DUMP_END__",
]


def _child_env_dump(client, env: dict) -> str:
    """Spawn a real PTY child through POST /sessions and return what IT saw in its env."""
    r = client.post("/sessions", json={"argv": _DUMP_ARGV, "cwd": "/tmp", "env": env})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    try:
        for _ in range(100):                      # the child prints and exits in ms
            time.sleep(0.05)
            snap = client.get(f"/sessions/{sid}/snapshot", params={"encoding": "b64"})
            assert snap.status_code == 200, snap.text
            out = base64.b64decode(snap.json()["bytes"]).decode("utf-8", "replace")
            if "__DUMP_END__" in out:
                return out
        raise AssertionError(f"child never finished its env dump; saw: {out!r}")
    finally:
        client.delete(f"/sessions/{sid}", params={"force": 1})


def test_spawned_pane_env_has_no_suite_service_vars():
    """THE test: the child process's OWN env carries none of the suite's service vars."""
    leaky = {**SUITE_SERVICE_ENV, **PANE_MUST_KEEP}

    # Not vacuous: the payload really is leaky, and the OLD assembly (base + caller
    # env, no scrub) really did hand these to the child.
    old_env = daemon._base_env()
    old_env.update(leaky)
    assert old_env["PTYD_PORT"] == "8032", "the pre-fix assembly should carry the leak"
    assert old_env["OBSERVATORY_PORT"] == "8031"

    with TestClient(daemon.app) as client:
        dump = _child_env_dump(client, leaky)

    # The child grepped its own env for PTYD_/OBSERVATORY_/VTT_/STT_/WEB_ — this is the
    # card's acceptance grep, and it must come back EMPTY. (The PTY echoes the command
    # line back in cooked mode, so drop the line carrying the grep pattern itself.)
    leaked = [
        ln for ln in dump.splitlines()
        if "=" in ln and not ln.lstrip().startswith(("env |", "$"))
        and "grep -E" not in ln
        and ln.split("=", 1)[0].strip().isidentifier()
    ]
    assert leaked == [], f"pane inherited the suite's service env: {leaked}"


def test_scrub_drops_every_service_var_and_keeps_the_workspace():
    """The helper itself: every service var out, a usable shell env in."""
    env = {**daemon._base_env(), **SUITE_SERVICE_ENV, **PANE_MUST_KEEP,
           "TERM": "xterm-256color", "PTYD_WS_BASE": "ws://127.0.0.1:8032",
           "PTYD_WRITE_DEADLINE": "10", "WEB_PORT": "8021",
           "STT_SIDECAR_URL": "http://127.0.0.1:8078"}
    assert set(SUITE_SERVICE_ENV) <= set(env)              # the input really is leaky

    out = daemon.scrub_service_env(env)

    for k in (*SUITE_SERVICE_ENV, "PTYD_WS_BASE", "PTYD_WRITE_DEADLINE", "WEB_PORT",
              "STT_SIDECAR_URL"):
        assert k not in out, f"{k} survived the scrub"
    for k in ("PATH", "HOME", "TERM", *PANE_MUST_KEEP):
        assert out.get(k) == env[k], f"{k} must survive — a pane is still a workspace"
    assert env["PTYD_PORT"] == "8032", "scrub must not mutate the caller's dict"


def test_is_service_env_key_classifies_the_families():
    """The suite's own service env (ports AND data stores) goes; the workspace stays."""
    for k in ("PTYD_PORT", "PTYD_BASE", "PTYD_HOST", "PTYD_MAX_SESSIONS", "PTYD_DETACH",
              "OBSERVATORY_PORT", "OBSERVATORY_HOST", "OBSERVATORY_AUDIT_ROOT",
              "OBSERVATORY_SESSIONS_DIR", "OBSERVATORY_CREW_BRIEFINGS_DIR",
              "OBSERVATORY_TRAIN_DIR", "VTT_PORT", "STT_PORT", "WEB_URL",
              "CHATTERBOX_PORT", "CHATTERBOX_HOST", "CHATTERBOX_URL"):
        assert daemon.is_service_env_key(k), f"{k} should be scrubbed"
    for k in ("PATH", "HOME", "TERM", "LANG", "SHELL", "USER", "ANTHROPIC_API_KEY",
              "ANTHROPIC_BASE_URL", "OPENAI_API_KEY", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        assert not daemon.is_service_env_key(k), f"{k} must NOT be scrubbed"


def test_the_daemon_and_the_observatory_scrub_the_same_families():
    """The two lists must stay in step (observatory/config.py says so)."""
    import ast
    src = (Path(__file__).resolve().parents[2] / "agent_observatory" / "observatory"
           / "config.py").read_text(encoding="utf-8")
    obs = next(ast.literal_eval(n.value) for n in ast.parse(src).body
               if isinstance(n, ast.Assign) and any(getattr(t, "id", "") ==
                                                    "PANE_SCRUB_ENV_PREFIXES" for t in n.targets))
    assert set(obs) == set(daemon._SERVICE_ENV_PREFIXES)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("ok:", fn.__name__)
    print("ALL PANE-ENV-SCRUB TESTS PASSED")
