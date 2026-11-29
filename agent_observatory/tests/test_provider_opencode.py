"""The opencode provider lane — the 2026-08-15 card, over a SYNTHETIC fixture SQLite DB.

FIXTURES, NOT REAL STORES. The fixture DB carries the measured 1.18.16 schema (thin
`session`/`message`/`part` rows, the typed record in the `data` JSON column — Phase-0 census in
`vendor_opencode`'s docstring and the run's coder notes) and every byte of CONTENT is invented —
the operator's 247 MB store stays out of Git history entirely, by standing rule.

WHAT IS DELIBERATELY ABSENT vs the four JSONL lanes: qwen's and grok's
`_lane_prompts_align_in_prefix` bind-door guard. Those exist because qwen's `subtype` and grok's
`synthetic_reason` machine records carry TEXT the binder's flattened extractor keeps — a match
riding on machine text. opencode's machine text is TYPED (`synthetic: true`, 2 of 841 user text
parts measured) and its candidates extractor refuses it BY TYPE (kimi's `origin.kind` door, one
table over), so the binder never sees it and there is no flattened/typed divergence to guard.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from observatory import actions, config
from chat_history import provider_adapters as pa
from chat_history import provider_coordinator as pc
from chat_history import provider_session_registry as psr
from chat_history import store
from chat_history import vendor_binding
from chat_history import vendor_ingest
from chat_history import vendor_opencode

SESSION = "ses_000000000000tRaiNpRoOf0001"
PANE = "op3nf00d154aa"


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "pane_logs" / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    store._DEDUP_CACHE.clear()
    pc._DIVERGENCE_WARNED.clear()
    pc._FD_REVERIFIED.clear()
    yield d
    store._DEDUP_CACHE.clear()
    pc._DIVERGENCE_WARNED.clear()
    pc._FD_REVERIFIED.clear()


def _pane(pane_id=PANE, pid=4242):
    return {"pane_id": pane_id, "addr": pane_id, "pid": pid,
            "process_start_time": 1718524530.0, "created_at": 1718524530.0,
            "runtime": "opencode", "command": "opencode", "cwd": "/tmp/x"}


# ----------------------------------------------------------------------- the fixture store

_SCHEMA = """
CREATE TABLE session (id text PRIMARY KEY, project_id text NOT NULL, parent_id text,
  slug text NOT NULL, directory text NOT NULL, title text NOT NULL, version text NOT NULL,
  share_url text, summary_additions integer, summary_deletions integer, summary_files integer,
  summary_diffs text, revert text, permission text, time_created integer NOT NULL,
  time_updated integer NOT NULL, time_compacting integer, time_archived integer,
  workspace_id text, path text, agent text, model text);
CREATE TABLE message (id text PRIMARY KEY, session_id text NOT NULL,
  time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL);
CREATE TABLE part (id text PRIMARY KEY, message_id text NOT NULL, session_id text NOT NULL,
  time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL);
"""

_CTR = {"n": 0}
_TIME = {"t": 1_786_000_000_000}


def _nid(prefix) -> str:
    """An id in the store's MEASURED shape, not a bare counter: `<kind>_` + a time prefix the
    whole session SHARES + `001` + per-record entropy (live: `msg_00a162e9c001VBz2GLGP50Q7sU`
    and `msg_00a162ebd001iSORqwzI9a5n9I`, two messages of one session). Monotone, so
    `ORDER BY time_created, id` is unchanged — but no longer unique in its first few
    characters, which is exactly the property the hold reason's record key must survive."""
    _CTR["n"] += 1
    return f"{prefix}_00a162{_CTR['n']:05x}001{_CTR['n']:014d}"


def _now() -> int:
    _TIME["t"] += 1000
    return _TIME["t"]


def make_db(path: Path) -> Path:
    """A fresh fixture store with the measured schema (the three conversation tables)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.executescript(_SCHEMA)
    con.commit()
    con.close()
    return path


def add_session(path: Path, sid=SESSION, *, directory="/tmp/x", created=None,
                parent_id=None) -> str:
    """A session row in the measured shape. ``directory`` is the row's own recorded cwd (the
    binder's narrowing axis) and ``parent_id`` marks a SUBAGENT session (never a candidate)."""
    created = created or _now()
    con = sqlite3.connect(str(path))
    with con:
        con.execute(
            "INSERT INTO session (id, project_id, parent_id, slug, directory, title, version,"
            " time_created, time_updated) VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, "prj_fixture", parent_id, "fixture", directory, "Fixture session", "1.18.16",
             created, created))
    con.close()
    return sid


def _user_data(*, closed=True) -> dict:
    """The measured INSERT shape of a user message. ``summary`` is opencode's closing field and
    an ordinary prompt is inserted carrying it already (875/886 measured, and a live sub-second
    watch); ``closed=False`` is the COMPACTION row's measured INSERT — the same row 2.8 s before
    opencode finishes it."""
    data = {"role": "user", "agent": "build",
            "model": {"providerID": "minimax", "modelID": "MiniMax-M3"},
            "time": {"created": _TIME["t"]}}
    if closed:
        data["summary"] = {"diffs": []}
    return data


def _assistant_data(parent: str, *, finish="stop", completed=True) -> dict:
    data = {"role": "assistant", "agent": "build", "mode": "build",
            "modelID": "MiniMax-M3", "providerID": "minimax", "parentID": parent,
            "path": {"cwd": "/tmp/x", "root": "/tmp/x"},
            "tokens": {"input": 1, "output": 1, "reasoning": 0, "cache": 0, "total": 2},
            "cost": 0, "time": {"created": _TIME["t"]}}
    if completed:
        data["time"]["completed"] = _TIME["t"] + 1
    if finish is not None:
        data["finish"] = finish
    return data


def add_user(path: Path, sid, text, *, synthetic=False, compaction=False, auto=True,
             file_part=False, closed=True) -> str:
    """One user message + its parts, written as ONE transaction — the store's own habit
    ('one complete message+parts at a time'). ``synthetic`` is opencode's TYPED machine text
    (compaction re-injection); ``compaction`` adds the compaction part (``auto=True`` is the
    context-overflow path, ``auto=False`` the operator's own ``/compact`` — both measured on
    the live store, both wrappers); ``file_part`` an attachment beside the typed text."""
    mid, pid = _nid("msg"), _nid("prt")
    created = _now()
    con = sqlite3.connect(str(path))
    with con:
        con.execute("INSERT INTO message VALUES (?,?,?,?,?)",
                    (mid, sid, created, created, json.dumps(_user_data(closed=closed))))
        if text is not None:
            pdata = {"type": "text", "text": text}
            if synthetic:
                pdata["synthetic"] = True
                pdata["metadata"] = {"compaction_continue": True}
            con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                        (pid, mid, sid, created, created, json.dumps(pdata)))
        if compaction:
            con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                        (_nid("prt"), mid, sid, created, created,
                         json.dumps({"type": "compaction", "auto": bool(auto),
                                     "tail_start_id": "msg_x"})))
        if file_part:
            con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                        (_nid("prt"), mid, sid, created, created,
                         json.dumps({"type": "file", "filename": "notes.txt",
                                     "mime": "text/plain",
                                     "source": {"type": "file", "path": "/tmp/x/notes.txt",
                                                "text": "SECRET-FILE-BODY"},
                                     "url": "file:///tmp/x/notes.txt"})))
    con.close()
    return mid


def add_assistant(path: Path, sid, parent, texts=(), *, finish="stop", completed=True,
                  reasoning=None, tool=None) -> str:
    """One assistant message with reasoning/text/tool/step parts in the measured shapes.
    ``completed=False`` is the IN-FLIGHT shape: no `time.completed`, a streaming text part
    whose `time` has `start` and no `end` — the row opencode keeps UPDATEing mid-stream."""
    mid = _nid("msg")
    created = _now()
    con = sqlite3.connect(str(path))
    with con:
        con.execute("INSERT INTO message VALUES (?,?,?,?,?)",
                    (mid, sid, created, created,
                     json.dumps(_assistant_data(parent, finish=finish, completed=completed))))
        con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                    (_nid("prt"), mid, sid, created, created,
                     json.dumps({"type": "step-start", "snapshot": "a1b2c3"})))
        if reasoning is not None:
            con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                        (_nid("prt"), mid, sid, created, created,
                         json.dumps({"type": "reasoning", "text": reasoning,
                                     "time": {"start": created, "end": created + 1}})))
        for text in texts:
            stamp = {"start": created}
            if completed:
                stamp["end"] = created + 1
            con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                        (_nid("prt"), mid, sid, created, created,
                         json.dumps({"type": "text", "text": text, "time": stamp})))
        if tool is not None:
            name, inp = tool
            con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                        (_nid("prt"), mid, sid, created, created,
                         json.dumps({"type": "tool", "tool": name, "callID": _nid("call"),
                                     "state": {"status": "completed", "input": inp,
                                               "output": "SECRET-TOOL-OUTPUT", "title": name,
                                               "time": {"start": created, "end": created + 1}}})))
        con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                    (_nid("prt"), mid, sid, created, created,
                     json.dumps({"type": "step-finish", "reason": finish or "unknown",
                                 "cost": 0.0, "snapshot": "a1b2c3",
                                 "tokens": {"input": 1, "output": 1, "reasoning": 0,
                                            "cache": 0, "total": 2}})))
    con.close()
    return mid


def message_part_ids(path: Path, mid: str) -> list:
    con = sqlite3.connect(str(path))
    rows = [r[0] for r in con.execute("SELECT id FROM part WHERE message_id=?", (mid,))]
    con.close()
    return rows


def rewrite_part_text(path: Path, pid: str, text: str) -> None:
    """An IN-PLACE UPDATE of a part row — opencode's streaming shape, and (post-seal) the
    rewrite the seal gate exists to stop."""
    con = sqlite3.connect(str(path))
    with con:
        data = json.loads(con.execute("SELECT data FROM part WHERE id=?", (pid,)).fetchone()[0])
        data["text"] = text
        con.execute("UPDATE part SET data=?, time_updated=? WHERE id=?",
                    (json.dumps(data), _now(), pid))
    con.close()


def delete_message(path: Path, mid: str) -> None:
    """opencode's undo/`revert` shape: history rewritten by deletion."""
    con = sqlite3.connect(str(path))
    with con:
        con.execute("DELETE FROM part WHERE message_id=?", (mid,))
        con.execute("DELETE FROM message WHERE id=?", (mid,))
    con.close()


