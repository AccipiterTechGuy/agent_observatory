"""Closed Sessions, PART 3 — the backend the discovery/hygiene layer stands on.

Same discipline as parts 1-2 (test_closed_session_rows.py): fixtures are built with the REAL
writers over a tmp ``pane_logs`` via monkeypatched ``observatory.config`` dirs, and the API half
drives the ASGI app in-process (httpx ASGITransport).

The load-bearing claims here are the ones a reviewer cannot check by reading:

  * the ⬇ download resolves ONLY to a file inside its own store dir — the traversal cases are
    asserted against what the resolver RETURNS, not against a status code alone;
  * the badge counts are counted the same way the viewers render (turn headings / JSONL records /
    `## ` sections), including across a chunk boundary a naive read would split;
  * ``sendbox`` — the flag 💬's routing turns on — is True for a send-box chat and False for an
    ENGINE-driven one, which is the whole point of step 7;
  * ✦ Compact without a pane writes the sidecar and sends nothing.
"""
from __future__ import annotations

import asyncio
import importlib
import json
from datetime import datetime, timedelta, tzinfo
from pathlib import Path

import pytest

from chat_history import store as chat_store
from code_history import store as code_store
from tool_calls import store as tool_store
import closed_session_history as csh

PANE_ID = "0123456789ab"
ENGINE_PANE_ID = "abcdef012345"
NO_CHAT_PANE_ID = "ffffffffff00"


@pytest.fixture
def pane_logs(tmp_path, monkeypatch):
    from observatory import config
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat_history")
    monkeypatch.setattr(config, "TOOL_CALLS_DIR", tmp_path / "tool_calls")
    monkeypatch.setattr(config, "CODE_HISTORY_DIR", tmp_path / "code_history")
    monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / "recordings")
    chat_store._DEDUP_CACHE.clear()     # sendbox_seen caches per chat per process
    yield tmp_path
    chat_store._DEDUP_CACHE.clear()


def _pane(pane_id=PANE_ID, pid=111, start=100.0, runtime="claude", cwd="/home/user/proj/alpha"):
    return {"pane_id": pane_id, "pid": pid, "process_start_time": start,
            "runtime": runtime, "command": runtime, "cwd": cwd}


def _seed_sendbox_session(pane_id=PANE_ID, turns=2, tools=3, code=1):
    """A SEND-BOX driven chat (the operator typed into the obs box) + its tool/code siblings."""
    pane = _pane(pane_id)
    chat_store.append_user_message(pane, "compact this please", from_sendbox=True)
    for i in range(turns):
        chat_store.append_assistant_message(pane, "reply number %d" % i)
    for i in range(tools):
        tool_store.append_tool_call(pane, {"tool": "Write", "target": "x%d.py" % i, "status": "done"})
    for i in range(code):
        code_store.append_code_change(pane, {"tool": "Write", "file_path": "x%d.py" % i,
                                             "diff": "+print(%d)" % i})
    return chat_store.lookup_chat_id(pane)


def _seed_engine_session(pane_id=ENGINE_PANE_ID):
    """An ENGINE-driven pane: the sweep stored assistant turns, the send box never typed one —
    exactly a crew/train role pane, and exactly what recordings.py's send-box gate excludes."""
    pane = _pane(pane_id, pid=222, cwd="/home/user/proj/engine")
    for i in range(3):
        chat_store.append_assistant_message(pane, "engine turn %d" % i)
    tool_store.append_tool_call(pane, {"tool": "Bash", "target": "pytest", "status": "ok"})
    return chat_store.lookup_chat_id(pane)


# ================================================================= badge COUNTS
def test_counts_match_what_the_three_viewers_render(pane_logs):
    cid = _seed_sendbox_session(turns=4, tools=3, code=2)
    counts = csh.session_counts(PANE_ID)
    # counted independently of the counter: through the readers the views actually use
    assert counts["chat"] == len(csh.read_session_history(PANE_ID, "chat")["entries"]) == 5
    assert counts["tool"] == len(csh.read_session_history(PANE_ID, "tool")["entries"]) == 3
    assert counts["code"] == len(csh.read_session_history(PANE_ID, "code")["entries"]) == 2
    assert cid


