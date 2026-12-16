"""The hermes provider lane — the 2026-08-15 card, over a SYNTHETIC fixture SQLite DB.

FIXTURES, NOT REAL STORES. The fixture DB carries the measured v0.16.0 schema (flat typed
`messages`/`sessions` columns — Phase-0 census in `vendor_hermes`' docstring and the run's coder
notes) and every byte of CONTENT is invented — the operator's 130 MB store stays out of Git
history entirely, by standing rule.

WHAT IS DELIBERATELY ABSENT vs the five prompt-bound lanes: the ledger prompt binder. hermes'
session rows carry the pane's launch cwd and a first-turn `started_at`, so binding is the
store's own narrowing (the card: "cwd + started_at make binding tractable without prompts") —
plus the claimed exclusion (a session durably bound to another pane is not a candidate), which
the discovery tests pin. The ledger still gates the WRITER (alignment), exactly as every lane.
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from observatory import actions, config
from chat_history import provider_adapters as pa
from chat_history import provider_coordinator as pc
from chat_history import provider_session_registry as psr
from chat_history import store
from chat_history import timekeeper
from chat_history import vendor_ingest

SESSION = "20260815_101500_ab12cd"
PANE = "he3nf00d154aa"


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "pane_logs" / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    store._DEDUP_CACHE.clear()
    pc._DIVERGENCE_WARNED.clear()
    pc._FD_REVERIFIED.clear()
    pa._HERMES_CHAIN_NOTE.clear()
    yield d
    store._DEDUP_CACHE.clear()
    pc._DIVERGENCE_WARNED.clear()
    pc._FD_REVERIFIED.clear()
    pa._HERMES_CHAIN_NOTE.clear()


def _pane(pane_id=PANE, pid=4242):
    # FIXED start stamps: the store's pane identity key reads them, so two calls must yield the
    # same identity (a time.time() here made every call a new pane and the ledger lookup missed).
    return {"pane_id": pane_id, "addr": pane_id, "pid": pid,
            "process_start_time": 1718524530.0, "created_at": 1718524530.0,
            "runtime": "hermes", "command": "hermes", "cwd": "/tmp/x"}


# ----------------------------------------------------------------------- the fixture store

#: The measured v0.16.0 schema (both conversation tables), verbatim column names.
_SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, user_id TEXT, model TEXT, model_config TEXT,
    system_prompt TEXT, parent_session_id TEXT, started_at REAL NOT NULL, ended_at REAL,
    end_reason TEXT, message_count INTEGER DEFAULT 0, tool_call_count INTEGER DEFAULT 0,
    input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0, cache_write_tokens INTEGER DEFAULT 0,
    reasoning_tokens INTEGER DEFAULT 0, billing_provider TEXT, billing_base_url TEXT,
    billing_mode TEXT, estimated_cost_usd REAL, actual_cost_usd REAL, cost_status TEXT,
    cost_source TEXT, pricing_version TEXT, title TEXT, api_call_count INTEGER DEFAULT 0,
    cwd TEXT, handoff_state TEXT, handoff_platform TEXT, handoff_error TEXT,
    rewind_count INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
    content TEXT, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT,
    timestamp REAL NOT NULL, token_count INTEGER, finish_reason TEXT, reasoning TEXT,
    reasoning_content TEXT, reasoning_details TEXT, codex_reasoning_items TEXT,
    codex_message_items TEXT, platform_message_id TEXT, observed INTEGER DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1);
"""


def _now() -> float:
    """The fixture clock is the WALL clock: hermes' binding window is keyed on the pane record's
    `minted_at` (real time), so fixture `started_at` stamps must live in real time too."""
    return time.time()


def _iso(ts: float) -> str:
    """Epoch seconds -> the registry's local-ISO `minted_at` shape."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat()


def _iso_seconds(ts: float) -> str:
    """Epoch seconds -> the registry's DISPLAY stamp, whole seconds (`now_local_iso` truncates
    with `timespec="seconds"`) — the shape a real record's `minted_at` carries."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def make_db(path: Path) -> Path:
    """A fresh fixture store with the measured schema (the two conversation tables)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.executescript(_SCHEMA)
    con.commit()
    con.close()
    return path


def add_session(path: Path, sid=SESSION, *, cwd="/tmp/x", started=None, source="cli",
                parent=None, model="minimax/MiniMax-M3") -> str:
    """A session row in the measured shape. ``cwd`` is the row's own recorded launch directory
    (the binder's narrowing axis), ``started_at`` its first-turn creation stamp, and
    ``parent_session_id`` marks a subagent/compression child (never a candidate)."""
    started = started if started is not None else _now()
    con = sqlite3.connect(str(path))
    with con:
        con.execute(
            "INSERT INTO sessions (id, source, model, parent_session_id, started_at, cwd)"
            " VALUES (?,?,?,?,?,?)",
            (sid, source, model, parent, started, cwd))
    con.close()
    return sid


def _insert_message(path: Path, sid, role, *, content=None, tool_call_id=None, tool_calls=None,
                    tool_name=None, finish=None, reasoning=None, reasoning_content=None,
                    reasoning_details=None, observed=0, active=1) -> int:
    con = sqlite3.connect(str(path))
    with con:
        cur = con.execute(
            "INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls,"
            " tool_name, timestamp, finish_reason, reasoning, reasoning_content,"
            " reasoning_details, observed, active) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, role, content, tool_call_id,
             json.dumps(tool_calls) if tool_calls is not None else None, tool_name, _now(),
             finish, reasoning, reasoning_content,
             json.dumps(reasoning_details) if reasoning_details is not None else None,
             observed, active))
        mid = cur.lastrowid
    con.close()
    return mid


def add_user(path: Path, sid, text, *, observed=0, active=1, raw_content=None) -> int:
    """One user row — written complete in ONE INSERT, the store's own habit (append_message).
    ``observed=1`` is the gateway group-chatter flag; ``raw_content`` injects a pre-encoded
    body (the `\\x00json:` multimodal envelope door)."""
    return _insert_message(path, sid, "user", content=raw_content if raw_content is not None
                           else text, observed=observed, active=active)


def add_assistant(path: Path, sid, text, *, finish="stop", reasoning=None, tool_calls=None,
                  active=1) -> int:
    """One assistant row, complete at INSERT (hermes has no streaming row updates). ``finish``
    is hermes' own word: 'stop' ends a turn, 'tool_calls' goes on to call tools, None is the
    measured interrupted/legacy shape (4 live rows). ``reasoning`` fills all three reasoning
    columns, as measured (237 rows carry the plaintext thinking)."""
    details = ([{"signature": "sig", "thinking": reasoning}] if reasoning is not None else None)
    return _insert_message(path, sid, "assistant", content=text, finish=finish,
                           reasoning=reasoning, reasoning_content=reasoning,
                           reasoning_details=details, tool_calls=tool_calls, active=active)


def add_tool(path: Path, sid, name="terminal", *, call_id=None, content="SECRET-TOOL-OUTPUT",
             active=1) -> int:
    """One tool-result row — 6,292/6,292 measured carry the `tool_call_id` pairing key."""
    return _insert_message(path, sid, "tool", content=content, tool_name=name,
                           tool_call_id=call_id or f"call_{_now()}", active=active)


def add_session_meta(path: Path, sid) -> int:
    """The gateway's self-describing header row — its single live occurrence carries NULL
    content."""
    return _insert_message(path, sid, "session_meta")


def end_session(path: Path, sid, reason="compression") -> None:
    """hermes' own `end_session(sid, reason)` — the FIRST of the two writes its compression split
    makes (`agent/conversation_compression.py`); `cli_close` is the ordinary exit's reason."""
    con = sqlite3.connect(str(path))
    with con:
        con.execute("UPDATE sessions SET ended_at = ?, end_reason = ? WHERE id = ?",
                    (_now(), reason, sid))
    con.close()


def compress_to(path: Path, sid, child, *, source="cli") -> str:
    """hermes' COMPRESSION SPLIT, both writes, in its own order: end the session with
    `end_reason='compression'`, then create the continuation carrying `parent_session_id` — and
    NO cwd, exactly as `conversation_compression.create_session(...)` leaves it (which is why no
    binder can ever reach the child on its own)."""
    end_session(path, sid, "compression")
    add_session(path, child, cwd=None, parent=sid, source=source)
    return child


def rewind_from(path: Path, sid, target_id: int) -> None:
    """hermes' OWN rewind op (`rewind_to_message`): soft-delete every row with id >= the target
    (a user row) IN THIS SESSION, and bump the session's rewind_count."""
    con = sqlite3.connect(str(path))
    with con:
        con.execute("UPDATE messages SET active = 0 WHERE session_id = ? AND id >= ?",
                    (sid, target_id))
        con.execute("UPDATE sessions SET rewind_count = COALESCE(rewind_count, 0) + 1"
                    " WHERE id = ?", (sid,))
    con.close()


def edit_content(path: Path, mid: int, text: str) -> None:
    """An IN-PLACE content UPDATE — no hermes write path does this today (the only UPDATEs flip
    `active`); it is the manual-edit / future-format rewrite the seal gate exists to stop."""
    con = sqlite3.connect(str(path))
    with con:
        con.execute("UPDATE messages SET content = ? WHERE id = ?", (text, mid))
    con.close()


def delete_message(path: Path, mid: int) -> None:
    """History rewritten by deletion (the subagent cascade-delete's shape, or a manual edit)."""
    con = sqlite3.connect(str(path))
    with con:
        con.execute("DELETE FROM messages WHERE id = ?", (mid,))
    con.close()


# ----------------------------------------------------------------------- registry fixtures

def bind(tmp_path, pane_id=PANE, session=SESSION, first_reply_written=False,
         path: Path = None) -> Path:
    """A BOUND hermes provider pane record (post-discovery state) pointing at a fixture DB
    (created fresh unless ``path`` is given — the multi-pane test binds two panes at ONE store)."""
    if path is None:
        path = make_db(tmp_path / ".hermes" / "state.db")
        add_session(path, session)
    minted = _now() - 30
    psr.record_spawn(pane_id, {
        "cli": "hermes", "session_uuid": session, "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "fd+window",
        "cwd": "/tmp/x", "transcript_path": str(path),
        "minted_at": _iso_seconds(minted), "minted_epoch": minted,
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": first_reply_written,
    })
    return path


def bind_pending(pane_id=PANE, *, minted_at=None, minted_epoch=None) -> None:
    """An UNBOUND hermes provider pane record (as plan_spawn writes it at spawn — BOTH mint
    fields, the sub-second epoch the window actually reads). The default mint is 5s ago: inside
    the bind timeout (age < 120s) AND inside the window the fixture sessions are about to start."""
    minted = minted_epoch if minted_epoch is not None else _now() - 5
    psr.record_spawn(pane_id, {
        "cli": "hermes", "session_uuid": "", "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "pending",
        "cwd": "/tmp/x", "transcript_path": "",
        "minted_at": minted_at or _iso_seconds(minted), "minted_epoch": minted,
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": False,
    })


def tick2(panes=None, **kw):
    pc.tick(panes or [_pane()], **kw)
    return pc.tick(panes or [_pane()], **kw)


def _aged_now():
    """A `now` 10,000s in the future — ages a pane past the bind timeout WITHOUT rewriting its
    recorded `minted_at`. The production invariant is that the mint never moves, so the binding
    window never widens; an aging technique that moves the mint would admit pre-spawn sessions
    the exact bound exists to exclude (audit rework #1)."""
    return timekeeper.now_local() + timedelta(seconds=10_000)


_SEQ = {"n": 0}


def ledger_user(text, pane_id=PANE, pid=4242, source="observatory_sendbox"):
    """One ledger-owned user turn. ``source`` is the INGRESS DOOR ptyd committed the line
    through — `observatory_sendbox` for the send-box API, `direct_terminal` for keystrokes typed
    straight into the pane. Alignment is blind to it by design (both are durable operator input);
    the card's sequence is driven through BOTH, so the tests below say which door they mean."""
    _SEQ["n"] += 1
    out = store.append_user_message(_pane(pane_id, pid=pid), text,
                                    source=source, input_seq=_SEQ["n"])
    assert out.get("appended") is True, out
    return out


def chat_text(chatdir) -> str:
    files = sorted(chatdir.glob("*.md"))
    return files[0].read_text(encoding="utf-8") if files else ""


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


def test_hermes_spawn_under_provider_records_a_pending_binding_and_changes_NO_argv(settings, spawns):
    """hermes v0.16.0 HAS no mint flag (probed: `--resume/-r` and `--continue/-c` are
    resume-only; session ids are auto-minted timestamps): the spawn argv is byte-for-byte
    today's plain `hermes`, and the pane's record is a PENDING provider binding the
    coordinator's discovery branch resolves after spawn."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r = actions.spawn_agent_pane("hermes")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("hermes"), "no flag appended — there is no mint"
    rec = psr.lookup(r["pane_id"])
    assert rec is not None, "hermes is governed by the setting now"
    assert rec["cli"] == "hermes"
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "provider"
    assert rec["session_uuid"] == "" and rec["transcript_path"] == "", "bound AFTER spawn"
    assert rec["binding"] == "pending"
    assert isinstance(rec.get("minted_epoch"), float) and rec["minted_epoch"] > 0, \
        "the sub-second mint the binding window reads (rework #2)"
    assert psr.provider_panes()[r["pane_id"]], "screen-demoted from spawn, like claude"


def test_hermes_spawn_under_screen_stays_byte_for_byte_today(settings, spawns):
    r = actions.spawn_agent_pane("hermes")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("hermes")
    assert psr.lookup(r["pane_id"]) is None


def test_a_hermes_identity_flag_spawn_is_out_of_scope_and_says_so(settings, spawns, monkeypatch):
    """`hermes -r <id>` / `--resume` / `-c` / `--continue` own the session identity — claude's
    identity-flag rule on hermes' flag vocabulary, the ATTACHED spellings included (argparse
    accepts `-r<id>` and `-c<name>` on v0.16.0's own parser): permanent visible screen,
    labelled."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    base = config.agent_argv("hermes")
    for flag in ("-r", "--resume", "--continue", "-r20260815_101500_ab12cd", "-cmy project",
                 "--resume=20260815_101500_ab12cd"):
        monkeypatch.setattr(config, "agent_argv",
                            lambda agent, f=flag: [*base, f] if agent == "hermes" else base)
        r = actions.spawn_agent_pane("hermes")
        rec = psr.lookup(r["pane_id"])
        assert rec["requested_source"] == "provider"
        assert rec["effective_source"] == "screen", f"{flag} bypassed the identity gate"
        assert "spawn_argv_carries_identity_flag" in rec["fallback_reason"]
        assert not psr.provider_panes()
        psr.mark_fallback(r["pane_id"], "test cleanup")  # keep the next iteration isolated


def test_a_running_hermes_pane_keeps_its_source_when_the_setting_flips(settings, spawns):
    r_screen = actions.spawn_agent_pane("hermes")
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r_provider = actions.spawn_agent_pane("hermes")
    settings.save({"chat_history": {"transcript_source": "screen"}})
    r_screen2 = actions.spawn_agent_pane("hermes")
    assert psr.lookup(r_screen["pane_id"]) is None
    assert psr.lookup(r_screen2["pane_id"]) is None
    rec = psr.lookup(r_provider["pane_id"])
    assert rec is not None and rec["effective_source"] == "provider"


# ------------------------------------------------------------------------------ turn grouping

def test_a_multi_row_reply_groups_to_ONE_reply_in_stream_order(chatdir, tmp_path):
    """One prompt, a reply spanning THREE assistant rows with tool rows interleaved (the agent
    loop: narration → tool → narration — 3,774 measured assistant rows carry BOTH content and
    tool_calls) — ONE logical reply, visible contents in stream (id) order."""
    path = bind(tmp_path)
    ledger_user("tell me a story")
    add_user(path, SESSION, "tell me a story")
    add_assistant(path, SESSION, "Part one.", finish="tool_calls",
                  reasoning="SECRET-REASONING-1",
                  tool_calls=[{"id": "c1", "type": "function",
                               "function": {"name": "read_file",
                                            "arguments": "{\"path\": \"/tmp/x/notes.txt\"}"}}])
    add_tool(path, SESSION, "read_file", call_id="c1")
    add_assistant(path, SESSION, "Part two.", finish="tool_calls",
                  reasoning="SECRET-REASONING-2",
                  tool_calls=[{"id": "c2", "type": "function",
                               "function": {"name": "terminal",
                                            "arguments": "{\"command\": \"wc -l x\"}"}}])
    add_tool(path, SESSION, "terminal", call_id="c2")
    add_assistant(path, SESSION, "Part three.")
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "one prompt = ONE logical reply"
    body = text.split("- assistant", 1)[1]
    assert body.index("Part one.") < body.index("Part two.") < body.index("Part three.")
    assert "SECRET-REASONING" not in text and "SECRET-TOOL-OUTPUT" not in text
    assert "[provider_hermes#0]" in text, "hermes' own provenance"


def test_quoted_tool_rows_survive_and_real_tool_rows_never_appear(chatdir, tmp_path):
    """THE QUOTING TEST, both directions at once: (a) prose QUOTING a hermes tool row is kept
    verbatim; (b) the real typed `tool` row's content and the `tool_calls` envelope contribute
    NOTHING — the two directions the screen lane cannot tell apart."""
    quoted = ("Your screen shows my call as a row like\n"
              "● terminal(ls /tmp/x)\n"
              "and its result as\n"
              "  ✓ 3 files\n"
              "— both are prose here, and my parser must keep them.")
    path = bind(tmp_path)
    ledger_user("explain the screen ambiguity")
    add_user(path, SESSION, "explain the screen ambiguity")
    add_assistant(path, SESSION, quoted, finish="tool_calls", reasoning="SECRET-THINK",
                  tool_calls=[{"id": "c1", "type": "function",
                               "function": {"name": "terminal",
                                            "arguments": "{\"command\": \"ls /tmp/x\"}"}}])
    add_tool(path, SESSION, "terminal", call_id="c1")
    add_assistant(path, SESSION, "Done — that is the whole trick.")
    tick2()
    text = chat_text(chatdir)
    assert "● terminal(ls /tmp/x)" in text, "quoted prose was eaten"
    assert "✓ 3 files" in text
    assert "Done — that is the whole trick." in text
    assert "SECRET-TOOL-OUTPUT" not in text       # the real tool row's content
    assert "SECRET-THINK" not in text             # the hidden columns
    assert '"arguments"' not in text              # the real call's envelope


def test_the_reasoning_exclusion_holds_end_to_end(chatdir, tmp_path):
    """hermes' reasoning columns are PLAINTEXT (nothing in this store is encrypted — the grok
    quarter has no analogue here) and are hidden BY KIND all the same: 237 rows measured, zero
    bytes reach the Conversation."""
    path = bind(tmp_path)
    ledger_user("hi")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "Hi! How can I help you today?",
                  reasoning="The user greeted me — I should greet back. SECRET-REASONING")
    tick2()
    text = chat_text(chatdir)
    assert "Hi! How can I help you today?" in text
    assert "SECRET-REASONING" not in text
    assert text.count("- assistant") == 1


