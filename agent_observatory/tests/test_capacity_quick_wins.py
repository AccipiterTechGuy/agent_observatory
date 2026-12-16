"""Focused tests for the Observatory capacity card 1 quick wins (train run 2026-11-20_0001).

One section per change:
  1. /api/terminals walks /proc for no pane      (also tests/test_agent_process_memo.py)
  2. provider registry: stat-keyed parse cache, private writer copies, compact JSON
  3. /send: post-send writes off the event loop, same order, same verdicts
  4. /api/terminals single-flight + shared result; one ptyd session list per pass; ledger cache
  5. _history_pass activity gate (recorder + shell accumulator output unchanged)
  6. phase timing logs
"""
from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from chat_history import provider_session_registry as psr
from chat_history import store as chat_store
from common import phase_timing
from observatory import config
from observatory import holo_terminal
from observatory import ptyd_client
from recorder import store as recorder_store


# ============================================================ 2. provider registry cache

@pytest.fixture
def registry_dir(tmp_path, monkeypatch):
    root = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", root)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    psr._clear_parse_cache()
    psr._clear_retired_cache()
    yield root
    psr._clear_parse_cache()
    psr._clear_retired_cache()


def _count_parses(monkeypatch):
    calls = {"n": 0}
    real = json.loads

    def counting(text, *a, **k):
        calls["n"] += 1
        return real(text, *a, **k)

    monkeypatch.setattr(psr, "json", SimpleNamespace(loads=counting, dumps=json.dumps))
    return calls


def _spawn_record(uuid="11111111-1111-4111-8111-111111111111"):
    return {"agent": "claude", "requested_source": "provider", "effective_source": "provider",
            "session_uuid": uuid, "transcript_path": "~/x.jsonl", "fallback_reason": "",
            "last_provider_turn_recorded": {"input_seq": 3, "nested": {"k": [1, 2]}}}


def test_registry_lookups_reuse_one_parse_until_the_file_changes(registry_dir, monkeypatch):
    psr.record_spawn("p1", _spawn_record())
    parses = _count_parses(monkeypatch)
    for _ in range(25):
        assert psr.lookup("p1")["session_uuid"].startswith("1111")
        assert psr.lookup("missing") is None
    psr.provider_panes()
    psr.pane_records()
    assert parses["n"] == 1, "unchanged file must be parsed once"

    psr.mark_retired("p1", "closed")            # a writer: atomic replace = new inode
    assert psr.lookup("p1")["retire_reason"] == "closed"
    assert psr.provider_panes() == {}
    # the writer's private copy came from the cached parse; the replace costs ONE re-parse of the
    # active file, and (capacity card 2) the row now lives in the append-only retired file, whose
    # one appended line is parsed once
    assert parses["n"] == 3
    for _ in range(25):
        assert psr.lookup("p1")["retire_reason"] == "closed"
    psr.pane_records()
    assert parses["n"] == 3, "unchanged files must not be parsed again"


def test_registry_cache_sees_external_replace_even_at_equal_size(registry_dir):
    psr.record_spawn("p1", _spawn_record())
    assert psr.lookup("p1")["agent"] == "claude"
    path = psr.registry_path()
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["panes"]["p1"]["agent"] = "CLAUDE"          # same byte length
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(raw, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)                           # how every real writer lands
    assert psr.lookup("p1")["agent"] == "CLAUDE"
    # One byte shorter, so the size really changes: an in-place rewrite of the SAME size inside
    # one clock tick keeps size, inode and mtime (Windows ticks every ~15.6 ms) and is not seen.
    path.write_text(path.read_text(encoding="utf-8").replace("CLAUDE", "codex"), encoding="utf-8")
    assert psr.lookup("p1")["agent"] == "codex"     # in-place rewrite: size changed


def test_registry_reader_results_are_private_copies(registry_dir):
    psr.record_spawn("p1", _spawn_record())
    first = psr.lookup("p1")
    first["last_provider_turn_recorded"]["nested"]["k"].append(99)
    first["agent"] = "mutated"
    again = psr.lookup("p1")
    assert again["agent"] == "claude"
    assert again["last_provider_turn_recorded"]["nested"]["k"] == [1, 2]
    psr.provider_panes()["p1"]["last_provider_turn_recorded"]["input_seq"] = 0
    psr.pane_records()["p1"]["agent"] = "x"
    writer_copy = psr._load()
    writer_copy["panes"]["p1"]["agent"] = "writer-mutation-not-saved"
    assert psr.lookup("p1") == again


def test_registry_missing_and_invalid_files_read_as_no_panes(registry_dir):
    assert psr.lookup("p1") is None and psr._load() == {"panes": {}}
    path = psr.registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert psr._load() == {"panes": {}} and psr.provider_panes() == {}
    path.write_text('{"panes": []}', encoding="utf-8")
    assert psr._load() == {"panes": {}}
    path.write_text('{"panes": {"p9": {"effective_source": "provider"}}}', encoding="utf-8")
    assert psr.lookup("p9") == {"effective_source": "provider"}


def test_registry_saves_compact_sorted_json_with_the_same_content(registry_dir):
    psr.record_spawn("p2", _spawn_record("22222222-2222-4222-8222-222222222222"))
    psr.record_spawn("p1", _spawn_record())
    text = psr.registry_path().read_text(encoding="utf-8")
    assert "\n" not in text and ": " not in text and ", " not in text
    data = json.loads(text)
    assert text == json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert list(data["panes"]) == ["p1", "p2"]
    assert data["panes"]["p1"]["session_uuid"] == "11111111-1111-4111-8111-111111111111"


# ============================================================ 3. /send outcome off the loop

