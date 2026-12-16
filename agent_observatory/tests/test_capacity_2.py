"""Focused tests for capacity card 2 (train run 2026-11-21_0001).

1. Registry: retired rows in their own append-only file; every reader reads both files; batched
   (and group-committed) retirement.
2. Separate executors (sends / background / reads) and per-route admission bounds.
3. Awaited browser poll timers.
4. Close: per-pane lifecycle locks, drain BEFORE kill, bulk close with bounded parallel kills and
   one retirement write, panes protected from GC and early seals for the whole close, CLOSED vs
   CRASHED.
5. Background captures shared within a tick; the recorder gets only its tail.
6. ptyd session cap in the suite config.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from chat_history import ledger_consumer
from chat_history import pane_lifecycle
from chat_history import provider_coordinator as pc
from chat_history import provider_session_registry as psr
from common import phase_timing
from observatory import actions, config, holo_terminal, ptyd_client
from recorder import store as recorder_store
from runtime import executors

ROOT = Path(__file__).resolve().parents[1]
_REAL_CAPTURE_FRESH_SEQ = holo_terminal.capture_fresh_seq
NODE = shutil.which("node")


@pytest.fixture
def reg(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat_history")
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    psr._clear_parse_cache()
    psr._clear_retired_cache()
    yield tmp_path / "chat_history"
    psr._clear_parse_cache()
    psr._clear_retired_cache()


def _rec(cli="claude", uuid="11111111-1111-4111-8111-111111111111", **extra):
    out = {"cli": cli, "requested_source": "provider", "effective_source": "provider",
           "session_uuid": uuid, "transcript_path": "~/x.jsonl", "fallback_reason": "",
           "cwd": "/tmp/w"}
    out.update(extra)
    return out


def _active_rows():
    path = psr.registry_path()
    return json.loads(path.read_text(encoding="utf-8"))["panes"] if path.exists() else {}


def _retired_lines():
    path = psr.retired_path()
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _count_saves(monkeypatch):
    saves = {"active": 0, "append": 0}
    real_write, real_append = psr.atomic_write_text, psr._append_retired

    def write(path, text):
        saves["active"] += 1
        return real_write(path, text)

    def append(rows):
        if rows:
            saves["append"] += 1
        return real_append(rows)

    monkeypatch.setattr(psr, "atomic_write_text", write)
    monkeypatch.setattr(psr, "_append_retired", append)
    return saves


# ============================================================ 1. registry: retired-row file

def test_retirement_moves_the_row_to_the_retired_file_and_every_reader_reads_both(reg):
    psr.record_spawn("p1", _rec())
    psr.record_spawn("p2", _rec(cli="kimi", uuid="22222222-2222-4222-8222-222222222222"))
    out = psr.mark_retired("p2", "observatory_close", session_started_at="S2")
    assert out["retired_at"] and out["retire_reason"] == "observatory_close"
    assert set(_active_rows()) == {"p1"}, "the active file holds live rows only"
    assert [r["pane_id"] for r in _retired_lines()] == ["p2"]
    # closed sessions / the lifecycle's "already retired?" check / forensics: lookup
    looked = psr.lookup("p2")
    assert looked["retire_reason"] == "observatory_close" and looked["session_started_at"] == "S2"
    # the binders' claimed-session sets: a retired session is still claimed
    assert set(psr.pane_records()) == {"p1", "p2"}
    assert psr.pane_records()["p2"]["session_uuid"].startswith("2222")
    assert set(psr.provider_panes()) == {"p1"}
    # first transition wins, from the retired file too
    again = psr.mark_retired("p2", "pane_crashed")
    assert again["retire_reason"] == "observatory_close"
    assert len(_retired_lines()) == 1
    # every writer refuses a retired row exactly as before
    assert psr.mark_fallback("p2", "x") is None
    psr.mark_binding_pending("p2", "binding_pending:x")
    assert "binding_pending_reason" not in psr.lookup("p2")
    assert psr.mark_retired("nope", "x") is None


def test_a_retirement_between_the_two_reads_never_unclaims_a_session(reg, monkeypatch):
    """Audit rework #1: pane_records (the binders' claimed-session sets) and lookup read two
    files. Whichever read runs first, retire the pane right after it: the row must still be in
    the answer (BASE, one file, always had it)."""
    for reader in ("pane_records", "lookup"):
        psr._clear_parse_cache()
        psr._clear_retired_cache()
        for path in (psr.registry_path(), psr.retired_path()):
            if path.exists():
                path.unlink()
        psr.record_spawn("old", _rec(cli="opencode", uuid="66666666-6666-4666-8666-666666666666"))
        real_active, real_retired = psr._load_shared, psr._retired_rows
        state = {"fired": False}

        def retire_after(fn):
            def wrapped():
                out = fn()
                if not state["fired"]:
                    state["fired"] = True
                    t = threading.Thread(target=psr.mark_retired, args=("old", "observatory_close"))
                    t.start()
                    t.join(5)
                return out
            return wrapped

        monkeypatch.setattr(psr, "_load_shared", retire_after(real_active))
        monkeypatch.setattr(psr, "_retired_rows", retire_after(real_retired))
        if reader == "pane_records":
            got = psr.pane_records().get("old")
        else:
            got = psr.lookup("old")
        monkeypatch.setattr(psr, "_load_shared", real_active)
        monkeypatch.setattr(psr, "_retired_rows", real_retired)
        assert state["fired"]
        assert got is not None and got["session_uuid"].startswith("6666"), reader
        assert psr.lookup("old")["retire_reason"] == "observatory_close"


def test_a_legacy_file_with_inline_retired_rows_reads_the_same_and_migrates_on_write(reg):
    reg.mkdir(parents=True)
    legacy = {"panes": {
        "old1": dict(_rec(), pane_id="old1", retired_at="2026-11-01T00:00:00+02:00",
                     retire_reason="observatory_close"),
        "old2": dict(_rec(uuid="33333333-3333-4333-8333-333333333333"), pane_id="old2",
                     retired_at="2026-11-02T00:00:00+02:00", retire_reason="pane_crashed"),
        "live": dict(_rec(uuid="44444444-4444-4444-8444-444444444444"), pane_id="live"),
    }}
    psr.registry_path().write_text(json.dumps(legacy, indent=2), encoding="utf-8")
    before = {pid: psr.lookup(pid) for pid in ("old1", "old2", "live")}
    records_before = psr.pane_records()
    assert set(psr.provider_panes()) == {"live"}
    psr.mark_binding_pending("live", "binding_pending:wait")      # any registry write
    assert set(_active_rows()) == {"live"}
    assert sorted(r["pane_id"] for r in _retired_lines()) == ["old1", "old2"]
    for pid in ("old1", "old2"):
        assert psr.lookup(pid) == before[pid]
    assert psr.pane_records().keys() == records_before.keys()
    psr.mark_binding_pending("live", "binding_pending:again")
    assert len(_retired_lines()) == 2, "a migrated row is never appended twice"


def test_a_crash_between_append_and_rewrite_loses_and_duplicates_nothing(reg, monkeypatch):
    psr.record_spawn("p1", _rec())
    psr.record_spawn("p2", _rec(uuid="22222222-2222-4222-8222-222222222222"))
    real_write = psr.atomic_write_text
    monkeypatch.setattr(psr, "atomic_write_text",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("power cut")))
    with pytest.raises(OSError):
        psr.mark_retired("p1", "observatory_close")
    monkeypatch.setattr(psr, "atomic_write_text", real_write)
    # appended, not yet dropped from the active file: still reads as NOT retired from the
    # active copy (the write did not land), and nothing is lost
    assert [r["pane_id"] for r in _retired_lines()] == ["p1"]
    assert "p1" in _active_rows()
    retired = psr.mark_retired("p1", "observatory_close")
    assert retired["retire_reason"] == "observatory_close"
    assert "p1" not in _active_rows()
    assert psr.lookup("p1")["retire_reason"] == "observatory_close"
    assert psr.lookup("p2")["effective_source"] == "provider"


def test_a_torn_final_line_is_skipped_and_the_next_append_starts_clean(reg):
    psr.record_spawn("p1", _rec())
    psr.record_spawn("p2", _rec(uuid="22222222-2222-4222-8222-222222222222"))
    psr.mark_retired("p1", "observatory_close")
    with open(psr.retired_path(), "ab") as fh:
        fh.write(b'{"pane_id":"torn","retired_at":"x"')        # a crash mid-append
    assert psr.lookup("torn") is None
    psr.mark_retired("p2", "pane_crashed")
    assert psr.lookup("p2")["retire_reason"] == "pane_crashed"
    assert psr.lookup("p1")["retire_reason"] == "observatory_close"
    psr._clear_retired_cache()                                   # a fresh process reads the same
    assert psr.lookup("p2")["retire_reason"] == "pane_crashed"
    assert psr.lookup("torn") is None


def test_a_recycled_pane_id_reads_its_newest_instance(reg):
    psr.record_spawn("p1", _rec(), session_started_at="first")
    psr.mark_retired("p1", "observatory_close")
    psr.record_spawn("p1", _rec(uuid="55555555-5555-4555-8555-555555555555"),
                     session_started_at="second")
    assert not psr.lookup("p1").get("retired_at"), "the live instance wins"
    assert psr.lookup("p1")["session_started_at"] == "second"
    assert set(psr.provider_panes()) == {"p1"}
    psr.mark_retired("p1", "pane_crashed")
    assert psr.lookup("p1")["retire_reason"] == "pane_crashed"
    assert psr.lookup("p1")["session_started_at"] == "second"


def test_the_retired_index_reads_only_what_was_appended(reg, monkeypatch):
    for i in range(3):
        psr.record_spawn(f"p{i}", _rec(uuid=f"{i}" * 8 + "-1111-4111-8111-111111111111"))
    psr.mark_retired("p0", "a")
    assert psr.lookup("p0")["retire_reason"] == "a"
    seen = []
    real = json.loads
    monkeypatch.setattr(psr, "json", SimpleNamespace(
        loads=lambda raw, *a, **k: seen.append(raw) or real(raw, *a, **k), dumps=json.dumps))
    for _ in range(10):
        psr.lookup("p0")
    assert seen == [], "an unchanged retired file is not parsed again"
    psr.mark_retired("p1", "b")
    psr.lookup("p1")
    retired_parses = [r for r in seen if '"panes"' not in str(r)]
    assert len(retired_parses) == 1 and '"pane_id":"p1"' in retired_parses[0], \
        "only the appended line is parsed"


# ============================================================ 1. batched retirement

def test_mark_retired_many_is_one_append_and_one_rewrite_with_single_call_answers(reg, monkeypatch):
    for i in range(6):
        psr.record_spawn(f"p{i}", _rec(uuid=f"{i}" * 8 + "-1111-4111-8111-111111111111"))
    psr.mark_retired("p5", "first")
    saves = _count_saves(monkeypatch)
    items = [(f"p{i}", "observatory_close", f"S{i}") for i in range(5)] + \
            [("p5", "second", None), ("missing", "x", None)]
    out = psr.mark_retired_many(items)
    assert saves == {"active": 1, "append": 1}
    assert all(out[f"p{i}"]["retire_reason"] == "observatory_close" for i in range(5))
    assert out["p5"]["retire_reason"] == "first", "first transition wins"
    assert out["missing"] is None
    assert _active_rows() == {}
    assert sorted(r["pane_id"] for r in _retired_lines()) == [f"p{i}" for i in range(6)]


def test_concurrent_retirements_are_group_committed(reg, monkeypatch):
    k = 8
    for i in range(k):
        psr.record_spawn(f"p{i}", _rec(uuid=f"{i}" * 8 + "-1111-4111-8111-111111111111"))
    saves = _count_saves(monkeypatch)
    answers = {}
    with psr._REGISTRY_LOCK:            # another writer is mid-transaction
        threads = [threading.Thread(
            target=lambda i=i: answers.__setitem__(i, psr.mark_retired(f"p{i}", f"r{i}")))
            for i in range(k)]
        for t in threads:
            t.start()
        deadline = time.monotonic() + 5
        while len(psr._RETIRE_QUEUE) < k and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(psr._RETIRE_QUEUE) == k
    for t in threads:
        t.join(5)
    assert saves == {"active": 1, "append": 1}, "K concurrent retirements, ONE write"
    for i in range(k):
        assert answers[i]["retire_reason"] == f"r{i}"
        assert psr.lookup(f"p{i}")["retire_reason"] == f"r{i}"


def test_after_close_many_ticks_each_pane_then_retires_all_in_one_write(reg, monkeypatch):
    rows = [{"pane_id": f"p{i}", "created_at": f"S{i}"} for i in range(4)]
    for i in range(4):
        psr.record_spawn(f"p{i}", _rec(uuid=f"{i}" * 8 + "-1111-4111-8111-111111111111"))
    psr.mark_retired("p3", "earlier")
    ticks = []
    monkeypatch.setattr(pc, "tick_pane", lambda row, **kw: ticks.append(
        (row["pane_id"], kw.get("final"), psr.lookup(row["pane_id"]).get("retired_at"))) or {})
    saves = _count_saves(monkeypatch)
    out = pane_lifecycle.after_close_many(rows)
    assert [t[0] for t in ticks] == ["p0", "p1", "p2"]
    assert all(final is True and not retired for _p, final, retired in ticks), \
        "the final pass runs BEFORE retirement"
    assert saves == {"active": 1, "append": 1}
    assert {p: v["provider_retired"] for p, v in out.items()} == {
        "p0": True, "p1": True, "p2": True, "p3": False}
    assert all(psr.lookup(f"p{i}")["retire_reason"] == "observatory_close" for i in range(3))
    assert psr.lookup("p3")["retire_reason"] == "earlier"


def test_a_row_without_an_id_is_answered_not_retired(reg):
    assert pane_lifecycle.after_close({}) == {"provider_retired": False, "archive_warning": ""}
    assert pane_lifecycle.after_crash({"pane_id": ""}) == {"provider_retired": False,
                                                           "archive_warning": ""}


def test_a_gc_sweep_retires_all_its_dead_panes_in_one_write(reg, monkeypatch):
    for i in range(3):
        psr.record_spawn(f"d{i}", _rec(uuid=f"{i}" * 8 + "-1111-4111-8111-111111111111"))
    saves = _count_saves(monkeypatch)
    out = pane_lifecycle.reconcile_live_panes(
        [{"pane_id": f"d{i}", "dead": True, "created_at": "S"} for i in range(3)])
    assert out["retired"] == ["d0", "d1", "d2"] and out["crashed"] == ["d0", "d1", "d2"]
    assert saves["append"] == 1
    assert all(psr.lookup(f"d{i}")["retire_reason"] == "pane_crashed" for i in range(3))


# ============================================================ 4. per-pane lifecycle locks

def test_a_close_does_not_wait_for_another_panes_pass(reg, monkeypatch):
    psr.record_spawn("A", _rec())
    psr.record_spawn("B", _rec(uuid="22222222-2222-4222-8222-222222222222"))
    monkeypatch.setattr(pc, "tick_pane", lambda row, **kw: {})
    held, release = threading.Event(), threading.Event()

    def long_pass_on_b():
        with pc.lifecycle_guard("B"):
            held.set()
            release.wait(10)

    t = threading.Thread(target=long_pass_on_b)
    t.start()
    done = threading.Event()
    closer = None
    try:
        held.wait(5)
        started = time.monotonic()
        out = pane_lifecycle.after_close({"pane_id": "A"})
        assert time.monotonic() - started < 2.0
        assert out["provider_retired"] is True
        # ...while a close of B itself waits for B's pass to end
        closer = threading.Thread(target=lambda: (pane_lifecycle.after_close({"pane_id": "B"}),
                                                  done.set()))
        closer.start()
        assert not done.wait(0.3), "a close crossed its own pane's running pass"
        release.set()
        assert done.wait(5)
    finally:
        # never leave B's close to finish after the registry fixture is undone
        release.set()
        t.join(5)
        if closer is not None:
            closer.join(5)


def test_the_fleet_tick_never_ticks_a_pane_retired_after_its_snapshot(reg, monkeypatch):
    psr.record_spawn("p1", _rec())
    snapshot = psr.provider_panes()
    psr.mark_retired("p1", "observatory_close")       # a close landed after the snapshot
    monkeypatch.setattr(pc.registry, "provider_panes", lambda: snapshot)
    called = []
    monkeypatch.setattr(pc, "_tick_pane", lambda *a, **k: called.append(a) or {})
    report = pc.tick([{"pane_id": "p1"}])
    assert called == [] and report["p1"] == {"skipped": "not_active_provider"}


def test_bindings_never_interleave_across_panes(monkeypatch):
    inside, overlap = [], []
    lock = threading.Lock()

    def slow_bind(pane_id, *a, **k):
        with lock:
            if inside:
                overlap.append((inside[0], pane_id))
            inside.append(pane_id)
        time.sleep(0.05)
        with lock:
            inside.remove(pane_id)
        return {"waiting": "x"}

    monkeypatch.setattr(pc, "_bind_pane_locked", slow_bind)
    threads = [threading.Thread(target=pc._bind_pane, args=(f"p{i}", {}, None, None))
               for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert overlap == []


def test_pane_locks_are_released_with_their_last_holder():
    pc._pane_lock("ephemeral-pane")
    import gc
    gc.collect()
    assert "ephemeral-pane" not in pc._PANE_LOCKS


# ============================================================ 4. close ordering + bulk close

def _close_rig(monkeypatch, tmp_path, ids, *, kill_delay=0.0, kill_fails=(), present=None,
               hold=None, final_hold=None, final_screens=None):
    monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / "pane_logs")
    monkeypatch.setattr(config, "RECORDER_ENABLED", True)
    recorder_store._reset_state()
    rows = [{"pane_id": i, "addr": i, "agent_kind": "claude", "command": "claude",
             "created_at": "2026-11-21T05:00:00", "pid": 7, "dead": False, "cwd": "/tmp/w"}
            for i in (present if present is not None else ids)]
    # seed an open recording for each pane, as the poller would have
    recorder_store.sync(rows, {r["pane_id"]: "hello\nworld" for r in rows}, time.time())
    events = []
    ev_lock = threading.Lock()
    state = {"in_kill": 0, "max_in_kill": 0}

    def note(e):
        with ev_lock:
            events.append(e)

    monkeypatch.setattr(actions.holo_terminal, "list_panes", lambda: [dict(r) for r in rows])
    monkeypatch.setattr(actions.holo_terminal, "list_panes_rich", lambda: [dict(r) for r in rows])
    monkeypatch.setattr(ledger_consumer, "consume_pane",
                        lambda row: note(("drain", row["pane_id"])) or {"error": None, "gap": 0})
    def tick_pane(row, **kw):
        pid = row["pane_id"]
        if kw.get("final") and final_hold and pid in final_hold:
            note(("final_paused", pid))
            final_hold[pid].wait(10)
        note(("final" if kw.get("final") else "tick", pid))
        return {}

    monkeypatch.setattr(pc, "tick_pane", tick_pane)

    def kill(pid, force=False):
        with ev_lock:
            state["in_kill"] += 1
            state["max_in_kill"] = max(state["max_in_kill"], state["in_kill"])
        note(("kill", pid))
        time.sleep(kill_delay)
        if hold and pid in hold:
            hold[pid].wait(10)
        note(("kill_ack", pid))
        with ev_lock:
            state["in_kill"] -= 1
        if pid in kill_fails:
            return {"ok": False, "error": "boom"}
        return {"ok": True}

    monkeypatch.setattr(actions.ptyd_client, "kill", kill)
    # the close's pre-kill capture (never a real ptyd read in these tests)
    screens = final_screens if final_screens is not None else {}
    monkeypatch.setattr(actions.holo_terminal, "capture_fresh_seq",
                        lambda pid: note(("final_capture", pid))
                        or (screens.get(pid, "hello\nworld"), holo_terminal.next_read_seq()))
    real_finalize = recorder_store.finalize_explicit_close
    monkeypatch.setattr(recorder_store, "finalize_explicit_close",
                        lambda sid, pane, now: note(("seal", sid)) or real_finalize(sid, pane, now))
    return SimpleNamespace(events=events, state=state, rows=rows)


def _states():
    return {r["sid"]: r["state"] for r in recorder_store.list_recordings()}


def test_bulk_close_drains_before_each_kill_kills_in_parallel_and_seals_closed(
        reg, tmp_path, monkeypatch):
    ids = [f"b{i:011d}" for i in range(10)]
    for i, pid in enumerate(ids):
        psr.record_spawn(pid, _rec(uuid=f"{i % 10}" * 8 + "-1111-4111-8111-111111111111"))
    rig = _close_rig(monkeypatch, tmp_path, ids, kill_delay=0.1)
    saves = _count_saves(monkeypatch)
    out = actions.close_panes(ids + [ids[0]])           # a duplicate id closes once
    assert out["ok"] is True and out["requested"] == 10 and out["closed"] == 10
    assert list(out["results"]) == ids
    for pid in ids:
        assert out["results"][pid] == {"ok": True, "closed": True, "archive_finalized": True,
                                       "provider_retired": True, "archive_warning": ""}
        ev = [e for e, p in rig.events if p == pid]
        assert ev == ["drain", "tick", "final_capture", "kill", "kill_ack", "final", "seal"], (pid, ev)
        assert psr.lookup(pid)["retire_reason"] == "observatory_close"
    assert 1 < rig.state["max_in_kill"] <= actions.CLOSE_PARALLEL
    assert saves == {"append": 1, "active": 1}, "ONE retirement write for the whole bulk close"
    assert set(_states().values()) == {"closed"}
    assert pane_lifecycle.closing_rows() == {}


def _recorder_passes(live_rows, gone, now):
    """Two recorder passes whose ptyd list no longer has the ``gone`` panes and marks them closed
    on request, seen through the history pass's hold exactly as runtime/loops hands them over."""
    from runtime import loops
    for _ in range(2):
        listed = holo_terminal._PaneRows([dict(r) for r in live_rows],
                                         closed_on_request={g: now for g in gone})
        rec_panes, rec_caps = loops._hold_closing_panes(listed, {})
        recorder_store.sync(rec_panes, rec_caps, time.time())