def close_user_message(path: Path, mid: str) -> None:
    """opencode FINISHING a user row it had already inserted: `data.summary` lands, and the row
    is UPDATEd in place (measured live, 2.8 s after the `/compact` INSERT)."""
    con = sqlite3.connect(str(path))
    with con:
        data = json.loads(con.execute("SELECT data FROM message WHERE id=?",
                                      (mid,)).fetchone()[0])
        data["summary"] = {"diffs": []}
        con.execute("UPDATE message SET data=?, time_updated=? WHERE id=?",
                    (json.dumps(data), _now(), mid))
    con.close()


def mark_completed(path: Path, mid: str, *, finish="stop") -> None:
    """The message SEALS: `time.completed` lands (and `finish` with it)."""
    con = sqlite3.connect(str(path))
    with con:
        data = json.loads(con.execute("SELECT data FROM message WHERE id=?",
                                      (mid,)).fetchone()[0])
        data["time"]["completed"] = _now()
        if finish is not None:
            data["finish"] = finish
        con.execute("UPDATE message SET data=?, time_updated=? WHERE id=?",
                    (json.dumps(data), _now(), mid))
        for (pid,) in con.execute("SELECT id FROM part WHERE message_id=?", (mid,)):
            pdata = json.loads(con.execute("SELECT data FROM part WHERE id=?",
                                           (pid,)).fetchone()[0])
            if pdata.get("type") == "text" and isinstance(pdata.get("time"), dict):
                pdata["time"]["end"] = _now()
                con.execute("UPDATE part SET data=?, time_updated=? WHERE id=?",
                            (json.dumps(pdata), _now(), pid))
    con.close()


# ----------------------------------------------------------------------- registry fixtures

def bind(tmp_path, pane_id=PANE, session=SESSION, first_reply_written=False) -> Path:
    """A BOUND opencode provider pane record (post-discovery state) pointing at a fixture DB."""
    path = make_db(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    psr.record_spawn(pane_id, {
        "cli": "opencode", "session_uuid": session, "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "fd+ledger",
        "cwd": "/tmp/x", "transcript_path": str(path),
        "minted_at": "2026-08-14T10:00:00+03:00",
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": first_reply_written,
    })
    add_session(path, session)
    return path


def bind_pending(pane_id=PANE, *, minted_at="2099-01-01T00:00:00+03:00") -> None:
    """An UNBOUND opencode provider pane record (as plan_spawn writes it at spawn)."""
    psr.record_spawn(pane_id, {
        "cli": "opencode", "session_uuid": "", "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "pending",
        "cwd": "/tmp/x", "transcript_path": "",
        "minted_at": minted_at,
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": False,
    })


def tick2(panes=None, **kw):
    pc.tick(panes or [_pane()], **kw)
    return pc.tick(panes or [_pane()], **kw)


_SEQ = {"n": 0}


def ledger_user(text, pane_id=PANE, pid=4242, source="observatory_sendbox"):
    """One durable ledger-owned user turn, the way the real consumer writes it.

    ``source`` is the INGRESS DOOR ptyd committed the line through — ``observatory_sendbox``
    for the send-box API, ``direct_terminal`` for keystrokes typed straight into the pane.
    Alignment is blind to it by design (both are durable operator input); the card's sequence
    is driven through both, so the tests below say which door they mean."""
    _SEQ["n"] += 1
    out = store.append_user_message(_pane(pane_id, pid=pid), text,
                                    source=source, input_seq=_SEQ["n"])
    assert out.get("appended") is True, out
    return out


def chat_text(chatdir) -> str:
    files = sorted(chatdir.glob("*.md"))
    return files[0].read_text(encoding="utf-8") if files else ""


def md_sections(chatdir):
    """``[(role, marker, body)]`` for the served chat — the byte-check surface, the same shape
    the run dir's `verify.py` compared against the live panes' own `message`/`part` rows."""
    out, role, marker, buf = [], None, "", []
    for line in chat_text(chatdir).splitlines():
        if line.startswith("## ") and (" - user" in line or " - assistant" in line):
            if role:
                out.append((role, marker, "\n".join(buf).strip()))
            head = line.split(" - ", 1)[1]
            role = head.split(" ", 1)[0].strip()
            marker = head.split("[", 1)[1].rstrip("]").strip() if "[" in head else ""
            buf = []
            continue
        if role:
            buf.append(line)
    if role:
        out.append((role, marker, "\n".join(buf).strip()))
    return out


# ----------------------------------------------------------------------------- spawn shape

@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "s.yaml"))
    from operator_settings import store as _settings
    return _settings


@pytest.fixture
def spawns(monkeypatch):
    calls = []

    def _fake_spawn(argv, cwd, **kw):
        calls.append((list(argv), cwd, kw))
        return {"id": f"ptyd-fake-{len(calls)}", "label": kw.get("label")}
    monkeypatch.setattr(actions.ptyd_client, "spawn", _fake_spawn)
    return calls


def test_opencode_spawn_under_provider_records_a_pending_binding_and_changes_NO_argv(settings, spawns):
    """opencode 1.18.16 HAS no mint flag (probed: `-c`/`-s`/`--fork` all resume-only;
    `opencode run --session <fresh-id>` exits "Session not found"): the spawn argv is
    byte-for-byte today's plain `opencode`, and the pane's record is a PENDING provider binding
    the coordinator's discovery branch resolves after spawn."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r = actions.spawn_agent_pane("opencode")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("opencode"), "no flag appended — there is no mint"
    rec = psr.lookup(r["pane_id"])
    assert rec is not None, "opencode is governed by the setting now"
    assert rec["cli"] == "opencode"
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "provider"
    assert rec["session_uuid"] == "" and rec["transcript_path"] == "", "bound AFTER spawn"
    assert rec["binding"] == "pending"
    assert psr.provider_panes()[r["pane_id"]], "screen-demoted from spawn, like claude"


def test_opencode_spawn_under_screen_stays_byte_for_byte_today(settings, spawns):
    r = actions.spawn_agent_pane("opencode")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("opencode")
    assert psr.lookup(r["pane_id"]) is None


def test_an_opencode_identity_flag_spawn_is_out_of_scope_and_says_so(settings, spawns, monkeypatch):
    """`opencode -s <id>` / `--continue` / `--fork` own the session identity — claude's
    identity-flag rule on opencode's flag vocabulary: permanent visible screen, labelled."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    base = config.agent_argv("opencode")
    for flag in ("-s", "--continue", "--fork"):
        monkeypatch.setattr(config, "agent_argv",
                            lambda agent, f=flag: [*base, f] if agent == "opencode" else base)
        r = actions.spawn_agent_pane("opencode")
        rec = psr.lookup(r["pane_id"])
        assert rec["requested_source"] == "provider"
        assert rec["effective_source"] == "screen", f"{flag} bypassed the identity gate"
        assert "spawn_argv_carries_identity_flag" in rec["fallback_reason"]
        assert flag in rec["fallback_reason"]
        assert not psr.provider_panes()
        psr.mark_fallback(r["pane_id"], "test cleanup")  # keep the next iteration isolated


def test_a_running_opencode_pane_keeps_its_source_when_the_setting_flips(settings, spawns):
    r_screen = actions.spawn_agent_pane("opencode")
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r_provider = actions.spawn_agent_pane("opencode")
    settings.save({"chat_history": {"transcript_source": "screen"}})
    r_screen2 = actions.spawn_agent_pane("opencode")
    assert psr.lookup(r_screen["pane_id"]) is None
    assert psr.lookup(r_screen2["pane_id"]) is None
    rec = psr.lookup(r_provider["pane_id"])
    assert rec is not None and rec["effective_source"] == "provider"


# ------------------------------------------------------------------------------ turn grouping

def test_a_multi_message_reply_groups_to_ONE_reply_in_stream_order(chatdir, tmp_path):
    """One prompt, a reply spanning THREE assistant messages (7.6 per user message measured —
    the agent loop: narration → tool → narration), with reasoning and step parts interleaved —
    ONE logical reply, visible texts in stream order."""
    path = bind(tmp_path)
    ledger_user("tell me a story")
    u = add_user(path, SESSION, "tell me a story")
    a1 = add_assistant(path, SESSION, u, ["Part one."], finish="tool-calls",
                       reasoning="SECRET-REASONING-1",
                       tool=("read", {"filePath": "/tmp/x/notes.txt"}))
    add_assistant(path, SESSION, u, ["Part two."], finish="tool-calls",
                  reasoning="SECRET-REASONING-2")
    add_assistant(path, SESSION, u, ["Part three."])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "one prompt = ONE logical reply"
    body = text.split("- assistant", 1)[1]
    assert body.index("Part one.") < body.index("Part two.") < body.index("Part three.")
    assert "SECRET-REASONING" not in text and "SECRET-TOOL-OUTPUT" not in text
    assert "[provider_opencode#0]" in text, "opencode's own provenance"


def test_quoted_tool_rows_survive_and_real_tool_parts_never_appear(chatdir, tmp_path):
    """THE QUOTING TEST, both directions at once: (a) prose QUOTING an opencode tool row is
    kept verbatim; (b) the real typed `tool` part, its `state.output` and the reasoning part
    contribute NOTHING — the two directions the screen lane cannot tell apart."""
    quoted = ("Your screen shows my call as a row like\n"
              "● edit(/tmp/x/notes.txt)\n"
              "and its result as\n"
              "  ✓ edited 3 lines\n"
              "— both are prose here, and my parser must keep them.")
    path = bind(tmp_path)
    ledger_user("explain the screen ambiguity")
    u = add_user(path, SESSION, "explain the screen ambiguity")
    add_assistant(path, SESSION, u, [quoted], finish="tool-calls",
                  reasoning="SECRET-THINK",
                  tool=("edit", {"filePath": "/tmp/x/notes.txt", "oldString": "a",
                                 "newString": "b"}))
    add_assistant(path, SESSION, u, ["Done — that is the whole trick."])
    tick2()
    text = chat_text(chatdir)
    assert "● edit(/tmp/x/notes.txt)" in text, "quoted prose was eaten"
    assert "✓ edited 3 lines" in text
    assert "Done — that is the whole trick." in text
    assert "SECRET-TOOL-OUTPUT" not in text       # the real tool part's output
    assert "SECRET-THINK" not in text             # the hidden kind
    assert '"callID"' not in text                 # the real call's envelope


def test_the_reasoning_exclusion_holds_end_to_end(chatdir, tmp_path):
    """opencode's reasoning parts are PLAINTEXT (nothing in this store is encrypted — the
    grok quarter has no analogue here) and are hidden BY KIND all the same: 4,401 measured,
    zero bytes reach the Conversation."""
    path = bind(tmp_path)
    ledger_user("hi")
    u = add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, u, ["Hi! How can I help you today?"],
                  reasoning="The user greeted me — I should greet back. SECRET-REASONING")
    tick2()
    text = chat_text(chatdir)
    assert "Hi! How can I help you today?" in text
    assert "SECRET-REASONING" not in text
    assert text.count("- assistant") == 1