PANE_ID = "abcdef123456"
SENDBOX = "observatory_sendbox"


def _request_many(app, bodies):
    async def _go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            loop_thread = threading.get_ident()
            return loop_thread, await asyncio.gather(*[
                client.post(f"/api/pane/{PANE_ID}/send", json=b) for b in bodies])
    return asyncio.run(_go())


@pytest.fixture
def send_env(tmp_path, monkeypatch):
    root = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", root)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    chat_store._DEDUP_CACHE.clear()
    appmod = importlib.import_module("app")
    from observatory import actions
    from chat_history import delivery_status

    pane = {"pane_id": PANE_ID, "addr": PANE_ID, "pid": 4242, "process_start_time": 111.0,
            "runtime": "codex", "command": "codex", "cwd": "/tmp/work"}
    monkeypatch.setattr(chat_store, "resolve_pane", lambda _sid: pane)
    journal: list = []
    lock = threading.Lock()

    def note(kind, **fields):
        with lock:
            journal.append({"kind": kind, "thread": threading.get_ident(),
                            "name": threading.current_thread().name, **fields})

    real_record = delivery_status.record

    def record(*a, **k):
        note("delivery", seq=a[2], state=k.get("state"))
        return real_record(*a, **k)

    monkeypatch.setattr(delivery_status, "record", record)
    monkeypatch.setattr(psr, "mark_binding_started",
                        lambda pane_id, **k: note("binding", seq=k.get("input_seq")))
    real_append = chat_store.append_user_message

    def append(pane_arg, text, **k):
        note("append_start", seq=k.get("input_seq"))
        time.sleep(0.15)                        # slow store: the loop must keep running
        out = real_append(pane_arg, text, **k)
        note("append_end", seq=k.get("input_seq"))
        return out

    monkeypatch.setattr(chat_store, "append_user_message", append)

    completed: list = []

    def send(pane_id, *, text=None, **_k):
        seq = int(text.split()[-1])
        time.sleep({1: 0.30, 2: 0.05}.get(seq, 0.0))   # 1 is the slowest write
        with lock:
            completed.append(seq)
        return {"ok": True, "sent": True, "submitted": seq != 3,
                "session_started_at": 111.0,
                "input_events": [{"seq": seq, "source": SENDBOX, "at": 112.0 + seq,
                                  "text": text, "sources": [SENDBOX]}]}

    monkeypatch.setattr(actions, "send_to_pane_by_id", send)
    yield SimpleNamespace(app=appmod.app, journal=journal, delivery_status=delivery_status,
                          completed=completed)
    chat_store._DEDUP_CACHE.clear()


def test_send_outcome_runs_off_the_loop_in_completion_order_with_same_verdicts(send_env):
    bodies = [{"pane_id": PANE_ID, "text": f"message {n}", "enter": True} for n in (1, 2, 3)]
    loop_thread, responses = _request_many(send_env.app, bodies)
    payloads = [r.json() for r in responses]
    assert [r.status_code for r in responses] == [200, 200, 200]
    assert [p["submitted"] for p in payloads] == [True, True, False]

    journal = send_env.journal
    assert journal and all(e["thread"] != loop_thread for e in journal), \
        "post-send writes ran on the event loop thread"

    # Outcomes are recorded one send at a time, never interleaved, in the order the writes
    # returned (as the inline blocks ran before) — and per send in the old order: delivery
    # verdict, binding clock (accepted only), chat append.
    by_seq = [e["seq"] for e in journal]
    outcome_order = list(dict.fromkeys(by_seq))
    assert outcome_order == send_env.completed and outcome_order[-1] == 1
    for seq, accepted in ((1, True), (2, True), (3, False)):
        kinds = [e["kind"] for e in journal if e["seq"] == seq]
        assert kinds == (["delivery", "binding", "append_start", "append_end"] if accepted
                         else ["delivery", "append_start", "append_end"])
        firsts = [i for i, e in enumerate(journal) if e["seq"] == seq]
        assert firsts == list(range(firsts[0], firsts[0] + len(firsts))), "outcomes interleaved"

    rows = send_env.delivery_status.read(PANE_ID, 111.0)
    assert {(r["input_seq"], r["state"]) for r in rows} == {
        (1, "accepted"), (2, "accepted"), (3, "failed")}
    # the chat holds the three user turns in that same order, once each
    chats = sorted((config.CHAT_HISTORY_DIR).glob("chat_*.md"))
    assert len(chats) == 1
    text = chats[0].read_text(encoding="utf-8")
    order = sorted((text.index(f"message {n}"), n) for n in (1, 2, 3))
    assert [n for _i, n in order] == send_env.completed
    assert all(text.count(f"message {n}") == 1 for n in (1, 2, 3))
    assert all(p.get("chat_history_skipped") is None for p in payloads)


def test_send_outcome_does_not_freeze_the_event_loop(send_env):
    async def _go():
        transport = httpx.ASGITransport(app=send_env.app)
        lags = []

        async def ticker(stop):
            while not stop.is_set():
                t = time.perf_counter()
                await asyncio.sleep(0.01)
                lags.append(time.perf_counter() - t - 0.01)

        stop = asyncio.Event()
        tick = asyncio.create_task(ticker(stop))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await client.post(f"/api/pane/{PANE_ID}/send",
                              json={"pane_id": PANE_ID, "text": "message 4", "enter": True})
        stop.set()
        await tick
        return lags

    lags = asyncio.run(_go())
    # the append sleeps 150 ms; inline on the loop that was one 150 ms stall
    assert max(lags) < 0.1, f"event loop stalled {max(lags):.3f}s during the send outcome"