def test_an_observed_user_row_opens_no_turn_and_never_renders(chatdir, tmp_path):
    """`observed=1` is gateway group chatter (0 live in cli sessions; hermes itself withholds
    these rows from replay). It opens NO group — a following assistant row still belongs to the
    real prompt's reply — and its text never renders."""
    path = bind(tmp_path)
    ledger_user("hi")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "Hello.")
    add_user(path, SESSION, "[Alice|111] SECRET-SIDE-CHATTER", observed=1)
    add_assistant(path, SESSION, "Still the same turn's tail.")
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "the observed row must not split the reply"
    assert "Hello." in text and "Still the same turn's tail." in text
    assert "SECRET-SIDE-CHATTER" not in text
    assert text.count("- user") == 1, "exactly the ledger's user turns"


def test_repeated_identical_replies_are_BOTH_stored(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("say ok")
    ledger_user("say it again")
    add_user(path, SESSION, "say ok")
    add_assistant(path, SESSION, "OK, done.")
    add_user(path, SESSION, "say it again")
    add_assistant(path, SESSION, "OK, done.")
    tick2()
    text = chat_text(chatdir)
    assert text.count("OK, done.") == 2
    assert text.count("- assistant") == 2
    assert "[provider_hermes#0]" in text and "[provider_hermes#1]" in text


def test_the_full_reply_lands_byte_exactly(chatdir, tmp_path):
    """A long reply (the lighthouse-story class the live proof drives, and the screen lane's
    KNOWN truncation class) lands WHOLE: head AND tail, verified against the store's rows."""
    path = bind(tmp_path)
    ledger_user("tell me a long story about a lighthouse")
    head = "STORY-HEAD the keeper climbed the spiral stairs."
    tail = "STORY-TAIL the lamp was lit, and the keeper slept."
    story = "\n\n".join([head] + [f"Paragraph {i} of the lighthouse story — the beam swept "
                                  f"the dark water. " * 2 for i in range(48)] + [tail])
    assert len(story) > 6_300, "fixture sanity: the truncation class"
    add_user(path, SESSION, "tell me a long story about a lighthouse")
    add_assistant(path, SESSION, story, reasoning="SECRET-PLAN")
    tick2()
    text = chat_text(chatdir)
    assert story in text, "the Conversation lost part of a long reply"
    assert head in text and tail in text
    assert "SECRET-PLAN" not in text


def test_restart_reappends_nothing(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one")
    ledger_user("two")
    add_user(path, SESSION, "one")
    add_assistant(path, SESSION, "first reply")
    add_user(path, SESSION, "two")
    add_assistant(path, SESSION, "second reply")
    tick2()
    before = chat_text(chatdir)
    assert before.count("- assistant") == 2
    store._DEDUP_CACHE.clear()               # the restart: all process-local state gone
    pc._FD_REVERIFIED.clear()
    pc.tick([_pane()])
    pc.tick([_pane()])
    assert chat_text(chatdir) == before, "a restart re-appended provider turns"
    state = pc._load_state(PANE, SESSION)
    assert state["seals"], "the DB lane's cursor persisted its per-row seals"


def test_an_orphaned_assistant_row_joins_nothing(chatdir, tmp_path):
    """claude's unknown-parent rule, flattened to 'no open group': an assistant row arriving
    before ANY user row is left out rather than guessed into a turn."""
    path = bind(tmp_path)
    ledger_user("hi")
    add_assistant(path, SESSION, "SECRET-ORPHAN")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "the real reply")
    tick2()
    text = chat_text(chatdir)
    assert "the real reply" in text
    assert "SECRET-ORPHAN" not in text


def test_a_wrapper_prompt_opens_a_WRAPPER_group(chatdir, tmp_path):
    """This system's own wrapper traffic riding hermes' user role (hermes itself wraps NOTHING —
    698/698 plain heads measured — so a wrapper head is ours by construction): a REAL boundary,
    never aligned, never written, cursor-tracked (kimi's machine-turn rule)."""
    path = bind(tmp_path)
    ledger_user("first question")
    ledger_user("second question")
    add_user(path, SESSION, "first question")
    add_assistant(path, SESSION, "First answer.")
    add_user(path, SESSION, "<system-reminder>SECRET-WRAPPER</system-reminder>")
    add_user(path, SESSION, "second question")
    add_assistant(path, SESSION, "Second answer.")
    report = tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 2, "the wrapper turn must not join either reply"
    assert "First answer." in text and "Second answer." in text
    assert "SECRET-WRAPPER" not in text
    assert report[PANE]["held_for_alignment"] == 0
    assert text.count("- user") == 2, "exactly the ledger's user turns"
    assert "[provider_hermes#0]" in text and "[provider_hermes#2]" in text, \
        "the wrapper turn took seq 1 but was never written"


# --------------------------------------------------------------------------- ledger alignment

def test_no_reply_is_written_until_its_ledger_user_turn_exists(chatdir, tmp_path):
    path = bind(tmp_path)
    add_user(path, SESSION, "the typed prompt")
    add_assistant(path, SESSION, "the reply")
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
    add_user(path, SESSION, "provider prompt")
    add_assistant(path, SESSION, "a reply that must stay held")
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 0
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("provider prompt")
    tick2()
    assert "a reply that must stay held" in chat_text(chatdir)


# --------------------------------------------------------------------------- the settle rule

def test_the_tail_waits_until_the_reply_row_EXISTS(chatdir, tmp_path):
    """THE HERMES IN-FLIGHT SHAPE: rows are complete at INSERT (no streaming updates anywhere in
    the hermes source), so a turn in flight is a row that has not been INSERTED yet — a trailing
    user row is never settled, no matter how many quiet ticks pass; the reply lands whole the
    moment its row exists."""
    path = bind(tmp_path)
    ledger_user("tell me a story")
    add_user(path, SESSION, "tell me a story")
    for _ in range(4):
        pc.tick([_pane()])
    assert chat_text(chatdir).count("- assistant") == 0, "a user tail must not settle"
    add_assistant(path, SESSION, "Chapter one, told all at once.")
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1
    assert "Chapter one, told all at once." in text


def test_a_tool_calls_tail_is_mid_loop(chatdir, tmp_path):
    """A trailing assistant row with `finish_reason='tool_calls'` goes ON to call tools (5,285
    measured) — narration before the call is not an ending (qwen's rule), so the tail is not
    done even with visible content on it. A trailing TOOL row is mid-loop the same way."""
    path = bind(tmp_path)
    ledger_user("do the thing")
    add_user(path, SESSION, "do the thing")
    add_assistant(path, SESSION, "Starting.", finish="tool_calls",
                  tool_calls=[{"id": "c1", "function": {"name": "terminal",
                                                          "arguments": "{}"}}])
    add_tool(path, SESSION, "terminal", call_id="c1")
    pc.tick([_pane()])
    early = chat_text(chatdir)
    assert early.count("- assistant") == 1 and "Starting." in early, \
        "finished text of an open turn is shown as it lands (tail_streams, 2026-10-02)"
    pc.tick([_pane()]); pc.tick([_pane()])
    assert chat_text(chatdir) == early, "idle ticks on an open turn rewrite nothing"
    add_assistant(path, SESSION, "Finished cleanly.")
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1
    assert "Starting." in text and "Finished cleanly." in text


def test_an_interrupted_tool_loop_still_lands_via_the_stall_door(chatdir, tmp_path):
    """hermes writes NO close record for an interrupted turn: Esc mid-tool-loop leaves a
    `tool_calls` tail that never continues (or a NULL finish_reason — the 4 measured). The
    generic stall release is the only door such a partial has: claude/codex/qwen/grok/opencode's
    position, the opposite of kimi's always-closing wire."""
    assert pa.HERMES.tail_stall_settles is True
    path = bind(tmp_path)
    ledger_user("go")
    add_user(path, SESSION, "go")
    add_assistant(path, SESSION, "Half an answer, then Esc.", finish="tool_calls",
                  tool_calls=[{"id": "c1", "function": {"name": "terminal",
                                                          "arguments": "{}"}}])
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])
    assert "Half an answer, then Esc." in chat_text(chatdir)