def test_a_compaction_user_message_opens_a_WRAPPER_group(chatdir, tmp_path):
    """opencode's machine turn: a user message carrying a `compaction` part and a TYPED
    `synthetic` text (the compaction re-injection, 2+2 measured). It is a REAL boundary —
    its continuation must not attach to either operator turn — never aligned, never
    written, cursor-tracked (kimi's machine-turn rule, on opencode's typing)."""
    path = bind(tmp_path)
    ledger_user("first question")
    ledger_user("second question")
    u1 = add_user(path, SESSION, "first question")
    add_assistant(path, SESSION, u1, ["First answer."])
    add_user(path, SESSION, "Previous context compacted. SECRET-COMPACTION",
             synthetic=True, compaction=True)
    u2 = add_user(path, SESSION, "second question")
    add_assistant(path, SESSION, u2, ["Second answer."])
    report = tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 2, "the machine turn must not join either reply"
    assert "First answer." in text and "Second answer." in text
    assert "SECRET-COMPACTION" not in text
    assert report[PANE]["held_for_alignment"] == 0
    assert text.count("- user") == 2, "exactly the ledger's user turns"
    assert "[provider_opencode#0]" in text and "[provider_opencode#2]" in text, \
        "the machine turn took seq 1 but was never written"


def test_a_file_attachment_rides_BESIDE_the_prompt(chatdir, tmp_path):
    """5 measured file parts: the operator typed the text, the attachment is not theirs
    (codex's `input_image` rule). The prompt still aligns to the ledger; the attachment body
    never reaches the Conversation."""
    path = bind(tmp_path)
    ledger_user("explain this file")
    u = add_user(path, SESSION, "explain this file", file_part=True)
    add_assistant(path, SESSION, u, ["It is a fixture file."])
    tick2()
    text = chat_text(chatdir)
    assert "It is a fixture file." in text
    assert "SECRET-FILE-BODY" not in text
    assert text.count("- user") == 1, "the typed text aligned; the attachment authored nothing"


def test_repeated_identical_replies_are_BOTH_stored(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("say ok")
    ledger_user("say it again")
    u1 = add_user(path, SESSION, "say ok")
    add_assistant(path, SESSION, u1, ["OK, done."])
    u2 = add_user(path, SESSION, "say it again")
    add_assistant(path, SESSION, u2, ["OK, done."])
    tick2()
    text = chat_text(chatdir)
    assert text.count("OK, done.") == 2
    assert text.count("- assistant") == 2
    assert "[provider_opencode#0]" in text and "[provider_opencode#1]" in text


def test_the_full_reply_lands_byte_exactly(chatdir, tmp_path):
    """A long reply (the lighthouse-story class the live proof drives, and the screen lane's
    KNOWN opencode defect — opencode_store's streamed partials and scrolled-off head) lands
    WHOLE: head AND tail, verified against the store's records."""
    path = bind(tmp_path)
    ledger_user("tell me a long story about a lighthouse")
    head = "STORY-HEAD the keeper climbed the spiral stairs."
    tail = "STORY-TAIL the lamp was lit, and the keeper slept."
    story = "\n\n".join([head] + [f"Paragraph {i} of the lighthouse story — the beam swept "
                                  f"the dark water. " * 2 for i in range(48)] + [tail])
    assert len(story) > 6_300, "fixture sanity: the truncation class"
    u = add_user(path, SESSION, "tell me a long story about a lighthouse")
    add_assistant(path, SESSION, u, [story], reasoning="SECRET-PLAN")
    tick2()
    text = chat_text(chatdir)
    assert story in text, "the Conversation lost part of a long reply"
    assert head in text and tail in text
    assert "SECRET-PLAN" not in text


def test_restart_reappends_nothing(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one")
    ledger_user("two")
    u1 = add_user(path, SESSION, "one")
    add_assistant(path, SESSION, u1, ["first reply"])
    u2 = add_user(path, SESSION, "two")
    add_assistant(path, SESSION, u2, ["second reply"])
    tick2()
    before = chat_text(chatdir)
    assert before.count("- assistant") == 2
    store._DEDUP_CACHE.clear()               # the restart: all process-local state gone
    pc._FD_REVERIFIED.clear()
    pc.tick([_pane()])
    pc.tick([_pane()])
    assert chat_text(chatdir) == before, "a restart re-appended provider turns"
    state = pc._load_state(PANE, SESSION)
    assert state["seals"], "the DB lane's cursor persisted its per-message seals"


def test_an_orphaned_assistant_message_joins_nothing(chatdir, tmp_path):
    """claude's unknown-parent rule, one hop deep: an assistant message whose parentID names
    NO user message in the session is left out rather than guessed into a turn."""
    path = bind(tmp_path)
    ledger_user("hi")
    add_assistant(path, SESSION, "msg_no_such_parent", ["SECRET-ORPHAN"])
    u = add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, u, ["the real reply"])
    tick2()
    text = chat_text(chatdir)
    assert "the real reply" in text
    assert "SECRET-ORPHAN" not in text


# ------------------------------------ THE CARD'S SEQUENCE, AND THIS LANE'S OWN DROP
#
# The 2026-08-16 opencode reply-loss card, reproduced and pinned. Live evidence: scratch
# opencode 1.18.18 panes 0376a3cace21 / 6617d4af90aa / 381dd56166a0, 2026-08-16 13:19-13:45,
# both ingress doors, byte-checked against each pane's OWN `message`/`part` rows.

def test_the_cards_both_doors_story_sequence_lands_COMPLETE(chatdir, tmp_path):
    """THE CARD'S SEQUENCE, PINNED IN TIME — and it does NOT lose a reply on this lane.

    Greeting → `tell me a long story about a lighthouse` (streamed to completion) → short
    follow-up, driven through BOTH ingress doors. Live-proven on two scratch panes each way
    round: three prompts, three replies, every reply byte-identical to the store's own record,
    exactly once, in order, under `provider_opencode#0..#2` (pane 0376a3cace21: send-box
    greeting + direct-terminal story and follow-up, a 19,009-character story; pane
    6617d4af90aa: the doors the other way round, 9,932 characters).

    THE STREAMING WINDOW is pinned in the middle of it, because that is the measured shape
    behind "the long one never appeared": opencode streams by UPDATEing the text part IN PLACE,
    so mid-story the message exists with partial text and NO `time.completed`. An unsealed tail
    is not settled however many quiet ticks pass (the marker keeps moving), so nothing may be
    published half-written; the message seals and the WHOLE text lands at once.
    """
    path = bind(tmp_path)
    story = "\n\n".join(
        ["# The Keeper of Cape Misère", "## Part I: The Inheritance"]
        + [f"Paragraph {i} — the beam swept the dark water and found nothing. " * 3
           for i in range(40)]
        + ["And in the morning the keeper slept, and the lamp was cold."])
    assert len(story) > 6_000, "fixture sanity: the long streaming reply the card names"

    # 1. the greeting, through the SEND BOX door.
    ledger_user("hi", source="observatory_sendbox")
    u1 = add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, u1, ["Hi! How can I help?"], reasoning="SECRET-PLAN-1")
    tick2()
    assert "Hi! How can I help?" in chat_text(chatdir)

    # 2. the story prompt, through the DIRECT TERMINAL door — mid-stream, opencode holds an
    #    UNSEALED assistant message whose text part is still being UPDATEd in place.
    ledger_user("tell me a long story about a lighthouse", source="direct_terminal")
    u2 = add_user(path, SESSION, "tell me a long story about a lighthouse")
    streaming = add_assistant(path, SESSION, u2, [story[:400]], reasoning="SECRET-PLAN-2",
                              finish=None, completed=False)
    part = message_part_ids(path, streaming)[2]         # step-start, reasoning, TEXT
    for cut in (700, 1_500, 2_600, 4_000, 5_200, len(story) - 1):
        # Every in-place part UPDATE bumps the row's `time_updated`, which is exactly what the
        # quiet marker reads — so a growing tail can never accumulate the quiet ticks the
        # stall release needs, however long the generation runs. MORE growth steps than
        # `_STALL_TICKS`, so a stall firing under a live stream would show up here.
        rewrite_part_text(path, part, story[:cut])
        pc.tick([_pane()])
        text = chat_text(chatdir)
        assert text.count("- assistant") == 1, \
            "an in-flight message is not a settled turn — nothing may be published half-written"
        assert "[provider_opencode#1]" not in text

    # 3. the seal at turn close: the whole story, in one settled turn.
    rewrite_part_text(path, part, story)
    mark_completed(path, streaming)
    tick2()
    assert story in chat_text(chatdir), \
        "the long reply that follows a DIRECT-TERMINAL prompt was lost"

    # 4. the short follow-up, back through the DIRECT TERMINAL door.
    ledger_user("okey thanks", source="direct_terminal")
    u3 = add_user(path, SESSION, "okey thanks")
    add_assistant(path, SESSION, u3, ["You're welcome — enjoy the read."])
    report = tick2()

    secs = md_sections(chatdir)
    assert [r for r, _m, _t in secs] == ["user", "assistant"] * 3, \
        f"the sequence is not prompt/reply three times over: {[(r, m) for r, m, _ in secs]}"
    assert [t for r, _m, t in secs if r == "user"] == [
        "hi", "tell me a long story about a lighthouse", "okey thanks"]
    assert [(m, t) for r, m, t in secs if r == "assistant"] == [
        ("provider_opencode#0", "Hi! How can I help?"),
        ("provider_opencode#1", story),
        ("provider_opencode#2", "You're welcome — enjoy the read.")], \
        "a reply is missing, duplicated, out of order, or not byte-identical"
    assert "SECRET-PLAN-1" not in chat_text(chatdir)
    assert "SECRET-PLAN-2" not in chat_text(chatdir)
    assert report[PANE]["held_for_alignment"] == 0
    assert report[PANE]["unowned_replies"] == 0
    assert report[PANE]["hold_reason"] == "", "a complete Conversation withholds nothing"
    assert psr.lookup(PANE)["health"]["stopped"] is False

    before = chat_text(chatdir)
    tick2()
    assert chat_text(chatdir) == before, "a quiet re-tick re-appended something"


