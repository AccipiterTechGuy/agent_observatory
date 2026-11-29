"""The pane registry stays THIN, and dedup lives in a rebuildable in-memory cache.

pane_registry.json used to carry the per-chat dedup blobs (assistant_hashes / assistant_recent /
code_hashes / tool_hashes) and was fully re-READ and re-WRITTEN on EVERY message. Live, it reached
6.3 MB / 252 entries for ONE live pane: the obs pegged a core in json.dump and wrote ~27 MB/s.

These tests pin the restructure:
  * an append does ZERO registry writes (the registry file is not even touched),
  * the dedup state survives a process RESTART by reseeding from the durable files (chat .md,
    code .md, tool JSONL) — so nothing is duplicated after the cache is lost,
  * a save THINS every entry to the identity whitelist (migrating an old fat file) and PRUNES
    entries no longer used,
  * a mere last_used bump is debounced,
  * delete_chat evicts the chat's cache.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from observatory import config
from chat_history import ids, store
from code_history import store as CC
from tool_calls import store as TC

_T0 = datetime(2026, 7, 13, 9, 0, 0, tzinfo=timezone(timedelta(hours=3)))


def _t(secs=0.0):
    return _T0 + timedelta(seconds=secs)


@pytest.fixture
def stores(tmp_path, monkeypatch):
    """All three stores under tmp_path, with the derived dedup cache cleared around the test
    (it is module state — a real process starts empty, and so must every test)."""
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat_history")
    monkeypatch.setattr(config, "CODE_HISTORY_DIR", tmp_path / "code_history")
    monkeypatch.setattr(config, "TOOL_CALLS_DIR", tmp_path / "tool_calls")
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CODE_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "TOOL_CALLS_ENABLED", True)
    store._DEDUP_CACHE.clear()
    yield tmp_path
    store._DEDUP_CACHE.clear()


def _pane(pane_id="cc206f1db459", pid=4242, start=1752000000.0):
    return {"pane_id": pane_id, "addr": pane_id, "pid": pid, "process_start_time": start,
            "created_at": start, "runtime": "claude", "command": "claude", "cwd": "/tmp/ws"}


def _restart():
    """Simulate an observatory restart: the derived cache is gone, the FILES remain."""
    store._DEDUP_CACHE.clear()


def _reg_path():
    return store._pane_registry_path()


def _reg_stamp():
    """(inode, mtime_ns, size) — every save is a tempfile + os.replace, so ANY write changes the
    inode. An unchanged stamp therefore proves the registry file was not written at all."""
    st = _reg_path().stat()
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _reg():
    return json.loads(_reg_path().read_text(encoding="utf-8"))


def _asst_turns(md):
    return md.count(" - assistant\n")


# --- 1. appends do ZERO registry I/O -----------------------------------------

def test_assistant_append_burst_never_writes_the_registry(stores):
    pane = _pane()
    store.chat_for_pane(pane, now=_t(0))            # the one write: mint + map the identity
    before = _reg_stamp()
    for i in range(50):
        r = store.append_assistant_message(pane, f"reply {i}", now=_t(1 + i))
        assert r["appended"] is True
    assert _reg_stamp() == before, "an assistant append rewrote pane_registry.json"


def test_user_code_and_tool_appends_never_write_the_registry(stores):
    pane = _pane()
    store.chat_for_pane(pane, now=_t(0))
    before = _reg_stamp()
    for i in range(20):
        store.append_user_message(pane, f"do thing {i}", now=_t(1 + i))
        CC.append_code_change(pane, {"tool": "Write", "file_path": f"f{i}.py", "diff": f"x={i}"},
                              now=_t(1 + i))
        TC.append_tool_call(pane, {"tool": "Bash", "target": f"ls {i}", "status": "ok"}, now=_t(1 + i))
    assert _reg_stamp() == before, "an append rewrote pane_registry.json"
    # and the registry entry itself never grew a dedup blob
    entry = next(iter(_reg()["panes"].values()))
    assert set(entry) == set(store._ENTRY_KEYS)


def test_registry_stays_kb_sized_with_many_dead_entries(stores):
    """150 pane sessions + a busy live pane: the file stays KB-sized (it was 6.3 MB)."""
    for i in range(150):
        store.chat_for_pane(_pane(pane_id=f"dead{i:08d}", pid=1000 + i), now=_t(i))
    live = _pane()
    store.chat_for_pane(live, now=_t(200))
    for i in range(200):
        store.append_assistant_message(live, f"a long-ish reply number {i} " + "x" * 500,
                                       now=_t(201 + i))
    size = _reg_path().stat().st_size
    assert len(_reg()["panes"]) == 151
    assert size < 64 * 1024, f"registry is {size} bytes — dedup state leaked back in"


# --- 2. restart survival: the cache reseeds from the durable files ------------

def test_assistant_dedup_survives_restart_by_reseeding_from_the_md(stores):
    pane = _pane()
    lines = ["● assistant", "Hi there!", "", "❯ user", "run it", "", "● assistant", "Done.", ""]
    assert store.sync_assistant_messages(pane, lines, source="claude", now=_t(1))["appended"] == 2
    md = next((config.CHAT_HISTORY_DIR).glob("chat_*.md"))
    before = md.read_text(encoding="utf-8")
    assert _asst_turns(before) == 2

    _restart()                                       # cache gone; the .md is the only memory left
    r = store.sync_assistant_messages(pane, lines, source="claude", now=_t(500))
    assert r["appended"] == 0, "reseed failed — the sweep re-appended turns already in the file"
    after = md.read_text(encoding="utf-8")
    assert after == before, "chat file changed after a restart re-sync (duplicated turns)"


def test_assistant_fragment_dedup_survives_restart(stores):
    pane = _pane()
    store.append_assistant_message(pane, "the full reply, all of it", now=_t(1))
    _restart()
    r = store.append_assistant_message(pane, "the full reply", now=_t(2))   # an older partial render
    assert r["appended"] is False and r["skipped"] == "fragment"


def test_code_dedup_survives_restart_by_reseeding_from_the_md(stores):
    pane = _pane()
    changes = [
        {"tool": "Write", "file_path": "snake.py", "diff": "def main():\n    pass"},
        {"tool": "Edit", "file_path": "a b/with spaces.py", "diff": ""},        # no fenced block
        {"tool": "", "file_path": "toolless.py", "diff": "x = 1"},              # heading says 'edit'
    ]
    assert CC.sync_code_changes(pane, changes, now=_t(1))["appended"] == 3
    md = config.CODE_HISTORY_DIR / f"{store.lookup_chat_id(pane)}.md"
    before = md.read_text(encoding="utf-8")
    assert before.count("## ") == 3

    _restart()
    r = CC.sync_code_changes(pane, changes, now=_t(500))
    assert r["appended"] == 0, "reseed failed — re-presented code changes were duplicated"
    assert md.read_text(encoding="utf-8") == before


def test_code_reseed_handles_a_diff_that_contains_a_bare_fence(stores):
    """A captured diff can itself contain a bare ``` line (a CLI printing a fenced block). The reseed
    must still rebuild that section's EXACT digest — otherwise the change is re-appended on every
    restart, forever, until the size cap."""
    pane = _pane()
    change = {"tool": "Edit", "file_path": "x.py", "diff": "before\n```\nafter"}
    assert CC.append_code_change(pane, change, now=_t(1))["appended"] is True
    md = config.CODE_HISTORY_DIR / f"{store.lookup_chat_id(pane)}.md"
    before = md.read_text(encoding="utf-8")
    assert before.count("## ") == 1

    _restart()
    r = CC.append_code_change(pane, change, now=_t(2))
    assert r["appended"] is False and r.get("skipped") == "duplicate"
    assert md.read_text(encoding="utf-8") == before, "the fenced diff was duplicated after a restart"