def _gc_sweeps(live_rows, gone, now):
    """Three GC sweeps that no longer list the ``gone`` panes — one carrying a dead row for them,
    the last past the missing-pane minimum age."""
    pane_lifecycle.reconcile_live_panes([dict(r) for r in live_rows])
    pane_lifecycle.reconcile_live_panes([dict(r) for r in live_rows]
                                        + [{"pane_id": g, "dead": True} for g in gone],
                                        now_epoch=now + 60)
    pane_lifecycle.reconcile_live_panes([dict(r) for r in live_rows], now_epoch=now + 120)


def test_a_pane_waiting_on_a_siblings_kill_stays_protected_until_its_own_archive(
        reg, tmp_path, monkeypatch):
    """Audit reworks #1/#2: pane B's kill acknowledgement is held. Pane A, killed, waits for the
    batch's one retirement write — and while it waits, GC never retires it as crashed/missing and
    the recorder never seals it. When B answers, A gets its final provider read, observatory_close
    retirement and CLOSED seal."""
    a, b = "a00000000001", "b00000000002"
    psr.record_spawn(a, _rec())
    psr.record_spawn(b, _rec(uuid="22222222-2222-4222-8222-222222222222"))
    release_b = threading.Event()
    rig = _close_rig(monkeypatch, tmp_path, [a, b], hold={b: release_b})
    saves = _count_saves(monkeypatch)
    done = {}
    t = threading.Thread(target=lambda: done.update(actions.close_panes([a, b])))
    t.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and ("kill_ack", a) not in rig.events:
            time.sleep(0.01)
        assert ("kill_ack", a) in rig.events and ("kill_ack", b) not in rig.events
        live_b = [r for r in rig.rows if r["pane_id"] == b]
        _gc_sweeps(live_b, [a], time.time())
        _recorder_passes(live_b, [a], time.time())
        assert not psr.lookup(a).get("retired_at"), "GC retired a pane its close still owns"
        assert _states()[a] == "open", "the recorder sealed a pane before its close archived it"
        assert ("final", a) not in rig.events
        saves.update(active=0, append=0)            # the GC sweeps' own missing-marks
    finally:
        release_b.set()
        t.join(10)
    assert [e for e, p in rig.events if p == a][-2:] == ["final", "seal"]
    for pid in (a, b):
        assert done["results"][pid]["provider_retired"] is True
        assert psr.lookup(pid)["retire_reason"] == "observatory_close"
    assert _states() == {a: "closed", b: "closed"}
    assert saves == {"append": 1, "active": 1}
    assert pane_lifecycle.closing_rows() == {}