def test_the_COMPACTION_turns_reply_is_COUNTED_never_dropped(chatdir, tmp_path):
    """THE DROP THIS CARD FOUND, reproduced live on scratch pane 0376a3cace21 (13:25-13:28).

    `/compact` (or the context overflowing) makes opencode write a `user` message carrying a
    `compaction` part — measured `auto: false` for the operator's command, `auto: true` for the
    overflow — and the model answers it with the SUMMARY. Nobody typed that prompt and it
    aligns to no ledger turn, so its group is a WRAPPER and its reply is never written:
    correct, and it stays. What was WRONG is that the Conversation simply lacked prose opencode
    had said out loud. Live: the pane's own screen rendered "Compaction · MiniMax-M3 /
    Objective / - Deliver a long story about a lighthouse…", the store held those 1,027
    characters at message 7, and `/api/session_log` served four turns — `provider_opencode#0`,
    `#1`, `#2`, `#4` — with `effective_source=provider`, `fallback_reason=""` and NO hold
    anywhere. Ordinal 3 was simply missing.
    """
    assert pa.OPENCODE.unowned_replies is pa.unowned_replies_opencode, \
        "the lane must claim the hook"
    path = bind(tmp_path)
    summary = ("## Objective\n- Deliver a long story about a lighthouse in response to a user "
               "request; story was provided and acknowledged.\n## Important Details\n"
               "- Story title used: \"The Keeper of Cape Misère\"")
    # The ledger, in the order the live probe committed it — the `/compact` IS the operator's
    # own typed line and IS recorded; opencode simply stores no user message for it.
    ledger_user("tell me a long story about a lighthouse", source="direct_terminal")
    ledger_user("/compact", source="observatory_sendbox")
    ledger_user("in one sentence, what did we just discuss?", source="observatory_sendbox")
    u1 = add_user(path, SESSION, "tell me a long story about a lighthouse")
    add_assistant(path, SESSION, u1, ["Once upon a lighthouse."])
    compact = add_user(path, SESSION, None, compaction=True, auto=False)   # the `/compact`
    add_assistant(path, SESSION, compact, [summary], reasoning="SECRET-PLAN")
    # …and the `/compact` ledger turn can never authorise it: the store's compaction message
    # carries NO text (only the compaction part), so there is nothing to match, and the AUTO
    # path has no ledger turn at all. One rule covers both — never written, always counted.
    assert pa._usable_prompt_opencode(
        vendor_ingest.read_opencode_session(str(path), SESSION)[0][2]) == ""
    u2 = add_user(path, SESSION, "in one sentence, what did we just discuss?")
    add_assistant(path, SESSION, u2, ["A lighthouse story."])
    report = tick2()

    text = chat_text(chatdir)
    assert "## Objective" not in text, \
        "a compaction prompt authorises no turn — the refusal stays"
    assert "Once upon a lighthouse." in text and "A lighthouse story." in text
    assert "[provider_opencode#0]" in text and "[provider_opencode#2]" in text
    assert "[provider_opencode#1]" not in text, "the compaction turn took opencode's ordinal 1"

    assert report[PANE]["unowned_replies"] == 1
    reason = report[PANE]["hold_reason"]
    assert reason.startswith("reply_unowned:1 reply record(s) belong to no turn;"), reason
    assert "record=msg_" in reason, "the store's own message id is this lane's record key"
    assert "## Objective" in reason
    assert "SECRET-PLAN" not in reason, "the hidden reasoning kind is not reply prose"
    assert psr.lookup(PANE)["hold_reason"] == reason, "persisted for the payload"
    from api import pane_live
    assert pane_live._provider_source_info(PANE)["hold_reason"] == reason, \
        "/api/session_log's payload must carry it"
    assert psr.lookup(PANE)["fallback_reason"] == "", "a counted reply is not a binding failure"
    assert psr.lookup(PANE)["health"]["stopped"] is False, "…and not a health stop either"


def test_a_compaction_row_opencode_is_STILL_WRITING_never_freezes_the_lane(chatdir, tmp_path):
    """THE SECOND, BIGGER LOSS THIS CARD FOUND — and the one no later tick could undo.

    Live, pane 6617d4af90aa at 13:42:42: a `/compact` froze the whole lane with
    `store_rewritten_under_cursor:digest:msg_00a2a969d001…`, `health.stopped=True`, and the NEXT
    turn's reply (`provider_opencode#7`, 111 characters, on screen and in the store) was never
    written and never could be. Measured to 200 ms on pane 0376a3cace21 (13:50:08 → 13:50:11):
    the compaction user row is INSERTed as `{role, model, agent, time}` and gains
    `summary: {"diffs": []}` 2.8 s later, while an ordinary prompt is INSERTed carrying it. The
    old "a user message seals on sight" rule consumed the half-written row, so opencode
    FINISHING ITS OWN WRITE read as a rewrite under the cursor.

    A tick MUST be able to land in that window — this drives one straight through it.
    """
    path = bind(tmp_path)
    ledger_user("tell me a long story about a lighthouse", source="direct_terminal")
    ledger_user("in one sentence, what did we just discuss?", source="observatory_sendbox")
    u1 = add_user(path, SESSION, "tell me a long story about a lighthouse")
    add_assistant(path, SESSION, u1, ["Once upon a lighthouse."])
    tick2()
    assert "Once upon a lighthouse." in chat_text(chatdir)

    # …the `/compact` row lands HALF WRITTEN, and a tick reads it right there.
    compact = add_user(path, SESSION, None, compaction=True, auto=False, closed=False)
    add_assistant(path, SESSION, compact, ["## Objective\n- Tell a lighthouse story."])
    assert pa._sealed_opencode(
        vendor_ingest.read_opencode_session(str(path), SESSION)[0][2]) is False, \
        "a user row opencode has not finished must not be consumed"
    tick2()
    assert psr.lookup(PANE)["health"]["stopped"] is False

    # …opencode finishes its own write. That is NOT a rewrite under the cursor.
    close_user_message(path, compact)
    tick2()
    assert psr.lookup(PANE)["health"]["stopped"] is False, \
        "the CLI completing a row it had already started froze the lane"
    assert psr.lookup(PANE)["health"]["diagnostic"] == ""

    # …and the NEXT turn's reply — the one that was lost for good — lands.
    u2 = add_user(path, SESSION, "in one sentence, what did we just discuss?")
    add_assistant(path, SESSION, u2, ["A lighthouse story."])
    report = tick2()
    text = chat_text(chatdir)
    assert "A lighthouse story." in text, "the reply after a compaction was lost for good"
    assert "[provider_opencode#0]" in text and "[provider_opencode#2]" in text
    assert "[provider_opencode#1]" not in text, "the compaction turn took opencode's ordinal 1"
    assert report[PANE]["unowned_replies"] == 1, "and the compaction summary is still counted"

    # …while a REAL rewrite of the now-closed row still stops the lane.
    con = sqlite3.connect(str(path))
    with con:
        data = json.loads(con.execute("SELECT data FROM message WHERE id=?",
                                      (compact,)).fetchone()[0])
        data["agent"] = "TAMPERED"
        con.execute("UPDATE message SET data=? WHERE id=?", (json.dumps(data), compact))
    con.close()
    assert pc.tick([_pane()])[PANE] == {"failed": "store_rewritten_under_cursor"}


def test_an_ordinary_prompt_is_sealed_the_moment_it_appears(chatdir, tmp_path):
    """The other side of the same rule, so the gate is not quietly disarmed: an ordinary user
    message is INSERTed complete (`data.summary` present — 875/886 measured, and both live
    doors), so it is consumed on the first look exactly as before, and editing it afterwards
    still stops the lane."""
    path = bind(tmp_path)
    ledger_user("the typed prompt")
    u = add_user(path, SESSION, "the typed prompt")
    records = vendor_ingest.read_opencode_session(str(path), SESSION)[0]
    assert pa._sealed_opencode(records[0]) is True, "an ordinary prompt seals on sight"
    add_assistant(path, SESSION, u, ["the reply"])
    tick2()
    assert "the reply" in chat_text(chatdir)
    rewrite_part_text(path, message_part_ids(path, u)[0], "a DIFFERENT prompt")
    assert pc.tick([_pane()])[PANE] == {"failed": "store_rewritten_under_cursor"}


def test_the_AUTO_compaction_CONTINUATION_is_counted_too(chatdir, tmp_path):
    """The other half of the compaction shape, and the expensive one: on the overflow path
    opencode re-injects the summary as a `synthetic` user text (`compaction_continue`) and the
    model picks the operator's own work straight back up. Every assistant message of that
    continuation — narration, tool calls and all, as many agent-loop iterations as it takes —
    hangs off the wrapper, so the whole stretch used to vanish at once. Measured on the live
    store: 3 wrapper groups carrying 18,763 characters between them."""
    path = bind(tmp_path)
    ledger_user("fix the toggle button")
    u1 = add_user(path, SESSION, "fix the toggle button")
    add_assistant(path, SESSION, u1, ["Looking at it now."])
    add_user(path, SESSION, None, compaction=True, auto=True)             # the overflow
    cont = add_user(path, SESSION,
                    "Continue if you have next steps, or stop and ask for clarification.",
                    synthetic=True)
    add_assistant(path, SESSION, cont, ["The CSS looks correct — checking the markup."],
                  finish="tool-calls", tool=("grep", {"pattern": "logmode-btn"}))
    add_assistant(path, SESSION, cont, ["Fixed: the button now keeps its label."])
    report = tick2()

    text = chat_text(chatdir)
    assert "Looking at it now." in text
    assert "The CSS looks correct" not in text and "Fixed: the button" not in text, \
        "a synthetic re-injection is not the operator's prompt — the refusal stays"
    assert report[PANE]["unowned_replies"] == 2, "both continuation messages are counted"
    reason = report[PANE]["hold_reason"]
    assert reason.startswith("reply_unowned:2 reply record(s) belong to no turn;"), reason
    assert "The CSS looks correct" in reason and "Fixed: the button" in reason


def test_the_census_stays_QUIET_on_a_healthy_session(chatdir, tmp_path):
    """A session whose every reply belongs to a written turn counts NOTHING, so the field never
    cries wolf — the whole reason a hold reason is worth reading at all. Live-proven the same
    way: the healthy scratch pane 6617d4af90aa's payload carried no `hold_reason` at all while
    its neighbour's named the compaction turn."""
    path = bind(tmp_path)
    ledger_user("hi")
    u = add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, u, ["Hi there!"], reasoning="SECRET-PLAN",
                  tool=("read", {"filePath": "/tmp/x/a"}))
    report = tick2()
    assert report[PANE]["unowned_replies"] == 0, "a healthy session must count nothing"
    assert report[PANE]["hold_reason"] == ""
    from api import pane_live
    assert "hold_reason" not in pane_live._provider_source_info(PANE)


