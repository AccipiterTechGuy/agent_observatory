"""Closed Sessions rows, PART 2 — the row's automatic TOPIC / operator NAME feed, the agent
finished-photo lookup, and the ✕ delete that must take a chat's tool/code SIBLINGS with it.

Same discipline as test_closed_session_history.py (Part 1): fixtures are built with the REAL
writers (chat_history.store / tool_calls.store / code_history.store, and the recorder's own
path+writer for a recording meta) over a tmp pane_logs via monkeypatched ``observatory.config``
dirs, and the API half drives the ASGI app in-process (httpx ASGITransport).

The load-bearing negative claims here are FILE claims — "the other session's files are still
there", "the recording is still there" — so they are asserted against the bytes on disk, never
against what a response says about itself.
"""
from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path

import pytest

from chat_history import store as chat_store
from code_history import store as code_store
from tool_calls import store as tool_store
import closed_session_history as csh

PANE_ID = "0123456789ab"
OTHER_PANE_ID = "abcdef012345"
NO_CHAT_PANE_ID = "ffffffffff00"


@pytest.fixture
def pane_logs(tmp_path, monkeypatch):
    from observatory import config
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat_history")
    monkeypatch.setattr(config, "TOOL_CALLS_DIR", tmp_path / "tool_calls")
    monkeypatch.setattr(config, "CODE_HISTORY_DIR", tmp_path / "code_history")
    monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / "recordings")
    return tmp_path


def _pane(pane_id=PANE_ID, pid=111, start=100.0, runtime="claude", cwd="/home/user/proj/alpha"):
    return {"pane_id": pane_id, "pid": pid, "process_start_time": start,
            "runtime": runtime, "command": runtime, "cwd": cwd}


def _seed_session(pane_id=PANE_ID, first_message="hi there", pid=111, cwd="/home/user/proj/alpha"):
    """One chat with a user turn + an assistant turn + a tool call + a code change."""
    pane = _pane(pane_id, pid=pid, cwd=cwd)
    if first_message is not None:
        chat_store.append_user_message(pane, first_message, from_sendbox=True)
    chat_store.append_assistant_message(pane, "hello back")
    tool_store.append_tool_call(pane, {"tool": "Write", "target": "x.py", "status": "done"})
    code_store.append_code_change(pane, {"tool": "Write", "file_path": "x.py", "diff": "+print(1)"})
    return chat_store.lookup_chat_id(pane)


