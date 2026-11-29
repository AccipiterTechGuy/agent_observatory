"""HA-T-0.9 — ``spawn_wavefront_pane()`` + WAVEFRONT_* config: a clean, provenance-clean spawn variant.

Per BUILD_PLAN HA-0.9 / 07 §3c-d, against the REAL observatory + REAL ptyd:

  * ``spawn_wavefront_pane("<model>")`` returns ``{ok: True}`` with a ``pane_id`` that appears in
    ``ptyd_client.list_sessions()``;
  * the pane's LABEL is the MODEL NAME (never "wavefront" generically, never "claude");
  * the spawn env carries ``WAVEFRONT_MODEL_BASE_URL`` and has **no** ``ANTHROPIC_*`` key (no LiteLLM hop,
    no claude binary) — the clean local-only path;
  * the observatory startup AST self-check still PASSES with the new function in ``actions.py`` (the
    already-spawn-allowlisted write surface) — no forbidden mutation was introduced.

The wavefront binary is on the venv's PATH (we prepend it for the spawn), so the soldier really execs.
Skips cleanly if ptyd is down. No mocks: real ptyd session, real actions.py, real AST scan.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

# …/.venv/bin (where the `wavefront` console script is installed). Use sys.executable's parent
# WITHOUT resolving the symlink — the venv python is a symlink to the system python, so
# .resolve() would point at /usr/bin, not the venv bin.
_VENV_BIN = Path(sys.executable).parent


def _child_environ(pid: int) -> dict:
    """The REAL environment of a running child, read from /proc (no mock). {} if gone."""
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes().decode("utf-8", "replace")
    except OSError:
        return {}
    return dict(p.split("=", 1) for p in raw.split("\0") if "=" in p)


@pytest.fixture
def wavefront_on_path():
    """Ensure the `wavefront` console script is resolvable by a ptyd-spawned child (execvpe uses the
    spawn env's PATH; the binary lives in this venv's bin)."""
    prev = os.environ.get("PATH", "")
    if str(_VENV_BIN) not in prev.split(os.pathsep):
        os.environ["PATH"] = str(_VENV_BIN) + os.pathsep + prev
    yield
    os.environ["PATH"] = prev


def test_ha_t_0_9_spawn_wavefront_pane_clean_env_and_label(require_wavefront_binary, require_ptyd,
                                                            wavefront_on_path):
    ptyd_client = require_ptyd
    from observatory import actions  # the allowlisted write surface (real)

    model_label = "qwen3-coder"
    env = actions.spawn_wavefront_pane(model_label)
    assert env.get("ok") is True, env
    sid = env["pane_id"]
    try:
        # the pane is a REAL ptyd session.
        sids = {s.get("id") for s in ptyd_client.list_sessions()}
        assert sid in sids, f"{sid} not in live ptyd sessions"

        # LABEL is the MODEL NAME — never "wavefront" generically, never "claude".
        sess = ptyd_client.get_session(sid) or {}
        assert sess.get("label") == model_label, sess.get("label")
        assert env["label"] == model_label and env["model"] == model_label
        assert sess.get("label") not in ("wavefront", "claude")
        # argv is the fixed WAVEFRONT_ARGV allowlist (no claude binary).
        assert list(sess.get("argv") or [])[0] == "wavefront"
        assert "claude" not in (sess.get("argv") or [])

        # the REAL child env (read from /proc, not the redacted session record) is the clean
        # local-only path. /proc/<pid>/environ is available the instant the child execs (before the
        # banner prints), so read it as soon as the child is alive — robust under model-startup latency.
        childenv = {}
        for _ in range(30):
            if (ptyd_client.get_session(sid) or {}).get("alive"):
                childenv = _child_environ(sess.get("pid"))
                if childenv:
                    break
            time.sleep(0.5)
        assert childenv, "could not read the live child's /proc environ"

        # the soldier really execs (the banner shows the MODEL NAME, not "wavefront"/"claude"). The banner
        # prints after wavefront probes the (possibly busy) model — poll generously, never a fixed sleep.
        banner_seen = False
        for _ in range(40):
            if model_label in ptyd_client.snapshot(sid, render="strip"):
                banner_seen = True
                break
            time.sleep(0.5)
        assert banner_seen, ptyd_client.snapshot(sid, render="strip")[-200:]

        # WAVEFRONT_MODEL_BASE_URL present, WAVEFRONT_MODEL set, and NO ANTHROPIC_* key.
        assert childenv.get("WAVEFRONT_MODEL_BASE_URL", "").endswith("/v1"), childenv.get("WAVEFRONT_MODEL_BASE_URL")
        assert childenv.get("WAVEFRONT_MODEL") == model_label
        anthropic = [k for k in childenv if k.startswith("ANTHROPIC_")]
        assert not anthropic, anthropic
        # NO_COLOR never reaches the soldier: inherited from the daemon's shell it would make rich
        # strip every SGR but bold, de-branding the pane the grid renders (BRAND v3). Asserted on the
        # REAL child's /proc environ, so it holds even when the SUITE RUNNER itself exports it.
        assert "NO_COLOR" not in childenv, "NO_COLOR leaked into the pane — its colours are stripped"
    finally:
        ptyd_client.kill(sid, force=True)
        time.sleep(0.2)


def test_ha_t_0_9_observatory_self_check_still_passes():
    """The new spawn_wavefront_pane lives in the spawn-allowlisted actions.py — the read-only AST
    self-check (app._self_check_sources) must still find ZERO forbidden mutation in the package.

    The REAL self-check is run in the observatory's OWN venv (it imports fastapi, which the lean
    holo_army venv deliberately lacks) so we exercise the actual shipped guard, not a copy.
    """
    import subprocess

    obs_root = Path(__file__).resolve().parents[2] / "agent_observatory"
    obs_py = obs_root / ".venv" / "bin" / "python"
    if not obs_py.exists():
        pytest.skip("observatory venv not present — cannot run the real AST self-check")

    code = (
        "import sys; sys.path.insert(0, '.'); import app; "
        "from pathlib import Path; app._self_check_sources(Path(app.__file__).resolve().parent); "
        "print('SELFCHECK_OK')"
    )
    r = subprocess.run([str(obs_py), "-c", code], cwd=str(obs_root),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "SELFCHECK_OK" in r.stdout, \
        f"self-check FAILED:\nstdout={r.stdout}\nstderr={r.stderr}"


def test_ha_t_0_9_wavefront_config_is_local_only():
    """WAVEFRONT_* config points only at the local endpoint; no Anthropic anywhere."""
    from observatory import config

    # P1: the UI "+ Local LLM" button spawns the INTERACTIVE soldier (banner + prompt) — WAVEFRONT_ARGV
    # must NOT carry --headless. The headless/auto-approve path lives in WAVEFRONT_CREW_ARGV (crew runtime).
    assert config.WAVEFRONT_ARGV[0] == "wavefront" and "--headless" not in config.WAVEFRONT_ARGV
    assert config.WAVEFRONT_CREW_ARGV[:2] == ["wavefront", "--headless"] and "--yes" in config.WAVEFRONT_CREW_ARGV
    assert config.WAVEFRONT_MODEL_BASE_URL.endswith("/v1")
    assert "anthropic" not in config.WAVEFRONT_MODEL_BASE_URL.lower()