def test_an_ORPHANED_reply_is_COUNTED_too(chatdir, tmp_path):
    """The grouper's other exclusion: an assistant message whose `parentID` reaches no group.
    ZERO occurrences over the whole live store (398 sessions / 6,461 assistant messages, every
    one naming a user message in its own session), which is why the one-hop walk is left
    exactly as it is — but it can no longer happen quietly."""
    path = bind(tmp_path)
    ledger_user("hi")
    add_assistant(path, SESSION, "msg_no_such_parent", ["SECRET-ORPHAN said to nobody."])
    u = add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, u, ["the real reply"])
    report = tick2()
    assert "the real reply" in chat_text(chatdir)
    assert "SECRET-ORPHAN" not in chat_text(chatdir), "the grouper still guesses nothing"
    assert report[PANE]["unowned_replies"] == 1
    reason = report[PANE]["hold_reason"]
    assert reason.startswith("reply_unowned:1 reply record(s) belong to no turn;"), reason
    assert "SECRET-ORPHAN said to nobody." in reason


def test_a_HELD_turns_reply_is_never_double_counted_by_the_census(chatdir, tmp_path):
    """The census speaks only for text NO WRITABLE turn carries. A real prompt whose ledger
    turn has not landed is HELD — a whole exchange this tick could not write and may write next
    tick — and the `reply_held:` clause already owns it. Counting it in the unowned clause as
    well would double-report the same missing prose, and a reason that cries wolf is worth no
    more than the silence it replaced."""
    path = bind(tmp_path)
    u = add_user(path, SESSION, "the typed prompt")
    add_assistant(path, SESSION, u, ["The answer nobody has a ledger turn for yet."])
    report = tick2()
    assert report[PANE]["unowned_replies"] == 0, "a held turn is not an unowned reply"
    reason = report[PANE]["hold_reason"]
    assert reason.startswith("reply_held:1 settled turn(s) not written;"), reason
    assert "reply_unowned" not in reason
    assert "The answer nobody has a ledger turn for yet." not in chat_text(chatdir)

    # …and the whole field retires the moment the ledger turn lands.
    ledger_user("the typed prompt")
    assert tick2()[PANE]["hold_reason"] == ""
    assert "The answer nobody has a ledger turn for yet." in chat_text(chatdir)


def test_the_unowned_census_is_a_pure_function_of_the_records(chatdir, tmp_path):
    """The hook itself, at its own door: it counts a wrapper group's reply and an orphan, it
    ignores tool-only and reasoning-only assistant messages (no visible TEXT part), it never
    counts text a real turn owns, and it keys on the store's own message id — falling back to
    the stream index for a record that has none (a shape `format_health_opencode` fails closed
    on before the writer ever sees it)."""
    def msg(mid, role, parts):
        # The reader's own output shape: `data` already PARSED, parts nested (never JSON text).
        return {"id": mid, "session_id": SESSION, "time_created": 1, "time_updated": 1,
                "data": {"role": role, **({"parentID": parts.pop("parent")}
                                          if "parent" in parts else {})},
                "parts": [{"id": f"prt_{mid}_{i}", "time_created": 1, "time_updated": 1,
                           "data": p}
                          for i, p in enumerate(parts["parts"])]}

    records = [
        msg("msg_orphan", "assistant", {"parent": "msg_nowhere",
                                        "parts": [{"type": "text", "text": "ORPHAN"}]}),
        msg("msg_u1", "user", {"parts": [{"type": "text", "text": "real prompt"}]}),
        msg("msg_think", "assistant",
            {"parent": "msg_u1", "parts": [{"type": "reasoning", "text": "SECRET-REASONING"}]}),
        msg("msg_tool", "assistant",
            {"parent": "msg_u1", "parts": [{"type": "tool", "tool": "read", "state": {}}]}),
        msg("msg_a1", "assistant",
            {"parent": "msg_u1", "parts": [{"type": "text", "text": "owned reply"}]}),
        msg("msg_u2", "user", {"parts": [{"type": "compaction", "auto": True}]}),
        msg("msg_a2", "assistant",
            {"parent": "msg_u2", "parts": [{"type": "text", "text": "compaction summary"}]}),
    ]
    groups = pa.group_turns_opencode(records)
    assert [g["wrapper"] for g in groups] == [False, True]
    assert pa.unowned_replies_opencode(records, groups) == [
        ("msg_orphan", "ORPHAN"), ("msg_a2", "compaction summary")]
    assert pa.unowned_replies_opencode([], []) == []

    idless = dict(records[0])
    idless.pop("id")
    assert pa.unowned_replies_opencode([idless], []) == [("index:0", "ORPHAN")], \
        "a record with no id is named by its stream position, never dropped"


def test_the_reason_names_WHICH_message_not_just_the_prefix(chatdir, tmp_path):
    """The record key must SEPARATE two messages of one session. opencode's ids are `msg_` plus
    a descending time prefix, so the shared clause's original 8-char cap (a claude-uuid width)
    printed the live pair msg_00a162e9c001…/msg_00a162ebd001… as the same `msg_00a1` — a key
    that cannot say WHICH reply is missing is no better than none. Two unowned replies in one
    session must therefore carry two DIFFERENT keys."""
    path = bind(tmp_path)
    ledger_user("hi")
    u = add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, u, ["the real reply"])
    c1 = add_user(path, SESSION, None, compaction=True, auto=True)
    a1 = add_assistant(path, SESSION, c1, ["FIRST unowned summary."])
    c2 = add_user(path, SESSION, None, compaction=True, auto=False)
    a2 = add_assistant(path, SESSION, c2, ["SECOND unowned summary."])
    assert a1[:8] == a2[:8], "fixture sanity: the ids share their head, as the live ones do"
    report = tick2()
    reason = report[PANE]["hold_reason"]
    keys = [chunk.split(",", 1)[0] for chunk in reason.split("record=")[1:]]
    assert len(keys) == 2 and keys[0] != keys[1], \
        f"two different messages rendered as the same record key: {reason}"
    assert all(k in a1 or k in a2 or k.rstrip("…") in a1 + a2 for k in keys)


# --------------------------------------------------------------------------- ledger alignment

def test_no_reply_is_written_until_its_ledger_user_turn_exists(chatdir, tmp_path):
    path = bind(tmp_path)
    u = add_user(path, SESSION, "the typed prompt")
    add_assistant(path, SESSION, u, ["the reply"])
    report = tick2()
    assert chat_text(chatdir) == "", "an assistant-only Conversation was written"
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("the typed prompt")
    tick2()
    text = chat_text(chatdir)
    assert "the reply" in text
    assert text.index("- user") < text.index("- assistant")


def test_an_unrelated_ledger_turn_authorizes_nothing(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("DIFFERENT ledger prompt")
    u = add_user(path, SESSION, "provider prompt")
    add_assistant(path, SESSION, u, ["a reply that must stay held"])
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 0
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("provider prompt")
    tick2()
    assert "a reply that must stay held" in chat_text(chatdir)


# --------------------------------------------------------------------------- the settle rule

def test_tail_waits_while_unsealed_and_writes_once_completed(chatdir, tmp_path):
    """THE DB SETTLE SHAPE: opencode streams by UPDATEing part rows in place, so an in-flight
    assistant message has no `time.completed` and its text part no `time.end` — the tail is
    NOT done, no matter how many quiet ticks pass while the marker keeps moving. The message
    seals (`time.completed` lands), the tail settles, the WHOLE streamed text lands at once —
    never a partial the next flush rewrites (kimi's forbidden shape, impossible here because
    the unsealed message is never settled mid-stream)."""
    path = bind(tmp_path)
    ledger_user("tell me a story")
    u = add_user(path, SESSION, "tell me a story")
    a = add_assistant(path, SESSION, u, ["Chapter one, still streaming…"],
                      finish=None, completed=False)
    for _ in range(3):
        pc.tick([_pane()])
    assert chat_text(chatdir).count("- assistant") == 0, "an in-flight tail must not settle"
    pid = message_part_ids(path, a)[1]           # [step-start, text, step-finish]
    rewrite_part_text(path, pid, "Chapter one, streaming further… SECRET-PARTIAL")
    pc.tick([_pane()])
    assert chat_text(chatdir).count("- assistant") == 0, "still in flight, still unsettled"
    mark_completed(path, a)
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1
    assert "Chapter one, streaming further… SECRET-PARTIAL" in text, \
        "the FINAL streamed text lands, whole — the early partial is not what was kept"


def test_a_tool_calls_tail_is_mid_loop(chatdir, tmp_path):
    """A SEALED assistant message with `finish == "tool-calls"` goes ON to call tools (5,614
    measured) — narration before the call is not an ending (qwen's rule), so the tail is not
    done even with visible text on it."""
    path = bind(tmp_path)
    ledger_user("do the thing")
    u = add_user(path, SESSION, "do the thing")
    add_assistant(path, SESSION, u, ["Starting."], finish="tool-calls",
                  tool=("bash", {"command": "ls /tmp/x"}))
    # The tail is still not DONE — but since 2026-10-02 a SEALED message's text is shown as it
    # lands (`tail_streams` + `stream_final`): final text, open turn, one section throughout.
    pc.tick([_pane()])
    early = chat_text(chatdir)
    assert early.count("- assistant") == 1 and "Starting." in early
    assert "ls /tmp/x" not in early, "a tool call is never conversation"
    assert "last_provider_turn_recorded" not in psr.lookup(PANE), "not a finished reply yet"
    pc.tick([_pane()])
    pc.tick([_pane()])
    assert chat_text(chatdir) == early, "idle ticks on an open turn rewrite nothing"
    add_assistant(path, SESSION, u, ["Finished cleanly."])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1
    assert "Starting." in text and "Finished cleanly." in text


def test_an_interrupted_turn_still_lands_via_the_stall_door(chatdir, tmp_path):
    """opencode writes NO close record for an interrupted turn — the crashed/interrupted shape
    measured live is `time.completed` NEVER landing (10 of 6,373 assistant messages). The
    generic stall release is the only door such a partial has: claude/codex/qwen/grok's
    position, the opposite of kimi's always-closing wire."""
    assert pa.OPENCODE.tail_stall_settles is True
    path = bind(tmp_path)
    ledger_user("go")
    u = add_user(path, SESSION, "go")
    add_assistant(path, SESSION, u, ["Half an answer, then Esc."], finish=None,
                  completed=False)
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])
    assert "Half an answer, then Esc." in chat_text(chatdir)


def test_a_reply_growing_after_settle_stays_ONE_reply(chatdir, tmp_path):
    """The extend door, opencode's growth shape: a settled turn's reply resumes in a NEW
    assistant message (the agent loop's next iteration — within-message growth is streaming,
    and streaming moves the quiet marker, so it can never read as settled). The SAME section
    extends rather than appending a second one."""
    path = bind(tmp_path)
    ledger_user("story please")
    u = add_user(path, SESSION, "story please")
    add_assistant(path, SESSION, u, ["Chapter one."])
    tick2()
    assert chat_text(chatdir).count("- assistant") == 1
    add_assistant(path, SESSION, u, ["Chapter two."], finish="tool-calls",
                  tool=("read", {"filePath": "/tmp/x/notes.txt"}))
    add_assistant(path, SESSION, u, ["Chapter three."])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "the grown turn must stay ONE reply"
    assert "Chapter one." in text and "Chapter three." in text
    assert text.count("[provider_opencode#0]") == 1