def test_counts_are_zero_not_an_error_for_a_session_with_nothing(pane_logs):
    assert csh.session_counts(NO_CHAT_PANE_ID) == {"chat": 0, "tool": 0, "code": 0}


def test_counting_spans_chunk_boundaries(pane_logs, monkeypatch):
    """The counter streams the file — a heading that straddles a chunk edge must still count
    once. Shrink the chunk so every boundary in a small fixture is exercised."""
    _seed_sendbox_session(turns=30, tools=40, code=5)
    whole = csh.session_counts(PANE_ID)
    for chunk in (7, 13, 64, 1024):
        monkeypatch.setattr(csh, "_COUNT_CHUNK", chunk)
        assert csh.session_counts(PANE_ID) == whole, chunk


def test_counts_sum_every_chat_of_a_session_whose_identity_rolled(pane_logs):
    _seed_sendbox_session(turns=1, tools=1, code=0)
    # the same pane, a NEW process identity -> a second chat_id under one session
    pane2 = _pane(PANE_ID, pid=999, start=500.0)
    chat_store.append_assistant_message(pane2, "after the roll")
    tool_store.append_tool_call(pane2, {"tool": "Read", "target": "y.py", "status": "ok"})
    assert len(csh._chat_ids_for_session(PANE_ID)) == 2
    counts = csh.session_counts(PANE_ID)
    assert counts["chat"] == 3 and counts["tool"] == 2      # 1 user + 1 asst + 1 asst, 1 + 1


def test_sessions_counts_is_bounded_and_skips_bad_ids(pane_logs):
    _seed_sendbox_session()
    rows = csh.sessions_counts([PANE_ID, "../etc/passwd", "NOTHEX", PANE_ID])
    assert set(rows) == {PANE_ID}
    over = csh.sessions_counts([PANE_ID] * (csh.TOPIC_BATCH_MAX + 50))
    assert len(over) <= csh.TOPIC_BATCH_MAX


# ================================================================= has_store (what ✕ / 🧹 gate on)
def test_has_store_says_whether_a_FILE_survives_not_whether_a_registry_link_does(pane_logs):
    """The pane registry is deliberately never pruned on delete (ids are never reused), so
    ``chat_ids`` outlives the files. ✕ and 🧹 must gate on the FILES — otherwise an already-emptied
    session still counts toward the armed "delete N sessions?", and the count is not exact."""
    cid = _seed_sendbox_session()
    assert csh.session_topic(PANE_ID)["has_store"] is True
    chat_store.delete_chat(cid)
    row = csh.session_topic(PANE_ID)
    assert row["chat_ids"] == [cid]          # the registry link is still there…
    assert row["has_store"] is False         # …but there is nothing left to delete


def test_has_store_stays_true_while_any_sibling_survives(pane_logs):
    """A partially-failed delete must stay RETRYABLE from the row (the part-2 auditor contract),
    so an orphaned tool/code sibling alone keeps the controls enabled."""
    cid = _seed_sendbox_session()
    chat_store._find_chat_file(cid).unlink()
    csh._code_history_path(cid).unlink()
    assert csh._tool_calls_path(cid).is_file()
    assert csh.session_topic(PANE_ID)["has_store"] is True
    csh._tool_calls_path(cid).unlink()
    assert csh.session_topic(PANE_ID)["has_store"] is False


def test_api_topics_feed_carries_has_store(pane_logs):
    cid = _seed_sendbox_session()
    row = _req("GET", "/api/closed/session_topics",
               params={"sids": PANE_ID}).json()["sessions"][PANE_ID]
    assert row["has_store"] is True
    _req("DELETE", "/api/chat_history/" + cid)
    row = _req("GET", "/api/closed/session_topics",
               params={"sids": PANE_ID}).json()["sessions"][PANE_ID]
    assert row["has_store"] is False