@pytest.mark.parametrize("bulk", [False, True])
def test_a_close_stalled_in_its_final_read_is_never_archived_early_or_retired_as_missing(
        reg, tmp_path, monkeypatch, bulk):
    """Audit rework #2 (after-seal race): pause A's close inside its final provider read, after
    its own successful kill. Meanwhile the recordings must not show A closed, GC sweeps that see
    A gone (and ptyd's closed-on-request mark) must not retire it, and the recorder pass must not
    seal it. Released, the close reports provider_retired, and A ends observatory_close + CLOSED.
    Same for a single close and a bulk close."""
    a, other = "a00000000001", "o00000000002"
    psr.record_spawn(a, _rec())
    psr.record_spawn(other, _rec(uuid="22222222-2222-4222-8222-222222222222"))
    pause = threading.Event()
    rig = _close_rig(monkeypatch, tmp_path, [a, other], final_hold={a: pause},
                     present=[a, other])
    done = {}
    call = (lambda: done.update(actions.close_panes([a]))) if bulk else (
        lambda: done.update({a: actions.close_pane(a)}))
    t = threading.Thread(target=call)
    t.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and ("final_paused", a) not in rig.events:
            time.sleep(0.01)
        assert ("final_paused", a) in rig.events
        assert _states()[a] == "open"
        live_other = [r for r in rig.rows if r["pane_id"] == other]
        _recorder_passes(live_other, [a], time.time())
        assert _states()[a] == "open" and _states()[other] == "open"
        # GC must wait for A's close (it holds A's lifecycle guard through its final read) and
        # then find A retired by that close — never retire it as crashed or missing itself
        gc_thread = threading.Thread(target=_gc_sweeps, args=(live_other, [a], time.time()))
        gc_thread.start()
        gc_thread.join(0.3)
        assert not psr.lookup(a).get("retired_at")
    finally:
        pause.set()
        t.join(10)
    gc_thread.join(10)
    assert not gc_thread.is_alive()
    result = done["results"][a] if bulk else done[a]
    assert result["closed"] is True and result["provider_retired"] is True
    assert psr.lookup(a)["retire_reason"] == "observatory_close"
    assert _states()[a] == "closed"
    assert pane_lifecycle.closing_rows() == {}


def test_gc_retires_a_pane_again_once_a_failed_close_has_let_it_go(reg, tmp_path, monkeypatch):
    """The protection lasts exactly as long as the close: a pane whose kill failed is released at
    once, and a pane that later dies is retired by GC as before."""
    a = "f00000000001"
    psr.record_spawn(a, _rec())
    _close_rig(monkeypatch, tmp_path, [a], kill_fails={a})
    out = actions.close_pane(a)
    assert out["ok"] is False and pane_lifecycle.closing_rows() == {}
    res = pane_lifecycle.after_crash({"pane_id": a})
    assert res["provider_retired"] is True
    assert psr.lookup(a)["retire_reason"] == "pane_crashed"


def test_a_close_owns_its_panes_and_only_it_can_release_them():
    first, second = object(), object()
    try:
        assert pane_lifecycle.begin_close([{"pane_id": "p1"}, {"pane_id": "p2"}], first) \
            == {"p1", "p2"}
        assert pane_lifecycle.begin_close([{"pane_id": "p2"}, {"pane_id": "p3"}], second) == {"p3"}
        pane_lifecycle.end_close(["p1", "p2", "p3"], second)     # second releases only p3
        assert sorted(pane_lifecycle.closing_rows()) == ["p1", "p2"]
        pane_lifecycle.end_close(["p1"], first)
        assert sorted(pane_lifecycle.closing_rows()) == ["p2"]
    finally:
        pane_lifecycle.end_close(["p1", "p2", "p3"], first)
        pane_lifecycle.end_close(["p1", "p2", "p3"], second)
    assert pane_lifecycle.closing_rows() == {}


@pytest.mark.parametrize("second_is_bulk", [False, True])
def test_an_overlapping_close_of_the_same_pane_is_refused_and_never_clears_its_protection(
        reg, tmp_path, monkeypatch, second_is_bulk):
    """Audit rework #3: a bulk close of A and B is waiting on B's held kill when a second close of
    A arrives (A still listed by ptyd). The second close is refused BEFORE any recorder intent,
    drain or kill, and A stays protected: GC and recorder passes leave it alone until the first
    close has given it its final read, observatory_close retirement and CLOSED seal."""
    a, b = "a00000000001", "b00000000002"
    psr.record_spawn(a, _rec())
    psr.record_spawn(b, _rec(uuid="22222222-2222-4222-8222-222222222222"))
    release_b = threading.Event()
    rig = _close_rig(monkeypatch, tmp_path, [a, b], hold={b: release_b})
    cancelled = []
    real_cancel = recorder_store.cancel_close_requested
    monkeypatch.setattr(recorder_store, "cancel_close_requested",
                        lambda sid: cancelled.append(sid) or real_cancel(sid))
    done = {}
    t = threading.Thread(target=lambda: done.update(actions.close_panes([a, b])))
    t.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and ("kill_ack", a) not in rig.events:
            time.sleep(0.01)
        assert ("kill_ack", a) in rig.events and ("kill_ack", b) not in rig.events
        before = list(rig.events)
        if second_is_bulk:
            second = actions.close_panes([a])
            assert second["closed"] == 0 and second["ok"] is False
            second = second["results"][a]
        else:
            second = actions.close_pane(a)
        assert second == {"ok": False, "closed": False,
                          "error": f"pane {a} is already being closed — close refused"}
        assert rig.events == before, "the refused close drained, ticked or killed"
        assert cancelled == [], "the refused close touched the first close's recorder intent"
        assert pane_lifecycle.is_closing(a)
        live_b = [r for r in rig.rows if r["pane_id"] == b]
        _gc_sweeps(live_b, [a], time.time())
        _recorder_passes(live_b, [a], time.time())
        assert not psr.lookup(a).get("retired_at")
        assert _states()[a] == "open"
    finally:
        release_b.set()
        t.join(10)
    assert done["results"][a] == {"ok": True, "closed": True, "archive_finalized": True,
                                  "provider_retired": True, "archive_warning": ""}
    assert psr.lookup(a)["retire_reason"] == "observatory_close"
    assert [e for e, p in rig.events if p == a][-2:] == ["final", "seal"]
    assert _states() == {a: "closed", b: "closed"}
    assert pane_lifecycle.closing_rows() == {}


@pytest.mark.parametrize("late_request", [False, True])
@pytest.mark.parametrize("pause", ["before_recorder_view", "inside_recorder_sync"])
def test_a_history_pass_that_captured_a_pane_before_its_close_never_reopens_it(
        reg, tmp_path, monkeypatch, pause, late_request):
    """Audit reworks #4 and #5 (the first race is also on the start commit). A history pass lists
    and captures pane P (its screen now shows SENTINEL), then pauses before handing that to the
    recorder. P prints one more line (LAST) and is closed and sealed meanwhile; with
    ``late_request`` a second close request that passed its existence gate BEFORE the close won
    reaches its claim only afterwards. Resumed, the pass must not reopen P's recording, and a later
    pass with ptyd's closed-on-request mark must leave exactly ONE recording of P, CLOSED, holding
    SENTINEL and LAST once each: the text read before the kill is in the archive whatever the
    order. The late request is refused as gone and never un-seals P."""
    from runtime import loops
    from observatory.session_store import SessionStore
    pid = "h00000000001"
    rig = _close_rig(monkeypatch, tmp_path, [pid],
                     final_screens={pid: "hello\nSENTINEL\nLAST\n"})
    monkeypatch.setattr(loops, "_session_store", SessionStore())
    loops._history_watch.clear()
    monkeypatch.setattr(loops.holo_terminal, "capture", lambda p, **k: "hello\nSENTINEL\n")
    stale = [dict(r, last_activity=1.0, pane_width=80, pane_height=24) for r in rig.rows]
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: holo_terminal._PaneRows([dict(r) for r in stale]))
    entered, go = threading.Event(), threading.Event()
    if pause == "before_recorder_view":
        real_view = loops._recorder_view

        def paused_view():
            entered.set()
            go.wait(10)
            return real_view()
        monkeypatch.setattr(loops, "_recorder_view", paused_view)
    else:
        real_sync = recorder_store.sync

        def paused_sync(panes, captures, now):
            if threading.current_thread() is history:
                entered.set()
                go.wait(10)
            return real_sync(panes, captures, now)
        monkeypatch.setattr(loops._recorder, "sync", paused_sync)
    late_at_claim, late_go, late_out = threading.Event(), threading.Event(), {}
    late = None
    if late_request:
        real_begin = pane_lifecycle.begin_close

        def begin(rows, owner):
            if threading.current_thread() is late:
                late_at_claim.set()
                late_go.wait(10)
            return real_begin(rows, owner)
        monkeypatch.setattr(pane_lifecycle, "begin_close", begin)
    history = threading.Thread(target=loops._history_pass)
    history.start()
    closer = None
    out = {}
    try:
        assert entered.wait(5)
        if late_request:
            late = threading.Thread(target=lambda: late_out.update(actions.close_pane(pid)))
            late.start()
            assert late_at_claim.wait(5)        # gated while P was alive, not yet claimed
        closer = threading.Thread(target=lambda: out.update(actions.close_pane(pid)))
        closer.start()
        if pause == "before_recorder_view":
            closer.join(10)
            assert out.get("closed") is True and ("seal", pid) in rig.events
        else:
            closer.join(0.3)
            assert ("seal", pid) not in rig.events, "the seal crossed a running recorder sync"
    finally:
        late_go.set()
        if late is not None:
            late.join(10)
        go.set()
        history.join(10)
        if closer is not None:
            closer.join(10)
    assert out.get("closed") is True
    if late_request:
        if pause == "before_recorder_view":
            assert late_out == {"ok": False, "closed": False,
                                "error": f"pane {pid} no longer exists — close refused"}
        else:   # the winner was still waiting on the history pass: refused as busy
            assert late_out["ok"] is False and "close refused" in late_out["error"]
        assert sum(1 for e, p in rig.events if e == "kill" and p == pid) == 1
    # a fresh pass: ptyd no longer lists P and marks it closed on request
    monkeypatch.setattr(loops._recorder, "sync", recorder_store.sync)
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: holo_terminal._PaneRows([], closed_on_request={pid: time.time()}))
    loops._history_pass()
    recs = [r for r in recorder_store.list_recordings() if r["sid"] == pid]
    assert [r["state"] for r in recs] == ["closed"], recs
    logs = sorted((tmp_path / "pane_logs").rglob(f"{pid}*.log"))
    assert len(logs) == 1, logs
    text = logs[0].read_text(encoding="utf-8")
    assert text.count("SENTINEL") == 1 and text.count("LAST") == 1, text
    assert pane_lifecycle.is_sealed(pid) and pane_lifecycle.closing_rows() == {}


def test_the_final_capture_completes_the_recording_and_seals_nothing_else(reg, tmp_path,
                                                                           monkeypatch):
    """Audit rework #5: the close hands the recorder its pre-kill capture through an UNTRUSTED
    ``sync`` — the closed panes' recordings gain their last lines, and no other pane's recording
    is sealed or aged by those one-pane passes (two trusted ones would seal Q as crashed)."""
    p1, p2, q = "p10000000001", "p20000000002", "q00000000003"
    _close_rig(monkeypatch, tmp_path, [p1, p2, q],
               final_screens={p1: "hello\nworld\nBYE1\n", p2: "hello\nworld\nBYE2\n"})
    actions.close_pane(p1)
    actions.close_pane(p2)
    assert _states() == {p1: "closed", p2: "closed", q: "open"}
    for pid, word in ((p1, "BYE1"), (p2, "BYE2")):
        text = (tmp_path / "pane_logs" / "closed" / f"{pid}.log").read_text(encoding="utf-8")
        assert text.count(word) == 1 and text.count("world") == 1


def test_a_pane_the_recorder_is_not_recording_gets_no_final_read(reg, tmp_path, monkeypatch):
    pid = "n00000000001"
    rig = _close_rig(monkeypatch, tmp_path, [pid])
    recorder_store._reset_state()               # the recorder holds no frame for it
    actions.close_pane(pid)
    assert ("final_capture", pid) not in rig.events


def _chrono_rig(monkeypatch, tmp_path, pid, *, own, newer, hold=None):
    """A close of ``pid`` whose own pre-kill read shows ``own``; history passes that read
    ``newer`` (later). Returns the rig and a runner for one history pass over the live pane."""
    from runtime import loops
    from observatory.session_store import SessionStore
    rig = _close_rig(monkeypatch, tmp_path, [pid], final_screens={pid: own}, hold=hold)
    monkeypatch.setattr(loops, "_session_store", SessionStore())
    loops._history_watch.clear()
    monkeypatch.setattr(loops.holo_terminal, "capture", lambda p, **k: newer)
    live = [dict(r, last_activity=2.0, pane_width=80, pane_height=24) for r in rig.rows]
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: holo_terminal._PaneRows([dict(r) for r in live]))
    return rig, loops


def _closed_text(monkeypatch, tmp_path, pid):
    from runtime import loops
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich", lambda: holo_terminal._PaneRows(
        [], closed_on_request={pid: time.time()}))
    loops._history_pass()                      # a fresh pass after the close
    recs = [r for r in recorder_store.list_recordings() if r["sid"] == pid]
    assert [r["state"] for r in recs] == ["closed"], recs
    logs = sorted((tmp_path / "pane_logs").rglob(f"{pid}*.log"))
    assert len(logs) == 1, logs
    return logs[0].read_text(encoding="utf-8")