def test_a_reply_continuing_in_new_rows_stays_ONE_reply(chatdir, tmp_path):
    """The extend door, hermes' growth shape: a settled turn's reply continues in NEW assistant
    rows (the agent loop's next iteration — within-row growth does not exist, and new rows move
    the quiet marker, so a growing tail never reads as settled). The SAME section extends rather
    than appending a second one."""
    path = bind(tmp_path)
    ledger_user("story please")
    add_user(path, SESSION, "story please")
    add_assistant(path, SESSION, "Chapter one.")
    tick2()
    assert chat_text(chatdir).count("- assistant") == 1
    add_assistant(path, SESSION, "Chapter two.", finish="tool_calls",
                  tool_calls=[{"id": "c1", "function": {"name": "read_file",
                                                          "arguments": "{}"}}])
    add_tool(path, SESSION, "read_file", call_id="c1")
    add_assistant(path, SESSION, "Chapter three.")
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "the grown turn must stay ONE reply"
    assert "Chapter one." in text and "Chapter three." in text
    assert text.count("[provider_hermes#0]") == 1


# ------------------------------------------------------- THE DB REWRITE GATE (the card's own)

def test_a_consumed_row_edited_under_the_cursor_stops_writes(chatdir, tmp_path):
    """THE CARD'S PRESCRIPTION: SQLite is not append-only, so the cursor is (message id, content
    digest) per CONSUMED row — and any already-consumed row whose digest changes STOPS the lane.
    What was written stays; the payload says why."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    add_user(path, SESSION, "one")
    a = add_assistant(path, SESSION, "a perfectly fine reply, long enough to notice")
    tick2()
    assert "perfectly fine reply" in chat_text(chatdir)
    edit_content(path, a, "REWRITTEN-UNDER-THE-CURSOR")
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("store_rewritten_under_cursor:digest:")
    assert rec_["effective_source"] == "provider", "written turns remain the Conversation"
    assert "REWRITTEN-UNDER-THE-CURSOR" not in chat_text(chatdir)


def test_a_consumed_row_vanishing_stops_writes(chatdir, tmp_path):
    """A consumed row that vanishes (the subagent cascade-delete's shape, or a manual edit) is
    the same class of fact as one whose digest changed: STOP."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    add_user(path, SESSION, "one")
    a = add_assistant(path, SESSION, "a reply about to be deleted")
    tick2()
    assert "about to be deleted" in chat_text(chatdir)
    delete_message(path, a)
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("store_rewritten_under_cursor:vanished:")


def test_a_consumed_row_rewound_under_the_cursor_stops_writes(chatdir, tmp_path):
    """THE CARD'S REWIND GATE: `/rewind` soft-deletes rows to `active=0` — hermes' ONLY in-place
    mutation. A row the lane already served that is rewound means the Conversation on disk is no
    longer the session's live truth: STOP, with a diagnostic that says REWOUND, not vanished —
    a different operator fact from a deletion."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    add_user(path, SESSION, "one")
    add_assistant(path, SESSION, "the reply that will be rewound")
    tick2()
    assert "will be rewound" in chat_text(chatdir)
    rows, diagnostic = vendor_ingest.read_hermes_session(str(path), SESSION)
    assert diagnostic == ""
    rewind_from(path, SESSION, rows[0]["id"])          # rewind to the FIRST user row
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("store_rewritten_under_cursor:rewound:")
    assert rec_["effective_source"] == "provider", "written turns remain, labelled"


def test_a_rewind_of_UNCONSUMED_rows_is_invisible_and_never_served(chatdir, tmp_path):
    """The gate's honest other side: rows rewound BEFORE the lane ever read them active were
    never sealed and never served — the rewind is correctly invisible, the lane keeps going, and
    the rewound text never enters the Conversation (the card: a rewound message must not be
    served as live conversation)."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    add_user(path, SESSION, "one")
    add_assistant(path, SESSION, "already written")
    tick2()
    assert "already written" in chat_text(chatdir)
    u2 = add_user(path, SESSION, "SECRET-REWOUND-PROMPT")
    add_assistant(path, SESSION, "SECRET-REWOUND-REPLY")
    rewind_from(path, SESSION, u2)                     # before any tick saw these rows
    ledger_user("two")
    add_user(path, SESSION, "two")
    add_assistant(path, SESSION, "the replacement answer")
    tick2()
    rec_ = psr.lookup(PANE)
    assert not rec_["health"]["stopped"], "an unconsumed rewind is not a rewrite under us"
    text = chat_text(chatdir)
    assert "the replacement answer" in text
    assert "SECRET-REWOUND" not in text


def test_the_rewrite_gate_also_fires_BEFORE_the_first_reply(chatdir, tmp_path):
    """Same evidence, the other door: before the first written reply a rewrite is a BINDING
    failure — permanent, visible screen fallback — not a health stop."""
    path = bind(tmp_path)
    # No ledger turn: since 2026-10-02 a row of an ALIGNED open turn is written on the first
    # tick (`tail_streams`), which would make this the health-stop door. The unowned turn is
    # the state that is still "sealed, nothing written".
    add_user(path, SESSION, "one")
    a = add_assistant(path, SESSION, "the reply")
    pc.tick([_pane()])                            # seals taken, nothing written
    assert chat_text(chatdir).count("- assistant") == 0
    edit_content(path, a, "REWRITTEN")
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"].startswith("store_rewritten_under_cursor:digest:")


# ------------------------------------------------------------------ fallback + format health

def test_a_tool_row_without_tool_call_id_is_fail_closed(chatdir, tmp_path):
    """tool_call_id is 6,292/6,292 — the replay pairing key. A self-update dropping it is
    exactly as unbindable as a wrong one (claude's fail-closed rule, on the DB's field)."""
    path = bind(tmp_path)
    ledger_user("hi")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "MUST-NOT-STORE")
    _insert_message(path, SESSION, "tool", content="x", tool_name="terminal")  # no tool_call_id
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:tool_call_id"
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_a_user_row_with_NULL_content_is_fail_closed(chatdir, tmp_path):
    """content is never NULL on user rows (707/707 measured — empty is fine, NULL is a shape
    change): fail closed, never guess."""
    path = bind(tmp_path)
    ledger_user("hi")
    _insert_message(path, SESSION, "user", content=None)
    add_assistant(path, SESSION, "MUST-NOT-STORE")
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:content"
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_unknown_roles_past_the_threshold_stop_writes(chatdir, tmp_path):
    """The format-drift gate: the role census is user/assistant/tool/session_meta — a flood of
    novel roles freezes the lane instead of being parsed past (hermes self-updates; one novel
    sidecar must not, so the threshold is the shared 5-and-10%)."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    add_user(path, SESSION, "one")
    add_assistant(path, SESSION, "kept reply")
    tick2()
    assert "kept reply" in chat_text(chatdir)
    add_user(path, SESSION, "two")
    for i in range(10):
        _insert_message(path, SESSION, f"wormhole_{i}", content="x")
    add_assistant(path, SESSION, "MUST-NOT-STORE")
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("unknown_record_types")
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_a_session_id_mismatch_is_fail_closed():
    """The reader filters by the bound session id, so a mismatched row reaching the gate means
    a READER defect — fail closed, never guess (the gate's second defence, unit-pinned)."""
    rec = {"id": 1, "session_id": "20260101_000000_OTHER", "role": "user", "content": "hi",
           "timestamp": 1.0, "observed": 0, "active": 1}
    assert pa.format_health_hermes([rec], SESSION) == \
        "session_id_mismatch:20260101_000!=20260815_101"
    assert pa.format_health_hermes([rec], "") == "", "no bound id, no mismatch check"


def test_a_malformed_ROW_is_a_binding_failure(chatdir, tmp_path):
    """The DB's strictness, pinned: SQLite commits whole transactions (hermes writes one
    complete row per INSERT), so a row whose JSON columns do not parse is a COMPLETE record
    this build cannot read (the JSONL lane's malformed-line door, one store over)."""
    path = bind(tmp_path)
    ledger_user("hi")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "MUST-NOT-STORE")
    con = sqlite3.connect(str(path))
    with con:
        con.execute("INSERT INTO messages (session_id, role, content, tool_calls, timestamp,"
                    " active) VALUES (?,?,?,?,?,1)",
                    (SESSION, "assistant", "x", "{not-json", _now()))
    con.close()
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"].startswith("malformed_row:message:")
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


# ------------------------------------------------------------------ the reader's own contract

def test_the_writer_path_never_reads_the_whole_store(tmp_path):
    """One DB holds EVERY session, so the per-tick reader REFUSES to run without the bound
    session id — an unfiltered read would be the whole 130 MB store as one 'session' (codex's
    history.jsonl trap, one table over)."""
    path = make_db(tmp_path / "state.db")
    add_session(path, "20260815_000001_aaaaaa")
    add_session(path, "20260815_000002_bbbbbb")
    add_user(path, "20260815_000001_aaaaaa", "prompt from a")
    add_user(path, "20260815_000002_bbbbbb", "prompt from b")
    records, diagnostic, marker = pa.read_transcript_hermes(str(path), "")
    assert records == [] and diagnostic == "", "no session id: the wait door, not the store"
    records, diagnostic, marker = pa.read_transcript_hermes(str(path), "20260815_000001_aaaaaa")
    assert diagnostic == ""
    assert [r["session_id"] for r in records] == ["20260815_000001_aaaaaa"]
    assert marker > 0