# ================================================================= the ⬇ store FILE resolver
def test_store_file_resolves_each_kind_inside_its_own_dir(pane_logs):
    from observatory import config
    cid = _seed_sendbox_session()
    for kind, root in (("chat", config.CHAT_HISTORY_DIR),
                       ("tool", config.TOOL_CALLS_DIR),
                       ("code", config.CODE_HISTORY_DIR)):
        path = csh.store_file(PANE_ID, kind)
        assert path is not None and path.is_file(), kind
        assert path.resolve().is_relative_to(Path(root).resolve()), kind
        assert cid in path.name, kind


@pytest.mark.parametrize("bad_id", ["../../etc/passwd", "..", "/etc/passwd", "not-hex",
                                    "0123456789AB", "0123456789ab/../../x"])
def test_store_file_refuses_a_malformed_session_id_before_touching_disk(pane_logs, bad_id):
    with pytest.raises(csh.InvalidSessionId):
        csh.store_file(bad_id, "chat")


@pytest.mark.parametrize("bad_kind", ["", "md", "../chat", "CHAT.", "history", "compacted"])
def test_store_file_refuses_an_unknown_kind(pane_logs, bad_kind):
    _seed_sendbox_session()
    assert csh.store_file(PANE_ID, bad_kind) is None


def test_store_file_is_none_when_the_session_has_no_such_store(pane_logs):
    pane = _pane()
    chat_store.append_user_message(pane, "chat only", from_sendbox=True)   # no tool/code siblings
    assert csh.store_file(PANE_ID, "chat") is not None
    assert csh.store_file(PANE_ID, "tool") is None
    assert csh.store_file(PANE_ID, "code") is None
    assert csh.store_file(NO_CHAT_PANE_ID, "chat") is None


def test_store_file_refuses_a_file_of_the_wrong_type_for_its_kind(pane_logs, monkeypatch):
    """The resolved path must carry the kind's OWN extension — a store dir holding something else
    under a chat_id-shaped name is not served just because the name matched."""
    _seed_sendbox_session()
    monkeypatch.setitem(csh._STORE_FILE_EXT, "tool", ".nope")
    assert csh.store_file(PANE_ID, "tool") is None


def test_store_file_refuses_a_chat_file_symlinked_out_of_the_store(pane_logs, tmp_path):
    """CONTAINMENT is checked on the RESOLVED path: a store entry that points outside its dir is
    refused, so the endpoint can never stream an arbitrary file even if the store is tampered with."""
    _seed_sendbox_session()
    real = csh.store_file(PANE_ID, "chat")
    outside = tmp_path / "secret.md"
    outside.write_text("not yours", encoding="utf-8")
    real.unlink()
    real.symlink_to(outside)            # same name inside the dir, resolving OUT of it
    assert csh.store_file(PANE_ID, "chat") is None


# ================================================================= the SENDBOX flag (step 7)
def test_sendbox_is_true_for_a_send_box_chat_and_false_for_an_engine_pane(pane_logs):
    _seed_sendbox_session()
    _seed_engine_session()
    assert csh.session_sendbox(PANE_ID) is True
    assert csh.session_sendbox(ENGINE_PANE_ID) is False
    assert csh.session_sendbox(NO_CHAT_PANE_ID) is False


def test_session_meta_carries_sendbox_and_has_compacted(pane_logs):
    cid = _seed_sendbox_session()
    meta = csh.session_meta(PANE_ID)
    assert meta["sendbox"] is True
    assert meta["has_compacted"] is False
    assert meta["kinds"] == {"chat": True, "code": True, "tool": True}   # parts 1-2 keys survive
    assert meta["topic"] and meta["primary_chat_id"] == cid
    chat_store.write_compacted_file(cid, "a saved briefing")
    assert csh.session_meta(PANE_ID)["has_compacted"] is True


def test_engine_session_meta_says_chat_store_exists_but_no_sendbox(pane_logs):
    """The exact shape 💬's routing keys on: a validated chat store, NOT send-box driven."""
    _seed_engine_session()
    meta = csh.session_meta(ENGINE_PANE_ID)
    assert meta["kinds"]["chat"] is True and meta["sendbox"] is False
    entries = csh.read_session_history(ENGINE_PANE_ID, "chat")["entries"]
    assert [e["text"] for e in entries] == ["engine turn 0", "engine turn 1", "engine turn 2"]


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