@pytest.mark.parametrize("diff", [
    "intro\n\n## Notes - detailed section\n\noutro",              # a plain H2 INSIDE the diff
    "intro\n\n## Notes - detailed section\n\n```\nx\n```\n\nend",  # …plus its own fenced block
    "## Notes - detailed section\n\nbody",                         # H2 as the diff's first line
    "before\n```\nafter",                                          # a bare fence
    "```python\ncode\n```",                                        # a diff that opens AND closes a fence
    "just a normal diff",
    "",
])
def test_code_reseed_round_trips_any_diff_shape(stores, diff):
    """A captured diff is ARBITRARY text — it can hold ordinary Markdown (an H2) and its own fences.
    None of that may be mistaken for the next stored section: the reseed must rebuild the SAME digest
    for every shape, or the change is re-appended on every cold-cache restart until the size cap."""
    pane = _pane()
    change = {"tool": "Edit", "file_path": "notes.md", "diff": diff}
    assert CC.append_code_change(pane, change, now=_t(1))["appended"] is True
    md = config.CODE_HISTORY_DIR / f"{store.lookup_chat_id(pane)}.md"
    before = md.read_text(encoding="utf-8")

    _restart()
    r = CC.append_code_change(pane, change, now=_t(2))
    assert r["appended"] is False and r.get("skipped") == "duplicate"
    assert md.read_text(encoding="utf-8") == before
    assert before.count(" - Edit notes.md") == 1