def test_a_cancelled_send_still_records_its_committed_outcome(send_env, monkeypatch):
    """Once the PTY write returned committed ledger events, the verdict, binding clock and chat
    append happen even if the request is cancelled (the old inline block could not be
    interrupted at that point either)."""
    from api import pane_actions
    from observatory import actions

    returned = threading.Event()
    stub = actions.send_to_pane_by_id

    def send(*a, **k):
        out = stub(*a, **k)
        returned.set()
        return out

    monkeypatch.setattr(actions, "send_to_pane_by_id", send)
    hold = threading.Event()
    slow_append = chat_store.append_user_message

    def append(*a, **k):
        hold.wait(5)
        return slow_append(*a, **k)

    monkeypatch.setattr(chat_store, "append_user_message", append)

    async def _go():
        req = asyncio.create_task(pane_actions.api_pane_send(
            PANE_ID, {"pane_id": PANE_ID, "text": "message 2", "enter": True}))
        while not returned.is_set():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)              # the outcome is now queued and running
        req.cancel()
        with pytest.raises(asyncio.CancelledError):
            await req
        hold.set()
        await asyncio.gather(*list(pane_actions._OUTCOME_TASKS))

    asyncio.run(_go())
    rows = send_env.delivery_status.read(PANE_ID, 111.0)
    assert [(r["input_seq"], r["state"]) for r in rows] == [(2, "accepted")]
    assert [e["kind"] for e in send_env.journal] == [
        "delivery", "binding", "append_start", "append_end"]
    chats = sorted((config.CHAT_HISTORY_DIR).glob("chat_*.md"))
    assert len(chats) == 1 and "message 2" in chats[0].read_text(encoding="utf-8")


def test_a_close_waits_for_a_committed_send_outcome(send_env, monkeypatch):
    """The outcome used to run inline, so a close could never be serviced between a send's
    committed write and its verdict/chat writes. The close route waits for pending outcomes, so
    the final archive still contains the turn (audit rework #2)."""
    from api import pane_actions
    from observatory import actions

    hold = threading.Event()
    in_record = threading.Event()
    real_record = send_env.delivery_status.record

    def record(*a, **k):
        in_record.set()
        hold.wait(5)
        return real_record(*a, **k)

    monkeypatch.setattr(send_env.delivery_status, "record", record)
    order = []

    def close_pane(pid):
        order.append(("close", [e["kind"] for e in send_env.journal]))
        return {"ok": True, "closed": True}

    monkeypatch.setattr(actions, "close_pane", close_pane)

    async def _go():
        send = asyncio.create_task(pane_actions.api_pane_send(
            PANE_ID, {"pane_id": PANE_ID, "text": "message 2", "enter": True}))
        while not in_record.is_set():
            await asyncio.sleep(0.01)
        close = asyncio.create_task(pane_actions.api_pane_close(PANE_ID, {"pane_id": PANE_ID}))
        await asyncio.sleep(0.2)
        assert order == [], "the close ran while the send's outcome was still being recorded"
        hold.set()
        await send
        return await close

    resp = asyncio.run(_go())
    assert resp.status_code == 200
    # the close saw the whole outcome already recorded: verdict, binding clock, chat append
    assert order == [("close", ["delivery", "binding", "append_start", "append_end"])]
    assert [(r["input_seq"], r["state"]) for r in send_env.delivery_status.read(PANE_ID, 111.0)] \
        == [(2, "accepted")]


# ============================================================ 4. /api/terminals single-flight

def _terminals_payload(resp):
    return json.loads(resp.body)


def test_terminals_single_flight_shares_one_build_and_reuses_it_briefly(monkeypatch):
    from api import pane_live

    builds = {"n": 0}
    started = threading.Event()

    def build():
        builds["n"] += 1
        started.set()
        time.sleep(0.2)
        return {"terminals": [{"pane_id": f"p{builds['n']}"}], "loop_engine_enabled": False,
                "pane_grid": {"max_live": 6}, "panes": [], "enumeration_ok": True,
                "generated_at": f"build-{builds['n']}", "cacheable": True}

    monkeypatch.setattr(pane_live, "_build_terminals_shared", build)

    async def _go():
        first = await asyncio.gather(*[pane_live.api_terminals() for _ in range(6)])
        again = await pane_live.api_terminals()               # inside the reuse window
        return first, again

    first, again = asyncio.run(_go())
    assert builds["n"] == 1
    bodies = [_terminals_payload(r) for r in first + [again]]
    assert {b["generated_at"] for b in bodies} == {"build-1"}
    assert all(b["terminals"] == [{"pane_id": "p1"}] for b in bodies)

    monkeypatch.setattr(pane_live, "_TERMINALS_SHARED_TTL_S", 0.0)   # the window has passed
    later = _terminals_payload(asyncio.run(pane_live.api_terminals()))
    assert builds["n"] == 2 and later["generated_at"] == "build-2"


def test_terminals_failed_build_is_shared_but_never_reused(monkeypatch):
    from api import pane_live

    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise RuntimeError("ptyd exploded")

    monkeypatch.setattr(pane_live, "_build_terminals_shared", boom)

    async def _go():
        return await asyncio.gather(pane_live.api_terminals(), pane_live.api_terminals())

    bodies = [_terminals_payload(r) for r in asyncio.run(_go())]
    assert calls["n"] == 1
    assert all(b["terminals"] == [] and b["enumeration_ok"] is False for b in bodies)
    asyncio.run(pane_live.api_terminals())
    assert calls["n"] == 2, "a failed build must not be served again"