def _write_recording_meta(sid, label="claude", cwd="/home/user/proj/alpha", kind="claude"):
    """A CLOSED recording's meta, written through the recorder's own path + writer."""
    from recorder import store as rec_store
    path = rec_store._meta_path(sid, closed=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    rec_store._atomic_write_json(path, {"sid": sid, "label": label, "cwd": cwd, "kind": kind,
                                        "first_seen": 100.0, "started_at": 100.0,
                                        "closed_at": 200.0, "truncated": False})
    return path


def _files(chat_id):
    """(chat .md, tool .jsonl, code .md) existence for one chat_id."""
    from observatory import config
    return (chat_store._find_chat_file(chat_id) is not None,
            (Path(config.TOOL_CALLS_DIR) / f"{chat_id}.jsonl").is_file(),
            (Path(config.CODE_HISTORY_DIR) / f"{chat_id}.md").is_file())


# ================================================================= the automatic TOPIC
def test_topic_is_the_first_user_message(pane_logs):
    _seed_session(first_message="rewire the closed list to the recordings feed")
    row = csh.session_topic(PANE_ID)
    assert row["topic"] == "rewire the closed list to the recordings feed"
    assert row["topic_source"] == "message"
    assert row["primary_chat_id"] == row["chat_ids"][0]


def test_topic_longer_than_the_cap_is_ellipsised(pane_logs):
    long_msg = "x" * 200
    _seed_session(first_message=long_msg)
    topic = csh.session_topic(PANE_ID)["topic"]
    assert len(topic) == csh.TOPIC_MAX
    assert topic.endswith("…")
    assert topic[:-1] == "x" * (csh.TOPIC_MAX - 1)


def test_topic_is_one_line_even_from_a_multiline_message(pane_logs):
    _seed_session(first_message="first line\nsecond line\n\nthird")
    assert csh.session_topic(PANE_ID)["topic"] == "first line second line third"


def test_topic_falls_back_to_the_chat_cwd_tail_when_there_is_no_user_turn(pane_logs):
    _seed_session(first_message=None, cwd="/home/user/agent_observatory_v1/worktree-77")
    row = csh.session_topic(PANE_ID)
    assert row["topic"] == "worktree-77"
    assert row["topic_source"] == "cwd"


def test_topic_is_empty_for_a_session_with_no_chat(pane_logs):
    row = csh.session_topic(NO_CHAT_PANE_ID)
    # PART 3 added `has_store` (is there a FILE left to delete, as opposed to a registry link) —
    # additive; every part-2 field below is unchanged.
    assert row == {"session_id": NO_CHAT_PANE_ID, "chat_ids": [], "primary_chat_id": "",
                   "name": "", "topic": "", "topic_source": "none", "has_store": False}


def test_saved_name_is_reported_beside_the_topic_and_a_cleared_name_falls_back(pane_logs):
    cid = _seed_session(first_message="the automatic topic")
    chat_store.set_chat_name(cid, "  MY  session name ")
    row = csh.session_topic(PANE_ID)
    assert row["name"] == "MY session name"          # collapsed, not ellipsised (it prefills ✎)
    assert row["topic"] == "the automatic topic"     # the automatic topic is still reported
    chat_store.set_chat_name(cid, "")                # cleared → the row falls back to the topic
    assert csh.session_topic(PANE_ID)["name"] == ""
    assert csh.session_topic(PANE_ID)["topic"] == "the automatic topic"


def test_session_meta_carries_the_topic_fields_too(pane_logs):
    _seed_session(first_message="meta carries the topic")
    meta = csh.session_meta(PANE_ID)
    assert meta["topic"] == "meta carries the topic"
    assert meta["name"] == ""
    assert meta["primary_chat_id"] == meta["chat_ids"][0]
    assert meta["kinds"] == {"chat": True, "code": True, "tool": True}   # Part 1's keys survive


def test_sessions_topics_is_batched_bounded_and_skips_bad_ids(pane_logs):
    _seed_session(PANE_ID, first_message="alpha session")
    _seed_session(OTHER_PANE_ID, first_message="beta session", pid=222, cwd="/home/user/proj/beta")
    rows = csh.sessions_topics([PANE_ID, OTHER_PANE_ID, "../etc/passwd", "NOTHEX", PANE_ID])
    assert set(rows) == {PANE_ID, OTHER_PANE_ID}                 # bad + duplicate ids skipped
    assert rows[PANE_ID]["topic"] == "alpha session"
    assert rows[OTHER_PANE_ID]["topic"] == "beta session"
    over = csh.sessions_topics([PANE_ID] * (csh.TOPIC_BATCH_MAX + 50))
    assert len(over) <= csh.TOPIC_BATCH_MAX


@pytest.mark.parametrize("bad_id", ["../../etc/passwd", "..", "", "not-hex", "0123456789AB"])
def test_session_topic_rejects_a_malformed_id(pane_logs, bad_id):
    with pytest.raises(csh.InvalidSessionId):
        csh.session_topic(bad_id)


# ================================================================= ✕ delete + the SIBLINGS
def test_delete_chat_takes_the_tool_and_code_siblings_with_it(pane_logs):
    cid = _seed_session()
    assert _files(cid) == (True, True, True)
    res = chat_store.delete_chat(cid)
    assert res["ok"] is True and res["deleted"] is True
    assert res["siblings"] == {"tool": True, "code": True, "errors": []}
    assert _files(cid) == (False, False, False)


def test_delete_only_touches_that_chat_ids_files(pane_logs):
    keep = _seed_session(OTHER_PANE_ID, first_message="keep me", pid=222, cwd="/home/user/proj/beta")
    doomed = _seed_session(PANE_ID, first_message="delete me")
    chat_store.delete_chat(doomed)
    assert _files(doomed) == (False, False, False)
    assert _files(keep) == (True, True, True)      # the OTHER session is untouched


def test_delete_of_an_already_gone_chat_still_reaps_orphan_siblings(pane_logs):
    cid = _seed_session()
    chat_store._find_chat_file(cid).unlink()        # the .md vanishes from under us
    res = chat_store.delete_chat(cid)
    assert res["ok"] is True and res["deleted"] is False        # idempotent (Part 1 contract)
    assert res["siblings"]["tool"] is True and res["siblings"]["code"] is True
    assert _files(cid) == (False, False, False)


def test_sibling_delete_is_idempotent_and_reports_nothing_removed(pane_logs):
    pane = _pane()
    chat_store.append_user_message(pane, "no tools, no code")
    cid = chat_store.lookup_chat_id(pane)
    res = chat_store.delete_chat(cid)
    assert res["siblings"] == {"tool": False, "code": False, "errors": []}


@pytest.mark.parametrize("bad_id", ["../etc/passwd", "", "nope"])
def test_sibling_delete_refuses_an_invalid_id_before_touching_disk(pane_logs, bad_id):
    for store in (tool_store, code_store):
        res = store.delete_for_chat(bad_id)
        assert res == {"ok": False, "deleted": False, "error": "invalid chat id"}


def test_delete_never_touches_the_recording(pane_logs):
    cid = _seed_session()
    meta_path = _write_recording_meta(PANE_ID)
    chat_store.delete_chat(cid)
    assert meta_path.is_file()          # the recording is the Pane Recordings tab's concern


# ================================================================= HTTP API
def _app():
    return importlib.import_module("app").app


def _req(method, path, **kw):
    import httpx

    async def _go():
        transport = httpx.ASGITransport(app=_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.request(method, path, **kw)

    return asyncio.run(_go())


def test_api_session_topics_batch(pane_logs):
    _seed_session(PANE_ID, first_message="alpha session")
    _seed_session(OTHER_PANE_ID, first_message="beta session", pid=222, cwd="/home/user/proj/beta")
    r = _req("GET", "/api/closed/session_topics",
             params={"sids": ",".join([PANE_ID, OTHER_PANE_ID])})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["count"] == 2
    assert d["sessions"][PANE_ID]["topic"] == "alpha session"
    assert d["sessions"][PANE_ID]["chat_ids"]
    assert d["sessions"][OTHER_PANE_ID]["topic_source"] == "message"


def test_api_session_topics_falls_back_to_the_recordings_registry_label(pane_logs):
    _write_recording_meta(NO_CHAT_PANE_ID, label="bash", cwd="/home/user")
    d = _req("GET", "/api/closed/session_topics", params={"sids": NO_CHAT_PANE_ID}).json()
    row = d["sessions"][NO_CHAT_PANE_ID]
    assert row["topic"] == "bash" and row["topic_source"] == "label"
    assert row["chat_ids"] == [] and row["primary_chat_id"] == ""


def test_api_session_topics_falls_back_to_the_recordings_cwd_tail(pane_logs):
    _write_recording_meta(NO_CHAT_PANE_ID, label="", cwd="/home/user/proj/gamma")
    d = _req("GET", "/api/closed/session_topics", params={"sids": NO_CHAT_PANE_ID}).json()
    row = d["sessions"][NO_CHAT_PANE_ID]
    assert row["topic"] == "gamma" and row["topic_source"] == "rec_cwd"


def test_api_session_topics_ignores_bad_ids_and_an_empty_query(pane_logs):
    _seed_session(first_message="still fine")
    d = _req("GET", "/api/closed/session_topics",
             params={"sids": "../../etc/passwd,NOTHEX," + PANE_ID}).json()
    assert set(d["sessions"]) == {PANE_ID}
    empty = _req("GET", "/api/closed/session_topics").json()
    assert empty == {"ok": True, "sessions": {}, "count": 0}


def test_api_delete_reports_the_sibling_unlinks(pane_logs):
    cid = _seed_session()
    r = _req("DELETE", "/api/chat_history/" + cid)
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["deleted"] is True
    assert d["siblings"] == {"tool": True, "code": True}
    assert d["sibling_errors"] == []
    assert _files(cid) == (False, False, False)


def test_api_delete_retry_reaps_a_sibling_that_failed_the_first_time(pane_logs, monkeypatch):
    """A partial failure must stay RETRYABLE: the retry arrives with the chat .md already gone, so
    a "no chat record -> 404" gate would strand the orphaned sibling with no way to finish the
    delete from the UI (auditor finding, rework #1)."""
    cid = _seed_session()
    real = code_store.delete_for_chat
    calls = {"n": 0}

    def flaky(chat_id):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"ok": False, "deleted": False, "error": "simulated unlink failure"}
        return real(chat_id)

    monkeypatch.setattr(code_store, "delete_for_chat", flaky)

    first = _req("DELETE", "/api/chat_history/" + cid)
    assert first.status_code == 200
    d1 = first.json()
    assert d1["deleted"] is True                          # the .md went
    assert d1["siblings"] == {"tool": True, "code": False}
    assert any("code:" in e for e in d1["sibling_errors"])   # …and the failure was reported
    assert _files(cid) == (False, False, True)             # the code sibling is orphaned

    second = _req("DELETE", "/api/chat_history/" + cid)     # the RETRY — .md already gone
    assert second.status_code == 200, second.json()
    d2 = second.json()
    assert d2["deleted"] is False and d2["siblings"]["code"] is True
    assert d2["sibling_errors"] == []
    assert _files(cid) == (False, False, False)            # the orphan is reaped

    # only once NOTHING is left anywhere does the id go back to 404
    assert _req("DELETE", "/api/chat_history/" + cid).status_code == 404


def test_api_delete_retry_still_refuses_a_live_pane(pane_logs, monkeypatch):
    """The retry path resolves the pane from the REGISTRY (there is no frontmatter left to read),
    so the refuse-while-live gate covers it too — it is not weakened to buy retryability."""
    from observatory import holo_terminal
    cid = _seed_session()
    chat_store._find_chat_file(cid).unlink()              # the .md is gone; siblings remain
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: [{"pane_id": PANE_ID}])
    r = _req("DELETE", "/api/chat_history/" + cid)
    assert r.status_code == 409
    assert _files(cid) == (False, True, True)             # nothing was unlinked
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: [])   # pane closes
    assert _req("DELETE", "/api/chat_history/" + cid).status_code == 200
    assert _files(cid) == (False, False, False)