def test_a_close_never_feeds_its_older_frame_after_a_newer_one(reg, tmp_path, monkeypatch):
    """Audit rework #6 (ordered): the close reads START, then (held at its kill) the pane prints
    NEWER and a history pass records START+NEWER. The close's older frame must not be fed after
    it — the recorder would append START again as a repaint."""
    pid = "c00000000001"
    release = threading.Event()
    rig, loops = _chrono_rig(monkeypatch, tmp_path, pid, own="hello\nworld\nSTART\n",
                             newer="hello\nworld\nSTART\nNEWER\n", hold={pid: release})
    out = {}
    closer = threading.Thread(target=lambda: out.update(actions.close_pane(pid)))
    closer.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and ("kill", pid) not in rig.events:
            time.sleep(0.01)
        assert ("final_capture", pid) in rig.events and ("kill", pid) in rig.events
        loops._history_pass()                  # the pane is still live: START+NEWER recorded
        opened = (tmp_path / "pane_logs" / "open" / f"{pid}.log").read_text(encoding="utf-8")
        assert opened.count("NEWER") == 1
    finally:
        release.set()
        closer.join(10)
    assert out["closed"] is True and out["archive_finalized"] is True
    text = _closed_text(monkeypatch, tmp_path, pid)
    assert text.count("START") == 1 and text.count("NEWER") == 1, text
    assert text.index("START") < text.index("NEWER")


def test_a_newer_frame_a_held_pass_read_before_the_kill_reaches_the_archive(
        reg, tmp_path, monkeypatch):
    """Audit rework #6 (held): the close reads START; a history pass then reads START+NEWER while
    the pane is still live, and is held before handing it to the recorder. The close must seal
    WITH that newer frame (the pass offered it); the resumed pass, finding the pane sealed, drops
    it — one recording, START and NEWER once each."""
    pid = "c00000000002"
    release = threading.Event()
    rig, loops = _chrono_rig(monkeypatch, tmp_path, pid, own="hello\nworld\nSTART\n",
                             newer="hello\nworld\nSTART\nNEWER\n", hold={pid: release})
    entered, go = threading.Event(), threading.Event()
    real_view = loops._recorder_view

    def paused_view():
        entered.set()
        go.wait(10)
        return real_view()
    monkeypatch.setattr(loops, "_recorder_view", paused_view)
    out = {}
    closer = threading.Thread(target=lambda: out.update(actions.close_pane(pid)))
    closer.start()
    history = threading.Thread(target=loops._history_pass)
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and ("kill", pid) not in rig.events:
            time.sleep(0.01)
        history.start()
        assert entered.wait(5)                 # the pass read START+NEWER and is held
        release.set()
        closer.join(10)
        assert out["closed"] is True and ("seal", pid) in rig.events
    finally:
        release.set()
        go.set()
        if history.is_alive() or history.ident:
            history.join(10)
        closer.join(10)
    monkeypatch.setattr(loops, "_recorder_view", real_view)
    text = _closed_text(monkeypatch, tmp_path, pid)
    assert text.count("START") == 1 and text.count("NEWER") == 1, text


def test_the_history_pass_never_feeds_a_closing_panes_frame_older_than_the_last_fed():
    from runtime import loops
    owner = object()
    pane_lifecycle.begin_close([{"pane_id": "z1"}], owner)
    try:
        pane_lifecycle.frame_fed("z1", 10.0)
        listed = holo_terminal._PaneRows([{"pane_id": "z1", "dead": False},
                                          {"pane_id": "z2", "dead": False}])
        caps = {"z1": "old frame", "z2": "other"}
        _rows, held = loops._hold_closing_panes(listed, caps, {"z1": 5.0, "z2": 1.0})
        assert held["z1"] is recorder_store.UNCHANGED and held["z2"] == "other"
        _rows, held = loops._hold_closing_panes(listed, caps, {"z1": 11.0, "z2": 1.0})
        assert held["z1"] == "old frame"
        pane_lifecycle.offer_frame("z1", "f", 12.0)
        pane_lifecycle.offer_frame("z1", "older", 3.0)
        assert pane_lifecycle.newest_offered("z1") == ("f", 12.0)
    finally:
        pane_lifecycle.end_close(["z1"], owner)
    assert pane_lifecycle.newest_offered("z1") is None and pane_lifecycle.last_fed("z1") is None
    pane_lifecycle.offer_frame("z1", "f", 1.0)            # not closing: nothing kept
    assert pane_lifecycle.newest_offered("z1") is None


def test_the_close_read_never_enters_the_shared_capture_cache(caps):
    """Audit rework #6: the close's fresh read is its own. Stored in the shared cache stamped
    after its round trip, a background tick listed during that round trip would reuse it as newer
    than its list. It is not cached at all."""
    caps.screens[("s1", "strip")] = "OLDER"
    text, seq = holo_terminal.capture_fresh_seq("s1")
    assert text == "OLDER" and isinstance(seq, int)
    assert holo_terminal._caps == {}
    caps.screens[("s1", "strip")] = "NEWER"
    with holo_terminal.capture_tick([_p("s1", 5.0)], time.monotonic()):
        assert holo_terminal.capture("s1", scrollback=True) == "NEWER"
    assert caps.calls == [("s1", "strip"), ("s1", "strip")]


def test_a_capture_reports_its_read_number(caps):
    """Ordered strip reads (the recorder's feeders) are numbered; everything else is not."""
    with holo_terminal.ordered_strip_reads():
        holo_terminal.capture("s2", scrollback=True)
        first = holo_terminal.last_capture_seq()
        assert isinstance(first, int)
        with holo_terminal.capture_tick([_p("s2", 5.0)], time.monotonic() - 100.0):
            holo_terminal.capture("s2", scrollback=True)  # reused: same read, same number
            assert holo_terminal.last_capture_seq() == first
        holo_terminal.capture("s9", scrollback=True)
        assert holo_terminal.last_capture_seq() > first   # a later read, a larger number
        caps.screens[("s3", "strip")] = ""
        holo_terminal.capture("s3", scrollback=True)
        assert holo_terminal.last_capture_seq() is None   # a failed read has no number
        holo_terminal.capture("s4")                        # a screen read is never ordered
        assert holo_terminal.last_capture_seq() is None
    holo_terminal.capture("s5", scrollback=True)           # a page route's read: unordered
    assert holo_terminal.last_capture_seq() is None
    holo_terminal.reset_capture_seq()
    assert holo_terminal.last_capture_seq() is holo_terminal.NO_STAMP


def test_an_ordered_reader_reuses_only_numbered_cached_reads(caps):
    holo_terminal.capture("s6", scrollback=True)           # unordered, cached, no number
    with holo_terminal.capture_tick([_p("s6", 5.0)], time.monotonic() - 100.0):
        with holo_terminal.ordered_strip_reads():
            holo_terminal.capture("s6", scrollback=True)
            assert isinstance(holo_terminal.last_capture_seq(), int)
    assert caps.calls == [("s6", "strip"), ("s6", "strip")]


def test_strip_reads_of_one_pane_are_served_one_at_a_time_and_numbered_in_that_order(
        monkeypatch):
    """Audit reworks #7/#8: request start time is not ptyd's serve order. The recorder's feeders
    (ordered reads, and the close's read) let one strip read per pane be in flight and number each
    under the pane's read lock, after ptyd answered, so per pane the numbers follow serve order.
    An ordered reader that cannot get the lock in time does an ordinary read instead — real text,
    no number, never "". A page route's read never waits at all; another pane is not held up."""
    monkeypatch.setattr(holo_terminal, "_caps", {})
    monkeypatch.setattr(holo_terminal, "_READ_WAIT_S", 0.3)
    first_in, release = threading.Event(), threading.Event()
    calls = []
    served = {}

    def snapshot(sid, timeout=None, render="raw"):
        calls.append(sid)
        served[(sid, calls.count(sid))] = holo_terminal.next_read_seq()
        if sid == "p1" and calls.count("p1") == 1:
            first_in.set()
            release.wait(10)
            return "first"
        return f"{sid}-text"
    monkeypatch.setattr(holo_terminal.ptyd_client, "snapshot", snapshot)
    got = {}
    closer = threading.Thread(target=lambda: got.update(close=holo_terminal.capture_fresh_seq("p1")))
    closer.start()
    assert first_in.wait(5)
    started = time.monotonic()
    assert holo_terminal.capture("p1", scrollback=True) == "p1-text"     # a route: no wait
    assert time.monotonic() - started < 0.2 and holo_terminal.last_capture_seq() is None
    with holo_terminal.ordered_strip_reads():
        started = time.monotonic()
        # the same pane, ordered: waits for the read in flight, then reads unordered — real text
        assert holo_terminal.capture("p1", scrollback=True) == "p1-text"
        assert time.monotonic() - started >= 0.25 and holo_terminal.last_capture_seq() is None
        assert holo_terminal.capture("p2", scrollback=True) == "p2-text"  # another pane
        assert isinstance(holo_terminal.last_capture_seq(), int)
    release.set()
    closer.join(5)
    assert got["close"][0] == "first"
    with holo_terminal.ordered_strip_reads():
        holo_terminal._caps.clear()
        assert holo_terminal.capture("p1", scrollback=True) == "p1-text"
        later = holo_terminal.last_capture_seq()
    assert got["close"][1] < later, "a read served later must carry a larger number"
    assert got["close"][1] > served[("p1", 1)] and later > served[("p1", calls.count("p1"))], \
        "a read is numbered after ptyd served it, never when the request started"


def test_a_closing_pane_is_never_read_unordered_by_the_history_pass(reg, tmp_path, monkeypatch):
    """Audit rework #8: while the close's own read of P is in flight (answered with START, not yet
    returned) the shell prints NEW. A history pass must not read P unordered (that frame could be
    placed neither before nor after the close's): it waits for the close's read, then reads P in
    order. One recording: START and NEW once each."""
    # The pass imports `app` on its first run (~0.6 s). Done here, before the threads start, so
    # the 0.4 s check below measures the WAIT on the closing pane — not that import. On a fresh
    # worker (macOS CI, or this test run alone) the import outlasted the check, the close sealed
    # the recording first, and NEW was never read.
    import app  # noqa: F401
    from runtime import loops
    from observatory.session_store import SessionStore
    pid = "c00000000082"
    rig = _close_rig(monkeypatch, tmp_path, [pid])
    monkeypatch.setattr(actions.holo_terminal, "capture_fresh_seq", _REAL_CAPTURE_FRESH_SEQ)
    monkeypatch.setattr(holo_terminal, "_caps", {})
    monkeypatch.setattr(holo_terminal, "_READ_WAIT_S", 0.1)
    screen = {"text": "hello\nworld\nSTART\n"}
    held_in, held_go = threading.Event(), threading.Event()
    box = {}

    def snapshot(sid, timeout=None, render="raw"):
        text = screen["text"]
        if threading.current_thread() is box.get("closer") and not held_go.is_set():
            held_in.set()
            held_go.wait(10)                              # answered START, not yet returned
        return text
    monkeypatch.setattr(holo_terminal.ptyd_client, "snapshot", snapshot)
    monkeypatch.setattr(loops, "_session_store", SessionStore())
    loops._history_watch.clear()
    live = [dict(r, last_activity=2.0, pane_width=80, pane_height=24) for r in rig.rows]
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: holo_terminal._PaneRows([dict(r) for r in live]))
    out = {}
    closer = threading.Thread(target=lambda: out.update(actions.close_pane(pid)))
    box["closer"] = closer
    closer.start()
    history = threading.Thread(target=loops._history_pass)
    try:
        assert held_in.wait(5)
        screen["text"] = "hello\nworld\nSTART\nNEW\n"
        history.start()
        time.sleep(0.4)                                   # well past the live-pane wait
        assert history.is_alive(), "the pass read the closing pane unordered instead of waiting"
    finally:
        held_go.set()
        closer.join(10)
        if history.ident:
            history.join(10)
    assert out["closed"] is True
    text = _closed_text(monkeypatch, tmp_path, pid)
    # the pass waited for the close's read, then read START+NEW in order: NEW is archived once
    assert text.count("START") == 1 and text.count("NEW") == 1, text


