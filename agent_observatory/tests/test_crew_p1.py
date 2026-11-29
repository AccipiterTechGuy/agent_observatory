"""P1 — sensing + drive over a REAL ptyd bash pane (no mocks). Skips if ptyd is down."""
from __future__ import annotations

import asyncio
import time

import pytest

from observatory import ptyd_client, config
from crew import drive
from crew.sensing import CrewSensor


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
def bash_pane():
    info = ptyd_client.spawn(["/bin/bash", "-l"], config.AGENT_SPAWN_CWD,
                             label="crew-test", cols=100, rows=30)
    sid = info["id"]
    time.sleep(0.6)  # let the shell prompt settle
    yield sid
    ptyd_client.kill(sid, force=True)


@requires_ptyd
def test_drive_brief_submits_on_shell(bash_pane):
    # brief types `echo HELLO_CREW` + Enter; a real shell runs it -> output appears.
    r = asyncio.run(drive.brief(bash_pane, "echo HELLO_CREW_MARKER"))
    assert r["ok"] is True
    time.sleep(0.6)
    screen = ptyd_client.snapshot(bash_pane, render="screen")
    assert "HELLO_CREW_MARKER" in screen


@requires_ptyd
def test_is_done_with_turn_settles(bash_pane):
    sensor = CrewSensor()
    # While a sleep runs, the pane keeps changing -> not done quickly; after it ends and
    # the screen is static for >= settle, is_done flips True.
    asyncio.run(drive.brief(bash_pane, "echo START && sleep 1 && echo END"))
    settle = 1.0
    deadline = time.time() + 12
    done = False
    while time.time() < deadline:
        now = time.time()
        ok, _state = sensor.is_done_with_turn(bash_pane, now, settle_s=settle)
        if ok:
            done = True
            break
        time.sleep(0.4)
    assert done, "pane never settled to IDLE"
    screen = ptyd_client.snapshot(bash_pane, render="screen")
    assert "END" in screen


@requires_ptyd
def test_drive_refuses_vanished_pane(bash_pane):
    ptyd_client.kill(bash_pane, force=True)
    time.sleep(0.4)
    r = asyncio.run(drive.brief(bash_pane, "echo SHOULD_NOT_RUN"))
    assert r["ok"] is False