def test_terminals_build_survives_its_first_caller_being_cancelled(monkeypatch):
    from api import pane_live

    release = threading.Event()

    def build():
        release.wait(2)
        return {"terminals": [{"pane_id": "x"}], "loop_engine_enabled": False,
                "pane_grid": {}, "panes": [], "enumeration_ok": True,
                "generated_at": "g", "cacheable": True}

    monkeypatch.setattr(pane_live, "_build_terminals_shared", build)

    async def _go():
        leader = asyncio.create_task(pane_live.api_terminals())
        await asyncio.sleep(0.05)
        follower = asyncio.create_task(pane_live.api_terminals())
        await asyncio.sleep(0.05)
        leader.cancel()                                   # the first browser went away
        release.set()
        return await follower

    body = _terminals_payload(asyncio.run(_go()))
    assert body["terminals"] == [{"pane_id": "x"}]


def test_terminals_screen_tail_stays_per_request(monkeypatch):
    from api import pane_live

    rows = [{"addr": "p1", "pane_id": "p1", "command": "codex", "agent_kind": "codex",
             "dead": False, "alive": True, "last_activity": 5.0, "pid": None, "cwd": ""},
            {"addr": "p2", "pane_id": "p2", "command": "codex", "agent_kind": "codex",
             "dead": False, "alive": True, "last_activity": 6.0, "pid": None, "cwd": ""}]
    lists = {"n": 0}

    def list_rich():
        lists["n"] += 1
        return [dict(r) for r in rows]

    monkeypatch.setattr(pane_live.holo_terminal, "list_panes_rich", list_rich)
    monkeypatch.setattr(pane_live.holo_terminal, "capture",
                        lambda pane_id, **_k: f"frame {pane_id}")
    pane_live._PANE_SCREEN_CACHE.clear()

    async def _go():
        return await asyncio.gather(pane_live.api_terminals(detached="p1"),
                                    pane_live.api_terminals(detached="p2"),
                                    pane_live.api_terminals())

    one, two, none = [_terminals_payload(r) for r in asyncio.run(_go())]
    assert lists["n"] == 1
    assert one["screen_tail"] == {"p1": "frame p1"}
    assert two["screen_tail"] == {"p2": "frame p2"}
    assert none["screen_tail"] == {}
    assert one["terminals"] == two["terminals"] == none["terminals"]
    assert [r["pane_id"] for r in one["terminals"]] == ["p1", "p2"]


def test_a_change_through_the_server_is_never_answered_from_an_older_build(monkeypatch):
    """Spawn/close/send/settings are non-GET requests: the next list must be a fresh build, and a
    build that was already running when the change landed is not joined either."""
    from api import pane_live

    appmod = importlib.import_module("app")
    builds = {"n": 0}

    def build():
        builds["n"] += 1
        return {"terminals": [{"pane_id": f"b{builds['n']}"}], "loop_engine_enabled": False,
                "pane_grid": {}, "panes": [], "enumeration_ok": True,
                "generated_at": f"g{builds['n']}", "cacheable": True}

    monkeypatch.setattr(pane_live, "_build_terminals_shared", build)

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            a = (await client.get("/api/terminals")).json()["generated_at"]
            b = (await client.get("/api/terminals")).json()["generated_at"]     # reused
            await client.post("/api/pane/nope/close", json={})                 # any non-GET
            c = (await client.get("/api/terminals")).json()["generated_at"]
            await client.get("/api/chat_history")                              # a GET: no bump
            d = (await client.get("/api/terminals")).json()["generated_at"]
            return a, b, c, d

    assert asyncio.run(_go()) == ("g1", "g1", "g2", "g2")

    release = threading.Event()

    def slow_build():
        release.wait(2)
        return build()

    monkeypatch.setattr(pane_live, "_build_terminals_shared", slow_build)
    pane_live._reset_terminals_shared()

    async def _race():
        before = asyncio.create_task(pane_live.api_terminals())
        await asyncio.sleep(0.05)                  # a build is now running...
        pane_live.invalidate_terminals_shared()    # ...when a change lands
        after = asyncio.create_task(pane_live.api_terminals())
        await asyncio.sleep(0.05)
        release.set()
        return [json.loads(r.body)["generated_at"] for r in await asyncio.gather(before, after)]

    first, second = asyncio.run(_race())
    assert first != second, "a request after the change joined the pre-change build"


def test_terminals_untrusted_listing_is_retried_not_reused(monkeypatch):
    from api import pane_live

    answers = [holo_terminal._PaneRows([], enumeration_ok=False),
               holo_terminal._PaneRows([{"addr": "p1", "pane_id": "p1", "command": "bash",
                                         "agent_kind": "shell", "dead": False, "alive": True,
                                         "pid": None, "cwd": ""}])]
    calls = {"n": 0}

    def list_rich():
        calls["n"] += 1
        return answers.pop(0)

    monkeypatch.setattr(pane_live.holo_terminal, "list_panes_rich", list_rich)
    first = _terminals_payload(asyncio.run(pane_live.api_terminals()))
    second = _terminals_payload(asyncio.run(pane_live.api_terminals()))
    assert (first["enumeration_ok"], len(first["terminals"])) == (False, 0)
    assert (second["enumeration_ok"], len(second["terminals"])) == (True, 1)
    assert calls["n"] == 2


