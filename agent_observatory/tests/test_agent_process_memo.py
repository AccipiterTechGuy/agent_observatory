"""Tests for the addr-keyed `_agent_process` memo wrapper (PERF card 2026-07-27_0002).

The RAW `transcript._agent_process` stays uncached (the pid-keyed tests in
test_antigravity_transcript.py / test_qwen_transcript.py pin that); these tests pin the
WRAPPER: `agent_process_for(addr, pane_pid)` shares one /proc walk between callers within
its ≤1s TTL, keyed on the ptyd addr — and `cwd_for_addr` memoizes ONLY the (pid, kind)
resolution, never the cwd read.

The conftest autouse fixture clears the memo around every test, so no explicit reset is
needed here (test (d) pins `clear_agent_process_memo` itself).
"""
from __future__ import annotations

from observatory import transcript


def _stub_agent(monkeypatch, counter, comm="claude"):
    """Make the raw resolver see one agent process; count the /proc descendant walks."""
    def _descendants(pid):
        counter["walks"] += 1
        return []

    monkeypatch.setattr(transcript, "_descendants", _descendants)
    monkeypatch.setattr(transcript, "_proc_comm", lambda pid: comm)
    monkeypatch.setattr(transcript, "_proc_cmdline", lambda pid: "")


def test_memo_hit_two_calls_within_ttl_do_one_walk(monkeypatch):
    counter = {"walks": 0}
    _stub_agent(monkeypatch, counter)
    first = transcript.agent_process_for("addr-1", 1234)
    second = transcript.agent_process_for("addr-1", 1234)
    assert first == (1234, "claude")
    assert second == first
    assert counter["walks"] == 1


def test_expiry_call_after_ttl_rewalks(monkeypatch):
    counter = {"walks": 0}
    _stub_agent(monkeypatch, counter)
    assert transcript.agent_process_for("addr-1", 1234) == (1234, "claude")
    assert counter["walks"] == 1
    # TTL = 0 ⇒ every stored entry is already expired ⇒ the next call re-walks.
    monkeypatch.setattr(transcript, "_AGENT_PROCESS_MEMO_TTL_S", 0.0)
    assert transcript.agent_process_for("addr-1", 1234) == (1234, "claude")
    assert counter["walks"] == 2


def test_key_isolation_different_addrs_same_pid_do_not_share(monkeypatch):
    counter = {"walks": 0}
    _stub_agent(monkeypatch, counter)
    assert transcript.agent_process_for("addr-1", 1234) == (1234, "claude")
    assert transcript.agent_process_for("addr-2", 1234) == (1234, "claude")
    assert counter["walks"] == 2
    # …and each addr's own entry still serves its repeat.
    assert transcript.agent_process_for("addr-1", 1234) == (1234, "claude")
    assert transcript.agent_process_for("addr-2", 1234) == (1234, "claude")
    assert counter["walks"] == 2


def test_clear_empties_the_memo(monkeypatch):
    counter = {"walks": 0}
    _stub_agent(monkeypatch, counter)
    assert transcript.agent_process_for("addr-1", 1234) == (1234, "claude")
    assert counter["walks"] == 1
    transcript.clear_agent_process_memo()
    assert len(transcript._agent_process_memo) == 0
    assert transcript.agent_process_for("addr-1", 1234) == (1234, "claude")
    assert counter["walks"] == 2


def test_bound_cache_never_exceeds_its_cap(monkeypatch):
    counter = {"walks": 0}
    _stub_agent(monkeypatch, counter)
    monkeypatch.setattr(transcript, "_AGENT_PROCESS_MEMO_CAP", 3)
    for i in range(10):
        transcript.agent_process_for("addr-%d" % i, 1234)
        assert len(transcript._agent_process_memo) <= 3


def test_cwd_freshness_change_visible_next_call_within_ttl(monkeypatch):
    counter = {"walks": 0}
    _stub_agent(monkeypatch, counter)
    cwd = {"value": "/repo/a"}
    monkeypatch.setattr(transcript, "_proc_cwd", lambda pid: cwd["value"])
    assert transcript.cwd_for_addr("addr-1", 1234) == "/repo/a"
    assert counter["walks"] == 1
    # The agent `cd`s; within the TTL the (pid, kind) resolution is served from the memo
    # (no second walk) but the cwd itself is a FRESH read and must reflect the move.
    cwd["value"] = "/repo/b"
    assert transcript.cwd_for_addr("addr-1", 1234) == "/repo/b"
    assert counter["walks"] == 1


def test_terminals_does_no_proc_walk_and_keeps_legacy_talk_kind(monkeypatch):
    """/api/terminals walks /proc for NO pane (capacity card 2026-11-20_0001): the per-pane
    walk it used to do fed nothing, and cost ~18 ms per pane per call. The memo entry a
    latest_reply/session_log call warmed is left exactly as it was, and the exposed
    ``talk_kind`` stays the legacy None (the pre-2026-07-27 resolver input was the ptyd
    session id, so the payload value could only ever be None).
    """
    import asyncio
    import json
    from types import SimpleNamespace

    from api import pane_live as pane_live_mod

    counter = {"walks": 0}
    _stub_agent(monkeypatch, counter, comm="codex")   # real-pid walk resolves (1234, "codex")
    pane = {"addr": "pane-1", "pane_id": "pane-1", "command": "codex", "pid": 1234,
            "cwd": "", "agent_kind": "codex", "alive": True, "dead": False}
    monkeypatch.setattr(pane_live_mod.holo_terminal, "list_panes_rich", lambda: [dict(pane)])
    monkeypatch.setattr(pane_live_mod.loop_engine_settings, "load_config",
                        lambda: SimpleNamespace(enabled=False))
    monkeypatch.setattr(pane_live_mod.loop_engine_enrollment, "is_keep_alive", lambda *a: False)
    monkeypatch.setattr(pane_live_mod.loop_engine_enrollment, "owner_of", lambda *a: "")
    monkeypatch.setattr(pane_live_mod, "_board", SimpleNamespace(units={}))
    monkeypatch.setattr(pane_live_mod, "_pane_state", SimpleNamespace(
        current_state=lambda key, now: {"state": "", "since_s": None, "finished_s": None,
                                        "visual_state": "idle", "visual_reason": "",
                                        "visual_since_s": None}))

    # Warm the bare addr exactly as /latest_reply (or /api/session_log) would.
    assert transcript.agent_process_for("pane-1", 1234) == (1234, "codex")
    assert counter["walks"] == 1

    # Exercise the terminals path within the TTL.
    resp = asyncio.run(pane_live_mod.api_terminals())
    rows = json.loads(resp.body)["terminals"]
    assert len(rows) == 1

    # Still the ONE walk the warm-up did, ONE key (str(addr)), payload talk_kind legacy None.
    assert counter["walks"] == 1
    assert list(transcript._agent_process_memo.keys()) == ["pane-1"]
    assert rows[0]["talk_kind"] is None

    # And with a COLD memo and a FRESH build (not the shared one above) the endpoint still walks
    # nothing — it used to walk once per pane.
    transcript.clear_agent_process_memo()
    pane_live_mod._reset_terminals_shared()
    resp = asyncio.run(pane_live_mod.api_terminals())
    rows = json.loads(resp.body)["terminals"]
    assert len(rows) == 1 and rows[0]["talk_kind"] is None
    assert counter["walks"] == 1, "/api/terminals walked /proc"
    assert transcript._agent_process_memo == {}
