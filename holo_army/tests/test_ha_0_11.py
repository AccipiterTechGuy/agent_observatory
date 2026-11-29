"""HA-T-0.11 — the remote placeholder seam: OFF, no-op, fail-closed. No network.

Per BUILD_PLAN HA-0.11 / 09 §2,§5:
  * the default ``get_remote_control()`` is ``DisabledRemoteControl``;
  * ``dispatch("start_crew", {"goal": "x"}, RemoteIdentity())`` returns ``reason=="remote_disabled"``;
  * every DENIED action (bash/send_keys/write_file/spawn_pane) is non-dispatchable, and so is anything
    off the allowlist;
  * setting ``WAVEFRONT_REMOTE_ENABLED=1`` with NO transport makes ``get_remote_control()`` RAISE (it never
    fabricates a live remote);
  * config rejects a non-loopback ``REMOTE_BIND`` (0.0.0.0);
  * ``ss -ltn`` shows NO new listener opened by importing/using the seam.
"""
from __future__ import annotations

import importlib
import subprocess

import pytest

from holo_army.wavefront.remote import (
    DisabledRemoteControl,
    RemoteIdentity,
    REMOTE_ACTION_ALLOWLIST,
    RiskClass,
    get_remote_control,
    is_dispatchable,
)


def test_ha_t_0_11_default_is_disabled_and_dispatch_is_noop():
    rc = get_remote_control()
    assert isinstance(rc, DisabledRemoteControl)
    assert rc.enabled is False

    res = rc.dispatch("start_crew", {"goal": "x"}, RemoteIdentity())
    assert res.ok is False and res.reason == "remote_disabled"
    # even a READ_ONLY action is a no-op while disabled (it never looks at the action).
    assert rc.dispatch("get_status", {}, RemoteIdentity()).reason == "remote_disabled"


def test_ha_t_0_11_denied_and_unknown_actions_are_non_dispatchable():
    # the explicit DENIED rows are present AND non-dispatchable.
    for denied in ("bash", "send_keys", "write_file", "spawn_pane"):
        assert REMOTE_ACTION_ALLOWLIST[denied].risk is RiskClass.DENIED
        assert is_dispatchable(denied) is False
    # the allowed rows ARE dispatchable (boundary predicate, not yet a live remote).
    for ok in ("get_status", "list_crews", "start_crew", "abort_crew"):
        assert is_dispatchable(ok) is True
    # anything off the list is refused too (fail-closed by omission).
    assert is_dispatchable("rm_rf") is False
    assert is_dispatchable("") is False


def test_ha_t_0_11_flag_on_without_transport_raises(monkeypatch):
    """Flag-flip alone cannot expose anything: with WAVEFRONT_REMOTE_ENABLED=1 and no transport built,
    the factory RAISES rather than fabricate a live remote."""
    monkeypatch.setenv("WAVEFRONT_REMOTE_ENABLED", "1")
    cfg = importlib.import_module("holo_army.wavefront.remote.config")
    importlib.reload(cfg)  # re-read the env with the flag set
    try:
        assert cfg.REMOTE_ENABLED is True
        with pytest.raises(NotImplementedError):
            get_remote_control()
    finally:
        monkeypatch.delenv("WAVEFRONT_REMOTE_ENABLED", raising=False)
        importlib.reload(cfg)  # restore the default-OFF module state
    assert cfg.REMOTE_ENABLED is False


def test_ha_t_0_11_non_loopback_bind_rejected():
    from holo_army.wavefront.remote import config as cfg

    assert cfg.validate_bind("") == ""               # empty (the v1 default) is fine
    assert cfg.validate_bind("127.0.0.1") == "127.0.0.1"
    assert cfg.validate_bind("::1") == "::1"
    for bad in ("0.0.0.0", "192.168.1.10", "::"):
        with pytest.raises(ValueError):
            cfg.validate_bind(bad)


def test_ha_t_0_11_no_listener_opened():
    """Importing + exercising the seam opens NO socket. Snapshot listeners before/after; the set
    must not grow (the seam is inert)."""
    def listeners() -> set[str]:
        try:
            out = subprocess.run(["ss", "-ltn"], capture_output=True, text=True, timeout=10).stdout
        except (FileNotFoundError, subprocess.SubprocessError):
            pytest.skip("ss not available")
        # collect the local address:port column from each LISTEN row
        rows = set()
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4:
                rows.add(parts[3])
        return rows

    before = listeners()
    rc = get_remote_control()
    rc.dispatch("start_crew", {"goal": "x"}, RemoteIdentity())
    rc.dispatch("get_status", {}, RemoteIdentity())
    after = listeners()
    assert after <= before, f"the seam opened a listener: {after - before}"