def test_pane_id_for_chat_reads_the_registry_link(pane_logs):
    cid = _seed_session()
    assert chat_store.pane_id_for_chat(cid) == PANE_ID
    chat_store._find_chat_file(cid).unlink()              # survives the .md being gone
    assert chat_store.pane_id_for_chat(cid) == PANE_ID
    assert chat_store.pane_id_for_chat("chat_20260101_000000_deadbeef") == ""
    assert chat_store.pane_id_for_chat("") == "" and chat_store.pane_id_for_chat(None) == ""


def test_api_rename_then_clear_flows_through_the_topic_feed(pane_logs):
    cid = _seed_session(first_message="automatic topic here")
    r = _req("PATCH", "/api/chat_history/" + cid, json={"name": "operator name wins"})
    assert r.status_code == 200 and r.json()["name"] == "operator name wins"
    row = _req("GET", "/api/closed/session_topics", params={"sids": PANE_ID}).json()["sessions"][PANE_ID]
    assert row["name"] == "operator name wins"
    assert row["topic"] == "automatic topic here"        # the automatic topic stays available
    _req("PATCH", "/api/chat_history/" + cid, json={"name": "  "})
    row = _req("GET", "/api/closed/session_topics", params={"sids": PANE_ID}).json()["sessions"][PANE_ID]
    assert row["name"] == "" and row["topic"] == "automatic topic here"


