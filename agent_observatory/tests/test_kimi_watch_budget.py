"""Portable Kimi watcher mitigation and diagnostic-only preflight."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from observatory import actions, config
from observatory.platform.base import WatchBudgetProbe
from observatory.platform.linux.watch_budget import LinuxWatchBudgetProbe


class _Probe:
    def __init__(self, snapshot):
        self._snapshot = dict(snapshot)

    def snapshot(self):
        return dict(self._snapshot)


@pytest.fixture
def spawned(monkeypatch):
    calls = []

    def _spawn(argv, cwd, **kwargs):
        calls.append((list(argv), cwd, kwargs))
        return {"id": f"pane-{len(calls)}", "created_at": 100.0}

    monkeypatch.setattr(actions.ptyd_client, "spawn", _spawn)
    return calls


def _budget(*, used=1, limit=128):
    return {"status": "known", "platform": "linux", "used": used,
            "limit": limit, "free": max(0, limit - used)}


def test_kimi_spawn_env_is_config_driven_and_isolated_to_kimi(monkeypatch, spawned):
    monkeypatch.setattr(actions, "make_watch_budget_probe", lambda: _Probe(_budget()))
    baseline = actions._agent_env()

    kimi = actions.spawn_agent_pane("kimi")
    kimi_argv, _, kimi_kw = spawned[-1]
    assert kimi["ok"] and kimi_argv == config.agent_argv("kimi")
    assert config.spawn_env("interactive", "kimi") == {
        "CHOKIDAR_USEPOLLING": "1", "CHOKIDAR_INTERVAL": "1000"}
    for key, value in config.spawn_env("interactive", "kimi").items():
        assert kimi_kw["env"][key] == value

    claude = actions.spawn_agent_pane("claude")
    _, _, claude_kw = spawned[-1]
    assert claude["ok"] and config.spawn_env("interactive", "claude") == {}
    assert claude_kw["env"] == baseline, "another CLI's env changed with Kimi's mitigation"
    assert "watch_budget" not in claude and "warning" not in claude


def test_autonomous_kimi_uses_the_same_env_plan(monkeypatch, spawned):
    monkeypatch.setattr(actions, "make_watch_budget_probe", lambda: _Probe(_budget()))
    result = actions.spawn_crew_agent("kimi", "/tmp")
    argv, _, kwargs = spawned[-1]
    assert result["ok"] and argv == config.crew_runtime_argv("kimi")
    for key, value in config.spawn_env("autonomous", "kimi").items():
        assert kwargs["env"][key] == value


def test_scarce_budget_warns_once_and_spawn_proceeds(monkeypatch, spawned, caplog):
    monkeypatch.setattr(actions, "make_watch_budget_probe",
                        lambda: _Probe(_budget(used=117, limit=128)))
    caplog.set_level(logging.WARNING, logger="agent_observatory.actions")

    result = actions.spawn_agent_pane("kimi")

    assert result["ok"] is True and spawned, "preflight must never refuse the spawn"
    assert result["watch_budget"] == _budget(used=117, limit=128)
    assert result["warning"].startswith("WARNING: kimi watcher budget is scarce")
    warnings = [record for record in caplog.records
                if "kimi watcher budget is scarce" in record.getMessage()]
    assert len(warnings) == 1


def test_ample_budget_is_silent(monkeypatch, spawned, caplog):
    monkeypatch.setattr(actions, "make_watch_budget_probe",
                        lambda: _Probe(_budget(used=20, limit=128)))
    result = actions.spawn_agent_pane("kimi")
    assert result["ok"] and result["watch_budget"]["status"] == "known"
    assert "warning" not in result
    assert not [r for r in caplog.records if "watcher budget is scarce" in r.getMessage()]


def test_non_linux_probe_is_unknown_silent_and_does_not_crash(monkeypatch, spawned, caplog):
    monkeypatch.setattr(actions, "make_watch_budget_probe", WatchBudgetProbe)
    result = actions.spawn_agent_pane("kimi")
    assert result["ok"] is True
    assert result["watch_budget"] == {
        "status": "unknown", "platform": "unsupported",
        "used": None, "limit": None, "free": None}
    assert "warning" not in result
    assert not caplog.records


@pytest.mark.skipif(os.name == "nt", reason="symlink fixture models Linux /proc")
def test_linux_probe_counts_only_the_current_users_inotify_fds(tmp_path):
    proc = tmp_path / "proc"
    limit = tmp_path / "max_user_instances"
    proc.mkdir()
    limit.write_text("128\n", encoding="ascii")

    def _process(pid, uid, links):
        root = proc / str(pid)
        (root / "fd").mkdir(parents=True)
        (root / "status").write_text(f"Name:\ttest\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n",
                                     encoding="utf-8")
        for number, target in enumerate(links, start=3):
            os.symlink(target, root / "fd" / str(number))

    _process(10, 1000, ["anon_inode:inotify", "socket:[1]"])
    _process(11, 1000, ["anon_inode:inotify"])
    _process(12, 1001, ["anon_inode:inotify"])

    assert LinuxWatchBudgetProbe(proc, limit, uid=1000).snapshot() == {
        "status": "known", "platform": "linux", "used": 2, "limit": 128, "free": 126}


def test_linux_probe_degrades_when_proc_or_limit_is_unreadable(tmp_path):
    probe = LinuxWatchBudgetProbe(tmp_path / "missing-proc", tmp_path / "missing-limit")
    assert probe.snapshot() == {
        "status": "unknown", "platform": "linux",
        "used": None, "limit": None, "free": None}


def test_spawn_warning_is_rendered_without_hiding_success():
    source = (Path(__file__).resolve().parents[1] / "static" / "app.js").read_text(
        encoding="utf-8")
    segment = source[source.index("function wireNewTerminalButtons"):]
    assert 'd.warning ? opened + " — " + d.warning : opened' in segment
    assert 'd.warning ? "warn" : "ok"' in segment