# ------------------------------------------------------- THE DB REWRITE GATE (the card's own)

def test_a_sealed_message_edited_under_the_cursor_stops_writes(chatdir, tmp_path):
    """THE CARD'S PRESCRIPTION: SQLite is not append-only, so the cursor is (message id,
    content digest) per CONSUMED message — and any already-consumed message whose digest
    changes STOPS the lane. What was written stays; the payload says why."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    u = add_user(path, SESSION, "one")
    a = add_assistant(path, SESSION, u, ["a perfectly fine reply, long enough to notice"])
    tick2()
    assert "perfectly fine reply" in chat_text(chatdir)
    pid = message_part_ids(path, a)[1]
    rewrite_part_text(path, pid, "REWRITTEN-UNDER-THE-CURSOR")
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("store_rewritten_under_cursor:digest:")
    assert rec_["effective_source"] == "provider", "written turns remain the Conversation"
    assert "REWRITTEN-UNDER-THE-CURSOR" not in chat_text(chatdir)


def test_a_sealed_message_vanishing_stops_writes(chatdir, tmp_path):
    """opencode's undo (`session.revert`) rewrites history by DELETING messages. A consumed
    message that vanishes is the same class of fact as one whose digest changed: STOP."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    u = add_user(path, SESSION, "one")
    a = add_assistant(path, SESSION, u, ["a reply about to be undone"])
    tick2()
    assert "about to be undone" in chat_text(chatdir)
    delete_message(path, a)
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("store_rewritten_under_cursor:vanished:")


def test_streaming_updates_before_sealing_do_NOT_trip_the_gate(chatdir, tmp_path):
    """THE GATE'S HONEST LIMIT, PINNED: an IN-FLIGHT message is not consumed, so its content
    legitimately changes between ticks (48,609 `message.part.updated.1` events measured in the
    live store). The seal gate stays quiet through the stream; the reply writes on completion;
    and the seal taken THEN is what any later edit breaks."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("zero")
    u0 = add_user(path, SESSION, "zero")
    add_assistant(path, SESSION, u0, ["already written"])
    ledger_user("two")
    u = add_user(path, SESSION, "two")
    a = add_assistant(path, SESSION, u, ["stream frame 1"], finish=None, completed=False)
    tick2()
    assert "already written" in chat_text(chatdir)
    pid = message_part_ids(path, a)[1]
    rewrite_part_text(path, pid, "stream frame 2 — longer")
    pc.tick([_pane()])
    rewrite_part_text(path, pid, "stream frame 3 — longer still")
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert not rec_["health"]["stopped"], "pre-seal streaming tripped the rewrite gate"
    mark_completed(path, a)
    tick2()
    assert "stream frame 3 — longer still" in chat_text(chatdir)
    rewrite_part_text(path, pid, "RETROACTIVE EDIT")
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True, "the post-seal edit is exactly what must stop us"
    assert rec_["health"]["diagnostic"].startswith("store_rewritten_under_cursor:digest:")


def test_the_rewrite_gate_also_fires_BEFORE_the_first_reply(chatdir, tmp_path):
    """Same evidence, the other door: before the first written reply a rewrite is a BINDING
    failure — permanent, visible screen fallback — not a health stop."""
    path = bind(tmp_path)
    # No ledger turn yet: since 2026-10-02 a sealed message of an ALIGNED open turn is written
    # on the first tick (`tail_streams`), which would make this the health-stop door. The
    # unowned turn is the state that is still "sealed, nothing written".
    u = add_user(path, SESSION, "one")
    a = add_assistant(path, SESSION, u, ["the reply"])
    pc.tick([_pane()])                            # seals taken, nothing written
    assert chat_text(chatdir).count("- assistant") == 0
    pid = message_part_ids(path, a)[1]
    rewrite_part_text(path, pid, "REWRITTEN")
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"].startswith("store_rewritten_under_cursor:digest:")


def test_an_unsealed_message_vanishing_is_NOT_a_rewrite(chatdir, tmp_path):
    """The gate's other honest limit: an in-flight message the store drops mid-stream (an
    aborted turn) was never consumed, so nothing was rewritten — the lane simply holds, and
    the already-written turn stays."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("zero")
    u0 = add_user(path, SESSION, "zero")
    add_assistant(path, SESSION, u0, ["already written"])
    tick2()
    ledger_user("two")
    u = add_user(path, SESSION, "two")
    a = add_assistant(path, SESSION, u, ["aborted mid-frame"], finish=None, completed=False)
    pc.tick([_pane()])
    delete_message(path, a)
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert not rec_["health"]["stopped"]
    assert "already written" in chat_text(chatdir)


# ------------------------------------------------------------------ fallback + format health

def test_an_assistant_message_without_parentID_is_fail_closed(chatdir, tmp_path):
    """parentID is 6,373/6,373 — the one-hop chain the grouper walks. A self-update dropping
    it is exactly as unbindable as a wrong one (claude's fail-closed rule, on the DB's field)."""
    path = bind(tmp_path)
    ledger_user("hi")
    u = add_user(path, SESSION, "hi")
    a = add_assistant(path, SESSION, u, ["MUST-NOT-STORE"])
    con = sqlite3.connect(str(path))
    with con:
        data = json.loads(con.execute("SELECT data FROM message WHERE id=?",
                                      (a,)).fetchone()[0])
        del data["parentID"]
        con.execute("UPDATE message SET data=? WHERE id=?", (json.dumps(data), a))
    con.close()
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:parentID"
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_unknown_part_types_past_the_threshold_stop_writes(chatdir, tmp_path):
    """The format-drift gate: the part-type census is text/reasoning/tool/step-start/
    step-finish/patch/file/compaction — a flood of novel part types freezes the lane instead
    of being parsed past (opencode self-updates; one novel sidecar must not, so the threshold
    is the shared 5-and-10%)."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    u = add_user(path, SESSION, "one")
    add_assistant(path, SESSION, u, ["kept reply"])
    tick2()
    assert "kept reply" in chat_text(chatdir)
    a = add_assistant(path, SESSION, u, ["MUST-NOT-STORE"])
    con = sqlite3.connect(str(path))
    with con:
        for i in range(10):
            created = _now()
            con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                        (_nid("prt"), a, SESSION, created, created,
                         json.dumps({"type": f"wormhole_{i}", "payload": {}})))
    con.close()
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("unknown_record_types")
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_a_session_id_mismatch_is_fail_closed():
    """The reader filters by the bound session id, so a mismatched row reaching the gate means
    a READER defect — fail closed, never guess (the gate's second defence, unit-pinned)."""
    rec = {"id": "msg_1", "session_id": "ses_OTHER", "time_created": 1,
           "data": {"role": "user", "time": {"created": 1}}, "parts": []}
    assert pa.format_health_opencode([rec], "ses_BOUND") == \
        "session_id_mismatch:ses_OTHER!=ses_BOUND"
    assert pa.format_health_opencode([rec], "") == "", "no bound id, no mismatch check"


def test_a_malformed_ROW_is_a_binding_failure(chatdir, tmp_path):
    """The DB's strictness, pinned: SQLite commits whole transactions, so there is no
    half-written row to tolerate — a row whose `data` does not parse is a COMPLETE record this
    build cannot read (the JSONL lane's malformed-line door, one store over)."""
    path = bind(tmp_path)
    ledger_user("hi")
    u = add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, u, ["MUST-NOT-STORE"])
    con = sqlite3.connect(str(path))
    with con:
        created = _now()
        con.execute("INSERT INTO message VALUES (?,?,?,?,?)",
                    ("msg_badjson", SESSION, created, created, "{not-json"))
    con.close()
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "malformed_row:message:msg_badjson"
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


# ------------------------------------------------------------------ the reader's own contract

def test_the_writer_path_never_reads_the_whole_store(tmp_path):
    """One DB holds EVERY session, so the per-tick reader REFUSES to run without the bound
    session id — an unfiltered read would be the whole 247 MB store as one 'session' (codex's
    history.jsonl trap, one table over)."""
    path = make_db(tmp_path / "opencode.db")
    add_session(path, "ses_a")
    add_session(path, "ses_b")
    add_user(path, "ses_a", "prompt from a")
    add_user(path, "ses_b", "prompt from b")
    records, diagnostic, marker = pa.read_transcript_opencode(str(path), "")
    assert records == [] and diagnostic == "", "no session id: the wait door, not the store"
    records, diagnostic, marker = pa.read_transcript_opencode(str(path), "ses_a")
    assert diagnostic == ""
    assert [r["session_id"] for r in records] == ["ses_a"]
    assert marker > 0


def test_the_reader_is_strict_and_read_only(tmp_path):
    """`read_opencode_session` opens `mode=ro` + query_only: the pattern the research measured
    safe under concurrency, and this lane never holds a write lock. A row that does not parse
    is reported BY NAME; a store that cannot be opened is 'no records yet', never a verdict."""
    path = make_db(tmp_path / "opencode.db")
    add_session(path, "ses_a")
    u = add_user(path, "ses_a", "hi")
    records, diagnostic = vendor_ingest.read_opencode_session(str(path), "ses_a")
    assert diagnostic == "" and len(records) == 1 and records[0]["id"] == u
    records, diagnostic = vendor_ingest.read_opencode_session(str(tmp_path / "gone.db"), "ses_a")
    assert records == [] and diagnostic == ""
    con = sqlite3.connect(str(path))
    with con:
        con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                    ("prt_bad", u, "ses_a", _now(), _now(), "not json"))
    con.close()
    records, diagnostic = vendor_ingest.read_opencode_session(str(path), "ses_a")
    assert records == [] and diagnostic == "malformed_row:part:prt_bad"
    # read-only means read-only: the store rejects a write through this door
    ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("INSERT INTO message VALUES ('x','y',1,1,'{}')")
    ro.close()