def test_the_reader_is_strict_and_read_only(tmp_path):
    """`read_hermes_session` opens `mode=ro` + query_only: never a write lock, never a block of
    the CLI's writer. A row whose JSON columns do not parse is reported BY NAME; a store that
    cannot be opened is 'no records yet', never a verdict."""
    path = make_db(tmp_path / "state.db")
    add_session(path, "ses_a")
    u = add_user(path, "ses_a", "hi")
    records, diagnostic = vendor_ingest.read_hermes_session(str(path), "ses_a")
    assert diagnostic == "" and len(records) == 1 and records[0]["id"] == u
    records, diagnostic = vendor_ingest.read_hermes_session(str(tmp_path / "gone.db"), "ses_a")
    assert records == [] and diagnostic == ""
    con = sqlite3.connect(str(path))
    with con:
        con.execute("INSERT INTO messages (session_id, role, content, reasoning_details,"
                    " timestamp, active) VALUES (?,?,?,?,?,1)",
                    ("ses_a", "assistant", "x", "not json", _now()))
    con.close()
    records, diagnostic = vendor_ingest.read_hermes_session(str(path), "ses_a")
    assert records == [] and diagnostic.startswith("malformed_row:message:")
    # read-only means read-only: the store rejects a write through this door
    ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("INSERT INTO messages (session_id, role, timestamp) VALUES ('x','y',1)")
    ro.close()


def test_the_multimodal_envelope_keeps_only_the_typed_text_parts(tmp_path):
    """hermes' own content envelope (`_encode_content`): structured content is stored as a
    `\\x00json:` sentinel + JSON — ZERO rows live, handled because the shape is DECLARED. A
    decoded list keeps only its typed `text` parts (an attachment is not the operator's words —
    codex's input_text rule); an undecodable or non-text envelope is a COMPLETE record this
    build cannot read, reported by name."""
    path = make_db(tmp_path / "state.db")
    add_session(path, "ses_a")
    add_user(path, "ses_a", "ignored", raw_content="\x00json:" + json.dumps(
        [{"type": "text", "text": "the typed words"},
         {"type": "image_url", "image_url": {"url": "data:image/png;base64,SECRET-IMAGE"}}]))
    records, diagnostic = vendor_ingest.read_hermes_session(str(path), "ses_a")
    assert diagnostic == ""
    assert records[0]["content"] == "the typed words"
    assert "SECRET-IMAGE" not in records[0]["content"]
    add_user(path, "ses_a", "ignored2", raw_content="\x00json:{\"not\": \"a list or text\"}")
    records, diagnostic = vendor_ingest.read_hermes_session(str(path), "ses_a")
    assert records == [] and diagnostic.startswith("malformed_row:message:")


def test_the_candidates_are_the_DBs_own_narrowing(tmp_path):
    """The binder's candidate set, narrowed by the store itself, WITHOUT prompts (the card's
    prescription): child sessions (`parent_session_id` — subagent/compression children, 10
    measured) are out by construction; non-cli sources are out (gateway/platform sessions, and a
    tui_gateway session CAN carry a cwd beside its own source word); cwd mismatches and
    pre-window sessions are out when the caller narrows."""
    path = make_db(tmp_path / "state.db")
    t0 = _now()
    add_session(path, "20260815_000010_live000", cwd="/tmp/x", started=t0)
    add_session(path, "20260815_000011_child00", cwd="/tmp/x", started=t0 + 1,
                parent="20260815_000010_live000")
    add_session(path, "20260815_000012_else000", cwd="/elsewhere", started=t0 + 2)
    add_session(path, "20260815_000013_signal0", cwd="/tmp/x", started=t0 + 3, source="signal")
    add_session(path, "20260815_000014_old0000", cwd="/tmp/x", started=t0 - 3_600)
    found = vendor_ingest.hermes_session_candidates(str(path), cwd="/tmp/x", since_s=t0 - 60)
    assert [r["id"] for r in found] == ["20260815_000010_live000"], \
        "child, wrong-cwd, non-cli and pre-window sessions are all out"
    everywhere = vendor_ingest.hermes_session_candidates(str(path))
    assert {r["id"] for r in everywhere} == \
        {"20260815_000010_live000", "20260815_000012_else000", "20260815_000014_old0000"}, \
        "un-narrowed by cwd/window: still never the child, never the non-cli session"


def test_the_gate_limits_live_in_the_module_docstring():
    """The card's exact requirement, the hermes half: what THIS lane's seal gate CAN and CANNOT
    detect is said in `provider_adapters`' MODULE DOCSTRING — rewind included — not only in a
    section comment a reader must already know to look for."""
    doc = pa.__doc__ or ""
    for needle in ("CAN detect", "CANNOT detect", "whole-DB swap", "rewound", "ROWS NEVER STREAM"):
        assert needle in doc, f"the module docstring must carry the gate's limits: {needle!r}"


# --------------------------------------------------------------- discovery: the card's order

def test_fd_discovery_proves_the_store_and_the_window_names_the_session(chatdir, tmp_path, monkeypatch):
    """THE CARD'S ORDER, hermes' shape: open-fd discovery FIRST — the pane's process tree holds
    `state.db` open on hermes' one persistent connection, and that fd names the STORE, never the
    session (one DB holds every session). The session inside it is named by the store's own
    narrowing: the row's recorded launch cwd plus its first-turn creation inside the pane's
    lifetime — no prompts. The verdict is durable, and the lane reads from the next tick."""
    bind_pending()
    path = make_db(tmp_path / ".hermes" / "state.db")
    add_session(path, SESSION)
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "hello there")
    ledger_user("hi")
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd+window"}
    rec_ = psr.lookup(PANE)
    # the registry persists the ~-collapsed form (`~/` + forward slashes) whenever the file sits
    # under the home — always on Windows CI, whose tmp_path is under %USERPROFILE%
    assert rec_["transcript_path"] == pa._tilde(str(path))
    assert rec_["session_uuid"] == SESSION
    assert rec_["binding"] == "fd+window" and rec_["bound_at"]
    tick2()                                    # bound lane: read, settle, write
    text = chat_text(chatdir)
    assert "hello there" in text
    assert "[provider_hermes#0]" in text


def test_fd_discovery_waits_for_a_first_turn_and_never_binds_on_the_fd_alone(chatdir, tmp_path, monkeypatch):
    """The fd names the store and NOTHING session-shaped, and the session row is created on the
    pane's FIRST TURN (`_ensure_db_session`): a pane nobody has typed into yet WAITS — a bind on
    the fd evidence alone does not exist here — and the bind timeout makes the absence terminal,
    visibly."""
    bind_pending()
    path = make_db(tmp_path / ".hermes" / "state.db")
    add_session(path, "20260101_000000_old000", started=_now() - 86_400)   # outside the window
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_in_window_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider", "waiting, never bound on fd evidence alone"
    assert rec_["transcript_path"] == ""
    report = pc.tick([_pane()], now=_aged_now())     # past the bind timeout, mint unmoved
    assert report[PANE] == {"failed": "fd_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "fd_bind:unbindable"


def test_fd_discovery_waits_while_no_store_is_held(chatdir, tmp_path, monkeypatch):
    """Zero held DBs is a real state, not a verdict (the pane's CLI has not started, or has
    exited): before the timeout the pane simply waits, screen-demoted, nothing fallen back."""
    bind_pending()
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": []})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_store_evidence_held_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider"
    assert rec_["transcript_path"] == ""


def test_fd_discovery_waits_when_proc_is_unreadable(chatdir, tmp_path, monkeypatch):
    bind_pending()
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: None)
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "proc_unreadable"}
    assert psr.lookup(PANE)["effective_source"] == "provider"


def test_the_window_fallback_binds_at_the_timeout_when_nothing_is_held(chatdir, tmp_path, monkeypatch):
    """THE FALLBACK PATH: fd enumeration kept finding nothing for the whole bind window, so the
    same narrowing decides over the default store's sessions created inside this pane's
    lifetime."""
    bind_pending()
    path = make_db(tmp_path / ".hermes" / "state.db")
    add_session(path, SESSION)
    add_user(path, SESSION, "a quite distinctive typed prompt")
    add_assistant(path, SESSION, "bound late, honestly")
    ledger_user("a quite distinctive typed prompt")
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": []})
    monkeypatch.setattr(pa, "_default_hermes_db", lambda: str(path))
    report = pc.tick([_pane()], now=_aged_now())     # past the bind timeout, mint unmoved
    assert report[PANE] == {"bound": "window"}
    assert psr.lookup(PANE)["session_uuid"] == SESSION