def test_terminals_never_run_two_builds_even_across_a_change(monkeypatch):
    """A change landing while a build runs makes the next request wait for it and then take a
    fresh build — never a second builder beside the first."""
    from api import pane_live

    state = {"running": 0, "peak": 0, "n": 0}
    lock = threading.Lock()
    release = threading.Event()

    def build():
        with lock:
            state["running"] += 1
            state["peak"] = max(state["peak"], state["running"])
            state["n"] += 1
            n = state["n"]
        if n == 1:
            release.wait(2)
        with lock:
            state["running"] -= 1
        return {"terminals": [], "loop_engine_enabled": False, "pane_grid": {}, "panes": [],
                "enumeration_ok": True, "generated_at": f"g{n}", "cacheable": True}

    monkeypatch.setattr(pane_live, "_build_terminals_shared", build)

    async def _go():
        before = asyncio.create_task(pane_live.api_terminals())
        await asyncio.sleep(0.05)
        pane_live.invalidate_terminals_shared()     # e.g. a POST that changed nothing
        after = [asyncio.create_task(pane_live.api_terminals()) for _ in range(3)]
        await asyncio.sleep(0.1)
        assert state["n"] == 1, "a second builder started beside the running one"
        release.set()
        return [json.loads(r.body)["generated_at"] for r in await asyncio.gather(before, *after)]

    got = asyncio.run(_go())
    assert got == ["g1", "g2", "g2", "g2"]
    assert state["peak"] == 1 and state["n"] == 2


# ---------------------------------------------------- one session list per pass + ledger cache

def _sessions(*ids, activity=10.0, label="codex"):
    return [{"id": sid, "label": label, "argv": [label], "alive": True, "cols": 120,
             "rows": 40, "last_activity": activity, "agent_kind": label} for sid in ids]


def test_session_scope_serves_one_list_to_every_per_pane_lookup(monkeypatch):
    lists = {"n": 0}
    monkeypatch.setattr(ptyd_client, "list_sessions",
                        lambda: (lists.__setitem__("n", lists["n"] + 1), _sessions("a", "b"))[1])
    with holo_terminal.session_scope():
        rows = holo_terminal.list_panes_rich()
        for row in rows:
            holo_terminal._processing_re_for(row["pane_id"])
            holo_terminal._state_capture_lines(row["pane_id"])
            holo_terminal._status_busy_for(row["pane_id"])
        with holo_terminal.session_scope():              # nested: still the one list
            holo_terminal._processing_re_for("a")
    assert lists["n"] == 1
    # outside a scope every lookup is a fresh read, exactly as before
    holo_terminal._processing_re_for("a")
    holo_terminal._state_capture_lines("a")
    assert lists["n"] == 3
    # and the answers are the ones a fresh list gives
    with holo_terminal.session_scope():
        scoped = holo_terminal._processing_re_for("a")
    assert scoped is holo_terminal._processing_re_for("a")


def test_session_scope_helpers_use_a_pane_id_map_not_a_scan(monkeypatch):
    class CountingList(list):
        iterations = 0

        def __iter__(self):
            CountingList.iterations += 1
            return super().__iter__()

    rows = CountingList(_sessions(*[f"p{i}" for i in range(20)]))
    monkeypatch.setattr(ptyd_client, "list_sessions", lambda: rows)
    with holo_terminal.session_scope():
        panes = holo_terminal.list_panes_rich()                   # 1 pass over the list
        for row in panes:
            holo_terminal._processing_re_for(row["pane_id"])
            holo_terminal._state_capture_lines(row["pane_id"])
            holo_terminal._status_busy_for(row["pane_id"])
        assert holo_terminal._session_row("missing") is None
    assert CountingList.iterations == 2                           # + 1 to build the id map


def test_session_scope_is_per_thread(monkeypatch):
    lists = {"n": 0}
    monkeypatch.setattr(ptyd_client, "list_sessions",
                        lambda: (lists.__setitem__("n", lists["n"] + 1), _sessions("a"))[1])
    with holo_terminal.session_scope():
        holo_terminal.list_panes_rich()
        t = threading.Thread(target=lambda: holo_terminal._processing_re_for("a"))
        t.start()
        t.join()
    assert lists["n"] == 2, "another thread must not see this thread's scope"


def test_pane_state_pass_lists_sessions_once(monkeypatch):
    from runtime import loops

    lists = {"n": 0}
    monkeypatch.setattr(ptyd_client, "list_sessions",
                        lambda: (lists.__setitem__("n", lists["n"] + 1),
                                 _sessions("a", "b", "c"))[1])
    monkeypatch.setattr(ptyd_client, "input_log", lambda sid, after=0: {"events": []})
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: "idle screen")
    monkeypatch.setattr(loops, "_pane_state", holo_terminal.PaneState())
    loops._pane_state_pass()
    assert lists["n"] == 1


class _FakeLedger:
    """ptyd's input_log contract: events above ``after`` among the retained ones."""

    def __init__(self):
        self.events = []          # (seq, source, text, mixed)
        self.top = 0              # ptyd's seq: the highest ever committed, retained or not
        self.first = 1
        self.started = 1000.0
        self.reads = []
        self.fail_next = False

    def commit(self, source, text, mixed=False):
        self.top += 1
        self.events.append((self.top, source, text, mixed))

    def retain_from(self, seq):
        self.first = seq
        self.events = [e for e in self.events if e[0] >= seq]

    def restart(self):
        self.events, self.first, self.top, self.started = [], 1, 0, self.started + 1

    def input_log(self, sid, after=0):
        self.reads.append(after)
        if self.fail_next:
            self.fail_next = False
            return None
        evs = [{"seq": q, "source": src, "at": 100.0 + q, "text": t, **({"mixed": True} if m else {})}
               for q, src, t, m in self.events if q > after]
        return {"ok": True, "seq": self.top, "first_seq": self.first if self.events else 0,
                "gap": 0, "session_started_at": self.started, "events": evs}


def _full_read(ledger, monkeypatch):
    """The answer of the historical whole-ledger read: a call with no cursor held."""
    saved = dict(holo_terminal._LEDGER_CURSORS)
    holo_terminal._LEDGER_CURSORS.clear()
    reads = len(ledger.reads)
    try:
        return holo_terminal._committed_status_input_observation("a")
    finally:
        del ledger.reads[reads:]
        holo_terminal._LEDGER_CURSORS.clear()
        holo_terminal._LEDGER_CURSORS.update(saved)