def test_the_candidates_are_the_DBs_own_narrowing(tmp_path):
    """The binder's candidate set, narrowed by the store itself: subagent sessions
    (`parent_id` — 7 measured) are out by construction; `directory` mismatches and pre-window
    sessions are out when the caller narrows; synthetic-only sessions yield NO prompts (the
    typed door at the extractor — there is nothing flattened to disagree with). In-scope and
    UNREADABLE sessions come back named in the second list — uncertainty, never absence."""
    path = make_db(tmp_path / "opencode.db")
    add_session(path, "ses_live", directory="/tmp/x")
    add_user(path, "ses_live", "the real prompt")
    add_session(path, "ses_sub", directory="/tmp/x", parent_id="ses_live")
    add_user(path, "ses_sub", "a subagent's prompt, never a candidate")
    add_session(path, "ses_elsewhere", directory="/elsewhere")
    add_user(path, "ses_elsewhere", "someone else's prompt")
    add_session(path, "ses_machine", directory="/tmp/x")
    add_user(path, "ses_machine", "compacted context blob", synthetic=True, compaction=True)
    found, unreadable = vendor_ingest.opencode_session_candidates(str(path), cwd="/tmp/x")
    assert set(found) == {"ses_live"}, "subagent, wrong-cwd and machine-only sessions are out"
    assert found["ses_live"] == ["the real prompt"]
    assert unreadable == [], "nothing unreadable in this fixture"
    everywhere, bad_everywhere = vendor_ingest.opencode_session_candidates(str(path))
    assert set(everywhere) == {"ses_live", "ses_elsewhere"}, \
        "un-narrowed: still never the subagent, never the machine session"
    assert bad_everywhere == []
    old, bad_old = vendor_ingest.opencode_session_candidates(str(path), cwd="/tmp/x",
                                                             since_ms=_TIME["t"] + 60_000)
    assert old == {} and bad_old == [], "the pane-lifetime window excludes what the pane outdates"


def test_an_in_scope_unreadable_session_is_reported_as_uncertainty(tmp_path):
    """The extractor's half of the audit's false-BOUND fix: a session INSIDE the narrowing
    (same cwd, inside the window, no parent) whose committed rows do not parse is NOT a
    candidate and NOT silence — its id comes back in the unreadable list, and the readable
    same-prompt competitor beside it changes nothing."""
    path = make_db(tmp_path / "opencode.db")
    add_session(path, "ses_true_but_unreadable", directory="/tmp/x")
    u = add_user(path, "ses_true_but_unreadable", "hi")
    add_session(path, "ses_other_readable", directory="/tmp/x")
    add_user(path, "ses_other_readable", "hi")
    con = sqlite3.connect(str(path))
    with con:        # a COMPLETE, committed row this build cannot read (strict door's shape)
        con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                    ("prt_bad", u, "ses_true_but_unreadable", _now(), _now(), "not json"))
    con.close()
    found, unreadable = vendor_ingest.opencode_session_candidates(str(path), cwd="/tmp/x")
    assert set(found) == {"ses_other_readable"}, "the readable competitor is still a candidate"
    assert unreadable == ["ses_true_but_unreadable"], \
        "the unreadable in-scope session is carried as uncertainty, never dropped"
    # out of scope = out of the uncertainty list too: the window and cwd still narrow first
    old, bad_old = vendor_ingest.opencode_session_candidates(
        str(path), cwd="/tmp/x", since_ms=_TIME["t"] + 60_000)
    assert old == {} and bad_old == []


def test_the_gate_limits_live_in_the_module_docstring():
    """The card's exact requirement (rework #1, finding 2): what the DB seal gate CAN and
    CANNOT detect is said in `provider_adapters`' MODULE DOCSTRING — not only in a section
    comment a reader must already know to look for."""
    doc = pa.__doc__ or ""
    for needle in ("CAN detect", "CANNOT detect", "whole-DB swap", "seal",
                   "IN-FLIGHT"):
        assert needle in doc, f"the module docstring must carry the gate's limits: {needle!r}"


# --------------------------------------------------------------- discovery: the card's order

def test_fd_discovery_binds_the_store_and_the_ledger_names_the_session(chatdir, tmp_path, monkeypatch):
    """THE CARD'S ORDER, opencode's shape: open-fd discovery FIRST — the pane's process tree
    holds `opencode.db` open continuously (measured live), and that fd names the STORE, never
    the session (one DB holds every session). The session inside it is the ledger prompt
    binder's call, over the store's own narrowed rows. The verdict is durable, and the lane
    reads from the next tick."""
    bind_pending()
    path = make_db(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    add_session(path, SESSION)
    u = add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, u, ["hello there"])
    ledger_user("hi")
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": [str(path)]})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd+ledger"}
    rec_ = psr.lookup(PANE)
    # the registry persists the ~-collapsed form (`~/` + forward slashes) whenever the file sits
    # under the home — always on Windows CI, whose tmp_path is under %USERPROFILE%
    assert rec_["transcript_path"] == pa._tilde(str(path))
    assert rec_["session_uuid"] == SESSION
    assert rec_["binding"] == "fd+ledger" and rec_["bound_at"]
    tick2()                                    # bound lane: read, settle, write
    text = chat_text(chatdir)
    assert "hello there" in text
    assert "[provider_opencode#0]" in text


def test_fd_discovery_separates_two_sessions_by_the_ledger_or_refuses(chatdir, tmp_path, monkeypatch):
    """Two windowed sessions in ONE held store: never guess, never newest — the prompts
    decide. Separable → bound. A genuine tie (this system's own `hi` protocol, twice) →
    permanent visible screen."""
    bind_pending()
    path = make_db(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    a_session, b_session = "ses_a00000000000000000000001", "ses_b00000000000000000000002"
    add_session(path, a_session)
    add_user(path, a_session, "hi")
    add_user(path, a_session, "tell me a story")
    add_session(path, b_session)
    add_user(path, b_session, "hi")
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": [str(path)]})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi", "tell me a story"),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd+ledger"}
    assert psr.lookup(PANE)["session_uuid"] == a_session

    # A genuine tie waits for a later distinctive prompt while the binding window is open, then
    # is REFUSED visibly at the timeout rather than guessed.
    bind_pending("p2opkf00d155b")
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    report = pc.tick([_pane("p2opkf00d155b")])
    assert report["p2opkf00d155b"] == {"waiting": "ambiguous"}
    pending = psr.lookup("p2opkf00d155b")
    pending["minted_at"] = "2026-08-14T08:00:00+03:00"
    psr.record_spawn("p2opkf00d155b", pending)
    report = pc.tick([_pane("p2opkf00d155b")])
    assert report["p2opkf00d155b"] == {"failed": "fd_bind:ambiguous"}
    rec2 = psr.lookup("p2opkf00d155b")
    assert rec2["effective_source"] == "screen"
    assert rec2["fallback_reason"] == "fd_bind:ambiguous"
    assert rec2["requested_source"] == "provider"
    assert rec2["transcript_path"] == "" and rec2["session_uuid"] == "", "nothing was guessed"


def test_fd_discovery_waits_past_spawn_timeout_for_a_first_usable_key(chatdir, tmp_path, monkeypatch):
    """The fd names only the store; an idle pane waits even after its old spawn timeout."""
    bind_pending()
    path = make_db(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    add_session(path, SESSION)
    add_user(path, SESSION, "hi")
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": [str(path)]})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_usable_prompts_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider", "waiting, never bound on fd evidence alone"
    assert rec_["transcript_path"] == ""
    rec_["minted_at"] = "2026-08-14T08:00:00+03:00"   # age it past the bind timeout
    psr.record_spawn(PANE, rec_)
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_usable_prompts_yet"}
    assert psr.lookup(PANE)["effective_source"] == "provider"
    assert psr.lookup(PANE)["fallback_reason"] == ""


def test_fd_discovery_waits_while_no_store_is_held(chatdir, tmp_path, monkeypatch):
    """Zero held DBs is a real state, not a verdict (the pane's CLI has not started, or has
    exited): before the timeout the pane simply waits, screen-demoted, nothing fallen back."""
    bind_pending()
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": []})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_store_evidence_held_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider"
    assert rec_["transcript_path"] == ""


def test_fd_discovery_waits_when_proc_is_unreadable(chatdir, tmp_path, monkeypatch):
    bind_pending()
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: None)
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "proc_unreadable"}
    assert psr.lookup(PANE)["effective_source"] == "provider"


def test_ledger_fallback_binds_at_the_timeout_when_nothing_is_held(chatdir, tmp_path, monkeypatch):
    """THE FALLBACK PATH: fd enumeration kept finding nothing for the whole bind window, so
    the ledger binder decides over the default store's sessions written inside this pane's
    lifetime — narrowed by the session rows' own directory and time_created."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")       # ancient: past the bind timeout
    path = make_db(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    add_session(path, SESSION)
    u = add_user(path, SESSION, "a quite distinctive typed prompt")
    add_assistant(path, SESSION, u, ["bound late, honestly"])
    ledger_user("a quite distinctive typed prompt")
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": []})
    monkeypatch.setattr(pa, "_default_opencode_db", lambda: str(path))
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(
                            sends=("a quite distinctive typed prompt",), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "ledger"}
    assert psr.lookup(PANE)["session_uuid"] == SESSION


def test_ledger_fallback_refuses_a_tie_and_never_picks_the_newest(chatdir, tmp_path, monkeypatch):
    """AMBIGUOUS at the timeout is a PERMANENT, VISIBLE screen fallback — the binder's
    measured refusal, not a guess at the most recent session. Same-cwd sessions with
    overlapping lifetimes are the card's named ambiguity, and a shared store manufactures
    them."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = make_db(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    for sess in ("ses_a00000000000000000000001", "ses_b00000000000000000000002"):
        add_session(path, sess)
        add_user(path, sess, "hi")
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": []})
    monkeypatch.setattr(pa, "_default_opencode_db", lambda: str(path))
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "ledger_bind:ambiguous"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "ledger_bind:ambiguous"
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == "", "nothing was guessed"


def test_an_unreadable_in_scope_session_blocks_binding_and_never_manufactures_uniqueness(
        chatdir, tmp_path, monkeypatch):
    """THE AUDIT'S REPRO (rework #1, finding 1): two sessions in the same cwd inside the pane's
    window, BOTH carrying the ledger's `hi` prompt — but the true one's committed rows do not
    parse. Before the fix the unreadable one was silently dropped and the readable competitor
    was BOUND on manufactured uniqueness. Now the unreadable in-scope session is binding
    uncertainty: the pane WAITS while the window is open, and the timeout makes it a
    permanent, VISIBLE fallback — never a bind past unreadable evidence."""
    bind_pending()
    path = make_db(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    add_session(path, "ses_true_but_unreadable", directory="/tmp/x")
    u = add_user(path, "ses_true_but_unreadable", "hi")
    add_assistant(path, "ses_true_but_unreadable", u, ["MUST-NOT-LEAK"])
    add_session(path, "ses_other_readable", directory="/tmp/x")
    u2 = add_user(path, "ses_other_readable", "hi")
    add_assistant(path, "ses_other_readable", u2, ["the competitor's reply"])
    con = sqlite3.connect(str(path))
    with con:
        con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                    ("prt_bad", u, "ses_true_but_unreadable", _now(), _now(), "not json"))
    con.close()
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": [str(path)]})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "session_unreadable:ses_true_but"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider", "waiting — never bound past the uncertainty"
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == ""
    rec_["minted_at"] = "2026-08-14T08:00:00+03:00"   # age it past the bind timeout
    psr.record_spawn(PANE, rec_)
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "fd_bind:session_unreadable:ses_true_but"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen", "terminal uncertainty is a VISIBLE fallback"
    assert rec_["fallback_reason"] == "fd_bind:session_unreadable:ses_true_but"
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == "", "nothing was guessed"
    assert "MUST-NOT-LEAK" not in chat_text(chatdir) and "competitor" not in chat_text(chatdir)