def test_a_pre_spawn_session_is_never_a_candidate__the_audit_repro(chatdir, tmp_path, monkeypatch):
    """THE AUDIT'S REPRO (rework #1): the window's lower bound is the recorded `minted_at`,
    EXACTLY — no pre-spawn slack. A same-cwd, unclaimed session created 30s BEFORE this pane
    existed (a screen-mode or hand-started hermes) is outside the pane's lifetime: with it as
    the only candidate the pane WAITS (never binds it on the fd's store-level evidence alone),
    and the timeout makes the absence terminal, visibly."""
    bind_pending()
    path = make_db(tmp_path / ".hermes" / "state.db")
    minted_epoch = psr.lookup(PANE)["minted_epoch"]
    add_session(path, "20260815_000050_stale0", started=minted_epoch - 30)
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_in_window_yet"}, \
        "a pre-spawn session must not be admitted"
    rec_ = psr.lookup(PANE)
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == ""
    report = pc.tick([_pane()], now=_aged_now())     # past the bind timeout, mint unmoved
    assert report[PANE] == {"failed": "fd_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == "", \
        "never bound to the stale session"


def test_the_window_edge_is_the_mint_exactly(chatdir, tmp_path, monkeypatch):
    """The boundary pin: a session whose first-turn `started_at` lands exactly ON the recorded
    mint is inside the pane's lifetime and binds; one second BEFORE it is outside (the repro
    above). The window is [minted_at, ∞), nothing else."""
    bind_pending()
    path = make_db(tmp_path / ".hermes" / "state.db")
    minted_epoch = psr.lookup(PANE)["minted_epoch"]
    edge = "20260815_000060_edge00"
    add_session(path, edge, started=minted_epoch)    # exactly at the recorded mint
    add_user(path, edge, "hi")
    add_assistant(path, edge, "hello there")
    ledger_user("hi")
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd+window"}
    assert psr.lookup(PANE)["session_uuid"] == edge


def test_a_same_second_pre_mint_candidate_is_never_bound(chatdir, tmp_path, monkeypatch):
    """THE AUDIT'S REPRO (rework #2), constructed DETERMINISTICALLY (rework #3): a whole-second
    base plus fixed fractions, so the candidate and the mint land in ONE displayed second on
    every run — asserted below, because a wall-clock base put them in different seconds whenever
    its fraction fell in [0.25, 0.75), and in that branch the pre-rework defect still waited:
    this pin passed the exact defect nondeterministically. The window reads the sub-second
    `minted_epoch`, so a candidate started earlier than the ACTUAL mint within that shared
    displayed second is before the pane existed: it waits, and the timeout makes it UNBINDABLE.
    The MUTANT CHECK at the end proves the pin has teeth: under the pre-rework bound (the
    display stamp parsed as-is) this exact construction BINDS — so this test fails if
    `minted_epoch` is ever ignored."""
    base = float(int(_now()))                        # a whole second — deterministic construction
    stale_started = base + 0.25
    actual_mint = base + 0.75
    assert _iso_seconds(stale_started) == _iso_seconds(actual_mint), \
        "the construction must BE the same-displayed-second case it claims to pin"
    bind_pending(minted_epoch=actual_mint, minted_at=_iso_seconds(actual_mint))
    path = make_db(tmp_path / ".hermes" / "state.db")
    add_session(path, "20260815_000070_subsec0", started=stale_started)
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_in_window_yet"}, \
        "a same-displayed-second pre-mint session must not be admitted"
    assert psr.lookup(PANE)["session_uuid"] == ""
    report = pc.tick([_pane()], now=_aged_now())
    assert report[PANE] == {"failed": "fd_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == ""
    # THE TEETH: under the pre-rework bound (the display stamp parsed as-is) this construction
    # BINDS — the pin catches any regression that ignores `minted_epoch`.
    monkeypatch.setattr(pa, "_since_s_hermes", lambda rec: pa._epoch(rec.get("minted_at")))
    out = pa._window_decide_hermes(PANE, psr.lookup(PANE), _pane(), [str(path)],
                                   via="fd+window", prefix="fd_bind", final=False)
    assert out.get("bind", {}).get("session_uuid") == "20260815_000070_subsec0", \
        "the mutant must BIND here — otherwise this test cannot catch the regression"


def test_a_display_only_record_rounds_the_window_UP(chatdir, tmp_path, monkeypatch):
    """The pre-upgrade shape: a record carrying ONLY the second-precision `minted_at` asserts
    the true mint happened somewhere in [stamp, stamp+1), so the fallback bound is the NEXT
    whole second — identity-safe refusal-first. A candidate inside the displayed second waits;
    one past it binds (it is after any mint the stamp could mean)."""
    base = _now()
    bind_pending(minted_epoch=base + 0.75, minted_at=_iso_seconds(base + 0.75))
    rec_ = psr.lookup(PANE)
    del rec_["minted_epoch"]                            # the pre-upgrade record shape
    psr.record_spawn(PANE, rec_)
    assert pa._since_s_hermes(psr.lookup(PANE)) == float(int(base + 0.75) + 1)
    path = make_db(tmp_path / ".hermes" / "state.db")
    add_session(path, "20260815_000080_within0", started=float(int(base + 0.75)) + 0.25)
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_in_window_yet"}, \
        "inside the displayed second the true mint is only known to a second — refuse"
    after = "20260815_000081_after00"
    add_session(path, after, started=float(int(base + 0.75)) + 1.5)
    add_user(path, after, "hi")
    add_assistant(path, after, "bound past the displayed second")
    ledger_user("hi")
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd+window"}
    assert psr.lookup(PANE)["session_uuid"] == after


def test_two_in_window_sessions_are_UNBINDABLE_never_newest_wins(chatdir, tmp_path, monkeypatch):
    """THE CARD'S AMBIGUITY RULE: two in-window sessions in one held store, neither claimed —
    the decision WAITS while the window is open (another pane's claim may resolve it) and is a
    PERMANENT, VISIBLE screen fallback at the timeout. Newest-wins does not exist here."""
    bind_pending()
    path = make_db(tmp_path / ".hermes" / "state.db")
    older = "20260815_000020_older0"
    newer = "20260815_000021_newer0"
    add_session(path, older)
    add_session(path, newer)
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": f"ambiguous_window:{older[:12]}"}
    assert psr.lookup(PANE)["session_uuid"] == ""
    report = pc.tick([_pane()], now=_aged_now())     # past the bind timeout, mint unmoved
    assert report[PANE] == {"failed": f"fd_bind:ambiguous_window:{older[:12]}"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == "", \
        "nothing was guessed — not the newer, not the older"


def test_the_claimed_exclusion_lets_a_second_pane_bind_its_own_session(chatdir, tmp_path, monkeypatch):
    """THE MULTI-PANE CASE — this suite's norm, two hermes panes in one worktree: a session the
    registry has durably bound to ANOTHER pane is not a candidate. Pane A bound the first
    session; pane B waits rather than cross-bind it, and binds its OWN session once its first
    turn creates the row."""
    path = make_db(tmp_path / ".hermes" / "state.db")
    a_session, b_session = "20260815_000030_aaaaaa", "20260815_000031_bbbbbb"
    add_session(path, a_session)
    bind(tmp_path, pane_id="aa3nf00d111aa", session=a_session, path=path)  # pane A durably BOUND
    bind_pending(PANE)
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_in_window_yet"}, \
        "the only in-window session is another pane's — wait, never cross-bind"
    assert psr.lookup(PANE)["session_uuid"] == ""
    add_session(path, b_session)                                  # pane B's first turn lands
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd+window"}
    assert psr.lookup(PANE)["session_uuid"] == b_session


def test_a_session_id_held_by_two_stores_is_permanently_ambiguous(chatdir, tmp_path, monkeypatch):
    """The duplicate-id door (opencode's rework rule, carried over): a session id advertised by
    MORE THAN ONE held store is ambiguous by multiplicity — permanently; a third store never
    re-adds what the second removed. Wait while the window is open, visible fallback at the
    timeout."""
    bind_pending()
    dbs = []
    for name in ("db1", "db2", "db3"):
        path = make_db(tmp_path / name / ".hermes" / "state.db")
        add_session(path, "20260815_000040_same00", cwd="/tmp/x")
        dbs.append(str(path))
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": dbs})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "ambiguous_store_multiplicity:20260815_000"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider" and rec_["session_uuid"] == ""
    report = pc.tick([_pane()], now=_aged_now())     # past the bind timeout, mint unmoved
    assert report[PANE] == {"failed": "fd_bind:ambiguous_store_multiplicity:20260815_000"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen", "permanent ambiguity is a VISIBLE fallback"
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == "", \
        "never bound — not to /db3, not to any path"


def test_discover_hermes_binding_doors_directly(tmp_path, monkeypatch):
    """The seam, pinned without the coordinator: a held store + one in-window unclaimed session
    binds (fd+window); the same evidence past the timeout with no candidate is the terminal
    fallback; no evidence pre-timeout waits."""
    path = make_db(tmp_path / "state.db")
    add_session(path, SESSION)
    add_user(path, SESSION, "hi")
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": [str(path)]})
    pane = {"pane_id": "probe", "pid": 1, "cwd": "/tmp/x"}
    record = {"minted_at": _iso(_now() - 5), "cwd": "/tmp/x"}
    out = pa.discover_hermes_binding(pane, record, age_s=60, timeout_s=120)
    assert out["bind"]["session_uuid"] == SESSION and out["bind"]["via"] == "fd+window"

    empty = make_db(tmp_path / "empty" / "state.db")
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": [str(empty)]})
    assert pa.discover_hermes_binding(pane, record, age_s=60, timeout_s=120) == \
        {"wait": "no_session_in_window_yet"}
    assert pa.discover_hermes_binding(pane, record, age_s=121, timeout_s=120) == \
        {"fallback": "fd_bind:unbindable"}

    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": []})
    assert pa.discover_hermes_binding(pane, record, age_s=60, timeout_s=120) == \
        {"wait": "no_store_evidence_held_yet"}
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: None)
    assert pa.discover_hermes_binding(pane, record, age_s=60, timeout_s=120) == \
        {"wait": "proc_unreadable"}


# ===========================================================================================
# THE 2026-08-16 REPLY-LOSS CARD — the card's own sequence, and the two losses under it
# ===========================================================================================

def test_the_cards_both_doors_story_sequence_is_complete_and_in_order(chatdir, tmp_path):
    """THE CARD'S EXACT SEQUENCE, driven IN TIME with hermes' measured flush shape: short
    greeting, `tell me a long story about a lighthouse` streamed to completion, short follow-up
    — every reply present exactly once, in order, byte-identical to the store's own rows, with
    nothing held.

    Live-proven on two scratch hermes v0.16.0 panes on 2026-08-16, both ingress doors each way
    round (pane 52325554a841: send-box greeting, direct-terminal story and follow-up, 4,972-char
    story; pane b838c395e2cb: the doors the other way, 12,658 chars). The ONE thing that looks
    like the operator's "the long one never appeared" and is not: hermes appends a turn's
    assistant row only when the turn COMPLETES, so the story existed on screen for ~2.5 minutes
    with nothing but its prompt on disk (measured 15:20:58 -> 15:23:25 on pane B). A trailing
    user row is `tail_ends_on_text_hermes`' "the reply has not arrived", so the lane waits
    instead of settling an empty turn, and the reply lands whole on the tick after the flush.
    """
    path = bind(tmp_path)

    # 1. the greeting, through the SEND BOX door.
    ledger_user("hi", source="observatory_sendbox")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "hey! what are we working on today")
    tick2()
    assert chat_text(chatdir).count("- assistant") == 1

    # 2. the story prompt, through the DIRECT TERMINAL door — hermes appends a turn's assistant
    #    row only at COMPLETION, so for the whole generation the store holds the prompt alone.
    ledger_user("tell me a long story about a lighthouse", source="direct_terminal")
    add_user(path, SESSION, "tell me a long story about a lighthouse")
    for _ in range(pc._STALL_TICKS + 2):            # the whole generation: prompt only, on disk
        pc.tick([_pane()])
    assert chat_text(chatdir).count("- assistant") == 1, \
        "an empty turn must never settle while the reply row does not exist yet"
    story = "The Lighthouse Keeper's Daughter\n\n" + ("On the northernmost tip. " * 400).strip()
    add_assistant(path, SESSION, story)
    tick2()

    # 3. the follow-up, through the DIRECT TERMINAL door again.
    ledger_user("was that story fun to write? one short line", source="direct_terminal")
    add_user(path, SESSION, "was that story fun to write? one short line")
    add_assistant(path, SESSION, "yeah, it was — got a bit of a groove going.")
    report = tick2()

    text = chat_text(chatdir)
    assert text.count("- user") == 3 and text.count("- assistant") == 3
    assert text.count(story) == 1, "the long reply, once and whole"
    for i, mark in enumerate(("provider_hermes#0", "provider_hermes#1", "provider_hermes#2")):
        assert f"[{mark}]" in text
        assert i == 0 or text.index(mark) > text.index(f"provider_hermes#{i - 1}")
    # THE MIXED INGRESS IS PART OF THE PIN, not decoration: the alignment surface is the ledger,
    # and the ledger records the DOOR. One send-box turn and two direct-terminal turns, in order.
    assert text.count("[observatory_sendbox#") == 1
    assert text.count("[direct_terminal#") == 2
    assert text.index("[observatory_sendbox#") < text.index("[direct_terminal#")
    assert report[PANE]["held_for_alignment"] == 0
    assert report[PANE]["unowned_replies"] == 0
    assert report[PANE]["hold_reason"] == ""
    assert not psr.lookup(PANE)["health"]["stopped"]


def test_the_cards_story_sequence_with_the_DOORS_REVERSED(chatdir, tmp_path):
    """The same sequence with the doors the other way round — pane b838c395e2cb's live order
    (direct-terminal greeting, send-box story, send-box follow-up, a 12,658-character story).
    Alignment is blind to the door by design; this is what proves it."""
    path = bind(tmp_path)
    ledger_user("hi", source="direct_terminal")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "Hey! What are we working on?")
    tick2()

    story = "The Light at Marrow Point\n\n" + ("The beam swept the dark water. " * 500).strip()
    ledger_user("tell me a long story about a lighthouse", source="observatory_sendbox")
    add_user(path, SESSION, "tell me a long story about a lighthouse")
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])
    add_assistant(path, SESSION, story)
    tick2()

    ledger_user("was that story fun to write? one short line", source="observatory_sendbox")
    add_user(path, SESSION, "was that story fun to write? one short line")
    add_assistant(path, SESSION, "Yeah, it was.")
    report = tick2()

    text = chat_text(chatdir)
    assert text.count("- user") == 3 and text.count("- assistant") == 3
    assert text.count(story) == 1
    assert text.count("[direct_terminal#") == 1
    assert text.count("[observatory_sendbox#") == 2
    assert text.index("[direct_terminal#") < text.index("[observatory_sendbox#")
    assert report[PANE]["hold_reason"] == ""
    assert not psr.lookup(PANE)["health"]["stopped"]


# --------------------------------------------------- the compression split (the lane's own loss)

def test_the_reply_after_a_COMPRESSION_split_is_written_not_lost(chatdir, tmp_path):
    """THE DEFECT THIS CARD FOUND, and the fix: hermes ROTATES THE SESSION ID when the context is
    compressed (or the operator types `/compress`) — `end_session(old, 'compression')` then a new
    session carrying `parent_session_id=old`, in the SAME process and pane, and the conversation
    carries on there.

    Before the fix the lane read the bound session alone, so it went permanently quiet at the
    boundary while the CLI kept answering on screen: reproduced live on pane 52325554a841 at
    15:15 (the reply to a send-box prompt at 15:17 was on screen and in the store, and
    `/api/session_log` served `effective_source=provider`, `fallback_reason=""`, no hold, no
    health stop and simply no reply), and 1,415 assistant rows / 557,811 characters across the 6
    compression boundaries in the operator's own store.
    """
    path = bind(tmp_path)
    ledger_user("hi")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "hey! what are we working on today")
    tick2()

    child = compress_to(path, SESSION, "20260815_101959_ch1ld0")
    ledger_user("in one sentence: what colour was the lighthouse lamp?")
    add_user(path, child, "in one sentence: what colour was the lighthouse lamp?")
    add_assistant(path, child, "the story never says — want me to pick one?")
    report = tick2()

    text = chat_text(chatdir)
    assert "the story never says — want me to pick one?" in text, \
        "the reply after the rotation was lost in silence"
    assert text.count("- assistant") == 2
    assert "[provider_hermes#1]" in text
    assert report[PANE]["hold_reason"] == ""
    assert not psr.lookup(PANE)["health"]["stopped"], \
        "following hermes' own parent link is not a rewrite"