def test_code_reseed_with_markdown_in_a_diff_still_sees_the_following_sections(stores):
    """The strict boundary must not swallow the sections that FOLLOW a Markdown-carrying diff."""
    pane = _pane()
    changes = [
        {"tool": "Edit", "file_path": "notes.md", "diff": "intro\n\n## Notes - detailed section\n\noutro"},
        {"tool": "Write", "file_path": "a.py", "diff": "x = 1"},
        {"tool": "Write", "file_path": "b.py", "diff": ""},
    ]
    assert CC.sync_code_changes(pane, changes, now=_t(1))["appended"] == 3
    md = config.CODE_HISTORY_DIR / f"{store.lookup_chat_id(pane)}.md"
    before = md.read_text(encoding="utf-8")

    _restart()
    assert CC.sync_code_changes(pane, changes, now=_t(2))["appended"] == 0
    assert md.read_text(encoding="utf-8") == before


def test_code_reseed_with_a_fenced_diff_still_sees_the_following_sections(stores):
    """The fence search must stop at the next section, not swallow it: the changes AFTER a
    fence-carrying diff have to stay recognised too."""
    pane = _pane()
    changes = [
        {"tool": "Edit", "file_path": "x.py", "diff": "before\n```\nafter"},   # bare fence inside
        {"tool": "Edit", "file_path": "y.py", "diff": "```python\ncode\n```"},  # opens AND closes
        {"tool": "Write", "file_path": "z.py", "diff": "plain diff"},
        {"tool": "Write", "file_path": "w.py", "diff": ""},                     # no fence at all
    ]
    assert CC.sync_code_changes(pane, changes, now=_t(1))["appended"] == 4
    md = config.CODE_HISTORY_DIR / f"{store.lookup_chat_id(pane)}.md"
    before = md.read_text(encoding="utf-8")

    _restart()
    assert CC.sync_code_changes(pane, changes, now=_t(2))["appended"] == 0
    assert md.read_text(encoding="utf-8") == before
    assert before.count("\n## ") == 4


def test_tool_dedup_survives_restart_by_reseeding_from_the_jsonl(stores):
    pane = _pane()
    calls = [{"tool": "Write", "target": "snake.py", "status": "ok"},
             {"tool": "Bash", "target": "python snake.py"}]
    assert TC.sync_tool_calls(pane, calls, now=_t(1))["appended"] == 2
    jsonl = config.TOOL_CALLS_DIR / f"{store.lookup_chat_id(pane)}.jsonl"
    before = jsonl.read_text(encoding="utf-8")
    assert len(before.strip().splitlines()) == 2

    _restart()
    r = TC.sync_tool_calls(pane, calls, now=_t(500))
    assert r["appended"] == 0, "reseed failed — re-presented tool calls were duplicated"
    assert jsonl.read_text(encoding="utf-8") == before


def test_restart_still_appends_genuinely_new_turns(stores):
    """The reseed must block only what the file ALREADY holds — new content still lands."""
    pane = _pane()
    store.append_assistant_message(pane, "first", now=_t(1))
    _restart()
    assert store.append_assistant_message(pane, "second", now=_t(2))["appended"] is True
    md = next((config.CHAT_HISTORY_DIR).glob("chat_*.md")).read_text(encoding="utf-8")
    assert _asst_turns(md) == 2 and "first" in md and "second" in md


def test_cold_restart_with_lost_registry_entry_does_not_duplicate(stores):
    """The worst case together: the registry entry is gone AND the cache is cold (a real restart
    that raced a registry write). chat_for_pane recovers the chat via the id_registry and pre-seeds
    the cache from the .md — the re-presented tail is skipped, not duplicated."""
    pane = _pane()
    store.append_assistant_message(pane, "Hi there!", now=_t(1))
    store.append_assistant_message(pane, "Done.", now=_t(2))
    md = next((config.CHAT_HISTORY_DIR).glob("chat_*.md"))
    before = md.read_text(encoding="utf-8")

    reg = store._load_pane_registry(); reg["panes"].clear(); store._save_pane_registry(reg)
    _restart()

    assert store.chat_for_pane(pane, now=_t(3))["created"] is False   # recovered, not re-minted
    assert store.append_assistant_message(pane, "Hi there!", now=_t(4))["appended"] is False
    assert store.append_assistant_message(pane, "Done.", now=_t(5))["appended"] is False
    assert md.read_text(encoding="utf-8") == before
    assert len(list((config.CHAT_HISTORY_DIR).glob("chat_*.md"))) == 1