def test_api_session_counts_batch(pane_logs):
    _seed_sendbox_session(turns=2, tools=3, code=1)
    _seed_engine_session()
    d = _req("GET", "/api/closed/session_counts",
             params={"sids": ",".join([PANE_ID, ENGINE_PANE_ID, "NOTHEX"])}).json()
    assert d["ok"] is True and set(d["sessions"]) == {PANE_ID, ENGINE_PANE_ID}
    assert d["sessions"][PANE_ID] == {"chat": 3, "tool": 3, "code": 1}
    assert d["sessions"][ENGINE_PANE_ID] == {"chat": 3, "tool": 1, "code": 0}
    assert _req("GET", "/api/closed/session_counts").json() == {"ok": True, "sessions": {}, "count": 0}


def test_api_store_file_streams_the_bytes_on_disk(pane_logs):
    cid = _seed_sendbox_session()
    for kind, path in (("chat", chat_store._find_chat_file(cid)),
                       ("tool", csh._tool_calls_path(cid)),
                       ("code", csh._code_history_path(cid))):
        r = _req("GET", "/api/closed/session_store_file/" + PANE_ID, params={"kind": kind})
        assert r.status_code == 200, (kind, r.text)
        assert r.content == path.read_bytes(), kind          # byte-identical to the store's file
        assert path.name in r.headers.get("content-disposition", "")
        # an agent-written file from the dashboard origin: inert (security audit 2026-11-14 #1)
        assert r.headers["content-security-policy"] == (
            "default-src 'none'; style-src 'unsafe-inline'; sandbox"), kind
        assert r.headers["x-content-type-options"] == "nosniff", kind


@pytest.mark.parametrize("bad", ["../../../etc/passwd", "..%2f..%2fetc%2fpasswd", "NOTHEX",
                                 "0123456789AB"])
def test_api_store_file_refuses_a_traversal_or_malformed_id(pane_logs, bad):
    r = _req("GET", "/api/closed/session_store_file/" + bad, params={"kind": "chat"})
    assert r.status_code in (400, 404), r.text
    assert b"root:" not in r.content and b"/bin/" not in r.content


@pytest.mark.parametrize("bad_kind", ["", "md", "../chat", "passwd"])
def test_api_store_file_refuses_an_unknown_kind(pane_logs, bad_kind):
    _seed_sendbox_session()
    r = _req("GET", "/api/closed/session_store_file/" + PANE_ID, params={"kind": bad_kind})
    assert r.status_code == 400
    assert r.json()["error"] == "kind must be chat|tool|code"


def test_api_store_file_404s_a_kind_this_session_never_stored(pane_logs):
    pane = _pane()
    chat_store.append_user_message(pane, "chat only", from_sendbox=True)
    r = _req("GET", "/api/closed/session_store_file/" + PANE_ID, params={"kind": "code"})
    assert r.status_code == 404 and r.json()["ok"] is False


# ================================================================= ✦ Compact without a pane
def _stub_lab(monkeypatch, briefing="THE BRIEFING"):
    import api.chat_history as ch_api

    async def _fake(conversation):
        assert conversation.strip(), "the real transcript must reach the compactor"
        return briefing

    monkeypatch.setattr(ch_api, "_lab_compact", _fake)