def test_a_compression_RE_FLUSH_never_writes_a_reply_twice(chatdir, tmp_path):
    """The complication the chain brings: hermes re-flushes part of the retained history into the
    continuation as FRESH rows (129..691 duplicate rows per live boundary; on the scratch pane,
    with no auxiliary summariser available, the child opened as a byte-identical copy of all six
    parent rows).

    Those groups are identified from the store's OWN session boundary
    (`_mark_compression_replays`): same prompt, same reply, an earlier session in the chain. A
    replay competes for no ledger turn, is never written, and is never reported as missing —
    nothing about it is a hole in the Conversation."""
    path = bind(tmp_path)
    ledger_user("tell me a long story about a lighthouse")
    add_user(path, SESSION, "tell me a long story about a lighthouse")
    add_assistant(path, SESSION, "Once, on a northern rock, ONE-OF-A-KIND-STORY.")
    tick2()

    child = compress_to(path, SESSION, "20260815_102000_ch1ld1")
    add_user(path, child, "tell me a long story about a lighthouse")     # the re-flush, verbatim
    add_assistant(path, child, "Once, on a northern rock, ONE-OF-A-KIND-STORY.")
    ledger_user("thanks")
    add_user(path, child, "thanks")
    add_assistant(path, child, "any time.")
    report = tick2()

    text = chat_text(chatdir)
    assert text.count("ONE-OF-A-KIND-STORY") == 1, "the re-flushed reply was written twice"
    assert "any time." in text, "the new turn after the re-flush must still land"
    assert report[PANE]["held_for_alignment"] == 0, "a replay is not a held turn"
    assert report[PANE]["unowned_replies"] == 0, "and not a missing one either"
    assert report[PANE]["hold_reason"] == ""
    assert psr.lookup(PANE).get("hold_reason", "") == ""


def test_a_prompt_REPEATED_across_a_compression_keeps_BOTH_answers(chatdir, tmp_path):
    """THE AUDIT'S REPRO (2026-08-16 rework #1, finding 1) — the case that makes the re-flush a
    LOSS rather than noise, and the reason a replay may not reach the ledger scan at all.

    The operator asks the same thing twice, once either side of a compression. The re-flushed
    copy of the FIRST turn sits between them, and the ordered subsequence has no reason to prefer
    the newer group: left in the scan it claims the second ledger turn, publishes the OLD answer
    a second time, and holds the REAL one for the life of the pane. Identified as a replay, it
    claims nothing — and both answers land, once each, in order."""
    path = bind(tmp_path)
    ledger_user("repeat this prompt")
    add_user(path, SESSION, "repeat this prompt")
    add_assistant(path, SESSION, "OLD ANSWER")
    tick2()

    child = compress_to(path, SESSION, "20260815_102006_repeat")
    add_user(path, child, "repeat this prompt")                    # the re-flush, verbatim
    add_assistant(path, child, "OLD ANSWER")
    ledger_user("repeat this prompt")                              # ...typed AGAIN, for real
    add_user(path, child, "repeat this prompt")
    add_assistant(path, child, "NEW ANSWER")
    report = tick2()

    text = chat_text(chatdir)
    assert text.count("OLD ANSWER") == 1, "the old answer was published twice"
    assert text.count("NEW ANSWER") == 1, "the real answer to the repeated prompt was lost"
    assert text.index("OLD ANSWER") < text.index("NEW ANSWER"), "and they must stay in order"
    assert report[PANE]["held_for_alignment"] == 0
    assert report[PANE]["hold_reason"] == ""


def _rows(*spec):
    """(session, role, content) triples -> the record shape the grouper reads."""
    return [{"id": i + 1, "session_id": s, "role": r, "content": c, "active": 1}
            for i, (s, r, c) in enumerate(spec)]


def test_the_reflush_is_a_LEADING_RUN_and_equality_after_it_proves_nothing(chatdir, tmp_path):
    """THE EVIDENCE IS POSITIONAL (audit rework #2). hermes' re-flush is ONE flush call made as
    the continuation session is created, so it is a LEADING RUN of that session's rows and
    everything after it is live traffic. Equality LATER in the child proves nothing at all — the
    operator may repeat themselves and be answered exactly the same way, and that is a second
    real turn.

    The ancestor pool is the rows of EARLIER sessions only, which is what stops a re-flushed copy
    from vouching for the genuine repeat that follows it."""
    same_session = _rows(("root", "user", "ping"), ("root", "assistant", "pong"),
                         ("root", "user", "ping"), ("root", "assistant", "pong"))
    assert [g["replay"] for g in pa.group_turns_hermes(same_session)] == [False, False], \
        "an identical repeat inside one session is conversation, not a re-flush"

    reflush = _rows(("root", "user", "ping"), ("root", "assistant", "pong"),
                    ("child", "user", "ping"), ("child", "assistant", "pong"))
    assert [g["replay"] for g in pa.group_turns_hermes(reflush)] == [False, True]

    # THE AUDIT'S CASE: the burst, and THEN the same exchange again for real.
    then_repeated = _rows(("root", "user", "ping"), ("root", "assistant", "pong"),
                          ("child", "user", "ping"), ("child", "assistant", "pong"),
                          ("child", "user", "ping"), ("child", "assistant", "pong"))
    assert [g["replay"] for g in pa.group_turns_hermes(then_repeated)] == [False, True, False], \
        "the run ended at the third turn; equality after it is a repeat, not a copy"

    answered_differently = _rows(("root", "user", "ping"), ("root", "assistant", "pong"),
                                 ("child", "user", "ping"), ("child", "assistant", "pong!"))
    assert [g["replay"] for g in pa.group_turns_hermes(answered_differently)] == [False, False], \
        "a turn that gains prose the burst never carried is no copy of anything"

    # The burst survives hermes' own split-time bookkeeping riding inside it, and it survives
    # compression having DROPPED middle turns (the match is a subsequence, not a slice).
    with_injections = _rows(
        ("root", "user", "one"), ("root", "assistant", "first"),
        ("root", "user", "two"), ("root", "assistant", "second"),
        ("child", "user", "one"), ("child", "assistant", "first"),
        ("child", "user", "[CONTEXT COMPACTION — REFERENCE ONLY] …"),
        ("child", "tool", "[Duplicate tool output — same content as a more recent call]"),
        ("child", "user", "two"), ("child", "assistant", "second"),
        ("child", "user", "three"), ("child", "assistant", "third"))
    assert [g["replay"] for g in pa.group_turns_hermes(with_injections)] == \
        [False, False, True, True, True, False]


def test_the_burst_ends_where_the_IN_FLIGHT_TURN_carries_on(chatdir, tmp_path):
    """The automatic-compression shape, measured on the operator's own store (chain
    5a878d -> 8940c7): the split lands MID-TURN, so the burst re-flushes the in-flight turn's
    prompt and the model's answer to it arrives afterwards, live. That turn is NOT a replay — it
    carries prose the burst never did — so it aligns and is written like any other, and only the
    rows before it are the copy.

    Every row of that live continuation carries the same `timestamp` as the burst rows on the
    operator's store, which is exactly why the evidence here is positional and not temporal.

    The turn's PROMPT was re-written, so it claims no second ledger turn — it inherits the one
    its own twin in the parent already claimed. Without that the whole in-flight turn would be
    held for the life of the pane, which is the loss this card exists to end wearing a reason."""
    path = bind(tmp_path)
    ledger_user("hi")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "hello")
    ledger_user("do the long thing")
    add_user(path, SESSION, "do the long thing")     # ...and the turn is still IN FLIGHT here
    tick2()
    assert chat_text(chatdir).count("- assistant") == 1

    child = compress_to(path, SESSION, "20260815_102008_midturn")
    add_user(path, child, "do the long thing")                     # the re-flush of the prompt
    add_assistant(path, child, "Here is the answer, written after the split.")
    report = tick2()

    groups = pa.group_turns_hermes(
        vendor_ingest.read_hermes_session(str(path), session_ids=[SESSION, child])[0])
    assert [g["replay"] for g in groups] == [False, False, False]
    assert [g["carried_prompt"] for g in groups] == [False, False, True], \
        "the in-flight turn's prompt was re-written; its reply was not"

    text = chat_text(chatdir)
    assert "Here is the answer, written after the split." in text, \
        "the in-flight turn's reply was lost across the boundary"
    assert text.count("- assistant") == 2
    assert report[PANE]["held_for_alignment"] == 0
    assert report[PANE]["hold_reason"] == ""


def test_a_carried_prompt_CANNOT_INHERIT_from_a_turn_that_is_not_its_own(chatdir, tmp_path):
    """THE AUDIT'S REPRO (2026-08-16 rework #3). A re-written prompt inherits its twin's ledger
    authorization — and inheritance keyed on the TEXT alone let an UNLEDGERED prompt cross the
    boundary on the authorization of an EARLIER, identical, properly-ledgered one. Its live reply
    was then written with no ledger owner at all, `hold_reason` empty and health green: an
    assistant-only turn, which is the one thing this whole lane may never produce.

    Inheritance now follows the exact twin the adapter named, and refuses whenever it is
    ambiguous: if ANY earlier occurrence of this prompt lacked a ledger owner, the copy could be a
    copy of that one, so it is held and says so."""
    path = bind(tmp_path)
    ledger_user("repeat this prompt")
    add_user(path, SESSION, "repeat this prompt")
    add_assistant(path, SESSION, "FIRST ANSWER")
    tick2()
    assert "FIRST ANSWER" in chat_text(chatdir)

    add_user(path, SESSION, "repeat this prompt")      # ...the SAME text, with NO ledger turn
    tick2()

    child = compress_to(path, SESSION, "20260815_102009_unledg")
    add_user(path, child, "repeat this prompt")        # the burst re-writes it
    add_assistant(path, child, "ANSWER TO UNLEDGERED PROMPT")
    report = tick2()

    groups = pa.group_turns_hermes(
        vendor_ingest.read_hermes_session(str(path), session_ids=[SESSION, child])[0])
    assert groups[-1]["carried_prompt"] is True and groups[-1]["replay"] is False

    text = chat_text(chatdir)
    assert "ANSWER TO UNLEDGERED PROMPT" not in text, \
        "a copy manufactured an authorization the original never had"
    assert text.count("- assistant") == 1
    assert text.count("- user") == 1
    assert report[PANE]["held_for_alignment"] == 1
    assert "reason=no_ledger_user_turn" in report[PANE]["hold_reason"]
    assert psr.lookup(PANE)["hold_reason"] == report[PANE]["hold_reason"]


def test_an_UNLEDGERED_prompt_carried_across_the_boundary_is_held_and_says_so(chatdir, tmp_path):
    """The same rule with no ambiguity to hide behind: a prompt that never had a ledger turn of
    its own, re-written into the continuation and answered there. The twin it names has no ledger
    owner, so neither has the copy — held, with the reason an operator can read."""
    path = bind(tmp_path)
    ledger_user("hi")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "hello")
    add_user(path, SESSION, "a prompt this pane's ledger never sent")     # in flight, unledgered
    tick2()

    child = compress_to(path, SESSION, "20260815_102011_noledg")
    add_user(path, child, "a prompt this pane's ledger never sent")
    add_assistant(path, child, "SECRET-UNOWNED-REPLY")
    report = tick2()

    text = chat_text(chatdir)
    assert "SECRET-UNOWNED-REPLY" not in text, "an assistant-only turn was published"
    assert text.count("- assistant") == 1
    assert report[PANE]["held_for_alignment"] == 1
    assert "reason=no_ledger_user_turn" in report[PANE]["hold_reason"]