def test_the_history_pass_decides_to_keep_waiting_when_its_wait_expires(monkeypatch):
    """Audit rework #9: whether the history pass keeps waiting for a pane's read lock is decided
    when the first wait EXPIRES, not before the read — a close can claim the pane meanwhile. It
    never reads unordered: unclaimed, it reads nothing and reports busy."""
    monkeypatch.setattr(holo_terminal, "_caps", {})
    monkeypatch.setattr(holo_terminal, "_READ_WAIT_S", 0.2)
    held_in, release = threading.Event(), threading.Event()
    calls = []

    def snapshot(sid, timeout=None, render="raw"):
        calls.append(threading.current_thread().name)
        if threading.current_thread().name == "holder":
            held_in.set()
            release.wait(10)
            return "old"
        return "new"
    monkeypatch.setattr(holo_terminal.ptyd_client, "snapshot", snapshot)

    def hold():
        with holo_terminal.ordered_strip_reads():
            holo_terminal.capture("h1", scrollback=True)
    holder = threading.Thread(target=hold, name="holder")
    holder.start()
    assert held_in.wait(5)
    # not claimed: nothing read, busy, no unordered read
    with holo_terminal.ordered_strip_reads(fallback=False, keep_waiting=lambda: False):
        assert holo_terminal.capture("h1", scrollback=True) == ""
        assert holo_terminal.last_capture_busy() and calls == ["holder"]
    # claimed DURING the first wait: keeps waiting, then reads in order
    claimed = {"now": False}
    threading.Timer(0.1, lambda: claimed.update(now=True)).start()
    threading.Timer(0.5, release.set).start()
    started = time.monotonic()
    with holo_terminal.ordered_strip_reads(fallback=False, keep_waiting=lambda: claimed["now"]):
        assert holo_terminal.capture("h1", scrollback=True) == "new"
        assert not holo_terminal.last_capture_busy()
        assert isinstance(holo_terminal.last_capture_seq(), int)
    assert time.monotonic() - started >= 0.4
    holder.join(5)


def test_a_close_claiming_a_pane_while_the_history_pass_reads_it_loses_nothing(
        reg, tmp_path, monkeypatch):
    """Audit rework #9 (the auditor's "early" schedule): the history pass reaches its read of a
    LIVE pane and is held there; the close then claims the pane and its own read (START) holds the
    pane's read lock; the shell prints NEW; the history pass resumes into the busy lock. It must
    not read unordered (that frame could be neither fed nor offered): it keeps waiting, reads
    START+NEW in order after the close's read, and the archive holds both lines once."""
    from runtime import loops
    from observatory.session_store import SessionStore
    pid = "e00000000092"
    kill_go = threading.Event()
    rig = _close_rig(monkeypatch, tmp_path, [pid], hold={pid: kill_go})
    monkeypatch.setattr(actions.holo_terminal, "capture_fresh_seq", _REAL_CAPTURE_FRESH_SEQ)
    monkeypatch.setattr(holo_terminal, "_caps", {})
    monkeypatch.setattr(holo_terminal, "_READ_WAIT_S", 0.1)
    screen = {"text": "hello\nworld\nSTART\n"}
    close_in, close_go = threading.Event(), threading.Event()
    box = {}

    def snapshot(sid, timeout=None, render="raw"):
        text = screen["text"]
        if threading.current_thread() is box.get("closer") and not close_go.is_set():
            close_in.set()
            close_go.wait(10)
        return text
    monkeypatch.setattr(holo_terminal.ptyd_client, "snapshot", snapshot)
    at_read, read_go = threading.Event(), threading.Event()
    real_strip_read = holo_terminal._strip_read

    def strip_read(sid, wait_s, keep_waiting=None):
        if threading.current_thread() is box.get("history") and not read_go.is_set():
            at_read.set()
            read_go.wait(10)                       # reached the read while the pane was live
        return real_strip_read(sid, wait_s, keep_waiting)
    monkeypatch.setattr(holo_terminal, "_strip_read", strip_read)
    monkeypatch.setattr(loops, "_session_store", SessionStore())
    loops._history_watch.clear()
    live = [dict(r, last_activity=2.0, pane_width=80, pane_height=24) for r in rig.rows]
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: holo_terminal._PaneRows([dict(r) for r in live]))
    out = {}
    history = threading.Thread(target=loops._history_pass)
    box["history"] = history
    closer = threading.Thread(target=lambda: out.update(actions.close_pane(pid)))
    box["closer"] = closer
    try:
        history.start()
        assert at_read.wait(5) and not pane_lifecycle.is_closing(pid)
        closer.start()
        assert close_in.wait(5)                    # claimed; its read answered START, held
        screen["text"] = "hello\nworld\nSTART\nNEW\n"
        read_go.set()                              # the pass meets the busy lock
        time.sleep(0.4)                            # well past the live-pane wait
        assert history.is_alive(), "the pass gave up instead of waiting for the close's read"
        close_go.set()
        history.join(10)
        assert not history.is_alive()
    finally:
        read_go.set()
        close_go.set()
        kill_go.set()
        closer.join(10)
        if history.ident:
            history.join(10)
    assert out["closed"] is True and out["archive_warning"] == ""
    text = _closed_text(monkeypatch, tmp_path, pid)
    assert text.count("START") == 1 and text.count("NEW") == 1, text


def test_a_busy_live_pane_is_left_unchanged_and_recorded_by_the_next_pass(
        reg, tmp_path, monkeypatch):
    """Audit reworks #8/#9: another ordered reader holds a LIVE pane's read lock past the wait.
    The history pass reads nothing for it — no empty frame, no unordered frame — and the next pass
    records the new line once."""
    from runtime import loops
    from observatory.session_store import SessionStore
    pid = "b00000000091"
    monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / "pane_logs")
    monkeypatch.setattr(config, "RECORDER_ENABLED", True)
    recorder_store._reset_state()
    monkeypatch.setattr(holo_terminal, "_caps", {})
    monkeypatch.setattr(holo_terminal, "_STRIP_TTL_S", 0.0)
    monkeypatch.setattr(holo_terminal, "_READ_WAIT_S", 0.2)
    monkeypatch.setattr(loops, "_session_store", SessionStore())
    loops._history_watch.clear()
    screen = {"text": "hello\nSTART\n"}
    held_in, release = threading.Event(), threading.Event()

    def snapshot(sid, timeout=None, render="raw"):
        text = screen["text"]
        if threading.current_thread().name == "holder" and not release.is_set():
            held_in.set()
            release.wait(10)
        return text
    monkeypatch.setattr(holo_terminal.ptyd_client, "snapshot", snapshot)
    row = {"pane_id": pid, "addr": pid, "agent_kind": "bash", "command": "bash", "dead": False,
           "created_at": "x", "cwd": "/tmp", "last_activity": 1.0, "pane_width": 80,
           "pane_height": 24}
    live = {"rows": [dict(row)]}
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: holo_terminal._PaneRows([dict(r) for r in live["rows"]]))
    loops._history_pass()                                  # START recorded
    screen["text"] = "hello\nSTART\nNEW\n"
    live["rows"] = [dict(row, last_activity=2.0)]

    def hold():
        with holo_terminal.ordered_strip_reads():
            holo_terminal.capture(pid, scrollback=True)
    holder = threading.Thread(target=hold, name="holder")
    holder.start()
    try:
        assert held_in.wait(5)
        loops._history_watch.clear()
        loops._history_pass()                              # busy: nothing read, nothing fed
        opened = (tmp_path / "pane_logs" / "open" / f"{pid}.log").read_text(encoding="utf-8")
        assert opened.count("START") == 1 and "NEW" not in opened
        assert recorder_store.holds_frame(pid)
        opened = (tmp_path / "pane_logs" / "open" / f"{pid}.log").read_text(encoding="utf-8")
        assert "MISSING" not in opened, "the busy pass was not busy"
    finally:
        release.set()
        holder.join(5)
    loops._history_watch.clear()
    loops._history_pass()
    text = (tmp_path / "pane_logs" / "open" / f"{pid}.log").read_text(encoding="utf-8")
    assert text.count("START") == 1 and text.count("NEW") == 1, text


def test_a_frame_whose_write_failed_is_retried_even_after_a_busy_pass(reg, tmp_path, monkeypatch):
    """Audit rework #10: the recorder failed to write a live pane's new line (twice), then a busy
    pass left the pane UNCHANGED — which clears the recorder's own failure mark. The history
    pass must not have committed that activity as seen: the next healthy pass at the SAME activity
    reads the pane again and records the line, and the crash archive holds both lines once."""
    from runtime import loops
    from observatory.session_store import SessionStore
    pid = "r00000000101"
    monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / "pane_logs")
    monkeypatch.setattr(config, "RECORDER_ENABLED", True)
    recorder_store._reset_state()
    monkeypatch.setattr(holo_terminal, "_caps", {})
    monkeypatch.setattr(holo_terminal, "_STRIP_TTL_S", 0.0)
    monkeypatch.setattr(holo_terminal, "_READ_WAIT_S", 0.1)
    monkeypatch.setattr(loops, "_session_store", SessionStore())
    loops._history_watch.clear()
    screen = {"text": "hello\nSTART\n"}
    held_in, release = threading.Event(), threading.Event()

    def snapshot(sid, timeout=None, render="raw"):
        text = screen["text"]
        if threading.current_thread().name == "holder" and not release.is_set():
            held_in.set()
            release.wait(10)
        return text
    monkeypatch.setattr(holo_terminal.ptyd_client, "snapshot", snapshot)
    row = {"pane_id": pid, "addr": pid, "agent_kind": "bash", "command": "bash", "dead": False,
           "created_at": "x", "cwd": "/tmp", "last_activity": 1.0, "pane_width": 80,
           "pane_height": 24}
    live = {"rows": [dict(row)]}
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: holo_terminal._PaneRows([dict(r) for r in live["rows"]]))
    loops._history_pass()                                    # START recorded
    screen["text"] = "hello\nSTART\nMISSING\n"
    live["rows"] = [dict(row, last_activity=2.0)]
    real_append = recorder_store._append_lines
    failures = []

    def append(path, lines):
        if pid in str(path) and any("MISSING" in ln for ln in lines) and len(failures) < 2:
            failures.append(1)
            raise OSError(5, "Input/output error")
        return real_append(path, lines)
    monkeypatch.setattr(recorder_store, "_append_lines", append)
    loops._history_pass()                                    # write fails
    loops._history_pass()                                    # write fails again
    assert len(failures) == 2 and not recorder_store.holds_frame(pid)
    def hold():
        with holo_terminal.ordered_strip_reads():
            holo_terminal.capture(pid, scrollback=True)
    with holo_terminal._caps_lock:
        holo_terminal._caps.clear()                          # the earlier read has expired
    holder = threading.Thread(target=hold, name="holder")
    holder.start()
    try:
        assert held_in.wait(5)
        with holo_terminal._caps_lock:
            holo_terminal._caps.clear()                      # not even the holder's own read
        loops._history_pass()                                # busy: UNCHANGED (clears the mark)
        assert recorder_store.holds_frame(pid)
        opened = (tmp_path / "pane_logs" / "open" / f"{pid}.log").read_text(encoding="utf-8")
        assert "MISSING" not in opened, "the busy pass was not busy"
    finally:
        release.set()
        holder.join(5)
    for _ in range(2):
        loops._history_pass()                                # healthy, SAME activity
    opened = (tmp_path / "pane_logs" / "open" / f"{pid}.log").read_text(encoding="utf-8")
    assert opened.count("START") == 1 and opened.count("MISSING") == 1, opened
    # the shell dies on its own: the crash archive keeps both lines once
    recorder_store.sync(holo_terminal._PaneRows([dict(live["rows"][0], dead=True)]), {}, time.time())
    recs = [r for r in recorder_store.list_recordings() if r["sid"] == pid]
    assert [r["state"] for r in recs] == ["crashed"]
    text = (tmp_path / "pane_logs" / "closed" / f"{pid}.log").read_text(encoding="utf-8")
    assert text.count("START") == 1 and text.count("MISSING") == 1, text


def test_a_slow_read_never_empties_a_live_pane_or_its_recording(reg, tmp_path, monkeypatch):
    """Audit rework #8: a page route's strip read of a LIVE pane (no close anywhere) is held
    after ptyd answered. Meanwhile another route read and a history pass must get the pane's
    real text at once — never an empty answer, never an empty recorder frame (which would make
    the next frame append START again)."""
    from runtime import loops
    from observatory.session_store import SessionStore
    pid = "l00000000081"
    monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / "pane_logs")
    monkeypatch.setattr(config, "RECORDER_ENABLED", True)
    recorder_store._reset_state()
    monkeypatch.setattr(holo_terminal, "_caps", {})
    monkeypatch.setattr(holo_terminal, "_STRIP_TTL_S", 0.0)
    monkeypatch.setattr(loops, "_session_store", SessionStore())
    loops._history_watch.clear()
    screen = {"text": "hello\nSTART\n"}
    held_in, held_go = threading.Event(), threading.Event()
    box = {}

    def snapshot(sid, timeout=None, render="raw"):
        text = screen["text"]
        if threading.current_thread() is box.get("route") and not held_go.is_set():
            held_in.set()
            held_go.wait(10)                              # answered, not yet returned
        return text
    monkeypatch.setattr(holo_terminal.ptyd_client, "snapshot", snapshot)
    row = {"pane_id": pid, "addr": pid, "agent_kind": "bash", "command": "bash", "dead": False,
           "created_at": "x", "cwd": "/tmp", "last_activity": 1.0, "pane_width": 80,
           "pane_height": 24}
    live = {"rows": [dict(row)]}
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: holo_terminal._PaneRows([dict(r) for r in live["rows"]]))
    loops._history_pass()                                 # START recorded
    screen["text"] = "hello\nSTART\nNEW\n"
    live["rows"] = [dict(row, last_activity=2.0)]
    route = threading.Thread(target=lambda: box.update(
        held=holo_terminal.capture(pid, scrollback=True)))
    box["route"] = route
    route.start()
    try:
        assert held_in.wait(5)
        started = time.monotonic()
        assert holo_terminal.capture(pid, scrollback=True) == "hello\nSTART\nNEW\n"
        assert time.monotonic() - started < 0.5
        loops._history_watch.clear()
        loops._history_pass()                             # must record NEW, not an empty frame
        assert time.monotonic() - started < 0.9
    finally:
        held_go.set()
        route.join(5)
    assert box["held"] == "hello\nSTART\nNEW\n"
    loops._history_watch.clear()
    loops._history_pass()                                 # and again: nothing appended twice
    text = (tmp_path / "pane_logs" / "open" / f"{pid}.log").read_text(encoding="utf-8")
    assert text.count("START") == 1 and text.count("NEW") == 1, text