def test_ledger_cursor_reads_only_new_events_and_always_equals_a_full_read(monkeypatch):
    led = _FakeLedger()
    monkeypatch.setattr(ptyd_client, "input_log", led.input_log)
    obs = holo_terminal._committed_status_input_observation
    steps = [
        lambda: None,                                            # empty ledger
        lambda: led.commit("observatory_sendbox", "hi"),
        lambda: led.commit("direct_terminal", "typed"),
        lambda: led.commit("observatory_sendbox", "   "),          # blank: ignored
        lambda: led.commit("direct_terminal", "x", mixed=True),   # mixed: ignored
        lambda: led.commit("crew_briefing", "machine"),           # other source: ignored
        lambda: led.commit("observatory_sendbox", "again"),
        lambda: led.retain_from(5),            # retention drops the newest direct-terminal event
        lambda: led.commit("observatory_sendbox", "later"),
        lambda: led.retain_from(9),            # ... and every clean event
        lambda: led.restart(),                 # another session instance on this id
        lambda: led.commit("direct_terminal", "fresh"),
    ]
    for step in steps:
        step()
        got = obs("a")
        assert got == _full_read(led, monkeypatch), f"diverged after {led.events}"
    # Every read after the first asks only for what is new. The restart (another session on this
    # id) is seen from the answer to the cursor read, and the ledger is then read whole once.
    assert led.reads == [0, 0, 1, 2, 3, 4, 5, 6, 6, 7, 7, 0, 0]
    assert obs("a")["latest_direct_terminal"]["input_seq"] == 1


def test_ledger_commit_racing_its_stamp_is_seen_by_the_next_pass(monkeypatch):
    """ptyd stamps last_activity on the write and commits the line one loop step later. A read in
    that gap sees the new stamp without the line; it must not be reused, so the next pass reads
    again and shows the committed line — same last_activity throughout (the audit's race)."""
    led = _FakeLedger()
    monkeypatch.setattr(ptyd_client, "input_log", led.input_log)
    stamp = time.time()                                    # the write just stamped the session
    monkeypatch.setattr(ptyd_client, "list_sessions", lambda: _sessions("a", activity=stamp))

    def observe():
        with holo_terminal.session_scope():
            holo_terminal.list_panes_rich()
            return holo_terminal._committed_status_input_observation("a")

    assert observe() is None                              # read in the gap: no line yet
    led.commit("direct_terminal", "typed")               # the commit lands, no new stamp
    got = observe()
    assert got is not None and got["latest_direct_terminal"]["input_seq"] == 1
    assert len(led.reads) == 2


def test_ledger_commit_long_after_an_unchanged_stamp_is_seen_by_the_next_pass(monkeypatch):
    """A backpressured write: ptyd stamped last_activity on its last accepted chunk long ago and
    commits the line only at its write deadline, with no new stamp (audit rework #4). Every pass
    still reads the ledger, so the committed line shows on the very next pass."""
    led = _FakeLedger()
    monkeypatch.setattr(ptyd_client, "input_log", led.input_log)
    stamp = time.time() - 30.0                               # an old, unchanged stamp
    monkeypatch.setattr(ptyd_client, "list_sessions", lambda: _sessions("a", activity=stamp))

    def observe():
        with holo_terminal.session_scope():
            holo_terminal.list_panes_rich()
            return holo_terminal._committed_status_input_observation("a")

    for _ in range(3):
        assert observe() is None                            # write still blocked: no line yet
    led.commit("direct_terminal", "typed")                  # commits at the deadline, same stamp
    got = observe()
    assert got is not None and got["latest_direct_terminal"]["input_seq"] == 1
    assert len(led.reads) == 4, "every pass must read the ledger"


def test_ledger_read_failure_answers_none_and_keeps_the_cursor(monkeypatch):
    led = _FakeLedger()
    monkeypatch.setattr(ptyd_client, "input_log", led.input_log)
    led.commit("direct_terminal", "x")
    assert holo_terminal._committed_status_input_observation("a")["latest_input"]["input_seq"] == 1
    led.fail_next = True
    assert holo_terminal._committed_status_input_observation("a") is None
    led.commit("observatory_sendbox", "y")
    got = holo_terminal._committed_status_input_observation("a")
    assert got["latest_input"]["input_seq"] == 2 and led.reads[-1] == 1
    got["latest_input"]["input_seq"] = 99                 # callers get private copies
    assert holo_terminal._committed_status_input_observation("a")["latest_input"]["input_seq"] == 2


# ============================================================ 5. history-pass activity gate

@pytest.fixture
def gate_env(tmp_path, monkeypatch):
    from runtime import loops
    from observatory.session_store import SessionStore

    monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / "pane_logs")
    monkeypatch.setattr(config, "RECORDER_ENABLED", True)
    recorder_store._reset_state()
    monkeypatch.setattr(loops, "_history_watch", {})
    monkeypatch.setattr(loops, "_session_store", SessionStore())
    monkeypatch.setattr(holo_terminal, "_STRIP_TTL_S", 0.0)     # no strip memo in this rig
    env = SimpleNamespace(rows=[], screens={}, captures=[], loops=loops, tmp=tmp_path)

    def list_rich():
        return [dict(r) for r in env.rows]

    def capture(pid, **_k):
        env.captures.append(pid)
        return env.screens[pid]

    monkeypatch.setattr(holo_terminal, "list_panes_rich", list_rich)
    monkeypatch.setattr(holo_terminal, "capture", capture)
    yield env
    recorder_store._reset_state()