def test_carried_from_names_the_ROW_the_copy_came_from(tmp_path):
    """The provenance the coordinator asks about is the adapter's, and it is a row identity —
    the ancestor group's own `prompt_uuid` — not a text lookup."""
    path = make_db(tmp_path / ".hermes" / "state.db")
    add_session(path, SESSION)
    first = add_user(path, SESSION, "the one and only prompt")
    add_assistant(path, SESSION, "an answer")
    child = compress_to(path, SESSION, "20260815_102012_prov00")
    copy = add_user(path, child, "the one and only prompt")
    add_assistant(path, child, "an answer")
    records, _ = vendor_ingest.read_hermes_session(str(path), session_ids=[SESSION, child])
    groups = pa.group_turns_hermes(records)
    assert groups[1]["carried_prompt"] is True
    assert groups[1]["carried_from"] == str(first), "the copy must name its own original"
    assert groups[0]["prompt_uuid"] == str(first) and groups[1]["prompt_uuid"] == str(copy)
    assert groups[0]["carried_from"] is None


#: hermes' compression makes exactly ONE rewrite to text it keeps: an image part persisted as
#: `[screenshot]` becomes `[Attached image — stripped after compression]` in the continuation
#: (`agent/context_compressor.py:407`). Measured on the operator's own store — message 2979 is
#: that rewrite of message 2078.
_IMAGE_ORIGINAL = "inspect this image\n\n[screenshot]"
_IMAGE_CARRIED = "inspect this image\n\n[Attached image — stripped after compression]"


def test_the_image_placeholder_the_compression_REWRITES_is_still_the_same_row(tmp_path):
    """Without folding that rewrite the whole burst of a continuation goes unrecognised, because
    its very first row is the one carrying an image."""
    rows = _rows(("root", "user", _IMAGE_ORIGINAL), ("root", "assistant", "sure"),
                 ("child", "user", _IMAGE_CARRIED), ("child", "assistant", "sure"),
                 ("child", "user", "and now something new"), ("child", "assistant", "ok"))
    assert [g["replay"] for g in pa.group_turns_hermes(rows)] == [False, True, False]


def test_an_AUTHORIZED_image_prompt_carried_IN_FLIGHT_is_written_not_held(chatdir, tmp_path):
    """THE AUDIT'S REPRO (2026-08-16 rework #4) — the in-flight form of the same rewrite, which
    the pure-replay pin above cannot reach.

    The operator's image prompt is ledgered and still IN FLIGHT when the compression fires, so
    its prompt is re-written into the continuation — with `[screenshot]` rewritten — and the
    answer arrives there, live. The turn is owned: its own twin claimed the ledger turn. Deciding
    inheritance by comparing prompt TEXT found two different strings and held a reply that had an
    owner all along; inheritance runs on the TURN IDENTITY the adapter names, so it does not."""
    path = bind(tmp_path)
    ledger_user(_IMAGE_ORIGINAL)
    original = add_user(path, SESSION, _IMAGE_ORIGINAL)      # ...still in flight at the split
    tick2()

    child = compress_to(path, SESSION, "20260815_102013_image0")
    add_user(path, child, _IMAGE_CARRIED)
    add_assistant(path, child, "VISIBLE IMAGE ANSWER")
    report = tick2()

    groups = pa.group_turns_hermes(
        vendor_ingest.read_hermes_session(str(path), session_ids=[SESSION, child])[0])
    assert groups[1]["carried_prompt"] is True and groups[1]["replay"] is False
    assert groups[1]["carried_from"] == str(original), "the rewrite still names its own original"
    assert groups[1]["carried_candidates"] == (str(original),)

    text = chat_text(chatdir)
    assert text.count("VISIBLE IMAGE ANSWER") == 1, "an owned reply was held as unowned"
    assert text.count("- assistant") == 1
    assert report[PANE]["held_for_alignment"] == 0
    assert report[PANE]["hold_reason"] == ""


def test_an_UNLEDGERED_image_prompt_carried_in_flight_is_still_refused(chatdir, tmp_path):
    """...and the rewrite does not become a way around the ledger: the same shape with no ledger
    turn behind it is still held, with the reason an operator can read."""
    path = bind(tmp_path)
    ledger_user("hi")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "hello")
    add_user(path, SESSION, _IMAGE_ORIGINAL)                 # in flight AND unledgered
    tick2()

    child = compress_to(path, SESSION, "20260815_102014_image1")
    add_user(path, child, _IMAGE_CARRIED)
    add_assistant(path, child, "SECRET-UNOWNED-IMAGE-ANSWER")
    report = tick2()

    assert "SECRET-UNOWNED-IMAGE-ANSWER" not in chat_text(chatdir)
    assert report[PANE]["held_for_alignment"] == 1
    assert "reason=no_ledger_user_turn" in report[PANE]["hold_reason"]


def test_a_prompt_repeated_after_a_compression_with_the_SAME_answer_is_still_a_turn(chatdir,
                                                                                    tmp_path):
    """THE AUDIT'S REPRO (2026-08-16 rework #2) — the residue the positional rule closes.

    The operator asks the same thing either side of a compression and hermes answers it exactly
    the same way. Nothing about that is a re-flush: it is two durable operator turns and two
    replies, and collapsing the second one was a silent drop with `hold_reason` empty and health
    green — the very shape this card exists to end."""
    path = bind(tmp_path)
    ledger_user("repeat this prompt")
    add_user(path, SESSION, "repeat this prompt")
    add_assistant(path, SESSION, "SAME ANSWER")
    tick2()

    child = compress_to(path, SESSION, "20260815_102007_same00")
    add_user(path, child, "repeat this prompt")                    # the re-flush, verbatim
    add_assistant(path, child, "SAME ANSWER")
    ledger_user("repeat this prompt")                              # ...typed AGAIN, for real
    add_user(path, child, "repeat this prompt")
    add_assistant(path, child, "SAME ANSWER")                      # ...and answered the same way
    report = tick2()

    text = chat_text(chatdir)
    assert text.count("- user") == 2, "two durable operator turns"
    assert text.count("- assistant") == 2, "the second real reply was dropped"
    assert text.count("SAME ANSWER") == 2
    assert report[PANE]["held_for_alignment"] == 0
    assert report[PANE]["unowned_replies"] == 0
    assert report[PANE]["hold_reason"] == ""
    assert not psr.lookup(PANE)["health"]["stopped"]


def test_the_shipped_in_session_repeat_pin_still_holds_end_to_end(chatdir, tmp_path):
    """The lane's shipped rule, restated against the replay classifier: inside ONE session an
    identical prompt answered identically is two turns and stays two turns."""
    path = bind(tmp_path)
    ledger_user("ping")
    ledger_user("ping")
    add_user(path, SESSION, "ping")
    add_assistant(path, SESSION, "pong")
    add_user(path, SESSION, "ping")
    add_assistant(path, SESSION, "pong")
    tick2()
    assert chat_text(chatdir).count("pong") == 2


def test_an_unaligned_turn_with_a_FAMILIAR_reply_still_says_no_ledger_user_turn(chatdir,
                                                                                tmp_path):
    """THE AUDIT'S REPRO (2026-08-16 rework #1, finding 2). Reply-text equality alone does not
    prove anything: a genuinely different prompt whose answer happens to read the same is a turn
    this Conversation has NOT carried, and the reason an operator is shown must say so. The
    replay rule above is keyed on the PROMPT and the SESSION as well, which is why it cannot make
    this claim."""
    path = bind(tmp_path)
    ledger_user("first prompt")
    add_user(path, SESSION, "first prompt")
    add_assistant(path, SESSION, "same short answer")
    tick2()

    add_user(path, SESSION, "genuinely new prompt with no ledger turn")
    add_assistant(path, SESSION, "same short answer")
    report = tick2()
    assert "reason=no_ledger_user_turn" in report[PANE]["hold_reason"]
    assert "prompt='genuinely new prompt with no ledger turn'" in report[PANE]["hold_reason"]
    assert report[PANE]["held_for_alignment"] == 1


def test_the_rewrite_GATE_covers_the_continuation_too(chatdir, tmp_path):
    """The chain widens what the cursor has consumed, so it widens what the seal protects: a
    row edited under the cursor stops the lane whichever session of the chain it lives in.
    `messages.id` is store-wide, so the seal needs no new key."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("hi")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "hello")
    child = compress_to(path, SESSION, "20260815_102005_sealed")
    ledger_user("carry on")
    add_user(path, child, "carry on")
    mid = add_assistant(path, child, "carrying on.")
    tick2()
    assert "carrying on." in chat_text(chatdir)
    assert not psr.lookup(PANE)["health"]["stopped"]

    edit_content(path, mid, "carrying on, REWRITTEN under the cursor.")
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "store_rewritten_under_cursor"}
    health = psr.lookup(PANE)["health"]
    assert health["stopped"] is True
    assert health["diagnostic"] == f"store_rewritten_under_cursor:digest:{mid}"


def test_two_continuations_of_one_compressed_session_are_UNBINDABLE(chatdir, tmp_path):
    """AMBIGUITY IS NEVER NEWEST-WINS, one table over from the binder's own rule: hermes writes
    exactly ONE continuation per compression, so two is a shape this build must not guess past.
    The lane stops and names it rather than following a fork."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("hi")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "hello")
    compress_to(path, SESSION, "20260815_102001_fork01")
    add_session(path, "20260815_102002_fork02", cwd=None, parent=SESSION)
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": f"compression_chain_ambiguous:{SESSION[:16]}:2"}
    health = psr.lookup(PANE)["health"]
    assert health["stopped"] is True
    assert health["diagnostic"].startswith("compression_chain_ambiguous:")


def test_a_SUBAGENT_child_is_never_followed(chatdir, tmp_path):
    """`parent_session_id` is ALSO how a subagent session names its spawner
    (`tools/delegate_tool.py`) — 4 measured on this box, every one `source='subagent'` under a
    parent whose `end_reason` is NULL. Both narrowings are checked, and either alone would have
    been enough: a live parent has no continuation, and a subagent is not the same source."""
    path = bind(tmp_path)
    ledger_user("delegate something")
    add_user(path, SESSION, "delegate something")
    add_assistant(path, SESSION, "on it.")
    add_session(path, "20260815_102003_sub000", cwd=None, parent=SESSION, source="subagent")
    add_user(path, "20260815_102003_sub000", "SECRET-SUBAGENT-PROMPT")
    add_assistant(path, "20260815_102003_sub000", "SECRET-SUBAGENT-REPLY")
    tick2()
    text = chat_text(chatdir)
    assert "on it." in text
    assert "SECRET-SUBAGENT" not in text, "a subagent session is not this pane's conversation"
    assert vendor_ingest.hermes_session_chain(str(path), SESSION) == ([SESSION], "")

    # ...and neither is a same-source child of a session that ended any other way.
    end_session(path, SESSION, "cli_close")
    assert vendor_ingest.hermes_session_chain(str(path), SESSION) == ([SESSION], "")


def test_a_compression_split_whose_child_was_never_indexed_SAYS_SO(chatdir, tmp_path):
    """hermes' compression split is two writes and its own except-branch logs "Session DB
    compression split failed — new session will NOT be indexed". When that fires the pane keeps
    talking into a session that exists nowhere and no reader can recover it — so the payload says
    the source moved, rather than showing a healthy lane with a hole in it.

    NOT a health stop, on purpose: hermes creates the child ~1.5 ms after ending the parent
    (measured), and a stopped lane cannot recover on its own while this state does — the note is
    recomputed every tick and retires itself the moment the continuation appears."""
    path = bind(tmp_path)
    ledger_user("hi")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "hello")
    tick2()
    assert psr.lookup(PANE).get("hold_reason", "") == ""

    end_session(path, SESSION, "compression")            # ...and no child row ever appears
    report = tick2()
    assert report[PANE]["hold_reason"] == pa._HERMES_ROTATED_NOTE
    assert psr.lookup(PANE)["hold_reason"].startswith("source_rotated:")
    assert not psr.lookup(PANE)["health"]["stopped"], "a recoverable state is not a health stop"

    add_session(path, "20260815_102004_late00", cwd=None, parent=SESSION)
    ledger_user("still there?")
    add_user(path, "20260815_102004_late00", "still there?")
    add_assistant(path, "20260815_102004_late00", "still here.")
    report = tick2()
    assert report[PANE]["hold_reason"] == "", "the note must retire itself"
    assert "still here." in chat_text(chatdir)