def test_compact_without_a_pane_saves_the_sidecar_and_sends_nothing(pane_logs, monkeypatch):
    from observatory import actions
    cid = _seed_sendbox_session()
    _stub_lab(monkeypatch)
    sent = []
    monkeypatch.setattr(actions, "send_to_pane_by_id",
                        lambda *a, **k: sent.append((a, k)) or {"ok": True, "sent": True})
    r = _req("POST", "/api/chat_history/%s/inject" % cid, json={"mode": "compact"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True and d["sent"] is False and d["compacted"] is True
    assert sent == []                                     # nothing was typed into any pane
    # the sidecar is the SAME file (same naming) the live page's Compact writes
    sidecar = chat_store._find_compacted_file(cid)
    assert sidecar is not None and "THE BRIEFING" in sidecar.read_text(encoding="utf-8")
    assert chat_store.has_compacted(cid) is True
    assert chat_store.read_chat(cid)["turns"] == 3        # the ORIGINAL chat is untouched


def test_compact_without_a_pane_reports_a_failed_write_instead_of_a_cheerful_ok(pane_logs, monkeypatch):
    cid = _seed_sendbox_session()
    _stub_lab(monkeypatch)
    monkeypatch.setattr(chat_store, "write_compacted_file",
                        lambda *a, **k: {"ok": False, "error": "disk on fire"})
    r = _req("POST", "/api/chat_history/%s/inject" % cid, json={"mode": "compact"})
    assert r.status_code == 500
    assert "disk on fire" in r.json()["error"]


def test_pane_id_is_still_required_for_every_mode_that_pastes(pane_logs, monkeypatch):
    cid = _seed_sendbox_session()
    _stub_lab(monkeypatch)
    for mode in ("full", "compacted"):
        r = _req("POST", "/api/chat_history/%s/inject" % cid, json={"mode": mode})
        assert r.status_code == 400 and r.json()["error"] == "pane_id required", mode
    bad = _req("POST", "/api/chat_history/%s/inject" % cid, json={"mode": "nope"})
    assert bad.status_code == 400 and "full|compact|compacted" in bad.json()["error"]


def test_compact_without_a_pane_still_409s_with_no_lab_model(pane_logs, monkeypatch):
    import api.chat_history as ch_api
    cid = _seed_sendbox_session()

    async def _unavailable(conversation):
        raise ch_api._LabUnavailable("no Local LLM loaded — start one on the LAB page")

    monkeypatch.setattr(ch_api, "_lab_compact", _unavailable)
    r = _req("POST", "/api/chat_history/%s/inject" % cid, json={"mode": "compact"})
    assert r.status_code == 409
    assert chat_store._find_compacted_file(cid) is None    # nothing written on the failure path


def test_api_compacted_read_endpoint_serves_the_saved_briefing(pane_logs, monkeypatch):
    cid = _seed_sendbox_session()
    assert _req("GET", "/api/chat_history/%s/compacted" % cid).status_code == 404
    _stub_lab(monkeypatch, "line one\nline two")
    _req("POST", "/api/chat_history/%s/inject" % cid, json={"mode": "compact"})
    d = _req("GET", "/api/chat_history/%s/compacted" % cid).json()
    assert d["ok"] is True and d["chat_id"] == cid
    assert d["text"].strip() == "line one\nline two"
    assert d["compacted_at"]


def test_api_compacted_404s_an_unknown_or_invalid_chat_id(pane_logs):
    for cid in ("chat_20260101_000000_deadbeef", "../etc/passwd", "nope"):
        assert _req("GET", "/api/chat_history/%s/compacted" % cid).status_code == 404, cid


# ================================================================= REWORK #1 (auditor findings)
def test_an_h2_inside_a_captured_diff_is_not_a_second_code_change(pane_logs):
    """AUDITOR FINDING 3. The 📝 store's body is captured CLI output, so a bare markdown H2 in a
    diff (`## Notes` in an edited file) used to open a phantom section — splitting ONE change into
    several in the view AND inflating its badge. Both now anchor on the heading the WRITER emits."""
    pane = _pane()
    code_store.append_code_change(pane, {
        "tool": "Write", "file_path": "notes.md",
        "diff": "\n## Notes\nstill the same diff\n## Another H2\nand more of it\n"})
    assert csh.session_counts(PANE_ID)["code"] == 1          # one change appended, one counted
    entries = csh.read_session_history(PANE_ID, "code")["entries"]
    assert len(entries) == 1                                  # …and one section rendered
    body = entries[0]["body"]
    assert "## Notes" in body and "## Another H2" in body     # the H2s stay INSIDE that one body
    assert entries[0]["heading"].endswith("Write notes.md")


@pytest.mark.parametrize("intruder", [
    "## Notes",                                     # a bare H2 (rework #1)
    "## 2026-07-27 12:00:00 UTC Release notes",     # TIMESTAMP-SHAPED, no writer suffix (rework #2)
    "## 2026-07-27 12:00:00 UTC - Write other.py",  # the FULL writer shape, mid-diff
])
def test_a_heading_shaped_line_inside_a_captured_diff_is_never_a_second_change(pane_logs, intruder):
    """AUDITOR REWORK #2. A timestamp anchor alone was still looser than the writer's real format,
    so a timestamp-shaped H2 in captured diff text became a phantom record. Both the view and the
    badge now use the WRITER's own ``_HEADING_RE`` plus its blank-line rule, so nothing inside a
    diff body can open a section — whatever it happens to look like."""
    pane = _pane()
    code_store.append_code_change(pane, {
        "tool": "Write", "file_path": "notes.md",
        "diff": "first line\n%s\nstill the same diff" % intruder})
    assert csh.session_counts(PANE_ID)["code"] == 1
    entries = csh.read_session_history(PANE_ID, "code")["entries"]
    assert len(entries) == 1, [e["heading"] for e in entries]
    assert intruder in entries[0]["body"]              # it stays INSIDE the one body
    assert entries[0]["heading"].endswith("Write notes.md")


def test_the_view_and_the_badge_agree_on_what_a_section_is(pane_logs):
    """The badge used to be a separate bytes approximation of the split — which is how they came
    to disagree. They now run the same ``_code_section_start``; assert that directly, over a file
    stuffed with every heading-ish shape."""
    pane = _pane()
    for i, diff in enumerate(["plain", "## H2\nx", "## 2026-01-01 00:00:00 UTC - Edit z.py\ny",
                              "```\n## fenced\n```"]):
        code_store.append_code_change(pane, {"tool": "Write", "file_path": "f%d.py" % i,
                                             "diff": diff})
    assert csh.session_counts(PANE_ID)["code"] == 4
    assert len(csh.read_session_history(PANE_ID, "code")["entries"]) == 4


def test_two_real_code_changes_still_split_and_count_as_two(pane_logs):
    """…and the anchor must not over-correct: genuine writer headings still separate."""
    pane = _pane()
    code_store.append_code_change(pane, {"tool": "Write", "file_path": "a.py", "diff": "+one"})
    code_store.append_code_change(pane, {"tool": "Edit", "file_path": "b.py", "diff": "+two"})
    assert csh.session_counts(PANE_ID)["code"] == 2
    assert len(csh.read_session_history(PANE_ID, "code")["entries"]) == 2


class _WindowsZone(tzinfo):
    """A local zone as Windows names it: ``tzname()`` is the multi-word display name."""

    def __init__(self, hours):
        self._offset = timedelta(hours=hours)

    def utcoffset(self, dt):
        return self._offset

    def dst(self, dt):
        return timedelta(0)

    def tzname(self, dt):
        return "Coordinated Universal Time" if not self._offset else "FLE Standard Time"


@pytest.mark.parametrize("hours, zone", [(0, "UTC"), (2, "UTC+02:00")])
def test_a_windows_zone_name_still_writes_a_readable_code_heading(pane_logs, monkeypatch, hours, zone):
    """WINDOWS PORT. No ``$TZ``, ``/etc/timezone`` or ``/etc/localtime`` there, so the heading's
    zone came from ``tzname()`` — the display name, with spaces — and the writer's ``_HEADING_RE``
    (one ``\\S+`` zone token) matched none of its own headings: an empty 📝 view, a code badge of 0.
    The zone is now one token, so the view and the badge see the change."""
    from chat_history import timekeeper
    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.setattr(timekeeper, "Path", lambda p: Path(pane_logs / "no-such-timezone"))

    def _no_link(path):
        raise OSError("not a symlink")

    monkeypatch.setattr(timekeeper.os, "readlink", _no_link)
    when = datetime(2026, 11, 1, 4, 0, 0, tzinfo=_WindowsZone(hours))
    assert timekeeper.now_local_label(when) == "2026-11-01 04:00:00 %s" % zone
    code_store.append_code_change(_pane(), {"tool": "Write", "file_path": "x.py", "diff": "+x"},
                                  now=when)
    assert csh.session_counts(PANE_ID)["code"] == 1
    entries = csh.read_session_history(PANE_ID, "code")["entries"]
    assert [e["heading"] for e in entries] == ["2026-11-01 04:00:00 %s - Write x.py" % zone]


def _roll_identity(pane_id=PANE_ID, pid=777, start=777.0):
    """The SAME pane under a new process identity — a second chat_id for one session."""
    return {"pane_id": pane_id, "pid": pid, "process_start_time": start,
            "runtime": "claude", "command": "claude", "cwd": "/proj/rolled"}


# chat ids are ``chat_YYYYMMDD_HHMMSS_<hex>`` and the index sorts them as STRINGS, so two chats
# minted in the same SECOND tie-break on their random hex. These fixtures need a definite
# older/newer, so they stamp the two identities minutes apart.
def _at(minute):
    from chat_history import timekeeper
    return timekeeper.now_local().replace(hour=4, minute=minute, second=0, microsecond=0)


_OLD_AT, _NEW_AT = _at(10), _at(40)


def test_download_resolves_a_kind_that_lives_only_on_an_older_chat_id(pane_logs):
    """AUDITOR FINDING 4. ``kinds``/entries aggregate across a rolled session's chat_ids, so the UI
    offers ⬇ for a kind held by an OLDER sibling — resolving only chat_ids[0] made that a 404."""
    old_pane = _pane()
    code_store.append_code_change(old_pane, {"tool": "Write", "file_path": "old.py", "diff": "+old"},
                                  now=_OLD_AT)
    old_chat = chat_store.lookup_chat_id(old_pane)
    new_pane = _roll_identity()                       # the pane rolls: a NEW primary chat…
    chat_store.append_assistant_message(new_pane, "after the roll", now=_NEW_AT)
    new_chat = chat_store.lookup_chat_id(new_pane)
    assert csh._chat_ids_for_session(PANE_ID)[0] == new_chat != old_chat   # …and it has NO code
    meta = csh.session_meta(PANE_ID)
    assert meta["kinds"]["code"] is True and meta["kind_files"]["code"] == 1
    assert len(csh.read_session_history(PANE_ID, "code")["entries"]) == 1
    path = csh.store_file(PANE_ID, "code")            # used to be None -> the endpoint 404'd
    assert path is not None and path.name == old_chat + ".md"
    assert "+old" in path.read_text(encoding="utf-8")


def test_download_prefers_the_newest_chat_that_has_the_kind(pane_logs):
    old_pane = _pane()
    code_store.append_code_change(old_pane, {"tool": "Write", "file_path": "old.py", "diff": "+old"},
                                  now=_OLD_AT)
    old_chat = chat_store.lookup_chat_id(old_pane)
    new_pane = _roll_identity()
    code_store.append_code_change(new_pane, {"tool": "Write", "file_path": "new.py", "diff": "+new"},
                                 now=_NEW_AT)
    new_chat = chat_store.lookup_chat_id(new_pane)
    assert [(c, p.name) for c, p in csh.store_files(PANE_ID, "code")] == [
        (new_chat, new_chat + ".md"), (old_chat, old_chat + ".md")]
    assert csh.store_file(PANE_ID, "code").name == new_chat + ".md"      # newest first
    # …and the older one stays reachable, explicitly
    assert csh.store_file(PANE_ID, "code", old_chat).name == old_chat + ".md"


def test_the_chat_id_parameter_cannot_widen_what_is_reachable(pane_logs):
    """``?chat_id=`` picks among the SESSION's OWN chats — never anything else."""
    _seed_sendbox_session()
    other = _seed_engine_session()                    # a different session's chat
    assert csh.store_file(PANE_ID, "chat", other) is None
    for bogus in ("../../etc/passwd", "chat_20260101_000000_deadbeef", "nope", ""):
        got = csh.store_file(PANE_ID, "chat", bogus)
        # "" means "no preference" -> the session's own newest; anything else is refused
        assert (got is not None) if bogus == "" else (got is None), bogus


def test_api_store_file_reports_the_multi_file_contract_in_its_headers(pane_logs):
    old_pane = _pane()
    code_store.append_code_change(old_pane, {"tool": "Write", "file_path": "old.py", "diff": "+old"},
                                  now=_OLD_AT)
    old_chat = chat_store.lookup_chat_id(old_pane)
    new_pane = _roll_identity()
    code_store.append_code_change(new_pane, {"tool": "Write", "file_path": "new.py", "diff": "+new"},
                                 now=_NEW_AT)
    r = _req("GET", "/api/closed/session_store_file/" + PANE_ID, params={"kind": "code"})
    assert r.status_code == 200
    assert r.headers["x-store-files"] == "2"
    assert "+new" in r.text                                   # the newest, by default
    picked = _req("GET", "/api/closed/session_store_file/" + PANE_ID,
                  params={"kind": "code", "chat_id": old_chat})
    assert picked.status_code == 200 and "+old" in picked.text
    denied = _req("GET", "/api/closed/session_store_file/" + PANE_ID,
                  params={"kind": "code", "chat_id": "chat_20260101_000000_deadbeef"})
    assert denied.status_code == 404


def test_the_store_file_headers_name_the_chat_id_not_a_filename_stem(pane_logs):
    """AUDITOR REWORK #2. A NAMED chat is stored as ``<slug>_chat_<id>.md``, so deriving the
    header's ids from ``Path.stem`` handed back something ``?chat_id=`` refuses — a contract that
    advertised a handle that does not work. The registry chat_id now travels with each path."""
    cid = _seed_sendbox_session()
    chat_store.set_chat_name(cid, "Operator Name")
    on_disk = chat_store._find_chat_file(cid).name
    assert on_disk != cid + ".md" and on_disk.endswith(cid + ".md")   # the rename really happened
    r = _req("GET", "/api/closed/session_store_file/" + PANE_ID, params={"kind": "chat"})
    assert r.status_code == 200
    assert r.headers["x-store-chat-ids"] == cid                       # …the ID, not the stem
    assert Path(on_disk).stem not in r.headers["x-store-chat-ids"]
    # and the advertised handle is one ?chat_id= actually accepts
    for advertised in r.headers["x-store-chat-ids"].split(","):
        again = _req("GET", "/api/closed/session_store_file/" + PANE_ID,
                     params={"kind": "chat", "chat_id": advertised})
        assert again.status_code == 200, advertised
        assert again.content == r.content


def test_store_files_hands_back_the_registry_id_beside_every_path(pane_logs):
    cid = _seed_sendbox_session()
    chat_store.set_chat_name(cid, "Renamed Here")
    pairs = csh.store_files(PANE_ID, "chat")
    assert [c for c, _p in pairs] == [cid]
    assert pairs[0][1].name.startswith("renamed_here")     # the FILE is the slugged one…
    assert csh.store_file(PANE_ID, "chat", cid) == pairs[0][1]   # …reachable by the ID


def test_a_rolled_sessions_history_is_in_time_order_and_the_tail_keeps_the_newest(pane_logs, monkeypatch):
    """CLOSED-10: chat_ids come newest-first, and read_session_history concatenated them in that
    order — a rolled pane's history read newest-chat-first, and the TAIL cut kept the OLDEST."""
    old_pane = _pane()
    code_store.append_code_change(old_pane, {"tool": "Write", "file_path": "old.py", "diff": "+old"},
                                  now=_OLD_AT)
    new_pane = _roll_identity()
    code_store.append_code_change(new_pane, {"tool": "Write", "file_path": "new.py", "diff": "+new"},
                                  now=_NEW_AT)
    assert len(csh._chat_ids_for_session(PANE_ID)) == 2
    entries = csh.read_session_history(PANE_ID, "code")["entries"]
    text = [json.dumps(e) for e in entries]
    assert "old.py" in text[0] and "new.py" in text[-1]
    monkeypatch.setattr(csh, "TAIL_LIMIT", 1)
    tail = csh.read_session_history(PANE_ID, "code")
    assert tail["truncated"] is True and "new.py" in json.dumps(tail["entries"])