# --- 3. thin + prune on save --------------------------------------------------

def test_save_thins_a_fat_legacy_registry_and_prunes_stale_entries(stores):
    """A registry written by the OLD code (dedup blobs inside the entries) plus a pane last used 8
    days ago: one save migrates it to the whitelist and drops the stale session."""
    pane = _pane()
    store.chat_for_pane(pane, now=_t(0))
    ident = store._identity_key(pane)

    reg = store._load_pane_registry()
    reg["panes"][ident].update({                      # the old fat format
        "assistant_hashes": ["a" * 40] * 5000,
        "assistant_recent": ["some earlier reply"] * 200,
        "code_hashes": ["b" * 40] * 100,
        "tool_hashes": ["c" * 40] * 100,
    })
    reg["panes"]["deadpane|pid:9|start:1.0"] = {      # a pane session long past the prune window
        "chat_id": "chat_20260705_090000_deadbeef", "pane_id": "deadpane",
        "identity": "deadpane|pid:9|start:1.0", "runtime": "qwen",
        "first_seen": store.timekeeper.now_local_iso(_t(0) - timedelta(days=31)),
        "last_used": store.timekeeper.now_local_iso(_t(0) - timedelta(days=30)),
        "assistant_hashes": ["d" * 40] * 5000,
    }
    store._atomic_write_json(store._pane_registry_path(), reg)
    fat_size = _reg_path().stat().st_size
    assert fat_size > 200_000                          # a fat file, like the live 6.3 MB one

    # ONE save through the real path: the live pane logs a message 30s later.
    store.append_user_message(pane, "hello", now=_t(30))

    out = _reg()
    assert list(out["panes"]) == [ident], "the long-dead entry was not pruned"
    assert set(out["panes"][ident]) == set(store._ENTRY_KEYS), "entry still carries derived state"
    assert out["panes"][ident]["chat_id"] and out["panes"][ident]["pane_id"] == pane["pane_id"]
    assert _reg_path().stat().st_size < 1024, "registry still fat after migration"


def test_thin_migration_does_not_cost_a_duplicate(stores):
    """The dropped assistant_hashes were DERIVED: after the fat entry is thinned (and the cache is
    cold), the same reply is still recognised — reseeded from the .md."""
    pane = _pane()
    store.append_assistant_message(pane, "Hi there!", now=_t(1))
    reg = store._load_pane_registry()
    reg["panes"][store._identity_key(pane)]["assistant_hashes"] = ["stale"]
    store._atomic_write_json(store._pane_registry_path(), reg)
    _restart()

    assert store.append_assistant_message(pane, "Hi there!", now=_t(2))["appended"] is False
    md = next((config.CHAT_HISTORY_DIR).glob("chat_*.md")).read_text(encoding="utf-8")
    assert _asst_turns(md) == 1


def test_prune_keeps_a_recent_entry_and_an_unparseable_stamp(stores):
    """A direct save (no `now` given) prunes against the WALL CLOCK, so build the stamps from it."""
    real_now = store.timekeeper.now_local()
    a = _pane(pane_id="alivepane01", pid=11)
    store.chat_for_pane(a, now=real_now)
    reg = store._load_pane_registry()
    reg["panes"]["recent|pid:2|start:2"] = {
        "chat_id": "chat_20260712_090000_aaaaaaaa", "pane_id": "recent",
        "identity": "recent|pid:2|start:2",
        "last_used": store.timekeeper.now_local_iso(real_now - timedelta(days=6, hours=23)),
    }
    reg["panes"]["weird|pid:3|start:3"] = {
        "chat_id": "chat_20260712_090000_bbbbbbbb", "pane_id": "weird",
        "identity": "weird|pid:3|start:3", "last_used": "not-a-timestamp",
    }
    reg["panes"]["stale|pid:4|start:4"] = {
        "chat_id": "chat_20260701_090000_cccccccc", "pane_id": "stale",
        "identity": "stale|pid:4|start:4",
        "last_used": store.timekeeper.now_local_iso(
            real_now - store._entry_stale_after() - timedelta(hours=1)),
    }
    store._save_pane_registry(reg)
    panes = _reg()["panes"]
    assert store._identity_key(a) in panes, "the live pane must survive"
    assert "recent|pid:2|start:2" in panes, "a 6-day-old entry must survive"
    assert "weird|pid:3|start:3" in panes, "an unparseable stamp must never lose an entry"
    assert "stale|pid:4|start:4" not in panes, "an entry past the window must be pruned"