def test_a_foreign_session_row_is_STILL_fail_closed(chatdir, tmp_path):
    """The health gate's session check survives the chain: a row of another session is admitted
    ONLY when the reader itself states hermes' parent link put it there (`continuation_root`).
    A reader defect that read somebody else's session carries no such marker."""
    good = {"id": 1, "session_id": "other", "role": "user", "content": "x", "timestamp": 1.0,
            "continuation_root": SESSION}
    assert pa.format_health_hermes([good], SESSION) == ""
    stray = dict(good)
    del stray["continuation_root"]
    assert pa.format_health_hermes([stray], SESSION).startswith("session_id_mismatch:")
    stray["continuation_root"] = "a-third-session"
    assert pa.format_health_hermes([stray], SESSION).startswith("session_id_mismatch:")


def test_a_chain_deeper_than_the_walk_bound_FAILS_CLOSED(chatdir, tmp_path):
    """THE AUDIT'S REPRO (2026-08-16 rework #1, finding 3). The walk's runaway bound is a
    backstop, not a working size — but reaching it used to return the first sessions as if they
    were the whole conversation, dropping every reply past the cap with NO visible reason: the
    exact silence this card exists to end. A chain still continuing at the bound is named and
    stops the lane, and the diagnostic reaches the payload."""
    path = bind(tmp_path, first_reply_written=True, session="s00")
    ledger_user("hi")
    add_user(path, "s00", "hi")
    add_assistant(path, "s00", "hello")
    tick2()
    assert "hello" in chat_text(chatdir)

    deep = pa.vendor_ingest._HERMES_CHAIN_MAX + 2
    for i in range(deep):
        compress_to(path, f"s{i:02d}", f"s{i + 1:02d}")
    chain, diagnostic = vendor_ingest.hermes_session_chain(str(path), "s00")
    assert diagnostic.startswith("compression_chain_too_deep:"), diagnostic
    assert len(chain) <= pa.vendor_ingest._HERMES_CHAIN_MAX + 1

    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": diagnostic}
    health = psr.lookup(PANE)["health"]
    assert health["stopped"] is True
    assert health["diagnostic"].startswith("compression_chain_too_deep:"), \
        "a truncated conversation must never be served as a whole one"


def test_hermes_session_chain_at_its_own_door(tmp_path):
    """The walk itself: hermes' own link, followed as deep as it goes, oldest first."""
    path = make_db(tmp_path / ".hermes" / "state.db")
    add_session(path, SESSION)
    assert vendor_ingest.hermes_session_chain(str(path), SESSION) == ([SESSION], "")
    a = compress_to(path, SESSION, "20260815_102010_aaaaaa")
    b = compress_to(path, a, "20260815_102011_bbbbbb")
    assert vendor_ingest.hermes_session_chain(str(path), SESSION) == ([SESSION, a, b], "")
    assert vendor_ingest.hermes_continuation_pending(str(path), b) is False
    end_session(path, b, "compression")
    assert vendor_ingest.hermes_continuation_pending(str(path), b) is True
    assert vendor_ingest.hermes_session_chain(str(tmp_path / "gone.db"), SESSION) == \
        ([SESSION], ""), "an unreadable store is 'just the bound session', never a verdict"


def test_the_chain_is_read_as_ONE_stream_in_store_id_order(tmp_path):
    """`messages.id` is a STORE-WIDE AUTOINCREMENT, so the concatenation is still the stream in
    order — and every continuation row carries the reader's own `continuation_root` statement."""
    path = make_db(tmp_path / ".hermes" / "state.db")
    add_session(path, SESSION)
    add_user(path, SESSION, "first")
    child = compress_to(path, SESSION, "20260815_102012_cccccc")
    add_user(path, child, "second")
    records, diagnostic = vendor_ingest.read_hermes_session(
        str(path), session_ids=[SESSION, child])
    assert diagnostic == ""
    assert [r["content"] for r in records] == ["first", "second"]
    assert [r["id"] for r in records] == sorted(r["id"] for r in records)
    assert "continuation_root" not in records[0]
    assert records[1]["continuation_root"] == SESSION


# ------------------------------------------- hermes' machine text riding the USER role (census)

#: hermes' OWN literals, quoted from its source — it injects each into the same pending-input
#: queue a typed prompt arrives on, so each becomes an ordinary `user` row it then ANSWERS.
_MACHINE_ROWS = (
    "[IMPORTANT: Background process proc_abc completed (exit code 0).\nCommand: sleep 90\n"
    "Output:\nLIGHTHOUSE-BEACON-DONE]",
    "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted into the summary below.",
    "[Your active task list was preserved across context compression]\n- [>] finish the story",
    "You've reached the maximum number of tool-calling iterations allowed. Summarise and stop.",
)


@pytest.mark.parametrize("injected", _MACHINE_ROWS)
def test_a_machine_injected_user_row_is_a_WRAPPER_and_its_reply_is_COUNTED(chatdir, tmp_path,
                                                                          injected):
    """hermes has NO synthetic flag on the user role (grok has `synthetic_reason`, opencode a
    typed part; hermes has nothing but the text head — codex's position), so its own machine
    text opens a turn nobody typed. Left as a real prompt it can never align, and the reply
    hermes gives it — out loud, on screen — was withheld for the life of the pane.

    58 such rows over the live store, stranding 744 assistant rows / 334,253 characters. The
    boundary stays real (the group opens, the neighbouring replies never merge across it); the
    group is a WRAPPER; and the reply is COUNTED into the operator-visible `reply_unowned:`
    clause instead of vanishing."""
    path = bind(tmp_path)
    ledger_user("start the job")
    add_user(path, SESSION, "start the job")
    add_assistant(path, SESSION, "Started.")
    add_user(path, SESSION, injected)
    add_assistant(path, SESSION, "SECRET-MACHINE-ANSWER, said out loud.")
    report = tick2()

    text = chat_text(chatdir)
    assert "Started." in text
    assert "SECRET-MACHINE-ANSWER" not in text, "a wrapper group's reply is never quoted"
    assert text.count("- assistant") == 1, "and it never merges into the neighbour's reply"
    assert report[PANE]["held_for_alignment"] == 0, "a wrapper is not a held turn"
    assert report[PANE]["unowned_replies"] == 1
    reason = psr.lookup(PANE)["hold_reason"]
    assert reason.startswith("reply_unowned:1 reply record(s) belong to no turn;")
    assert "SECRET-MACHINE-ANSWER" in reason, "the reason names what is missing"


def test_the_census_is_SILENT_on_a_healthy_session(chatdir, tmp_path):
    """A reason that cries wolf is worth no more than the silence it replaced: an ordinary
    exchange counts nothing, and neither does a turn merely HELD for its ledger (the
    `reply_held:` clause already speaks for those)."""
    path = bind(tmp_path)
    ledger_user("hi")
    add_user(path, SESSION, "hi")
    add_assistant(path, SESSION, "hello")
    add_user(path, SESSION, "a prompt with no ledger turn yet")
    add_assistant(path, SESSION, "its reply, held not dropped")
    report = tick2()
    assert report[PANE]["unowned_replies"] == 0
    reason = psr.lookup(PANE)["hold_reason"]
    assert "reply_unowned" not in reason
    assert reason.startswith("reply_held:1 settled turn(s) not written;")

    ledger_user("a prompt with no ledger turn yet")
    report = tick2()
    assert report[PANE]["hold_reason"] == "", "the whole field retires when the turn lands"
    assert "its reply, held not dropped" in chat_text(chatdir)


def test_unowned_replies_hermes_at_its_own_door():
    """The hook itself: the wrapper case, the no-open-group orphan, the rewound row that is
    never counted, and a row with no integer id keyed by stream index."""
    rows = [
        {"id": 1, "role": "assistant", "content": "ORPHAN, before any prompt", "active": 1},
        {"id": 2, "role": "user", "content": "a typed prompt", "active": 1},
        {"id": 3, "role": "assistant", "content": "its reply", "active": 1},
        {"id": 4, "role": "user", "content": "[CONTEXT COMPACTION — REFERENCE ONLY] …",
         "active": 1},
        {"id": 5, "role": "assistant", "content": "the machine turn's answer", "active": 1},
        {"id": 6, "role": "assistant", "content": "REWOUND, never counted", "active": 0},
        {"role": "assistant", "content": "no id at all", "active": 1},
    ]
    groups = pa.group_turns_hermes(rows)
    stray = pa.unowned_replies_hermes(rows, groups)
    assert [k for k, _ in stray] == ["1", "5", "index:6"]
    assert "its reply" not in [t for _, t in stray]


# --------------------------------------------------------------- Hermes 1.0 session labels

def _v1_db(path: Path) -> Path:
    """Hermes 1.0's store: the same tables plus `created_source` (schema 35). A pane's REPL session
    is stored as source='local', created_source='cli' (gateway/session_policy.py STORED_AS_LOCAL)."""
    make_db(path)
    con = sqlite3.connect(str(path))
    with con:
        con.execute("ALTER TABLE sessions ADD COLUMN created_source TEXT")
    con.close()
    return path


def _label(path: Path, sid, created):
    con = sqlite3.connect(str(path))
    with con:
        con.execute("UPDATE sessions SET created_source = ? WHERE id = ?", (created, sid))
    con.close()


def test_hermes_1_cli_sessions_stored_as_local_are_candidates(tmp_path):
    """Hermes 1.0 stores a cli pane's session as local/cli; desktop, tui, oneshot, tool and
    platform sessions stay out, and a legacy 0.x 'cli' row in the same store still counts."""
    path = _v1_db(tmp_path / "state.db")
    t0 = _now()
    rows = {"20261210_000001_pane000": ("local", "cli"), "20261210_000002_desk000": ("local", "gui"),
            "20261210_000003_tui0000": ("local", "tui"), "20261210_000004_oneshot": ("oneshot", "oneshot"),
            "20261210_000005_tool000": ("tool", "tool"), "20261210_000006_signal0": ("signal", None),
            "20261210_000007_legacy0": ("cli", None)}
    for i, (sid, (source, created)) in enumerate(rows.items()):
        add_session(path, sid, cwd="/tmp/x", started=t0 + i, source=source)
        _label(path, sid, created)
    found = vendor_ingest.hermes_session_candidates(str(path), cwd="/tmp/x", since_s=t0 - 60)
    assert [r["id"] for r in found] == ["20261210_000001_pane000", "20261210_000007_legacy0"]
    assert found[0]["created_source"] == "cli"
    assert vendor_ingest.hermes_row_is_cli(vendor_ingest.hermes_session_row(str(path), "20261210_000001_pane000"))
    assert not vendor_ingest.hermes_row_is_cli(vendor_ingest.hermes_session_row(str(path), "20261210_000002_desk000"))


def test_hermes_0x_store_without_created_source_still_reads(tmp_path):
    """A 0.x store has no created_source column: the query must not ask for it."""
    path = make_db(tmp_path / "state.db")
    add_session(path, SESSION, cwd="/tmp/x")
    found = vendor_ingest.hermes_session_candidates(str(path), cwd="/tmp/x")
    assert [r["id"] for r in found] == [SESSION] and found[0]["created_source"] is None
    row = vendor_ingest.hermes_session_row(str(path), SESSION)
    assert row["source"] == "cli" and vendor_ingest.hermes_row_is_cli(row)


def test_discover_hermes_binding_binds_a_hermes_1_pane_session(tmp_path, monkeypatch):
    path = _v1_db(tmp_path / "state.db")
    add_session(path, SESSION, source="local")
    _label(path, SESSION, "cli")
    add_user(path, SESSION, "hi")
    monkeypatch.setattr(pa, "hermes_session_fds", lambda pid: {"dbs": [str(path)]})
    pane = {"pane_id": "probe", "pid": 1, "cwd": "/tmp/x"}
    record = {"minted_at": _iso(_now() - 5), "cwd": "/tmp/x"}
    out = pa.discover_hermes_binding(pane, record, age_s=60, timeout_s=120)
    assert out["bind"]["session_uuid"] == SESSION and out["bind"]["via"] == "fd+window"