# ================================================================= the FINISHED photo lookup
def test_api_finished_photos_covers_every_spawnable_agent_kind(pane_logs):
    from observatory import config
    d = _req("GET", "/api/gallery/finished_photos").json()
    assert d["ok"] is True
    shells = set(getattr(config, "_SHELL_ARGV", {}))
    expected = {k for k in config.AGENT_ARGV if k not in shells}
    assert expected == set(d["kinds"]) == set(d["photos"])
    assert {"claude", "codex", "opencode", "qwen", "antigravity", "hermes", "grok", "kimi"} <= expected
    for kind, row in d["photos"].items():
        assert set(row) == {"photo_url", "target_id", "fallback_from"}
        # PHOTOS ONLY: the payload never carries a video/animation url
        assert "video" not in json.dumps(row)


def test_api_finished_photos_resolves_the_finished_status_through_the_gallery(pane_logs, monkeypatch):
    from gallery_store import store as gstore
    seen = []

    def fake_resolved_media(target_id, status):
        seen.append((target_id, status))
        return {"photo_url": "/static/holo/library/robot-02/finished.png", "video_url": None,
                "fallback_from": None, "set_id": "s1", "asset_revision": 3}

    monkeypatch.setattr(gstore, "resolved_media", fake_resolved_media)
    d = _req("GET", "/api/gallery/finished_photos").json()
    assert seen and {status for _t, status in seen} == {"finished"}
    assert d["photos"]["claude"]["photo_url"].endswith("finished.png")


def test_api_finished_photos_degrades_to_a_placeholder_url_not_a_500(pane_logs, monkeypatch):
    from gallery_store import store as gstore
    monkeypatch.setattr(gstore, "resolved_media",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("manifest gone")))
    r = _req("GET", "/api/gallery/finished_photos")
    assert r.status_code == 200
    assert r.json()["photos"]["claude"] == {"photo_url": None, "target_id": None,
                                            "fallback_from": None}


# ================================================================= the recorder's meta-only read
def test_recorder_meta_only_reader_matches_get_recording_without_the_lines(pane_logs):
    from recorder import store as rec_store
    _write_recording_meta(PANE_ID, label="claude", cwd="/home/user/proj/alpha")
    meta = rec_store.get_recording_meta(PANE_ID)
    assert meta["sid"] == PANE_ID and meta["label"] == "claude"
    assert meta["open"] is False and meta["file_sid"] == PANE_ID
    assert "lines" not in meta
    full = rec_store.get_recording(PANE_ID)
    assert full["meta"]["sid"] == PANE_ID and full["open"] is False
    assert rec_store.get_recording_meta("ffffffffffff") is None
    assert rec_store.get_recording_meta("../../etc/passwd") is None