def test_a_session_id_held_by_three_stores_is_permanently_ambiguous(chatdir, tmp_path, monkeypatch):
    """THE AUDIT'S REPRO (rework #2): the duplicate-id door was PARITY-based — the second held
    store removed the ambiguous id, but a THIRD re-added it, so three stores naming one
    session id produced a confident BOUND to the third path. Multiplicity is now permanent:
    an id advertised by more than one held store is never bound, from any path, and blocks
    the decision — wait while the window is open, visible fallback at the timeout."""
    bind_pending()
    dbs = []
    for name in ("db1", "db2", "db3"):
        path = make_db(tmp_path / name / ".local" / "share" / "opencode" / "opencode.db")
        add_session(path, "ses_same000000000000000001", directory="/tmp/x")
        add_user(path, "ses_same000000000000000001", "hi")
        dbs.append(str(path))
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": dbs})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "ambiguous_store_multiplicity:ses_same0000"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider" and rec_["session_uuid"] == ""
    rec_["minted_at"] = "2026-08-14T08:00:00+03:00"   # age it past the bind timeout
    psr.record_spawn(PANE, rec_)
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "fd_bind:ambiguous_store_multiplicity:ses_same0000"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen", "permanent ambiguity is a VISIBLE fallback"
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == "", \
        "never bound — not to /db3, not to any path"


def test_a_pane_never_typed_into_stays_pending_past_the_old_spawn_timeout(chatdir, tmp_path, monkeypatch):
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": []})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_store_evidence_held_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider" and rec_["binding_pending_reason"]


def test_a_machine_only_session_is_never_a_candidate_end_to_end(chatdir, tmp_path, monkeypatch):
    """A session whose only user message is opencode's TYPED machine traffic (a synthetic
    compaction re-injection) yields NO binder prompts — the typed door at the candidates
    extractor. The binder gets no key from it: UNBINDABLE, permanent and visible, and the
    machine reply is never written."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = make_db(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    add_session(path, SESSION)
    m = add_user(path, SESSION, "compacted context blob", synthetic=True, compaction=True)
    add_assistant(path, SESSION, m, ["SECRET-MACHINE-REPLY"])
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": []})
    monkeypatch.setattr(pa, "_default_opencode_db", lambda: str(path))
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(
                            sends=("compacted context blob",), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "ledger_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["transcript_path"] == "" and rec_["session_uuid"] == ""
    assert "SECRET-MACHINE-REPLY" not in chat_text(chatdir)


def test_discover_opencode_binding_doors_directly(tmp_path, monkeypatch):
    """The seam, pinned without the coordinator: a held store + a matching ledger key binds
    (fd+ledger); the same evidence past the timeout with an empty key is the terminal
    fallback; no evidence pre-timeout waits."""
    path = make_db(tmp_path / "opencode.db")
    add_session(path, SESSION)
    add_user(path, SESSION, "hi")
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": [str(path)]})
    pane = {"pane_id": "probe", "pid": 1, "cwd": "/tmp/x"}
    record = {"minted_at": "2026-08-14T00:00:00+03:00", "cwd": "/tmp/x"}
    out = pa.discover_opencode_binding(pane, record, age_s=60, timeout_s=120)
    assert out["bind"]["session_uuid"] == SESSION and out["bind"]["via"] == "fd+ledger"

    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(), since=1718524530.0))
    assert pa.discover_opencode_binding(pane, record, age_s=60, timeout_s=120) == \
        {"wait": "no_usable_prompts_yet"}
    assert pa.discover_opencode_binding(pane, record, age_s=121, timeout_s=120) == \
        {"fallback": "fd_bind:unbindable"}

    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": []})
    assert pa.discover_opencode_binding(pane, record, age_s=60, timeout_s=120) == \
        {"wait": "no_store_evidence_held_yet"}
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: None)
    assert pa.discover_opencode_binding(pane, record, age_s=60, timeout_s=120) == \
        {"wait": "proc_unreadable"}


def test_usable_ledger_waits_for_not_yet_materialized_opencode_candidate(
        tmp_path, monkeypatch):
    """Regression for delayed first traffic after a long idle.

    The accepted turn opens a fresh 120-second window, but opencode can commit its input-ledger
    event before the session row is visible in the held DB. The real binder sees a usable key plus
    zero candidates and returns UNBINDABLE. At ``final=False`` that is a retryable store race, not
    a same-sweep permanent fallback; once the row appears, the same adapter binds it.
    """
    path = make_db(tmp_path / "opencode.db")
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": [str(path)]})
    pane = {"pane_id": "delayed-row", "pid": 1, "cwd": "/tmp/x"}
    record = {"cwd": "/tmp/x"}

    assert pa.discover_opencode_binding(pane, record, age_s=0, timeout_s=120) == \
        {"wait": "unbindable"}

    add_session(path, SESSION)
    add_user(path, SESSION, "hi")
    outcome = pa.discover_opencode_binding(pane, record, age_s=1, timeout_s=120)
    assert outcome["bind"]["session_uuid"] == SESSION
    assert outcome["bind"]["via"] == "fd+ledger"

    still_empty = make_db(tmp_path / "still-empty.db")
    monkeypatch.setattr(pa, "opencode_session_fds",
                        lambda pid: {"dbs": [str(still_empty)]})
    assert pa.discover_opencode_binding(pane, record, age_s=120, timeout_s=120) == \
        {"fallback": "fd_bind:unbindable"}


# ---------------------------------------------- orchestrator-driven panes bind by WINDOW
# A crew/train pane's prompts are orchestrator sends: no ledger event, so no key for the
# prompt binder, and the binding window never opens. Live 2026-10-02 (run 2026-10-02_0006):
# three opencode panes waited `no_usable_prompts_yet` until retired; three empty chats.

def _orch_record(minted_ms):
    return {"minted_epoch": minted_ms / 1000, "cwd": "/tmp/x", "cli": "opencode",
            "prompt_authority": "orchestrator"}


def _no_ledger(monkeypatch, path):
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(), since=None))
    monkeypatch.setattr(pa, "opencode_session_fds", lambda pid: {"dbs": [str(path)]})


def test_orchestrator_pane_binds_the_one_session_in_its_cwd_and_lifetime(chatdir, tmp_path, monkeypatch):
    path = make_db(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    t0 = _now()
    add_session(path, "ses_before", created=t0 - 600_000)            # an earlier role's session
    add_user(path, "ses_before", "an earlier brief")
    add_session(path, "ses_elsewhere", directory="/tmp/other", created=t0 + 5_000)
    add_user(path, "ses_elsewhere", "another folder's brief")
    _no_ledger(monkeypatch, path)
    pane = {"pane_id": "probe", "pid": 1, "cwd": "/tmp/x"}
    assert pa.discover_opencode_binding(pane, _orch_record(t0), age_s=0, timeout_s=120) == \
        {"wait": "orchestrator_window_empty"}
    add_session(path, SESSION, created=t0 + 60_000)
    add_user(path, SESSION, "You have joined coding session X as the coder.")
    out = pa.discover_opencode_binding(pane, _orch_record(t0), age_s=0, timeout_s=120)
    assert out["bind"]["session_uuid"] == SESSION and out["bind"]["via"] == "fd+ledger+window"


def test_orchestrator_pane_never_takes_a_session_another_pane_claimed(chatdir, tmp_path, monkeypatch):
    path = make_db(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    t0 = _now()
    add_session(path, "ses_sibling", created=t0 + 10_000)
    add_user(path, "ses_sibling", "auditor brief")
    add_session(path, SESSION, created=t0 + 20_000)
    add_user(path, SESSION, "supervisor brief")
    _no_ledger(monkeypatch, path)
    pane = {"pane_id": "probe", "pid": 1, "cwd": "/tmp/x"}
    assert pa.discover_opencode_binding(pane, _orch_record(t0), age_s=0, timeout_s=120) == \
        {"wait": "orchestrator_window_ambiguous:2"}
    psr.record_spawn("sibling-pane", {"cli": "opencode", "session_uuid": "ses_sibling",
                                      "effective_source": "provider", "cwd": "/tmp/x"})
    out = pa.discover_opencode_binding(pane, _orch_record(t0), age_s=0, timeout_s=120)
    assert out["bind"]["session_uuid"] == SESSION


def test_a_plain_pane_with_no_ledger_key_still_waits_for_one(chatdir, tmp_path, monkeypatch):
    """The `+` button's rule is untouched: no flag, no window binding."""
    path = make_db(tmp_path / ".local" / "share" / "opencode" / "opencode.db")
    t0 = _now()
    add_session(path, SESSION, created=t0 + 1_000)
    add_user(path, SESSION, "a brief")
    _no_ledger(monkeypatch, path)
    record = dict(_orch_record(t0)); record.pop("prompt_authority")
    pane = {"pane_id": "probe", "pid": 1, "cwd": "/tmp/x"}
    assert pa.discover_opencode_binding(pane, record, age_s=0, timeout_s=120) == \
        {"wait": "no_usable_prompts_yet"}


def test_an_IN_FLIGHT_message_is_never_streamed_only_sealed_ones(chatdir, tmp_path):
    """opencode streams by UPDATEing the open message's part rows in place; showing that text
    early would then trip the rewrite gate. Only the leading run of SEALED messages is written
    while the turn is open."""
    path = bind(tmp_path)
    ledger_user("go")
    u = add_user(path, SESSION, "go")
    add_assistant(path, SESSION, u, ["Step one done."], finish="tool-calls",
                  tool=("bash", {"command": "true"}))
    add_assistant(path, SESSION, u, ["half a sent"], completed=False, finish=None)
    pc.tick([_pane()])
    text = chat_text(chatdir)
    assert "Step one done." in text and "half a sent" not in text
    pc.tick([_pane()])
    assert "half a sent" not in chat_text(chatdir)
    assert psr.lookup(PANE)["effective_source"] == "provider"
    assert not (psr.lookup(PANE).get("health") or {}).get("stopped")
