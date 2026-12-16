"""Self-repair of a stuck Codex background service (added 2026-11-11, common/codex_service.py).

Never touches the real Codex service: subprocess, ptyd and the spawn are all replaced.
"""
from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest

from common import codex_service
from observatory import actions

CRASH = ("› Ask Codex to do anything\nError: account/read failed during TUI bootstrap: account/read "
         "failed: failed to load\n workspace requirements: other error (code -32603)")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_SERVICE_SELF_HEAL", "1")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    codex_service._reset_for_tests()
    runs = []

    def fake_run(argv, **kw):
        runs.append(argv)
        return SimpleNamespace(returncode=0, stdout='{"status":"restarted"}\n', stderr="")
    monkeypatch.setattr(codex_service.subprocess, "run", fake_run)
    yield runs
    codex_service._reset_for_tests()


def _write_log(text):
    path = codex_service.daemon_log()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_crash_text_is_recognised_across_line_wraps_and_nothing_else():
    assert codex_service.is_service_crash(CRASH)
    assert not codex_service.is_service_crash("Error: failed to load workspace requirements")
    assert not codex_service.is_service_crash("› Ask Codex to do anything    ? for shortcuts")


def test_stuck_marker_comes_from_the_running_daemon_log():
    assert codex_service.service_stuck() == ""
    _write_log("ERROR codex_app_server: Invalid configuration; using defaults. "
               "Failed to synchronize managed preferences\n")
    assert "Failed to synchronize managed preferences" in codex_service.service_stuck()


def test_restart_is_rate_limited_and_reports_failures(_isolated, monkeypatch):
    first = codex_service.restart_service("/bin/codex", reason="test")
    second = codex_service.restart_service("/bin/codex", reason="test")
    assert first == {"ok": True, "restarted": True, "detail": "Codex service restarted"}
    assert second["ok"] and not second["restarted"] and len(_isolated) == 1
    assert _isolated[0] == ["/bin/codex", "app-server", "daemon", "restart"]
    codex_service._reset_for_tests()
    monkeypatch.setattr(codex_service.subprocess, "run",
                        lambda argv, **kw: SimpleNamespace(returncode=1, stdout="", stderr="boom"))
    failed = codex_service.restart_service("/bin/codex", reason="test")
    assert not failed["ok"] and "exited 1" in failed["detail"]


def test_heal_only_when_stuck_never_when_switched_off_and_never_in_a_loop(_isolated, monkeypatch):
    assert codex_service.heal_if_stuck("/bin/codex", reason="t") is None      # healthy log
    log = _write_log("x Failed to synchronize managed preferences\n")
    monkeypatch.setenv("CODEX_SERVICE_SELF_HEAL", "0")
    assert codex_service.heal_if_stuck("/bin/codex", reason="t") is None      # switched off
    monkeypatch.setenv("CODEX_SERVICE_SELF_HEAL", "1")
    old = time.time() - 600
    os.utime(log, (old, old))
    assert codex_service.heal_if_stuck("/bin/codex", reason="t")["restarted"]
    # The NEW daemon logs the same failure: persistent, so no second restart. Stamped a second
    # after the restart, as a real daemon's log is: ``os.utime(log, None)`` takes Windows' coarse
    # file clock, which can read up to ~15 ms BEFORE the precise ``time.time()`` the restart just
    # recorded, and then the log looked older than the restart.
    later = time.time() + 1
    os.utime(log, (later, later))
    again = codex_service.heal_if_stuck("/bin/codex", reason="t")
    assert again["ok"] is False and "still stuck" in again["detail"] and len(_isolated) == 1


class _Ptyd:
    def __init__(self, alive_after=0, text=CRASH):
        self.polls, self.alive_after, self.text, self.killed = 0, alive_after, text, []

    def get_session(self, sid):
        self.polls += 1
        return {"id": sid, "alive": self.polls <= self.alive_after}

    def snapshot(self, sid, render="raw"):
        return self.text

    def kill(self, sid, force=False):
        self.killed.append((sid, force))
        return {"ok": True}


@pytest.fixture
def watcher(monkeypatch):
    monkeypatch.setattr(actions, "CODEX_BOOT_POLL_S", 0.0)
    monkeypatch.setattr(actions, "CODEX_BOOT_WATCH_S", 2.0)
    spawned = []
    monkeypatch.setattr(actions, "spawn_agent_pane",
                        lambda agent, split, cwd=None, _after_heal=False:
                        spawned.append((agent, cwd, _after_heal)) or {"ok": True, "pane_id": "new1"})
    return spawned


def test_dashboard_pane_dying_of_a_stuck_service_is_repaired_and_reopened(watcher, monkeypatch, _isolated):
    fake = _Ptyd(alive_after=2)
    monkeypatch.setattr(actions, "ptyd_client", fake)
    assert actions._watch_codex_boot("old1", "window", None, "/bin/codex") == "new1"
    assert watcher == [("codex", None, True)], "the replacement never starts a second watcher"
    assert fake.killed == [("old1", True)] and len(_isolated) == 1


def test_other_exits_and_healthy_panes_are_left_alone(watcher, monkeypatch, _isolated):
    monkeypatch.setattr(actions, "ptyd_client", _Ptyd(alive_after=0, text="bye\n[exit 1]"))
    assert actions._watch_codex_boot("old1", "window", None, "/bin/codex") is None
    monkeypatch.setattr(actions, "CODEX_BOOT_WATCH_S", 0.05)
    monkeypatch.setattr(actions, "ptyd_client", _Ptyd(alive_after=10**6))
    assert actions._watch_codex_boot("old2", "window", None, "/bin/codex") is None
    assert watcher == [] and _isolated == []
