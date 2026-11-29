"""
Phase C — REAL test of observatory/ptyd_client.py against a live suite ptyd.

Spawn → input → snapshot → resize → kill, all via the client (no mocks). The target is
this checkout's own ptyd (V2 default :8132) and a resolved V1 port is refused — see
tests/live_suite_target.py. Run with the suite ptyd up:
  cd agent_observatory && ./.venv/bin/python -m pytest tests/test_ptyd_client.py
(skips cleanly if ptyd is not reachable).
"""
import os
import sys
import time

import httpx
import pytest

from live_suite_target import ptyd_base

ptyd_base()  # pins PTYD_BASE to the V2 target before observatory.config reads it

from observatory import ptyd_client as pc  # noqa: E402


def _require_ptyd():
    if not pc.health().get("ok"):
        pytest.skip("suite ptyd not reachable on PTYD_BASE")


@pytest.mark.live_suite
def test_spawn_input_snapshot_resize_kill_roundtrip():
    _require_ptyd()
    info = pc.spawn(["/bin/bash", "--norc", "-i"], os.getcwd(), label="tc", cols=80, rows=24)
    sid = info["id"]
    try:
        assert info["agent_kind"] == "shell"
        # input → snapshot
        pc.input(sid, b"echo CLIENTVAL_77\n")
        time.sleep(0.6)
        assert "CLIENTVAL_77" in pc.snapshot(sid)
        # appears in the list
        assert any(s["id"] == sid for s in pc.list_sessions())
        # resize → the shell sees the new width
        pc.resize(sid, 100, 30)
        pc.input(sid, b"echo COLS=$(tput cols)\n")
        time.sleep(0.6)
        assert "COLS=100" in pc.snapshot(sid)
    finally:
        # kill removes it from the list
        pc.kill(sid, force=True)
    time.sleep(0.4)
    assert all(s["id"] != sid for s in pc.list_sessions())


@pytest.mark.live_suite
def test_control_bytes_interrupt():
    _require_ptyd()
    info = pc.spawn(["/bin/sleep", "120"], os.getcwd(), label="tc-sleep")
    sid = info["id"]
    pc.input(sid, b"\x03")  # Ctrl-C
    time.sleep(0.5)
    s = pc.get_session(sid)
    # either already reaped (gone) or marked not-alive
    assert s is None or not s.get("alive")
    pc.kill(sid, force=True)


@pytest.mark.live_suite
def test_kill_unknown_is_safe():
    _require_ptyd()
    r = pc.kill("deadbeefdead", force=True)
    assert r["ok"] is False


# ================================================= list_sessions_checked: fail-safe distinction
# No live ptyd needed — these fake the pooled client directly so they run everywhere.
class _FakeResp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, *, raise_error=False, status_code=200, payload=None):
        self._raise = raise_error
        self._status = status_code
        self._payload = payload or {}

    def get(self, path, **kw):
        if self._raise:
            raise httpx.ConnectError("connection refused")
        return _FakeResp(self._status, self._payload)


def test_list_sessions_checked_distinguishes_empty_from_failed(monkeypatch):
    """``list_sessions`` folds "unreachable" and "genuinely empty" into the same ``[]`` — fine
    for its existing callers, useless for a fail-safe caller (:mod:`conveyor_engine.landing`,
    T4c). The ``_checked`` variant must tell them apart."""
    monkeypatch.setattr(pc, "_c", lambda: _FakeClient(payload={"sessions": []}))
    assert pc.list_sessions_checked() == []                       # genuinely empty — NOT a failure

    monkeypatch.setattr(pc, "_c", lambda: _FakeClient(
        payload={"sessions": [{"id": "s1"}]}))
    assert pc.list_sessions_checked() == [{"id": "s1"}]           # a real session list round-trips

    monkeypatch.setattr(pc, "_c", lambda: _FakeClient(raise_error=True))
    assert pc.list_sessions_checked() is None                     # the query itself failed

    monkeypatch.setattr(pc, "_c", lambda: _FakeClient(status_code=500))
    assert pc.list_sessions_checked() is None                     # non-200 is a failure too


class _BadJsonResp:
    """A 200 response whose body is not valid JSON — ``.json()`` raises, same as a real
    ``json.JSONDecodeError`` on a truncated/garbled reply."""
    status_code = 200

    def json(self):
        raise ValueError("bad body")


class _BadJsonClient:
    def get(self, path, **kw):
        return _BadJsonResp()


def test_list_sessions_checked_normalizes_a_raised_json_decode_to_failure(monkeypatch):
    """AUDIT 2026-07-14_0014, auditor NEEDS_FIX #1 (exact repro): a 200 whose body fails to
    decode used to raise straight out of ``list_sessions_checked`` instead of degrading to the
    documented ``None`` — a fail-safe caller (:mod:`conveyor_engine.landing`) that catches
    nothing narrower than that would then see the exception escape onto ITS caller's fail-open
    boundary and read the whole run as unreadable/gone, opening the rails onto a live landing."""
    monkeypatch.setattr(pc, "_c", lambda: _BadJsonClient())
    assert pc.list_sessions_checked() is None


def test_list_sessions_checked_rejects_a_non_list_sessions_field(monkeypatch):
    """A malformed-but-decodable body (``sessions`` is not a list) is also a failure, not ``[]``."""
    monkeypatch.setattr(pc, "_c", lambda: _FakeClient(payload={"sessions": "not-a-list"}))
    assert pc.list_sessions_checked() is None


def test_list_sessions_checked_rejects_a_body_with_no_sessions_key(monkeypatch):
    """AUDIT 2026-07-14_0014, auditor NEEDS_FIX #2 (exact repro): a 200 body with NO ``sessions``
    key at all — e.g. ``{}`` — used to default via ``.get("sessions", [])`` into "confirmed
    empty", the same claim a real empty daemon makes. A missing key is not a claim about
    sessions at all, so it must normalize to ``None`` like any other malformed response."""
    monkeypatch.setattr(pc, "_c", lambda: _FakeClient(payload={}))
    assert pc.list_sessions_checked() is None


def test_list_sessions_checked_rejects_an_entry_without_a_usable_id(monkeypatch):
    """One malformed session entry (missing/empty ``id``) taints the WHOLE response — it must
    not be silently dropped from the id set while the rest of the list is trusted, since the
    dropped entry could be exactly the recorded pane's own session."""
    monkeypatch.setattr(pc, "_c", lambda: _FakeClient(
        payload={"sessions": [{"id": "s1"}, {"label": "no id field"}]}))
    assert pc.list_sessions_checked() is None

    monkeypatch.setattr(pc, "_c", lambda: _FakeClient(
        payload={"sessions": [{"id": ""}]}))
    assert pc.list_sessions_checked() is None


def test_loopback_client_does_not_inherit_proxy_environment(monkeypatch):
    """The ptyd channel is local and must not route through hosted-runner proxies."""
    captured = {}

    class _Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def close(self):
            pass

    monkeypatch.setattr(pc.httpx, "Client", _Client)
    pc.reset()
    pc._c()
    assert captured["base_url"] == pc.config.PTYD_BASE
    assert captured["trust_env"] is False
    pc.reset()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
