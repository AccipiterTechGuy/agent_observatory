"""
Phase MT — REAL multi-terminal concurrency E2E, driven through the OBSERVATORY HTTP API
which drives ptyd. No mocks, no stubs. Proves the headline product requirement:
heterogeneous agents (claude + codex + bash + python) coexist, isolated, each
independently driveable + killable.

Both targets come from THIS checkout's config (V2 defaults: observatory 8131, ptyd 8132)
and a resolved V1 port is refused — see tests/live_suite_target.py. This module spawns
four real agent CLIs and types into them, so pointing it at V1 drove the operator's
production panes; that is the hazard the resolver closes.

Skips if the resolved suite is not up.
"""
import os
import sys
import time

import httpx
import pytest

from live_suite_target import observatory_url, ptyd_base
from observatory import config

OBS = observatory_url()
PTYD = ptyd_base()


def _up():
    try:
        return httpx.get(f"{OBS}/api/health", timeout=3).status_code == 200 \
            and httpx.get(f"{PTYD}/health", timeout=3).json().get("ok")
    except Exception:
        return False


# The agent CLIs this module spawns; an unresolved one comes back as its bare name.
_MISSING = [cli for cli in ("claude", "codex")
            if not os.path.isabs(config.resolve_agent_bin(cli, runtime=cli))]

# EVERY test here spawns four real agent CLIs and types into them, so the whole
# module is the lane — unlike the others, which are mostly offline.
pytestmark = [pytest.mark.live_suite,
              pytest.mark.skipif(bool(_MISSING),
                                 reason=f"{', '.join(_MISSING)} not installed on this machine"),
              pytest.mark.skipif(not _up(),
                                 reason=f"suite (obs {OBS} + ptyd {PTYD}) not up")]


def _sessions():
    return httpx.get(f"{PTYD}/sessions", timeout=5).json()["sessions"]


def _snap(sid, render="screen"):
    return httpx.get(f"{PTYD}/sessions/{sid}/snapshot",
                     params={"encoding": "utf8", "render": render}, timeout=5).json()["bytes"]


def _spawn(agent):
    r = httpx.post(f"{OBS}/api/terminal/new", json={"agent": agent}, timeout=10).json()
    assert r["ok"], f"spawn {agent} failed: {r}"
    return r["pane_id"]


def _send(sid, text, enter=True):
    return httpx.post(f"{OBS}/api/pane/{sid}/send",
                      json={"pane_id": sid, "text": text, "enter": enter}, timeout=10).json()


def test_concurrent_heterogeneous_agents():
    ids = {}
    try:
        # spawn 4 heterogeneous terminals concurrently
        for a in ("claude", "codex", "bash", "python"):
            ids[a] = _spawn(a)
        time.sleep(8)  # let TUIs draw / shells settle

        live = {s["id"]: s for s in _sessions() if s["alive"]}
        # all four alive at once
        for a, sid in ids.items():
            assert sid in live, f"{a} ({sid}) not alive"
        assert live[ids["claude"]]["agent_kind"] == "claude"
        assert live[ids["codex"]]["agent_kind"] == "codex"
        assert live[ids["bash"]]["agent_kind"] == "shell"

        # real TUIs rendered their startup (rendered screen, robust banner markers that
        # are present whether or not the folder was already trusted)
        csnap = _snap(ids["claude"]).lower()
        assert "claude code" in csnap or "welcome" in csnap or "trust" in csnap, csnap[:200]
        xsnap = _snap(ids["codex"]).lower()
        assert "codex" in xsnap or "trust" in xsnap or "continue" in xsnap or ">_" in xsnap, xsnap[:200]

        # drive the shells independently + assert NO cross-talk between sessions
        _send(ids["bash"], "echo MARK_BASH_7a1")
        _send(ids["python"], "print('MARK_PY_9c3')")
        time.sleep(1.0)
        bash_snap, py_snap = _snap(ids["bash"]), _snap(ids["python"])
        assert "MARK_BASH_7a1" in bash_snap
        assert "MARK_PY_9c3" in py_snap
        assert "MARK_PY_9c3" not in bash_snap, "cross-talk: python output leaked into bash"
        assert "MARK_BASH_7a1" not in py_snap, "cross-talk: bash output leaked into python"

        # resize ONE shell; others unaffected
        httpx.post(f"{PTYD}/sessions/{ids['bash']}/resize", json={"cols": 111, "rows": 30}, timeout=5)
        _send(ids["bash"], "echo COLS=$(tput cols)")
        time.sleep(0.8)
        assert "COLS=111" in _snap(ids["bash"])

        # kill ONE independently; the others stay alive
        httpx.post(f"{OBS}/api/pane/{ids['python']}/close", json={"pane_id": ids["python"]}, timeout=10)
        time.sleep(0.6)
        live2 = {s["id"] for s in _sessions() if s["alive"]}
        assert ids["python"] not in live2, "python should be gone"
        assert ids["bash"] in live2 and ids["claude"] in live2 and ids["codex"] in live2, \
            "killing one must not affect the others"
    finally:
        for sid in ids.values():
            httpx.post(f"{OBS}/api/pane/{sid}/close", json={"pane_id": sid}, timeout=5)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-s"]))