def test_prune_never_orphans_the_closed_sessions_viewer(stores, monkeypatch):
    """The registry entry is the ONLY session_id -> chat_id link the Closed Sessions history viewer
    has (closed_session_history._chat_ids_for_session), while a pane RECORDING is kept for
    RECORDER_RETAIN_DAYS (14) and the chat .md is kept forever. So an entry must NOT be pruned while
    a session that references it can still be listed on /closed — otherwise the row renders with no
    transcript while the .md sits right there on disk.

    This is the assertion whose absence let a 7-day prune ship: every closed-session fixture used
    last_used=now, so nothing ever aged past the window."""
    import closed_session_history as csh
    from code_history import store as code_store
    from tool_calls import store as tool_store

    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 14)
    pane = _pane(pane_id="0123456789ab", pid=111, start=100.0)
    store.append_user_message(pane, "hi there", now=_t(0))
    store.append_assistant_message(pane, "hello back", now=_t(1))
    tool_store.append_tool_call(pane, {"tool": "Write", "target": "x.py", "status": "done"}, now=_t(2))
    code_store.append_code_change(pane, {"tool": "Write", "file_path": "x.py", "diff": "+print(1)"}, now=_t(3))
    chat_id = store.lookup_chat_id(pane)
    assert csh.session_meta("0123456789ab")["has_history"] is True

    # the session goes quiet and ages to 8 days — still WELL inside the recorder's 14-day retention,
    # so /closed still lists it and the viewer must still find its transcript
    reg = store._load_pane_registry()
    aged = store.timekeeper.now_local_iso(store.timekeeper.now_local() - timedelta(days=8))
    reg["panes"][store._identity_key(pane)]["last_used"] = aged
    store._atomic_write_json(store._pane_registry_path(), reg)

    # ANY live pane's sync runs a save, and the save prunes — in production this happens within
    # minutes of the obs starting (the 10-minute last_used debounce)
    store.chat_for_pane(_pane(pane_id="livepane001", pid=999), now=store.timekeeper.now_local())

    meta = csh.session_meta("0123456789ab")
    assert meta["chat_ids"] == [chat_id], "the 8-day-old session lost its chat_id index"
    assert meta["has_history"] is True and meta["kinds"] == {"chat": True, "code": True, "tool": True}
    for kind in ("chat", "code", "tool"):
        assert csh.read_session_history("0123456789ab", kind) is not None, f"{kind} history orphaned"


def test_prune_window_is_derived_from_the_recorder_retention(stores, monkeypatch):
    """The two windows can never drift: the entry always outlives the recordings that reference it."""
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 14)
    assert store._entry_stale_after() > timedelta(days=14)

    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 30)   # operator keeps recordings longer
    assert store._entry_stale_after() > timedelta(days=30)
    now = store.timekeeper.now_local()
    reg = {"panes": {"old|pid:1|start:1": {
        "chat_id": "chat_20260601_090000_aaaaaaaa", "pane_id": "old", "identity": "old|pid:1|start:1",
        "last_used": store.timekeeper.now_local_iso(now - timedelta(days=20))}}}
    assert "old|pid:1|start:1" in store._thin_and_prune(reg)["panes"], \
        "a 20-day entry must survive a 30-day recorder retention"

    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 1)    # …and the floor still protects it
    assert store._entry_stale_after() > timedelta(days=7)


def test_prune_is_absolute_so_an_all_stale_registry_empties(stores):
    """No fresh entry ANYWHERE. Staleness is measured against the clock, not against the registry's
    own newest entry — otherwise a file of only-dead panes keeps its newest one forever and never
    shrinks, which is exactly the unbounded growth this card exists to kill."""
    now = store.timekeeper.now_local()
    reg = {"panes": {
        "dead|pid:9|start:1": {
            "chat_id": "chat_20260601_090000_deadbeef", "pane_id": "dead",
            "identity": "dead|pid:9|start:1",
            "last_used": store.timekeeper.now_local_iso(now - timedelta(days=30))},
        "deader|pid:8|start:1": {
            "chat_id": "chat_20260401_090000_deadbee2", "pane_id": "deader",
            "identity": "deader|pid:8|start:1",
            "last_used": store.timekeeper.now_local_iso(now - timedelta(days=90))},
    }}
    assert store._thin_and_prune(reg)["panes"] == {}, "an all-stale registry must prune to nothing"
    store._save_pane_registry(reg)
    assert _reg()["panes"] == {}