def test_a_close_read_that_reached_ptyd_late_is_still_its_newest_frame(reg, tmp_path, monkeypatch):
    """Audit rework #7 (arrival): the close's read is held before it reaches ptyd; a history pass
    meanwhile cannot read the pane (one read per pane in flight) and leaves it unchanged; the
    shell prints NEWER; the close's read then returns START+NEWER and must be fed. The recording
    holds START and NEWER once each."""
    from runtime import loops
    from observatory.session_store import SessionStore
    pid = "a00000000071"
    rig = _close_rig(monkeypatch, tmp_path, [pid])
    # the real close read (the rig stubs it): numbered in this pane's read order
    monkeypatch.setattr(actions.holo_terminal, "capture_fresh_seq", _REAL_CAPTURE_FRESH_SEQ)
    monkeypatch.setattr(holo_terminal, "_READ_WAIT_S", 0.2)
    monkeypatch.setattr(holo_terminal, "_caps", {})
    screen = {"text": "hello\nworld\nSTART\n"}
    close_in, close_go = threading.Event(), threading.Event()

    def snapshot(sid, timeout=None, render="raw"):
        if threading.current_thread() is closer and not close_go.is_set():
            close_in.set()
            close_go.wait(10)
        return screen["text"]
    monkeypatch.setattr(holo_terminal.ptyd_client, "snapshot", snapshot)
    monkeypatch.setattr(loops, "_session_store", SessionStore())
    loops._history_watch.clear()
    live = [dict(r, last_activity=2.0, pane_width=80, pane_height=24) for r in rig.rows]
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: holo_terminal._PaneRows([dict(r) for r in live]))
    loops._history_pass()                            # START recorded while the pane is live
    out = {}
    closer = threading.Thread(target=lambda: out.update(actions.close_pane(pid)))
    closer.start()
    try:
        assert close_in.wait(5)                      # the close's read has not reached ptyd
        loops._history_watch.clear()
        loops._history_pass()                        # cannot read the pane now: unchanged
        screen["text"] = "hello\nworld\nSTART\nNEWER\n"
    finally:
        close_go.set()
        closer.join(10)
    assert out["closed"] is True and out["archive_warning"] == ""
    text = _closed_text(monkeypatch, tmp_path, pid)
    assert text.count("START") == 1 and text.count("NEWER") == 1, text


def test_a_close_whose_final_frame_was_not_recorded_says_so(reg, tmp_path, monkeypatch):
    pid = "w00000000073"
    _close_rig(monkeypatch, tmp_path, [pid], final_screens={pid: "hello\nworld\nLAST\n"})
    real_append = recorder_store._append_lines

    def append(path, lines):
        if pid in str(path) and any("LAST" in ln for ln in lines):
            raise OSError(5, "Input/output error")
        return real_append(path, lines)
    monkeypatch.setattr(recorder_store, "_append_lines", append)
    out = actions.close_pane(pid)
    assert out["closed"] is True
    assert "recorder did not record the final frame" in out["archive_warning"]
    assert _states()[pid] == "closed"


def test_a_history_frame_the_recorder_failed_to_write_never_counts_as_fed(
        reg, tmp_path, monkeypatch):
    """Audit rework #7 (ingest): the close reads START+NEWER and is held at its kill; a history
    pass reads the same and its recorder write fails once (the pass itself RAN). That frame was
    not recorded, so the close must still feed START+NEWER: one recording, both lines once."""
    pid = "i00000000072"
    release = threading.Event()
    rig, loops = _chrono_rig(monkeypatch, tmp_path, pid, own="hello\nworld\nSTART\nNEWER\n",
                             newer="hello\nworld\nSTART\nNEWER\n", hold={pid: release})
    real_append = recorder_store._append_lines
    failed = []

    def append(path, lines):
        if pid in str(path) and not failed and any("NEWER" in ln for ln in lines) \
                and threading.current_thread() is not closer:
            failed.append(path)
            raise OSError(5, "Input/output error")
        return real_append(path, lines)
    monkeypatch.setattr(recorder_store, "_append_lines", append)
    out = {}
    closer = threading.Thread(target=lambda: out.update(actions.close_pane(pid)))
    closer.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and ("kill", pid) not in rig.events:
            time.sleep(0.01)
        loops._history_pass()                        # reads both lines; its write fails
        assert failed and not recorder_store.holds_frame(pid)
    finally:
        release.set()
        closer.join(10)
    assert out["closed"] is True and out["archive_warning"] == ""
    text = _closed_text(monkeypatch, tmp_path, pid)
    assert text.count("START") == 1 and text.count("NEWER") == 1, text


def test_the_sealed_list_is_bounded():
    for i in range(pane_lifecycle._SEALED_MAX + 10):
        pane_lifecycle.mark_sealed([f"bound{i}"])
    ids = pane_lifecycle.sealed_ids()
    assert len(ids) <= pane_lifecycle._SEALED_MAX and "bound0" not in ids
    assert f"bound{pane_lifecycle._SEALED_MAX + 9}" in ids


def test_the_history_pass_hold_passes_everything_else_through():
    from runtime import loops
    listed = holo_terminal._PaneRows([{"pane_id": "live1", "dead": False},
                                      {"pane_id": "dead1", "dead": True}],
                                     closed_on_request={"gone1": 1.0})
    caps = {"live1": "x"}
    assert loops._hold_closing_panes(listed, caps) == (listed, caps)   # no close in flight
    owner = object()
    pane_lifecycle.begin_close([{"pane_id": "dead1", "agent_kind": "claude"},
                                {"pane_id": "gone2", "agent_kind": "codex"}], owner)
    try:
        held, held_caps = loops._hold_closing_panes(listed, caps)
    finally:
        pane_lifecycle.end_close(["dead1", "gone2"], owner)
    by_id = {r["pane_id"]: r for r in held}
    assert by_id["live1"] == {"pane_id": "live1", "dead": False}
    assert by_id["dead1"]["dead"] is False and by_id["gone2"]["dead"] is False
    assert held_caps["live1"] == "x"
    assert held_caps["dead1"] is recorder_store.UNCHANGED
    assert held_caps["gone2"] is recorder_store.UNCHANGED
    assert held.closed_on_request == {"gone1": 1.0} and held.enumeration_ok is True
    assert caps == {"live1": "x"}, "the caller's captures are not changed"