def _row(pid, kind, activity, cols=120, rows=40):
    return {"pane_id": pid, "addr": pid, "agent_kind": kind, "command": kind,
            "session": kind, "cwd": "", "created_at": "2026-11-20T10:00:00", "pid": 7,
            "dead": False, "last_activity": activity, "pane_width": cols, "pane_height": rows}


def _open_log(env, sid):
    p = env.tmp / "pane_logs" / "open" / f"{sid}.log"
    return p.read_text(encoding="utf-8") if p.exists() else None


def test_history_pass_skips_captures_of_unchanged_panes_and_records_the_same(gate_env):
    env = gate_env
    env.rows = [_row("agent1", "codex", 10.0), _row("shell1", "bash", 20.0)]
    env.screens = {"agent1": "line a\nline b", "shell1": "$ ls\nfile"}
    env.loops._history_pass()                                   # captures both, confirms both
    assert env.captures == ["agent1", "shell1"]
    log_a, log_s = _open_log(env, "agent1"), _open_log(env, "shell1")
    shell_tail = env.loops._session_store.tail("shell1")
    for _ in range(3):
        env.loops._history_pass()
    assert env.captures == ["agent1", "shell1"], "unchanged panes were captured again"
    assert _open_log(env, "agent1") == log_a and _open_log(env, "shell1") == log_s
    assert env.loops._session_store.tail("shell1") == shell_tail

    # new output moves last_activity: that pane (only) is captured, and its delta recorded
    env.rows[0]["last_activity"] = 11.0
    env.screens["agent1"] = "line a\nline b\nline c"
    env.loops._history_pass()
    assert env.captures[2:] == ["agent1"]
    assert _open_log(env, "agent1").endswith("line c\n")
    # a resize re-wraps without new bytes: captured again
    env.rows[1]["pane_width"] = 80
    env.loops._history_pass()
    assert env.captures[3:] == ["shell1"]


def test_history_gate_output_matches_an_ungated_pass_sequence(gate_env, tmp_path, monkeypatch):
    """The same screens through the gate and with no activity clock (never gated): the recorder's
    open log and the shell accumulator end identical."""
    env = gate_env
    script = [(10.0, "a\nb"), (10.0, "a\nb"), (11.0, "a\nb\nc"), (11.0, "a\nb\nc"),
              (11.0, "a\nb\nc"), (12.0, "b\nc\nd"), (12.0, "b\nc\nd")]

    def run(activity_known: bool):
        recorder_store._reset_state()
        env.loops._history_watch.clear()
        for activity, screen in script:
            env.rows = [_row("s", "bash", activity if activity_known else None)]
            env.screens = {"s": screen}
            env.loops._history_pass()
        return _open_log(env, "s"), env.loops._session_store.tail("s")

    gated = run(True)
    gated_captures = len(env.captures)
    monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / "ungated")
    env.tmp = tmp_path / "ungated_root"
    monkeypatch.setattr(config, "RECORDER_DIR", env.tmp / "pane_logs")
    from observatory.session_store import SessionStore
    monkeypatch.setattr(env.loops, "_session_store", SessionStore())
    env.captures.clear()
    ungated = run(False)
    assert len(env.captures) == len(script)
    assert gated_captures < len(script)
    assert gated == ungated


def test_history_gate_waits_out_the_strip_memo_before_trusting_a_capture(gate_env, monkeypatch):
    env = gate_env
    monkeypatch.setattr(holo_terminal, "_STRIP_TTL_S", 2.0)
    clock = {"t": 1000.0}
    monkeypatch.setattr(env.loops.time, "monotonic", lambda: clock["t"])
    env.rows = [_row("p", "codex", 10.0)]
    env.screens = {"p": "x"}
    env.loops._history_pass()          # may be a memo hit older than the activity it sits under
    clock["t"] += 1.0
    env.loops._history_pass()          # still inside the memo's lifetime: not proof yet
    assert env.captures == ["p", "p"]
    clock["t"] += 2.5
    env.loops._history_pass()          # taken > TTL after the activity was listed: proof
    clock["t"] += 10.0
    env.loops._history_pass()
    assert env.captures == ["p", "p", "p"]


def test_history_gate_trusts_only_frames_the_recorder_really_ingested(gate_env, monkeypatch):
    env = gate_env
    env.rows = [_row("p", "codex", 10.0)]
    env.screens = {"p": "x"}
    # a skipped recorder pass (another pass held its lock) confirms nothing
    monkeypatch.setattr(env.loops._recorder, "sync", lambda *a, **k: False)
    env.loops._history_pass()
    env.loops._history_pass()
    assert env.captures == ["p", "p"]
    monkeypatch.undo()


def test_history_gate_recaptures_after_a_failed_recorder_ingest(gate_env, monkeypatch):
    env = gate_env
    env.rows = [_row("p", "codex", 10.0)]
    env.screens = {"p": "x"}
    env.loops._history_pass()
    real = recorder_store._roll_open_log
    monkeypatch.setattr(recorder_store, "_roll_open_log",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("ENOSPC")))
    env.rows[0]["last_activity"] = 11.0
    env.screens["p"] = "x\ny"
    env.loops._history_pass()          # the delta write fails
    assert not recorder_store.holds_frame("p")
    monkeypatch.setattr(recorder_store, "_roll_open_log", real)
    env.loops._history_pass()          # so the unchanged pane is captured again, and recorded
    assert env.captures == ["p", "p", "p"]
    assert _open_log(env, "p").endswith("y\n")
    env.loops._history_pass()
    assert env.captures == ["p", "p", "p"]


