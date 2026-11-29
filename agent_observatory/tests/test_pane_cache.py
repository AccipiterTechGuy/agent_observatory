"""Perf gate — pane_cache sig + bounded cache + the /api/session_log gate (docs/archive/OBS_PERF_GATE_PLAN.md P0)."""
from __future__ import annotations

import asyncio

from observatory import pane_cache


def test_pane_sig_reads_ptyd_metadata(monkeypatch):
    monkeypatch.setattr(pane_cache.ptyd_client, "list_sessions",
                        lambda: [{"id": "p1", "last_activity": 1782569494.33, "ring_bytes": 165119}])
    assert pane_cache.pane_sig("p1") == (1782569494.33, 165119)


def test_pane_sig_none_when_absent_or_ptyd_down(monkeypatch):
    monkeypatch.setattr(pane_cache.ptyd_client, "list_sessions", lambda: [{"id": "other"}])
    assert pane_cache.pane_sig("p1") is None            # not live -> miss (recompute, never stale)
    def _boom():
        raise RuntimeError("ptyd down")
    monkeypatch.setattr(pane_cache.ptyd_client, "list_sessions", _boom)
    assert pane_cache.pane_sig("p1") is None            # ptyd down -> no signal -> recompute


def test_sigcache_hit_and_miss():
    c = pane_cache.SigCache(cap=8)
    assert c.get(("p1", (1.0, 2))) is None               # cold miss
    c.put(("p1", (1.0, 2)), "payload")
    assert c.get(("p1", (1.0, 2))) == "payload"          # same sig -> hit
    assert c.get(("p1", (1.0, 3))) is None               # bumped ring_bytes -> miss


def test_sigcache_bounded_clears_at_cap():
    c = pane_cache.SigCache(cap=4)
    for i in range(4):
        c.put(("p", (float(i), i)), i)
    assert len(c) == 4
    c.put(("p", (99.0, 99)), 99)                         # at cap -> wholesale clear, then insert
    assert len(c) == 1


def test_sigcache_prune_drops_stale_panes():
    c = pane_cache.SigCache()
    c.put(("p1", (1.0, 1)), "a"); c.put(("p2", (1.0, 1)), "b"); c.put(("p3", (1.0, 1)), "c")
    assert c.prune(["p1", "p3"]) == 1                    # p2 gone from the live set -> dropped
    assert c.get(("p2", (1.0, 1))) is None
    assert c.get(("p1", (1.0, 1))) == "a"                # live ones survive


def test_session_log_gate_skips_build_on_unchanged_sig(monkeypatch):
    # The clinching test: with the sig held fixed, the 2nd /api/session_log call must be a cache hit
    # and skip _build entirely (no further capture()). Proves the gate actually saves the work.
    import app
    from observatory import holo_terminal
    pane_cache.SESSIONLOG.clear()
    monkeypatch.setattr(pane_cache, "pane_sig", lambda addr: (123.0, 456))   # fixed -> 2nd call hits
    calls = {"n": 0}
    def _counting_capture(*a, **k):
        calls["n"] += 1
        return ""
    monkeypatch.setattr(holo_terminal, "capture", _counting_capture)
    asyncio.run(app.api_session_log("gatepane", tail=0, tools=0))            # miss -> builds (captures)
    n1 = calls["n"]
    assert n1 >= 1, "first call must build and capture at least once"
    asyncio.run(app.api_session_log("gatepane", tail=0, tools=0))            # hit -> no build
    assert calls["n"] == n1, "cache hit must skip _build -> zero additional captures"


def test_session_log_gate_rebuilds_when_stored_chat_changes(monkeypatch):
    # A history-kind's Conversation comes from the STORED chat file, which the background archive
    # sweep appends to with NO PTY write. So even with pane_sig held FROZEN (idle pane), a change in
    # the stored chat (_session_log_chat_sig) must MISS the cache and rebuild — otherwise an idle pane
    # serves the pre-sweep build until a repaint/remount (the antigravity reply-lag bug).
    import app
    from api import pane_live as pane_live_mod
    from observatory import holo_terminal
    pane_cache.SESSIONLOG.clear()
    monkeypatch.setattr(pane_cache, "pane_sig", lambda addr: (123.0, 456))     # pane sig FROZEN (idle)
    chat = {"sig": ("chat_1", (1, 10))}
    # A11: the gate + its chat-sig helper live in api/pane_live.py — patch the OWNER (a patch on
    # the `app._session_log_chat_sig` re-export would not reach the handler).
    monkeypatch.setattr(pane_live_mod, "_session_log_chat_sig", lambda addr: chat["sig"])
    calls = {"n": 0}
    def _counting_capture(*a, **k):
        calls["n"] += 1
        return ""
    monkeypatch.setattr(holo_terminal, "capture", _counting_capture)
    asyncio.run(app.api_session_log("agy1", tail=0, tools=0))                  # miss -> builds
    n1 = calls["n"]
    assert n1 >= 1, "first call must build"
    asyncio.run(app.api_session_log("agy1", tail=0, tools=0))                  # same chat sig -> HIT
    assert calls["n"] == n1, "unchanged stored chat + frozen pane sig must still cache-hit (perf kept)"
    chat["sig"] = ("chat_1", (2, 25))                                         # sweep appended a turn
    asyncio.run(app.api_session_log("agy1", tail=0, tools=0))                  # MISS -> rebuild
    assert calls["n"] > n1, "a stored-chat change must invalidate the gate and rebuild (freshness)"