def test_the_close_bound_holds_across_overlapping_requests(reg, tmp_path, monkeypatch):
    first = [f"x{i:011d}" for i in range(5)]
    second = [f"y{i:011d}" for i in range(5)]
    rig = _close_rig(monkeypatch, tmp_path, first + second, kill_delay=0.2)
    threads = [threading.Thread(target=actions.close_panes, args=(ids,)) for ids in (first, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert rig.state["max_in_kill"] <= actions.CLOSE_PARALLEL
    assert sum(1 for e, _p in rig.events if e == "kill_ack") == 10


def test_bulk_close_refuses_missing_panes_and_reports_failed_kills_like_a_single_close(
        reg, tmp_path, monkeypatch):
    ids = ["c00000000001", "c00000000002", "c00000000003"]
    for pid in ids:
        psr.record_spawn(pid, _rec())
    rig = _close_rig(monkeypatch, tmp_path, ids, kill_fails={"c00000000002"},
                     present=["c00000000001", "c00000000002"])
    out = actions.close_panes(ids)
    assert out["ok"] is False and out["closed"] == 1
    assert out["results"]["c00000000003"] == {
        "ok": False, "closed": False, "error": "pane c00000000003 no longer exists — close refused"}
    failed = out["results"]["c00000000002"]
    assert failed["ok"] is False and failed["error"] == "ptyd kill failed: boom"
    assert failed["provider_retired"] is False
    assert not psr.lookup("c00000000002").get("retired_at"), "a failed kill never retires"
    assert psr.lookup("c00000000001")["retire_reason"] == "observatory_close"
    assert ("kill", "c00000000003") not in rig.events
    assert _states()["c00000000001"] == "closed"
    assert _states()["c00000000002"] == "open"
    # the same answers a single close gives
    single = actions.close_pane("c00000000003")
    assert single == out["results"]["c00000000003"]
    assert actions.close_panes([]) ["error"] == "pane_ids required"


def test_bulk_close_refuses_everything_when_panes_cannot_be_enumerated(monkeypatch):
    monkeypatch.setattr(actions.holo_terminal, "list_panes",
                        lambda: (_ for _ in ()).throw(RuntimeError("ptyd down")))
    killed = []
    monkeypatch.setattr(actions.ptyd_client, "kill", lambda *a, **k: killed.append(a) or {"ok": 1})
    out = actions.close_panes(["x1", "x2"])
    assert killed == [] and out["closed"] == 0
    assert out["results"]["x1"]["error"] == "could not enumerate panes — close refused"


def test_closed_vs_crashed_after_a_bulk_close(reg, tmp_path, monkeypatch):
    rig = _close_rig(monkeypatch, tmp_path, ["k00000000001", "k00000000002"])
    actions.close_panes(["k00000000001"])
    # the other pane's process died on its own: ptyd reports it dead
    dead = [dict(r, dead=True) for r in rig.rows if r["pane_id"] == "k00000000002"]
    recorder_store.sync(dead, {}, time.time())
    assert _states() == {"k00000000001": "closed", "k00000000002": "crashed"}


def test_bulk_close_route(monkeypatch):
    from api import pane_actions
    seen = []
    monkeypatch.setattr(actions, "close_panes", lambda ids: seen.append(ids) or {
        "ok": len(ids) == 1, "requested": len(ids), "closed": 1, "results": {}})

    def call(body):
        r = asyncio.run(pane_actions.api_panes_close(body))
        return r.status_code, json.loads(r.body)

    assert call({"pane_ids": "abc"})[0] == 400
    assert call({"pane_ids": [1, 2]})[0] == 400
    assert call({})[0] == 400
    assert call({"pane_ids": ["a"]})[0] == 200
    assert call({"pane_ids": ["a", "b"]})[0] == 409
    assert seen == [["a"], ["a", "b"]]
    monkeypatch.setattr(actions, "close_panes", lambda ids: {
        "ok": False, "requested": 0, "closed": 0, "results": {}, "error": "pane_ids required"})
    assert call({"pane_ids": []})[0] == 400


def test_the_close_timing_line_separates_kill_ack_from_archive(reg, tmp_path, monkeypatch):
    _close_rig(monkeypatch, tmp_path, ["t00000000001"], kill_delay=0.05)
    lines = []
    real = phase_timing._record
    monkeypatch.setattr(phase_timing, "_record", lambda name, total, phases, fields, **k: (
        lines.append((name, fields)), real(name, total, phases, fields, **k)))
    actions.close_panes(["t00000000001"])
    close = [f for n, f in lines if n == "close"][-1]
    assert close["kill_ack_s"] >= 0.05 and close["archive_s"] >= 0
    bulk = [f for n, f in lines if n == "close_bulk"][-1]
    assert bulk == {"requested": 1, "closed": 1, "parallel": actions.CLOSE_PARALLEL}


# ============================================================ 2. executors + admission

def test_lanes_run_on_their_own_threads_and_record_queue_wait(monkeypatch):
    noted = []
    monkeypatch.setattr(phase_timing, "note", lambda name, s, **f: noted.append(name))

    async def go():
        executors.install()
        try:
            send = await executors.run_send(lambda: threading.current_thread().name)
            back = await executors.run_background(lambda: threading.current_thread().name)
            read = await asyncio.to_thread(lambda: threading.current_thread().name)
        finally:
            await executors.uninstall()
        return send, back, read

    send, back, read = asyncio.run(go())
    assert send.startswith("obs-sends") and back.startswith("obs-background")
    assert read.startswith("obs-reads")
    assert {"queue_wait_sends", "queue_wait_background", "queue_wait_reads"} <= set(noted)


def test_sleeping_sends_never_starve_page_reads(monkeypatch):
    monkeypatch.setattr(executors, "SENDS", executors.TimedExecutor("sends", 2))
    release = threading.Event()

    async def go():
        executors.install()
        try:
            sends = [asyncio.ensure_future(executors.run_send(release.wait, 10))
                     for _ in range(6)]            # far more sends than the lane has threads
            await asyncio.sleep(0.05)
            started = time.monotonic()
            await asyncio.wait_for(asyncio.to_thread(lambda: "read"), 2)
            took = time.monotonic() - started
            release.set()
            await asyncio.gather(*sends)
            return took
        finally:
            await executors.uninstall()

    assert asyncio.run(go()) < 1.0
    executors.SENDS.shutdown(wait=False)


def test_queue_depth_counts_a_cancelled_queued_task_out(monkeypatch):
    """Audit rework #1: a task cancelled while still queued must leave the depth."""
    ex = executors.TimedExecutor("unit", 1)
    gate = threading.Event()
    busy = ex.submit(gate.wait, 10)
    queued = ex.submit(lambda: "never")
    assert ex.depth() == 2
    assert queued.cancel()
    gate.set()
    busy.result(5)
    ex.submit(lambda: None).result(5)             # a barrier job
    deadline = time.monotonic() + 2
    while ex.depth() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ex.depth() == 0
    ex.shutdown()


def test_the_archive_sweep_logs_archive_age_and_pane_lag(monkeypatch, tmp_path):
    from runtime import loops
    noted = []
    monkeypatch.setattr(phase_timing, "note", lambda name, s, **f: noted.append((name, s, f)))
    activity = time.time() - 4.0
    rows = [{"pane_id": "a1", "addr": "a1", "agent_kind": "claude", "command": "claude",
             "dead": False, "created_at": "x", "cwd": "", "last_activity": activity,
             "pane_width": 80, "pane_height": 24}]
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich", lambda: [dict(r) for r in rows])
    screen = {"text": "screen one"}
    monkeypatch.setattr(loops.holo_terminal, "capture", lambda pid, **k: screen["text"])
    monkeypatch.setattr(loops, "_archive_watch", {})
    monkeypatch.setattr(loops, "_archive_age", {"last_done": None})
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "ch")
    monkeypatch.setattr(config, "CHAT_HISTORY_LEDGER_CONSUMER_ENABLED", False)
    loops._archive_chat_history_once()
    assert not [n for n in noted if n[0] == "archive_age"], "no age before a previous sweep"
    time.sleep(0.05)
    rows[0]["last_activity"] = activity + 1.0           # new output: re-archived
    screen["text"] = "screen two"
    loops._archive_chat_history_once()
    ages = [n for n in noted if n[0] == "archive_age"]
    assert len(ages) == 1
    name, age, fields = ages[0]
    assert 0.05 <= age < 5
    assert fields["panes"] == 1 and 2.5 <= fields["pane_lag_s"] < 10


def test_a_sweep_that_cannot_enumerate_never_counts_as_archive_freshness(monkeypatch, tmp_path):
    """Audit rework #2: during a ptyd outage nothing is archived, so failed sweeps must not log a
    healthy ``archive_age`` cadence or restart its clock. Each logs ``archive_unobserved`` (time
    since the last observed sweep, growing), and the first good sweep after it logs the whole
    gap as its age."""
    from runtime import loops
    noted = []
    monkeypatch.setattr(phase_timing, "note", lambda name, s, **f: noted.append((name, s, f)))
    rows = [{"pane_id": "a1", "addr": "a1", "agent_kind": "claude", "command": "claude",
             "dead": False, "created_at": "x", "cwd": "", "last_activity": time.time(),
             "pane_width": 80, "pane_height": 24}]
    state = {"ok": True}
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich", lambda: holo_terminal._PaneRows(
        [dict(r) for r in rows] if state["ok"] else [], enumeration_ok=state["ok"]))
    monkeypatch.setattr(loops.holo_terminal, "capture", lambda pid, **k: "screen")
    monkeypatch.setattr(loops, "_archive_watch", {})
    monkeypatch.setattr(loops, "_archive_age", {"last_done": None})
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "ch")
    monkeypatch.setattr(config, "CHAT_HISTORY_LEDGER_CONSUMER_ENABLED", False)
    loops._archive_chat_history_once()                  # observed: starts the clock
    state["ok"] = False
    for _ in range(3):                                  # ptyd down: three failed sweeps
        time.sleep(0.03)
        loops._archive_chat_history_once()
    assert not [n for n in noted if n[0] == "archive_age"], "a failed sweep logged freshness"
    gaps = [s for name, s, _f in noted if name == "archive_unobserved"]
    assert len(gaps) == 3 and gaps == sorted(gaps) and gaps[0] >= 0.03
    state["ok"] = True
    time.sleep(0.03)
    loops._archive_chat_history_once()
    ages = [s for name, s, _f in noted if name == "archive_age"]
    assert len(ages) == 1 and ages[0] > gaps[-1], "the outage counts in the next age"


def test_event_loop_lag_is_measured(monkeypatch):
    noted = []
    monkeypatch.setattr(executors, "LAG_INTERVAL_S", 0.02)
    monkeypatch.setattr(phase_timing, "note", lambda name, s, **f: noted.append((name, s)))

    async def go():
        executors.install()
        await asyncio.sleep(0.05)
        time.sleep(0.3)                              # a blocking call on the loop
        await asyncio.sleep(0.05)
        await executors.uninstall()

    asyncio.run(go())
    lags = [s for n, s in noted if n == "event_loop_lag"]
    assert lags and max(lags) >= 0.2


def test_admission_serves_last_good_then_503_beyond_its_bound():
    adm = executors.Admission("unit", 1, stale_s=30)
    gate = asyncio.Event()
    from fastapi.responses import JSONResponse

    @executors.admitted(adm, ("addr", "tail"))
    async def route(addr: str, tail: int = 0, wait: bool = False):
        if wait:
            await gate.wait()
        return JSONResponse({"addr": addr, "tail": tail})

    async def go():
        slow = asyncio.ensure_future(route("p1", wait=True))
        await asyncio.sleep(0)
        busy_no_memory = await route("p1")
        gate.set()
        first = await slow
        gate.clear()
        slow2 = asyncio.ensure_future(route("p1", wait=True))
        await asyncio.sleep(0)
        busy_with_memory = await route("p1", tail=0)
        busy_other_key = await route("p1", tail=5)
        gate.set()
        await slow2
        return busy_no_memory, first, busy_with_memory, busy_other_key

    busy, first, stale, other = asyncio.run(go())
    assert busy.status_code == 503 and busy.headers["retry-after"] == "1"
    assert first.status_code == 200
    assert stale.status_code == 200 and stale.headers["x-observatory-stale"] == "1"
    assert stale.body == first.body
    assert other.status_code == 503
    assert adm.inflight == 0


def test_action_feeding_routes_never_serve_last_good():
    adm = executors.Admission("unit2", 1)
    gate = asyncio.Event()
    from fastapi.responses import JSONResponse

    @executors.admitted(adm, ("addr",), last_good=False)
    async def route(addr: str, wait: bool = False):
        if wait:
            await gate.wait()
        return JSONResponse({"addr": addr})

    async def go():
        await route("p")
        slow = asyncio.ensure_future(route("p", wait=True))
        await asyncio.sleep(0)
        busy = await route("p")
        gate.set()
        await slow
        return busy

    assert asyncio.run(go()).status_code == 503


def test_the_hot_read_routes_are_bounded_and_keep_their_http_signature():
    from api import pane_live
    import app as appmod
    for name, fn, lg in [("session_log", pane_live.api_session_log, True),
                         ("pane", pane_live.api_pane, True),
                         ("latest_reply", pane_live.api_session_log_latest_reply, False),
                         ("pane_prompt", pane_live.api_pane_prompt, False),
                         ("pane_changes", pane_live.api_pane_changes, True),
                         ("closed_session_history", pane_live.api_closed_session_history, True)]:
        assert hasattr(fn, "__wrapped__"), name
        assert name in executors.ADMISSIONS
    # FastAPI still sees the route's own query parameters through the wrapper
    from fastapi.dependencies.utils import get_dependant
    dep = get_dependant(path="/api/pane/{addr}", call=pane_live.api_pane)
    assert {p.name for p in dep.query_params} == {"lines", "scrollback"}
    assert {p.name for p in dep.path_params} == {"addr"}
    # ...and over real HTTP: a query parameter reaches the route, the answer is a normal 200
    from fastapi.testclient import TestClient
    client = TestClient(appmod.app)
    r = client.get("/api/closed/session_topics", params={"sids": ""})
    assert r.status_code == 200 and r.json() == {"ok": True, "sessions": {}, "count": 0}


def test_phase_timing_note_rate_limits_its_line_and_keeps_the_summary(monkeypatch, caplog):
    import logging
    phase_timing.reset()
    caplog.set_level(logging.INFO, logger="agent_observatory.timing")
    for _ in range(5):
        phase_timing.note("unit_wait", 2.0, depth=3)
    lines = [m for m in caplog.messages if "unit_wait" in m]
    assert len(lines) == 1 and "SLOW" in lines[0] and "depth=3" in lines[0]
    monkeypatch.setattr(phase_timing, "NOTE_LINE_EVERY_S", 0.0)
    phase_timing.note("unit_wait", 2.0)
    assert "(+4 more since the last line)" in caplog.messages[-1]
    phase_timing.note("unit_fast", 0.001)
    assert not any("unit_fast" in m for m in caplog.messages)
    assert phase_timing._STATS["unit_wait"]["n"] == 6
    phase_timing.reset()


# ============================================================ 5. shared captures + recorder tail

@pytest.fixture
def caps(monkeypatch):
    calls = []
    screens = {}

    def snapshot(sid, timeout=None, render="raw"):
        calls.append((sid, render))
        return screens.get((sid, render), f"{sid}:{render}:{len(calls)}")

    monkeypatch.setattr(holo_terminal.ptyd_client, "snapshot", snapshot)
    monkeypatch.setattr(holo_terminal, "_caps", {})
    return SimpleNamespace(calls=calls, screens=screens)


def _p(pid, act, cols=120, rows=40):
    return {"pane_id": pid, "last_activity": act, "pane_width": cols, "pane_height": rows}


def test_outside_a_tick_capture_is_unchanged(caps, monkeypatch):
    monkeypatch.setattr(holo_terminal, "_STRIP_TTL_S", 2.0)
    a = holo_terminal.capture("p")                  # screen: always fresh
    b = holo_terminal.capture("p")
    assert a != b and caps.calls == [("p", "screen"), ("p", "screen")]
    s1 = holo_terminal.capture("p", scrollback=1)   # strip: the 2 s memo
    s2 = holo_terminal.capture("p", scrollback=400)
    assert s1 == s2 and caps.calls[2:] == [("p", "strip")]
    monkeypatch.setattr(holo_terminal, "_STRIP_TTL_S", 0)
    holo_terminal.capture("p", scrollback=1)
    assert caps.calls[3:] == [("p", "strip")]


def test_a_tick_reuses_reads_by_activity_key_or_list_time_and_never_older(caps, monkeypatch):
    monkeypatch.setattr(holo_terminal, "_STRIP_TTL_S", 2.0)
    # an old memo read, taken BEFORE this tick listed the panes: never reused inside the tick
    holo_terminal.capture("p", scrollback=1)
    listed = time.monotonic() + 0.001
    time.sleep(0.002)
    with holo_terminal.capture_tick([_p("p", 10.0)], listed):
        first = holo_terminal.capture("p", scrollback=1)
        again = holo_terminal.capture("p", scrollback=1)      # same tick: shared
        scr = holo_terminal.capture("p")
        scr2 = holo_terminal.capture("p")
    assert caps.calls == [("p", "strip"), ("p", "strip"), ("p", "screen")]
    assert first == again and scr == scr2
    # a LATER tick (listed after those reads) with the SAME activity key reuses them
    later = time.monotonic() + 100
    with holo_terminal.capture_tick([_p("p", 10.0)], later):
        assert holo_terminal.capture("p", scrollback=1) == first
        assert holo_terminal.capture("p") == scr
    assert len(caps.calls) == 3
    # new bytes (or a resize) move the key: read fresh
    with holo_terminal.capture_tick([_p("p", 11.0)], later):
        holo_terminal.capture("p", scrollback=1)
    with holo_terminal.capture_tick([_p("p", 11.0, cols=80)], later):
        holo_terminal.capture("p")
    assert caps.calls[3:] == [("p", "strip"), ("p", "screen")]
    # a pane with no activity clock shares only reads taken after the list
    with holo_terminal.capture_tick([{"pane_id": "q"}], later):
        holo_terminal.capture("q")
        holo_terminal.capture("q")
    assert caps.calls[5:] == [("q", "screen"), ("q", "screen")]
    # an empty (failed) read is never shared
    caps.screens[("r", "screen")] = ""
    with holo_terminal.capture_tick([_p("r", 1.0)], time.monotonic()):
        holo_terminal.capture("r")
        holo_terminal.capture("r")
    assert caps.calls[7:] == [("r", "screen"), ("r", "screen")]