def test_history_gate_never_confirms_on_a_failed_snapshot(gate_env):
    """capture() answers "" when ptyd's snapshot fails: that is no proof, so the unchanged pane is
    captured again and its text reaches the recorder and the shell accumulator."""
    env = gate_env
    env.rows = [_row("s", "bash", 10.0)]
    answers = ["", "", "$ echo MARKER\nMARKER"]

    def capture(pid, **_k):
        env.captures.append(pid)
        return answers.pop(0) if answers else "$ echo MARKER\nMARKER"

    import observatory.holo_terminal as ht
    env.loops.holo_terminal.capture = capture
    try:
        for _ in range(4):
            env.loops._history_pass()
    finally:
        env.loops.holo_terminal.capture = ht.capture
    assert len(env.captures) == 3, "the failed captures must not have confirmed the gate"
    assert "MARKER" in (_open_log(env, "s") or "")
    assert "MARKER" in "\n".join(env.loops._session_store.tail("s"))


def test_history_gate_never_applies_without_an_activity_clock(gate_env):
    env = gate_env
    env.rows = [_row("p", "codex", None)]
    env.screens = {"p": "x"}
    for _ in range(3):
        env.loops._history_pass()
    assert env.captures == ["p", "p", "p"]


def test_recorder_unchanged_marker_equals_the_identical_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "RECORDER_ENABLED", True)
    outs = []
    for use_marker in (False, True):
        monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / str(use_marker))
        recorder_store._reset_state()
        pane = _row("S1", "claude", 1.0)
        assert recorder_store.sync([pane], {"S1": "a\nb"}, now=1.0) is True
        same = recorder_store.UNCHANGED if use_marker else "a\nb"
        recorder_store.sync([pane], {"S1": same}, now=2.0)
        recorder_store.sync([pane], {"S1": "a\nb\nc"}, now=3.0)
        entry = recorder_store._open_index["S1"]
        outs.append(((tmp_path / str(use_marker) / "open" / "S1.log").read_text(encoding="utf-8"),
                     entry["prev_frame"], entry["absent_count"]))
    recorder_store._reset_state()
    assert outs[0] == outs[1]


# ============================================================ 6. phase timing

def test_phase_timing_logs_slow_passes_closes_and_a_periodic_summary(monkeypatch, caplog):
    phase_timing.reset()
    caplog.set_level(logging.INFO, logger="agent_observatory.timing")
    fast = phase_timing.PassClock("unit_pass")
    fast.mark("a")
    fast.finish(panes=3)
    assert not caplog.records, "a fast pass logs nothing on its own"

    monkeypatch.setattr(phase_timing, "SLOW_S", 0.0)
    slow = phase_timing.PassClock("unit_pass")
    slow.mark("list")
    slow.mark("rows")
    slow.finish(panes=4)
    line = caplog.records[-1].getMessage()
    assert line.startswith("timing unit_pass SLOW total=") and "list=" in line \
        and "rows=" in line and "panes=4" in line

    monkeypatch.setattr(phase_timing, "SLOW_S", 99.0)
    close = phase_timing.PassClock("close", always=True)
    close.mark("kill")
    close.finish(pane="abc", ok=True)
    assert caplog.records[-1].getMessage().startswith("timing close total=")

    monkeypatch.setattr(phase_timing, "SUMMARY_EVERY_S", 0.0)
    phase_timing.PassClock("unit_pass").finish(panes=5)
    summary = caplog.records[-1].getMessage()
    assert summary.startswith("timing unit_pass summary: ") and "last panes=5" in summary
    phase_timing.reset()


def test_terminals_history_archive_and_close_are_timed(monkeypatch, caplog):
    """Each instrumented pass reaches phase_timing with its named phases."""
    from api import pane_live
    from runtime import loops

    seen = []
    real = phase_timing._record
    monkeypatch.setattr(phase_timing, "_record",
                        lambda name, total, phases, fields, **k: seen.append(
                            (name, [p for p, _s in phases], fields)) or real(
                            name, total, phases, fields, **k))
    monkeypatch.setattr(pane_live.holo_terminal, "list_panes_rich", lambda: [])
    asyncio.run(pane_live.api_terminals())
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich", lambda: [])
    loops._history_pass()
    loops._archive_chat_history_once()
    names = {s[0]: s for s in seen}
    assert names["terminals_build"][1] == ["list", "enrich_setup", "rows"]
    assert names["history_pass"][1] == ["list", "capture", "recorder_sync"]
    assert names["archive_sweep"][1][:1] == ["list"]

    from observatory import actions
    monkeypatch.setattr(actions.holo_terminal, "list_panes", lambda: [{"pane_id": "z"}])
    monkeypatch.setattr(actions.holo_terminal, "list_panes_rich", lambda: [])
    monkeypatch.setattr(actions.ptyd_client, "kill", lambda pid, force=True: {"ok": True})
    caplog.set_level(logging.INFO, logger="agent_observatory.timing")
    out = actions.close_pane("z")
    assert out["ok"] is True
    close = names_close = [s for s in seen if s[0] == "close"][-1]
    # capacity card 2 (audit rework #2): the recorder seal comes LAST, after the final provider
    # pass + retirement, so a pane never reads closed before it is archived
    assert close[1] == ["gate", "identity", "recorder_intent", "before_close", "final_capture",
                        "kill", "after_close", "recorder_finalize"]
    # capacity card 2: the close line also separates the kill acknowledgement from archive
    # completion (seconds, measured on the same clock)
    assert set(names_close[2]) == {"pane", "ok", "kill_ack_s", "archive_s"}
    assert names_close[2]["pane"] == "z" and names_close[2]["ok"] is True
    assert names_close[2]["kill_ack_s"] >= 0 and names_close[2]["archive_s"] >= 0
