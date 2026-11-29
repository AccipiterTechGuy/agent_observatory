"""P2b — the REAL-pane plumbing over ptyd (bash panes; no autonomous LLM):
injection -> the pane runs `crew join` -> all-aboard detected -> a pane writes a real file
in the workspace -> a verdict via the generated CLI is read back. Proves every real surface
the engine relies on, end-to-end, safely. Skips if ptyd is down.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from observatory import config, ptyd_client, normalize
from crew import manifest, sensing
from crew.service import get_registry
from crew.models import role_token


# `live_suite` rides WITH the skipif, so the lane and the runtime skip can
# never disagree: a test that needs a live suite declares it exactly once.
_needs_ptyd = pytest.mark.skipif(
    not ptyd_client.health().get("ok"), reason="ptyd not reachable"
)


def requires_ptyd(fn):
    """Both marks, applied together — `pytest.mark.live_suite(_needs_ptyd)` does NOT
    compose them; it makes the skipif an ARGUMENT of live_suite and the skip is lost,
    which turned a clean skip into a real failure with the suite down."""
    return _needs_ptyd(pytest.mark.live_suite(fn))



@pytest.fixture
def two_bash():
    a = ptyd_client.spawn(["/bin/bash", "-l"], config.AGENT_SPAWN_CWD, label="bash", cols=100, rows=30)["id"]
    b = ptyd_client.spawn(["/bin/bash", "-l"], config.AGENT_SPAWN_CWD, label="bash", cols=100, rows=30)["id"]
    time.sleep(0.6)
    yield a, b
    ptyd_client.kill(a, force=True)
    ptyd_client.kill(b, force=True)


@requires_ptyd
def test_real_pane_injection_join_workspace_verdict(two_bash, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    # A PLAIN workspace is what this test wants — so the spawn cwd (create's target_repo fallback)
    # must not sit inside a git repo, or prepare() grafts a real crew worktree + branch onto the
    # checkout the tests are running in. tmp_path is in none.
    plain_cwd = tmp_path / "spawn_cwd"
    plain_cwd.mkdir()
    monkeypatch.setattr(config, "AGENT_SPAWN_CWD", str(plain_cwd))
    co_pane, au_pane = two_bash
    reg = get_registry()
    # plain workspace (no target_repo)
    res = reg.create(preset="S1", goal="write hello.txt then audit",
                     assignments={"CO": co_pane, "AU": au_pane})
    assert res["ok"], res
    crew_id = res["crew_id"]
    ws = Path(res["workspace"])

    # Send-Pair: the REAL bootstrap is typed into each bash pane, which RUNS it ->
    # `crew join` appends a join line for both roles.
    sp = asyncio.run(reg.send_pair(crew_id))
    assert sp["ok"], sp

    log_path = manifest.log_path(crew_id)
    tokens = ["coder", "auditor"]
    # wait for all-aboard (both joined) — real injection over real PTYs
    deadline = time.time() + 25
    while time.time() < deadline:
        js = sensing.join_status(log_path, tokens)
        if all(js.get(t) for t in tokens):
            break
        time.sleep(0.5)
    js = sensing.join_status(log_path, tokens)
    assert js.get("coder") and js.get("auditor"), f"join not detected: {js}"

    # the coder pane writes a real file in the shared workspace + logs a handoff
    cmd_co = str(manifest.crew_dir(crew_id) / "bin" / "coder")
    bash_co = f'cd "{ws}" && echo "hello from crew" > hello.txt && {cmd_co} log "wrote hello.txt"\n'
    ptyd_client.input(co_pane, bash_co.encode())
    # the auditor files a PASS verdict via the generated CLI
    cmd_au = str(manifest.crew_dir(crew_id) / "bin" / "auditor")
    ptyd_client.input(au_pane, f'{cmd_au} verdict PASS "hello.txt present"\n'.encode())
    time.sleep(2.0)

    # the file landed in the shared workspace
    assert (ws / "hello.txt").is_file(), f"workspace file missing in {ws}"
    assert "hello from crew" in (ws / "hello.txt").read_text(encoding="utf-8")

    # the verdict is readable by the engine's parser (gate-role scoped)
    idx = normalize.index_log_md(log_path, verdict_roles=frozenset({"auditor"}))
    assert idx["latest_verdict"] and idx["latest_verdict"]["kind"] == "PASS"

    # cleanup crew state (release panes)
    asyncio.run(reg.abort(crew_id))