def test_the_archive_sweep_and_history_pass_run_inside_capture_ticks(monkeypatch, tmp_path):
    from runtime import loops
    seen = []
    rows = [dict(_p("a1", 5.0), addr="a1", agent_kind="claude", command="claude", dead=False,
                 created_at="x", cwd="")]

    def capture(pid, **k):
        seen.append(getattr(holo_terminal._TICK, "state", None) is not None)
        return "x"

    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich", lambda: [dict(r) for r in rows])
    monkeypatch.setattr(loops.holo_terminal, "capture", capture)
    monkeypatch.setattr(loops, "_archive_watch", {})
    monkeypatch.setattr(loops, "_history_watch", {})
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "ch")
    monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / "pane_logs")
    monkeypatch.setattr(config, "CHAT_HISTORY_LEDGER_CONSUMER_ENABLED", False)
    loops._archive_chat_history_once()
    loops._history_pass()
    assert seen and all(seen)
    assert getattr(holo_terminal._TICK, "state", None) is None


def test_the_recorder_gets_only_its_tail_and_records_the_same(monkeypatch, tmp_path):
    from runtime import loops
    from observatory.session_store import SessionStore
    monkeypatch.setattr(config, "RECORDER_FRAME_TAIL_LINES", 50)
    handed = []
    real_sync = recorder_store.sync
    monkeypatch.setattr(loops._recorder, "sync",
                        lambda panes, captures, now: handed.append(dict(captures))
                        or real_sync(panes, captures, now))
    monkeypatch.setattr(loops, "_session_store", SessionStore())

    def run(root, frames):
        monkeypatch.setattr(config, "RECORDER_DIR", root)
        monkeypatch.setattr(config, "RECORDER_ENABLED", True)
        recorder_store._reset_state()
        loops._history_watch.clear()
        for i, frame in enumerate(frames):
            monkeypatch.setattr(loops.holo_terminal, "list_panes_rich", lambda i=i: [
                {"pane_id": "s1", "addr": "s1", "agent_kind": "codex", "command": "codex",
                 "dead": False, "created_at": "x", "cwd": "", "last_activity": float(i),
                 "pane_width": 80, "pane_height": 24}])
            monkeypatch.setattr(loops.holo_terminal, "capture", lambda pid, **k: frame)
            loops._history_pass()
        return (root / "open" / "s1.log").read_text(encoding="utf-8")

    frames = ["\n".join(f"line {j}" for j in range(n)) + "\n\n" for n in (120, 130, 200)]
    got = run(tmp_path / "a", frames)
    assert all(len(c["s1"].split("\n")) <= 50 for c in handed)
    # the recorder's own ingest of the FULL frame writes byte-identical logs
    monkeypatch.setattr(loops._recorder, "frame_tail", lambda cap: cap)
    full = run(tmp_path / "b", frames)
    assert got == full
    assert recorder_store.frame_tail(recorder_store.frame_tail(frames[0])) == \
        recorder_store.frame_tail(frames[0])
    assert recorder_store.frame_tail(recorder_store.UNCHANGED) is recorder_store.UNCHANGED


def test_prune_drops_reads_of_gone_panes(caps):
    holo_terminal.capture("gone")
    holo_terminal.capture("kept")
    holo_terminal.prune_captures(["kept"])
    assert {k[0] for k in holo_terminal._caps} == {"kept"}


# ============================================================ 3. awaited browser poll timers

_POLL_FILES = [ROOT / "static" / n for n in (
    "app.js", "crew.js", "settings.js", "lab_indicator.js", "train_topbar.js",
    "train/drawer.js")] + [ROOT / "templates" / n for n in ("closed.html", "talk_station.html")]


def test_no_page_script_polls_with_setinterval():
    """setInterval fires on a fixed beat whether or not the previous poll answered. The one left
    is pty_grid.js's local repaint timer, which makes no request."""
    hits = []
    for path in list((ROOT / "static").rglob("*.js")) + list((ROOT / "templates").glob("*.html")):
        if "vendor" in path.parts:
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("//", 1)[0]
            if "setInterval(" in code:
                hits.append(f"{path.relative_to(ROOT).as_posix()}:{n}")
    assert hits == ["static/pty_grid.js:646"] or (
        len(hits) == 1 and hits[0].startswith("static/pty_grid.js:")), hits
    grid = (ROOT / "static" / "pty_grid.js").read_text(encoding="utf-8")
    block = grid[grid.index("repaintTimer = setInterval("):]
    block = block[:block.index("}, paneGrid.repaint_ms)")]
    assert "fetch(" not in block


def _js_function(src: str, name: str) -> str:
    start = src.index(f"function {name}(")
    depth, i = 0, src.index("{", start)
    while True:
        ch = src[i]
        depth += ch == "{"
        depth -= ch == "}"
        i += 1
        if depth == 0:
            return src[start:i]


_TIMER_HARNESS = r"""
const src = process.argv[1], mode = process.argv[2];
const timers = []; let now = 0;
global.setTimeout = (fn, ms) => { timers.push({ fn, at: now + ms }); return timers.length; };
global.clearTimeout = (id) => { if (timers[id - 1]) timers[id - 1].fn = null; };
async function advance(ms) {
  now += ms;
  for (;;) {
    const due = timers.filter((t) => t.fn && t.at <= now);
    if (!due.length) break;
    for (const t of due) { const f = t.fn; t.fn = null; f(); }
    await new Promise((r) => setImmediate(r));
  }
  await new Promise((r) => setImmediate(r));
}
eval(src);
let calls = 0, inflight = 0, maxInflight = 0; const resolvers = [];
const fn = () => { calls++; inflight++; maxInflight = Math.max(maxInflight, inflight);
  return new Promise((res) => resolvers.push(() => { inflight--; res(); })); };
(async () => {
  const out = {};
  if (mode === "every") {
    const t = awaitedEvery(fn, 1000, true);
    await advance(0); out.afterStart = calls;
    await advance(5000); out.whileSlow = calls;          // the first call has not answered
    resolvers.shift()(); await advance(0);
    await advance(999); out.beforeDelay = calls;
    await advance(1); out.afterDelay = calls;
    t.stop(); resolvers.shift()(); await advance(10000); out.afterStop = calls;
  } else {
    const t = adaptiveTimer(fn, () => 1000);
    t.start(); await advance(1000); out.first = calls;
    await advance(5000); out.whileSlow = calls;
    t.fireNow(); t.fireNow(); await advance(0); out.fireDuringFlight = calls;
    resolvers.shift()(); await advance(0); out.rerunAfter = calls;
    resolvers.shift()(); await advance(0);
    await advance(999); out.beforeDelay = calls;
    await advance(1); out.afterDelay = calls;
  }
  out.maxInflight = maxInflight;
  console.log(JSON.stringify(out));
  process.exit(0);
})();
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("path", [p for p in _POLL_FILES if p.suffix == ".js"],
                         ids=lambda p: p.name)
def test_awaited_every_waits_for_the_previous_call(path):
    src = path.read_text(encoding="utf-8")
    helper = _js_function(src, "awaitedEvery")
    out = subprocess.run([NODE, "-e", _TIMER_HARNESS, helper, "every"], capture_output=True,
                         text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got == {"afterStart": 1, "whileSlow": 1, "beforeDelay": 1, "afterDelay": 2,
                   "afterStop": 2, "maxInflight": 1}, got


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_app_js_adaptive_timer_never_overlaps_and_honours_fire_now():
    src = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    helper = _js_function(src, "adaptiveTimer")
    out = subprocess.run([NODE, "-e", _TIMER_HARNESS, helper, "adaptive"], capture_output=True,
                         text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got == {"first": 1, "whileSlow": 1, "fireDuringFlight": 1, "rerunAfter": 2,
                   "beforeDelay": 2, "afterDelay": 3, "maxInflight": 1}, got


_CLOSED_POLL_HARNESS = r"""
const fs = require("fs"); const page = fs.readFileSync(process.argv[1], "utf8");
const start = page.indexOf("// Crew history: finished crews");
const block = page.slice(page.lastIndexOf("<script>", start) + 8, page.indexOf("</script>", start));
const timers = []; let now = 0;
global.setTimeout = (fn, ms) => { timers.push({ fn, at: now + ms }); return timers.length; };
global.setInterval = () => { throw new Error("setInterval used"); };
const box = { innerHTML: "", querySelectorAll() { return []; } };
global.document = { getElementById: () => box };
const requests = []; const pending = [];
global.fetch = (url) => { requests.push({ url, at: now });
  return new Promise((res) => pending.push(() => res({ json: () => Promise.resolve({ crews: [] }) }))); };
async function advance(ms) {
  const end = now + ms;
  for (;;) {
    const due = timers.filter((t) => t.fn && t.at <= end).sort((a, b) => a.at - b.at);
    if (!due.length) break;
    const t = due[0]; now = t.at; const f = t.fn; t.fn = null; f();
    for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
  }
  now = end;
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
}
(0, eval)(block);
(async () => {
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
  const out = { atStart: requests.length };
  await advance(20000); out.whileFirstHeld = requests.length;
  pending.shift()(); for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r));
  await advance(7999); out.beforeDelay = requests.length;
  await advance(1); out.afterDelay = requests.length;
  console.log(JSON.stringify(out)); process.exit(0);
})();
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_closed_page_crew_history_never_overlaps_its_first_load():
    """Audit rework #1: the first /api/crew load is the poll's own first call."""
    out = subprocess.run([NODE, "-e", _CLOSED_POLL_HARNESS,
                          str(ROOT / "templates" / "closed.html")],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {"atStart": 1, "whileFirstHeld": 1, "beforeDelay": 1,
                                      "afterDelay": 2}


def test_app_js_first_paints_are_each_timers_first_call():
    src = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    block = src[src.index("    // initial paint + polling cadences"):]
    block = block[:block.index("\n  }\n")]
    assert "t.fireNow()" in block and "refreshTerminals();" not in block
    lab = src[src.index("awaitedEvery(refreshLabReady, 30000, true);") - 400:]
    assert "    refreshLabReady();" not in lab[:400]
    bindings = src[src.index("let bindingsPoll = null;"):][:600]
    assert ".then(() => {\n      if (!leaving) bindingsPoll = awaitedEvery(" in bindings


def test_every_polled_function_returns_its_request():
    """An awaited timer can only wait for a call that returns its promise."""
    checks = {
        "static/crew.js": ["function pollStatus() {\n    return Promise.all(",
                           "return Promise.all([detailsDone, roster]);"],
        "static/settings.js": ['return fetch("/api/heads/voice_settings"',
                               'return fetch("/api/voice/engines"'],
        "static/train_topbar.js": ['return fetch("/api/crew/live_count"',
                                   "return Promise.all([settings, pollLiveCount()]);",
                                   "awaitedEvery(poll, 8000, true);"],
        "static/train/drawer.js": ["return fetchRun(card).then(",
                                   "pop.timer = awaitedEvery(pollRun, 8000, true);"],
        "static/app.js": ['return fetch("/api/asset_v")', "awaitedEvery(check, 60000);",
                          "awaitedEvery(refresh, 30000, true);"],
        "templates/closed.html": ['return api("/api/crew")', 'return fetch("/api/recordings")',
                                  "awaitedEvery(function () { if (!selId) return load(); }, 8000, true);"],
        "templates/talk_station.html": ["return fetch('/api/heads/status'",
                                        "awaitedEvery(refresh, 5000);"],
    }
    for rel, needles in checks.items():
        text = (ROOT / rel).read_text(encoding="utf-8")
        for needle in needles:
            assert needle in text, (rel, needle)


# ============================================================ 6. ptyd session cap

def test_suite_config_default_ptyd_cap_fits_fifty_panes_plus_the_operators():
    import sys
    suite = ROOT.parent
    sys.path.insert(0, str(suite))
    try:
        from suite_control import config as suite_config
    finally:
        sys.path.remove(str(suite))
    assert suite_config.DEFAULTS["ptyd_max_sessions"] == 96
    text = (suite / "suite_control" / "config.py").read_text(encoding="utf-8")
    assert re.search(r"96 = 50 working agent panes", text)