def test_prune_uses_the_writing_callers_clock(stores):
    """…but the entry a caller is CURRENTLY writing is measured on THAT caller's clock, so a save can
    never prune the mapping it exists to persist (a caller may pass a fixed instant — tests do)."""
    past = datetime(2026, 1, 5, 9, 0, 0, tzinfo=timezone(timedelta(hours=3)))   # months behind the wall clock
    pane = _pane(pane_id="pastpane001", pid=55)
    info = store.chat_for_pane(pane, now=past)
    assert info["ok"] is True
    assert store._identity_key(pane) in _reg()["panes"], "the save pruned the entry it was persisting"


# --- 4. last_used debounce ----------------------------------------------------

def test_last_used_bump_is_debounced_then_persisted(stores):
    pane = _pane()
    store.chat_for_pane(pane, now=_t(0))              # create -> one write
    stamp = _reg_stamp()
    first_iso = _reg()["panes"][store._identity_key(pane)]["last_used"]

    for i in range(1, 10):                            # every 60s for 9 minutes
        store.chat_for_pane(pane, now=_t(60 * i))
    assert _reg_stamp() == stamp, "a last_used bump inside the debounce window rewrote the registry"
    assert _reg()["panes"][store._identity_key(pane)]["last_used"] == first_iso

    store.chat_for_pane(pane, now=_t(60 * 11))        # past the 10-minute window -> one write
    assert _reg_stamp() != stamp
    assert _reg()["panes"][store._identity_key(pane)]["last_used"] != first_iso


def test_new_pane_always_writes_immediately(stores):
    store.chat_for_pane(_pane(), now=_t(0))
    stamp = _reg_stamp()
    store.chat_for_pane(_pane(pane_id="otherpane01", pid=77), now=_t(1))   # a NEW identity
    assert _reg_stamp() != stamp, "a brand-new pane's mapping must persist at once"
    assert len(_reg()["panes"]) == 2


# --- 5. delete_chat evicts the cache -----------------------------------------

def test_delete_chat_evicts_the_dedup_cache(stores):
    pane = _pane()
    store.append_assistant_message(pane, "Hi there!", now=_t(1))
    chat_id = store.lookup_chat_id(pane)
    assert chat_id in store._DEDUP_CACHE

    assert store.delete_chat(chat_id)["deleted"] is True
    assert chat_id not in store._DEDUP_CACHE, "a deleted chat's dedup memory must go with its file"


def test_delete_chat_evicts_even_when_the_file_is_already_gone(stores):
    """The .md vanished from under us, so delete_chat takes its IDEMPOTENT path (deleted=False). It
    must still drop the cache: chat_for_pane recreates the file for a still-live pane, and stale
    hashes would then skip that pane's next turns as 'duplicates' — swallowing content into a file
    that no longer holds it."""
    pane = _pane()
    store.append_assistant_message(pane, "Hi there!", now=_t(1))
    chat_id = store.lookup_chat_id(pane)
    store._find_chat_file(chat_id).unlink()                 # the file disappears WITHOUT delete_chat

    r = store.delete_chat(chat_id)
    assert r["ok"] is True and r["deleted"] is False        # the already-gone path
    assert chat_id not in store._DEDUP_CACHE, "an idempotent delete must still evict the cache"

    # the still-live pane re-presents the same reply: it must LAND in the recreated file
    assert store.append_assistant_message(pane, "Hi there!", now=_t(2))["appended"] is True
    assert "Hi there!" in store._find_chat_file(chat_id).read_text(encoding="utf-8")


def test_dedup_bucket_seeds_once_then_reuses(stores):
    """The reseed runs ONCE per chat per process (it reads a file — it must not run per message)."""
    calls = []

    def _seed():
        calls.append(1)
        return set()

    cid = "chat_20260713_090000_feedface"
    b1 = store.dedup_bucket(cid, "tool", _seed)
    b1.add("x")
    b2 = store.dedup_bucket(cid, "tool", _seed)
    assert b2 is b1 and "x" in b2 and len(calls) == 1
    store.dedup_evict(cid)
    b3 = store.dedup_bucket(cid, "tool", _seed)
    assert b3 == set() and len(calls) == 2            # evicted -> reseeded
