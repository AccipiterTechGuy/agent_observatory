"""The provider coordinator — the card's decisive tests, over SYNTHETIC claude JSONL.

FIXTURES, NOT REAL FILES. Record shapes follow the real ones (user/assistant records with uuid,
parentUuid, sessionId, isSidechain, timestamp, message.content blocks of text / tool_use /
tool_result / thinking, chained per turn via parentUuid) but every byte of content is invented
here — operator transcripts stay out of Git history entirely, by standing rule.

THE QUOTING TEST IS WHY THE CARD EXISTS: a reply whose prose quotes `● Bash(git status)` and a
real tool_use record are byte-identical to the screen after stripping. Here they are two
different typed records, and the test pins both directions at once.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from observatory import config
from chat_history import provider_coordinator as pc
from chat_history import provider_session_registry as psr
from chat_history import delivery_status
from chat_history import store


SESSION = "11111111-2222-4333-8444-555555555555"
PANE = "abcd1234ef56"


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "pane_logs" / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    store._DEDUP_CACHE.clear()
    pc._DIVERGENCE_WARNED.clear()
    yield d
    store._DEDUP_CACHE.clear()
    pc._DIVERGENCE_WARNED.clear()


def _pane(pane_id=PANE):
    return {"pane_id": pane_id, "addr": pane_id, "pid": 4242,
            "process_start_time": 1718524530.0, "created_at": 1718524530.0,
            "runtime": "claude", "command": "claude", "cwd": "/tmp/x"}


_COUNTER = {"n": 0}


def rec(rtype, blocks=None, *, parent=None, uuid=None, session=SESSION, sidechain=False,
        body=None, ts=None, **extra):
    """One synthetic claude JSONL record, in the REAL field shape."""
    _COUNTER["n"] += 1
    r = {"type": rtype,
         "uuid": uuid or f"00000000-0000-4000-8000-{_COUNTER['n']:012d}",
         "parentUuid": parent,
         "sessionId": session,
         "isSidechain": sidechain,
         "timestamp": ts or f"2026-08-14T08:{_COUNTER['n'] % 60:02d}:00.000Z"}
    if body is not None:
        r["message"] = {"content": body}
    elif blocks is not None:
        r["message"] = {"content": blocks}
    r.update(extra)
    return r


def text_block(t):
    return {"type": "text", "text": t}


def chain(*records):
    """Thread parentUuid through records in order (the real linked-list shape)."""
    prev = None
    for r in records:
        r["parentUuid"] = prev
        prev = r["uuid"]
    return list(records)


def write_jsonl(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def bind(tmp_path, pane_id=PANE, session=SESSION, first_reply_written=False) -> Path:
    """A provider-bound pane record pointing at a tmp transcript path."""
    path = tmp_path / "vendor" / f"{session}.jsonl"
    psr.record_spawn(pane_id, {
        "cli": "claude", "session_uuid": session, "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "",
        "cwd": "/tmp/x", "transcript_path": str(path),
        "minted_at": "2026-08-14T10:00:00+03:00",
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": first_reply_written,
    })
    return path


def tick2(panes=None):
    """Two coordinator passes: a static fixture file goes quiet on the second, which is when
    the TAIL turn settles (a turn followed by a later prompt settles on the first)."""
    pc.tick(panes or [_pane()])
    return pc.tick(panes or [_pane()])


_SEQ = {"n": 0}


def ledger_user(text, pane_id=PANE, source="observatory_sendbox"):
    """Simulate the ledger consumer: one durable ledger-owned user turn, the way the real
    consumer writes it (the coordinator NEVER writes user turns — it aligns to these).

    ``source`` is the INGRESS DOOR ptyd committed the line through — ``observatory_sendbox``
    for the send-box API, ``direct_terminal`` for keystrokes typed into the pane. Alignment is
    blind to it by design (both are durable operator input), and the card's sequence is run
    through both, so the tests below say which door they mean."""
    _SEQ["n"] += 1
    out = store.append_user_message(_pane(pane_id), text,
                                    source=source, input_seq=_SEQ["n"],
                                    session_started_at=1718524530.0)
    assert out.get("appended") is True, out
    return out


def chat_text(chatdir) -> str:
    files = sorted(chatdir.glob("*.md"))
    return files[0].read_text(encoding="utf-8") if files else ""


# ------------------------------------------------------------------ the quoting test, both ways

def test_quoted_tool_rows_survive_and_real_tool_use_never_appears(chatdir, tmp_path):
    """THE reason this card exists. (a) prose QUOTING `● Bash(git status)` and a `⎿` line is
    kept verbatim; (b) a real tool_use record contributes NOTHING to the Conversation. The
    screen path cannot make this distinction; the typed records can."""
    quoted = ("To check the tree the CLI renders a row like\n"
              "● Bash(git status)\n"
              "⎿ On branch main, nothing to commit\n"
              "and that rendering is exactly what my parser must not eat.")
    path = bind(tmp_path)
    ledger_user("explain the screen ambiguity")
    write_jsonl(path, chain(
        rec("user", body="explain the screen ambiguity"),
        rec("assistant", [text_block(quoted)]),
        rec("assistant", [{"type": "tool_use", "id": "toolu_01", "name": "Bash",
                           "input": {"command": "git status", "description": "check tree"}}]),
        rec("user", [{"type": "tool_result", "tool_use_id": "toolu_01",
                      "content": "On branch train/x — SECRET-TOOL-OUTPUT"}]),
        rec("assistant", [text_block("Done — that is the whole trick.")]),
    ))
    tick2()
    text = chat_text(chatdir)
    assert "● Bash(git status)" in text, "quoted prose was eaten — the screen defect, reborn"
    assert "⎿ On branch main, nothing to commit" in text
    # nothing from the REAL tool call or its result may appear
    assert "command: git status" not in text     # tool_use rendered form
    assert "check tree" not in text              # tool_use input
    assert "SECRET-TOOL-OUTPUT" not in text      # tool_result payload
    assert "Done — that is the whole trick." in text


# ------------------------------------------------------------------------------ turn grouping

def test_three_text_records_render_as_ONE_reply_in_order(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("tell me a story")
    write_jsonl(path, chain(
        rec("user", body="tell me a story"),
        rec("assistant", [text_block("Part one.")]),
        rec("assistant", [{"type": "tool_use", "id": "t1", "name": "Read",
                           "input": {"file_path": "/tmp/notes"}}]),
        rec("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "notes body"}]),
        rec("assistant", [text_block("Part two.")]),
        rec("assistant", [text_block("Part three.")]),
    ))
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "one prompt = ONE logical reply"
    body = text.split("- assistant", 1)[1]
    assert body.index("Part one.") < body.index("Part two.") < body.index("Part three.")


@pytest.fixture()
def athens_tz():
    """Pin the process's local zone to Europe/Athens where POSIX ``time.tzset`` exists;
    yields whether it did. Restored (and re-tzset) on teardown."""
    import os
    import time
    if not hasattr(time, "tzset"):
        yield False
        return
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/Athens"
    time.tzset()
    try:
        yield True
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def test_durable_provider_reply_publishes_exact_ledger_turn_fact(chatdir, tmp_path, athens_tz):
    """The registry fact follows Conversation durability and carries both clocks + identities."""
    path = bind(tmp_path)
    ledger_user("hi", source="direct_terminal")
    input_seq = _SEQ["n"]
    user = rec("user", body="hi", ts="2026-08-19T06:15:14.000Z")
    assistant = rec(
        "assistant", [text_block("hello")], parent=user["uuid"],
        ts="2026-08-19T06:15:15.000Z")
    write_jsonl(path, chain(user, assistant))

    # The typed provider record publishes immediately. Since 2026-10-02 claude's finished text
    # records are also written as they land (`Adapter.tail_streams`), so the reply is already
    # in the Conversation on this first tick — and stays ONE reply on the next.
    pc.tick([_pane()])
    fact = psr.lookup(PANE)["last_provider_turn_recorded"]
    assert fact["input_seq"] == input_seq
    assert fact["input_source"] == "direct_terminal"
    assert fact["provider"] == "provider_claude"
    assert fact["turn_seq"] == 0
    assert fact["record_uuids"] == [assistant["uuid"]]
    # The record's UTC stamp in LOCAL time. The fixture's tz is pinned to Athens (see
    # athens_tz) on POSIX, so a UTC runner still catches a local-vs-UTC regression; Windows
    # has no tzset, so there the expectation is computed from the runner's own zone.
    assert fact["provider_recorded_at"] == (
        "2026-08-19T09:15:15+03:00" if athens_tz else
        datetime(2026, 8, 19, 6, 15, 15, tzinfo=timezone.utc).astimezone().isoformat())
    assert fact["published_at"]
    assert chat_text(chatdir).count("hello") == 1
    pc.tick([_pane()])
    assert chat_text(chatdir).count("hello") == 1

    # Simulate the one crash window the publication order permits: Conversation/cursor durable,
    # registry fact absent.  The next coordinator replay repairs the fact without another reply.
    psr._update(PANE, lambda entry: entry.pop("last_provider_turn_recorded", None))
    assert "last_provider_turn_recorded" not in psr.lookup(PANE)
    pc.tick([_pane()])
    assert psr.lookup(PANE)["last_provider_turn_recorded"]["input_seq"] == input_seq
    assert chat_text(chatdir).count("hello") == 1


def test_timestamp_less_provider_publishes_at_coordinator_observation(chatdir, tmp_path):
    """Grok has no record timestamps; that must not suppress its completion fact entirely."""
    bind(tmp_path)
    ledger_user("hi", source="observatory_sendbox")
    observed = datetime.fromisoformat("2026-08-19T12:20:58+03:00")

    pc._publish_recorded_turn(
        PANE,
        pc._GROK_ADAPTER,
        {"seq": 0, "uuids": ["index:7"]},
        {"input_seq": _SEQ["n"], "source": "observatory_sendbox"},
        provider_when=None,
        now=observed,
    )

    fact = psr.lookup(PANE)["last_provider_turn_recorded"]
    assert fact["provider"] == "provider_grok"
    assert fact["input_seq"] == _SEQ["n"]
    assert fact["provider_recorded_at"] == observed.isoformat()
    assert fact["published_at"] == observed.isoformat()


def test_sidechain_thinking_tool_use_tool_result_never_appear(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("main question")
    main = chain(
        rec("user", body="main question"),
        rec("assistant", [{"type": "thinking", "thinking": "INVISIBLE-REASONING"}]),
        rec("assistant", [text_block("Visible answer.")]),
    )
    side = chain(
        rec("user", body="SUBAGENT-PROMPT", sidechain=True),
        rec("assistant", [text_block("SUBAGENT-REPLY")], sidechain=True),
    )
    write_jsonl(path, main + side)
    tick2()
    text = chat_text(chatdir)
    assert "Visible answer." in text
    assert "INVISIBLE-REASONING" not in text
    assert "SUBAGENT-PROMPT" not in text and "SUBAGENT-REPLY" not in text


def test_no_reply_is_written_until_its_ledger_user_turn_exists(chatdir, tmp_path):
    """THE ALIGNMENT RULE (audit rework #1, finding 1): the ledger consumer owns user turns,
    and the provider's `user` records are for alignment ONLY. With no ledger turn in the chat,
    a settled reply is HELD — never an assistant-only Conversation. The moment the ledger turn
    lands, the held reply follows it."""
    path = bind(tmp_path)
    write_jsonl(path, chain(
        rec("user", body="the typed prompt"),
        rec("assistant", [text_block("the reply")]),
    ))
    report = tick2()
    assert chat_text(chatdir) == "", "an assistant-only Conversation was written"
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("the typed prompt")          # the consumer catches up
    tick2()
    text = chat_text(chatdir)
    assert "the reply" in text
    assert text.count("- user") == 1, "exactly the ledger's user turn, none from the coordinator"
    assert "observatory_sendbox" in text, "the user turn carries the LEDGER door's provenance"
    assert text.index("- user") < text.index("- assistant"), "reply lands AFTER its user turn"


def test_coordinator_alignment_marks_exact_failed_seq_accepted_late(chatdir, tmp_path):
    path = bind(tmp_path)
    turn = ledger_user("the swallowed prompt")
    seq = turn["input_seq"]
    delivery_status.record(PANE, 1718524530.0, seq, source="observatory_sendbox",
                           state="failed", reason="no_positive_session_acceptance")
    delivery_status.record(PANE, 1718524530.0, seq + 1, source="observatory_sendbox",
                           state="failed", reason="no_positive_session_acceptance")
    write_jsonl(path, chain(
        rec("user", body="the swallowed prompt"),
        rec("assistant", [text_block("the late reply")]),
    ))
    tick2()
    rows = {row["input_seq"]: row for row in delivery_status.read(PANE, 1718524530.0)}
    assert rows[seq]["state"] == "accepted_late"
    assert rows[seq + 1]["state"] == "failed", "alignment may update only its matched seq"


# ---------------------------------------------------------------------------- identity, not content

def test_repeated_identical_replies_are_BOTH_stored(chatdir, tmp_path):
    """The screen path's content dedup would silently drop the second — the exact defect the
    identity-keyed write path exists to avoid."""
    path = bind(tmp_path)
    ledger_user("say ok"); ledger_user("say it again")
    write_jsonl(path, chain(
        rec("user", body="say ok"),
        rec("assistant", [text_block("OK, done.")]),
        rec("user", body="say it again"),
        rec("assistant", [text_block("OK, done.")]),
    ))
    tick2()
    text = chat_text(chatdir)
    assert text.count("OK, done.") == 2
    assert text.count("- assistant") == 2


def test_restart_reappends_nothing(chatdir, tmp_path):
    """Simulated observatory restart: process caches cleared, coordinator re-created over the
    SAME JSONL + cursor. Zero re-appended turns."""
    path = bind(tmp_path)
    ledger_user("one"); ledger_user("two")
    write_jsonl(path, chain(
        rec("user", body="one"),
        rec("assistant", [text_block("first reply")]),
        rec("user", body="two"),
        rec("assistant", [text_block("second reply")]),
    ))
    tick2()
    before = chat_text(chatdir)
    assert before.count("- assistant") == 2
    store._DEDUP_CACHE.clear()          # the restart: all process-local state gone
    pc.tick([_pane()])
    pc.tick([_pane()])
    assert chat_text(chatdir) == before, "a restart re-appended provider turns"


def test_even_a_LOST_cursor_replays_into_refusals_not_duplicates(chatdir, tmp_path):
    """Belt and braces: turn_seq is the group's ordinal IN THE FILE, and the `provider#seq`
    heading marker is seeded back from the .md — so losing the coordinator's cursor file
    entirely still cannot duplicate a turn."""
    path = bind(tmp_path)
    ledger_user("one")
    write_jsonl(path, chain(
        rec("user", body="one"),
        rec("assistant", [text_block("only reply")]),
        rec("user", body="two"),
    ))
    tick2()
    before = chat_text(chatdir)
    for state_file in (chatdir / pc._STATE_DIR).glob("*.json"):
        state_file.unlink()
    store._DEDUP_CACHE.clear()
    tick2()
    assert chat_text(chatdir) == before


def test_the_store_is_keyed_on_record_uuids_seq_second_content_never(chatdir):
    """The card's identity rule at the store door: the assistant record uuids are the primary
    key (same uuid never stores twice, under ANY seq), the seq marker is the durable fallback,
    and content is never consulted — identical text under a genuinely new identity is a new
    turn."""
    pane = _pane("cafe00112233")
    r1 = store.append_provider_assistant_message(
        pane, "same words", provider=pc.PROVIDER, turn_seq=0, record_uuids=["uuid-a"])
    assert r1["appended"] is True
    r2 = store.append_provider_assistant_message(
        pane, "same words", provider=pc.PROVIDER, turn_seq=0, record_uuids=["uuid-a"])
    assert r2["appended"] is False and r2["skipped"] == "replayed_seq"
    # THE AUDIT'S EXACT HOLE: the same backing uuid arriving under a NEW seq is a replay of a
    # stored turn, not a new one — refused on identity, before any content comparison.
    r2b = store.append_provider_assistant_message(
        pane, "different words entirely", provider=pc.PROVIDER, turn_seq=7,
        record_uuids=["uuid-a"])
    assert r2b["appended"] is False and r2b["skipped"] == "replayed_identity"
    r3 = store.append_provider_assistant_message(
        pane, "same words", provider=pc.PROVIDER, turn_seq=1, record_uuids=["uuid-b"])
    assert r3["appended"] is True, "identical text under a NEW identity is a new turn"
    text = (Path(r3["path"])).read_text(encoding="utf-8")
    assert text.count("same words") == 2
    assert f"[{pc.PROVIDER}#0]" in text and f"[{pc.PROVIDER}#1]" in text
    # no identity, no write — the signature's contract, not a default
    r4 = store.append_provider_assistant_message(
        pane, "orphan text", provider=pc.PROVIDER, turn_seq=2, record_uuids=[])
    assert r4["ok"] is False and r4["skipped"] == "no_identity"


# ------------------------------------------------------------------------- the settle rule

def test_open_turn_streams_finished_text_and_stays_ONE_reply(chatdir, tmp_path):
    """Was `test_tail_turn_waits_while_mid_tool…`: the open turn used to show nothing until it
    settled, which left a crew/train pane (one long turn per role) blank for the whole role.
    claude's text records are final when written, so they are shown as they land; the turn is
    still ONE section, and it is not reported as a finished reply while a tool is running."""
    path = bind(tmp_path)
    ledger_user("do the thing")
    mid_tool = chain(
        rec("user", body="do the thing"),
        rec("assistant", [text_block("Starting.")]),
        rec("assistant", [{"type": "tool_use", "id": "t9", "name": "Bash",
                           "input": {"command": "sleep 60"}}]),
    )
    write_jsonl(path, mid_tool)
    pc.tick([_pane()])
    early = chat_text(chatdir)
    assert early.count("- assistant") == 1 and "Starting." in early
    assert "sleep 60" not in early, "a tool call is never conversation"
    assert "last_provider_turn_recorded" not in psr.lookup(PANE), \
        "an open turn must not be reported as a finished reply"
    assert pc._load_state(PANE, SESSION)["tail_pending"] is True, "still in flight"
    pc.tick([_pane()]); pc.tick([_pane()])
    assert chat_text(chatdir) == early, "idle ticks on an open turn rewrite nothing"
    # extend the SAME chain by hand (chain() would reset the parents)
    tool_result = rec("user", [{"type": "tool_result", "tool_use_id": "t9", "content": "done"}],
                      parent=mid_tool[-1]["uuid"])
    closing = rec("assistant", [text_block("Finished cleanly.")], parent=tool_result["uuid"])
    write_jsonl(path, mid_tool + [tool_result, closing])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1
    assert "Starting." in text and "Finished cleanly." in text


def test_an_interrupted_tail_still_lands_after_the_stall_window(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("go")
    write_jsonl(path, chain(
        rec("user", body="go"),
        rec("assistant", [text_block("Half an answer, then Esc.")]),
        rec("assistant", [{"type": "tool_use", "id": "t2", "name": "Bash",
                           "input": {"command": "true"}}]),
    ))
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])
    assert "Half an answer, then Esc." in chat_text(chatdir)


def test_a_reply_growing_after_settle_stays_ONE_reply(chatdir, tmp_path):
    """The extend door: a settled tail that gains more text records is rewritten in place
    while it is still the chat's last section."""
    path = bind(tmp_path)
    ledger_user("story please")
    first = chain(
        rec("user", body="story please"),
        rec("assistant", [text_block("Chapter one.")]),
    )
    write_jsonl(path, first)
    tick2()
    assert chat_text(chatdir).count("- assistant") == 1
    more = rec("assistant", [text_block("Chapter two.")], parent=first[-1]["uuid"])
    write_jsonl(path, first + [more])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "the grown turn must stay ONE reply"
    assert "Chapter one." in text and "Chapter two." in text


def test_a_written_reply_records_its_ledger_alignment(chatdir, tmp_path):
    """The reply→prompt pairing the Conversation serves is written WITH the reply: the
    store's identity sidecar names the exact committed ledger turn (door + seq) each provider
    group aligned to — the record that lets the served view pair by identity, never position."""
    path = bind(tmp_path)
    first_user = ledger_user("first question")                                  # the send-box door
    second_user = ledger_user("second question", source="direct_terminal")      # the terminal door
    write_jsonl(path, chain(
        rec("user", body="first question"),
        rec("assistant", [text_block("answer one")]),
        rec("user", body="second question"),
        rec("assistant", [text_block("answer two")]),
    ))
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 2
    assert text.count("[provider_claude#") == 2     # headings keep their exact provenance bytes
    chat_id = store.lookup_chat_id(_pane())
    assert store.provider_turn_alignment(chat_id) == {
        0: {"input_seq": first_user["input_seq"], "input_source": "observatory_sendbox"},
        1: {"input_seq": second_user["input_seq"], "input_source": "direct_terminal"},
    }


# ------------------------------------------------------------------ fallback + format health

def test_a_transcript_that_never_appears_falls_back_permanently_and_visibly(chatdir, tmp_path):
    bind(tmp_path)   # path is never written
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "transcript_never_appeared"
    assert rec_["requested_source"] == "provider"


def test_a_sessionId_mismatch_falls_back_before_first_reply(chatdir, tmp_path):
    path = bind(tmp_path)
    write_jsonl(path, chain(
        rec("user", body="hi", session="99999999-8888-4777-8666-555555555544"),
        rec("assistant", [text_block("hello")], session="99999999-8888-4777-8666-555555555544"),
    ))
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"].startswith("session_id_mismatch")
    assert chat_text(chatdir) == "", "nothing was written on a failed binding"


def test_required_identifiers_disappearing_stops_writes_and_keeps_what_exists(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one")
    good = chain(
        rec("user", body="one"),
        rec("assistant", [text_block("kept reply")]),
        rec("user", body="two"),
    )
    write_jsonl(path, good)
    tick2()
    assert "kept reply" in chat_text(chatdir)
    drifted = dict(rec("assistant", [text_block("post-drift reply")], parent=good[-1]["uuid"]))
    del drifted["uuid"]                     # the self-updated binary dropped an identifier
    write_jsonl(path, good + [drifted])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "required_identifier_missing" in rec_["health"]["diagnostic"]
    assert rec_["effective_source"] == "provider", "written turns remain the Conversation"
    assert "kept reply" in chat_text(chatdir)
    assert "post-drift reply" not in chat_text(chatdir), "never guess past a shape change"


def test_unknown_record_types_past_the_threshold_stop_writes(chatdir, tmp_path):
    path = bind(tmp_path, first_reply_written=True)
    records = chain(rec("user", body="one"), rec("assistant", [text_block("r")]))
    records += [rec("wormhole-frame", body=None) for _ in range(10)]
    write_jsonl(path, records)
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("unknown_record_types")


def test_a_file_shrinking_under_the_cursor_stops_writes(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one")
    full = chain(
        rec("user", body="one"),
        rec("assistant", [text_block("a perfectly fine reply, long enough to notice")]),
        rec("user", body="two"),
    )
    write_jsonl(path, full)
    tick2()
    assert "perfectly fine reply" in chat_text(chatdir)
    write_jsonl(path, full[:1])            # the file was truncated/rewritten underneath us
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "transcript_shrank_under_cursor" in rec_["health"]["diagnostic"]
    assert "perfectly fine reply" in chat_text(chatdir), "what was written stays intact"


def test_a_health_stopped_pane_is_skipped_not_retried(chatdir, tmp_path):
    path = bind(tmp_path)
    write_jsonl(path, chain(rec("user", body="x"), rec("assistant", [text_block("y")])))
    psr.mark_health_stop(PANE, "frozen by test")
    report = pc.tick([_pane()])
    assert report[PANE] == {"skipped": "health_stopped"}


# --------------------------------------------------------------------- the screen-side control

def test_screen_control_warns_on_material_divergence_and_only_once(chatdir, tmp_path, caplog):
    path = bind(tmp_path)
    ledger_user("q"); ledger_user("next")
    write_jsonl(path, chain(
        rec("user", body="q"),
        rec("assistant", [text_block("The provider-side reply, comfortably past forty characters.")]),
        rec("user", body="next"),
        rec("assistant", [text_block("A second settled reply so the tail is closed.")]),
    ))
    tick2()
    agreeing = ["● assistant", "The provider-side reply, comfortably past forty characters."]
    assert pc.screen_control_check(PANE, agreeing) == 0
    diverging = ["● assistant",
                 "A completely different screen-side reply the provider file never contained."]
    import logging as _logging
    with caplog.at_level(_logging.WARNING):
        assert pc.screen_control_check(PANE, diverging) == 1
        # The measured Antigravity artifact shrank on every repaint, so exact digests made it
        # look new every tick.  Strict containment remains the same rate-limited incident.
        shrinking = ["● assistant", diverging[1][:-16]]
        assert pc.screen_control_check(PANE, shrinking) == 0
        # Once the repaint tail falls below the material-divergence floor it is ignored; it
        # must not reopen as a fresh occurrence-1 warning while disappearing.
        for keep in (39, 24, 8):
            assert pc.screen_control_check(PANE, ["● assistant", diverging[1][:keep]]) == 0
        assert pc.screen_control_check(PANE, diverging) == 0
    warnings = [m for m in caplog.messages if "DIVERGENCE" in m]
    assert len(warnings) == 1 and "occurrence 1" in warnings[0]
    assert pc.screen_control_check(PANE, diverging) == 0, "warned once, not once per sweep"
    assert pc._DIVERGENCE_WARNED[PANE][0]["count"] == 4


def test_screen_control_is_inert_for_non_provider_panes(chatdir):
    assert pc.screen_control_check("not-a-provider-pane", ["● assistant", "x" * 80]) == 0


def test_screen_control_stays_quiet_while_a_turn_is_in_flight(chatdir, tmp_path):
    """Live-proven false positive (2026-08-14, four warnings on one story): mid-stream the
    screen is AHEAD of the store by design — the control must wait for the turn to settle."""
    path = bind(tmp_path)
    ledger_user("story")
    write_jsonl(path, chain(
        rec("user", body="story"),
        rec("assistant", [text_block("A long opening the coordinator has not settled yet, "
                                     "well past the forty character floor.")]),
    ))
    pc.tick([_pane()])   # ONE tick: the tail is observed but not yet written
    partial = ["● assistant",
               "A long opening the coordinator has not settled yet, well past the forty"]
    assert pc.screen_control_check(PANE, partial) == 0, "warned about an in-flight reply"
    pc.tick([_pane()])   # quiet second tick settles and writes the tail
    assert pc.screen_control_check(PANE, partial) == 0, "the settled reply CONTAINS this block"
    diverging = ["● assistant",
                 "Entirely different words the provider transcript has never once contained."]
    assert pc.screen_control_check(PANE, diverging) == 1


def test_screen_control_matches_a_tail_window_of_a_long_reply(chatdir, tmp_path):
    """The 4k-fold regression: a screen window deep inside a reply longer than the old head
    cap must still read as agreement."""
    path = bind(tmp_path)
    ledger_user("long story"); ledger_user("thanks")
    story = " ".join(f"sentence-{i} of the very long lighthouse story" for i in range(400))
    assert len(story) > 8000
    write_jsonl(path, chain(
        rec("user", body="long story"),
        rec("assistant", [text_block(story)]),
        rec("user", body="thanks"),
        rec("assistant", [text_block("Glad you liked the lighthouse story, truly.")]),
    ))
    tick2()
    tail_window = ["● assistant", story[-500:]]   # the screen scrolled: only the tail visible
    assert pc.screen_control_check(PANE, tail_window) == 0


def test_screen_control_stays_quiet_through_a_long_silent_generation(chatdir, tmp_path):
    """Live 2026-08-14, third false-positive class: claude writes the text record only at turn
    COMPLETION, so a 74s story streams to the screen while the JSONL sits at prompt+thinking.
    The stall path settles that tail as empty — which must NOT re-arm the control."""
    path = bind(tmp_path)
    ledger_user("story")
    write_jsonl(path, chain(
        rec("user", body="story"),
        rec("assistant", [{"type": "thinking", "thinking": "planning the story"}]),
    ))
    for _ in range(pc._STALL_TICKS + 3):     # well past the stall settle of the empty tail
        pc.tick([_pane()])
    streaming = ["● assistant",
                 "The half-rendered story text the file will only hold at completion time."]
    assert pc.screen_control_check(PANE, streaming) == 0


def test_screen_control_ignores_markdown_decoration_differences(chatdir, tmp_path):
    """Live 2026-08-14: the CLI RENDERS backticks/bold, so the screen parse lacks the
    decoration the provider text carries — that is rendering, not divergence."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_jsonl(path, chain(
        rec("user", body="hi"),
        rec("assistant", [text_block("I am ready to work in the `2026-08-14_0001` sandbox "
                                     "worktree on branch `train/2026-08-14_0001`, all clean.")]),
        rec("user", body="next"),
        rec("assistant", [text_block("A closing reply so the tail settles for the control.")]),
    ))
    tick2()
    rendered = ["● assistant",
                "I am ready to work in the 2026-08-14_0001 sandbox worktree on branch "
                "train/2026-08-14_0001, all clean."]
    assert pc.screen_control_check(PANE, rendered) == 0


# ------------------------------------------------------- rework #1: the audit's three findings

def test_wrapper_prompts_neither_align_nor_write(chatdir, tmp_path):
    """This system's own wrapper prompts (`<command-name>` traffic) are not conversation: they
    consume NO alignment slot and their chains write nothing — one ledger turn is enough for
    the one real prompt that follows a wrapper."""
    path = bind(tmp_path)
    ledger_user("real question")
    write_jsonl(path, chain(
        rec("user", body="<command-name>/model</command-name>"
                         "<command-message>model</command-message>"),
        rec("assistant", [text_block("COMMAND-ACK-NOISE")]),
        rec("user", body="real question"),
        rec("assistant", [text_block("The real answer.")]),
    ))
    tick2()
    text = chat_text(chatdir)
    assert "The real answer." in text, "the wrapper consumed the real prompt's alignment slot"
    assert "COMMAND-ACK-NOISE" not in text, "a wrapper chain's output is not conversation"


def test_an_EMPTY_sessionId_is_a_binding_failure_not_a_pass(chatdir, tmp_path):
    """Audit REPRO A: presence-only checking let sessionId:"" through. Empty is unbindable."""
    assert pc.format_health(
        [{"type": "user", "uuid": "u", "parentUuid": None, "sessionId": "",
          "message": {"content": "hi"}}],
        "11111111-2222-4333-8444-555555555555",
    ).startswith("required_identifier_missing:sessionId")
    path = bind(tmp_path)
    ledger_user("hi")
    write_jsonl(path, chain(
        rec("user", body="hi", session=""),
        rec("assistant", [text_block("hello")], session=""),
    ))
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"].startswith("required_identifier_missing:sessionId")
    assert "hello" not in chat_text(chatdir)


def test_a_malformed_MIDDLE_line_is_a_binding_failure(chatdir, tmp_path):
    """Audit REPRO B: `vendor_ingest.read_records` silently skips a malformed mid-file line —
    fine for a census, fatal for a writer. The coordinator's own reader fails closed."""
    path = bind(tmp_path)
    ledger_user("hi")
    good = chain(rec("user", body="hi"), rec("assistant", [text_block("MUST-NOT-STORE")]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(good[0]) + "\n{bad-json\n" + json.dumps(good[1]) + "\n",
                    encoding="utf-8")
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"].startswith("malformed_record_line:2")
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_a_half_written_TAIL_line_is_normal_life_not_a_failure(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("hi")
    good = chain(rec("user", body="hi"), rec("assistant", [text_block("stored fine")]),
                 rec("user", body="next"))
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(r) + "\n" for r in good) + '{"type":"assist'   # torn tail
    path.write_text(body, encoding="utf-8")
    tick2()
    assert psr.lookup(PANE)["effective_source"] == "provider"
    assert "stored fine" in chat_text(chatdir)


def test_an_unrelated_ledger_turn_authorizes_nothing(chatdir, tmp_path):
    """Re-audit finding 1: alignment is MATCHING, not counting. A durable ledger turn whose
    text is not this provider prompt's text holds the reply exactly like no turn at all."""
    path = bind(tmp_path)
    ledger_user("DIFFERENT ledger prompt")
    write_jsonl(path, chain(
        rec("user", body="provider prompt"),
        rec("assistant", [text_block("a reply that must stay held")]),
    ))
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 0
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("provider prompt")           # ...but the MATCHING turn releases it
    tick2()
    text = chat_text(chatdir)
    assert "a reply that must stay held" in text
    assert text.index("provider prompt") < text.index("a reply that must stay held")


def test_a_TERMINATED_malformed_final_line_is_a_failure_not_a_tail(chatdir, tmp_path):
    """Re-audit finding 2: a newline-terminated line is a COMPLETE record — `[]\\n` at the end
    of the file is a shape this build cannot read, never an in-flight partial. Only text after
    the last newline is a partial."""
    good = chain(rec("user", body="hi"), rec("assistant", [text_block("MUST-NOT-STORE-2")]))
    body = "".join(json.dumps(r) + "\n" for r in good) + "[]\n"
    # the reader unit, exactly the auditor's shape:
    probe = tmp_path / "probe.jsonl"
    probe.write_text(body, encoding="utf-8")
    records, diag, _consumed = pc._read_transcript(probe)
    assert len(records) == 2 and diag == "malformed_record_line:3"
    # and end to end: fallback before the first reply, nothing written
    path = bind(tmp_path)
    ledger_user("hi")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "malformed_record_line:3"
    assert "MUST-NOT-STORE-2" not in chat_text(chatdir)


def test_a_same_uuid_content_rewrite_health_stops(chatdir, tmp_path):
    """Re-audit finding 3: keeping the uuids while changing the bytes they carry is still a
    rewrite under the cursor — the content digests catch what the uuid subset check cannot."""
    path = bind(tmp_path)
    ledger_user("one")
    def session(reply):
        return chain(
            rec("user", body="one", uuid="dddddddd-0000-4000-8000-000000000001"),
            rec("assistant", [text_block(reply)],
                uuid="dddddddd-0000-4000-8000-000000000002"),
            rec("user", body="two", uuid="dddddddd-0000-4000-8000-000000000003"),
        )
    write_jsonl(path, session("AAAA-original-content"))
    tick2()
    assert "AAAA-original-content" in chat_text(chatdir)
    size_before = path.stat().st_size
    write_jsonl(path, session("BBBB-swapped-content!"))
    assert path.stat().st_size == size_before, "fixture sanity: byte-for-byte equal"
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "transcript_rewritten_under_cursor" in rec_["health"]["diagnostic"]
    text = chat_text(chatdir)
    assert "AAAA-original-content" in text
    assert "BBBB-swapped-content!" not in text


def test_extend_never_touches_a_DIFFERENT_turn_that_happens_to_be_a_prefix(chatdir):
    """Re-audit finding 4, the auditor's exact shape: turn 0 'prefix', turn 1 'prefix', then
    turn 0 grows. The last section (#1) must stay untouched; #0 gains a continuation under its
    OWN marker — heading identity decides, never a content relation."""
    pane = _pane("beef11223344")
    store.append_provider_assistant_message(
        pane, "prefix", provider=pc.PROVIDER, turn_seq=0, record_uuids=["turn0-a"])
    store.append_provider_assistant_message(
        pane, "prefix", provider=pc.PROVIDER, turn_seq=1, record_uuids=["turn1-a"])
    out = store.extend_provider_assistant_message(
        pane, "prefix plus extension", provider=pc.PROVIDER, turn_seq=0,
        record_uuids=["turn0-a", "turn0-b"], previous_len=len("prefix"))
    assert out["appended"] is True and out["mode"] == "continuation"
    text = Path(out["path"]).read_text(encoding="utf-8")
    sections = [s for s in text.split("## ") if " - assistant " in s.split("\n", 1)[0]]
    bodies = {}
    for s in sections:
        head, body = s.split("\n", 1)
        marker = head.split("[")[1].rstrip("]")
        bodies.setdefault(marker, []).append(body.strip())
    assert bodies[f"{pc.PROVIDER}#1"] == ["prefix"], "#1 was overwritten by #0's extension"
    assert bodies[f"{pc.PROVIDER}#0"] == ["prefix", "plus extension"]
    # and when the growing turn IS last, it is rewritten in place, same identity rule
    out2 = store.extend_provider_assistant_message(
        pane, "prefix plus extension and more", provider=pc.PROVIDER, turn_seq=0,
        record_uuids=["turn0-c"], previous_len=len("prefix plus extension"))
    assert out2["mode"] in ("replace", "continuation")


def test_punctuation_distinct_prompts_do_not_compare_equal(chatdir, tmp_path):
    """Re-audit #2 REPRO A: 'read alpha_beta_gamma' and 'read alphabetagamma' are different
    submissions — the screen-render markdown strip has no business in ledger alignment."""
    path = bind(tmp_path)
    ledger_user("read alphabetagamma")
    write_jsonl(path, chain(
        rec("user", body="read alpha_beta_gamma"),
        rec("assistant", [text_block("a reply that must stay held forever here")]),
    ))
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 0
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("read alpha_beta_gamma")     # the byte-true turn releases it
    tick2()
    assert "a reply that must stay held forever here" in chat_text(chatdir)


def test_a_truncated_provider_prompt_never_claims_a_longer_ledger_turn(chatdir, tmp_path):
    """Re-audit #3: the envelope allowance is DIRECTIONAL. Only the committed ledger text
    inside a LONGER provider record is an envelope; a provider prompt that is a substring of
    the committed submission is a truncated/different prompt and stays held."""
    assert pc._prompt_matches_ledger("shared phrase long enough",
                                     "PREFIX shared phrase long enough SUFFIX") is False
    assert pc._prompt_matches_ledger("ENVELOPE shared phrase long enough WRAP",
                                     "shared phrase long enough") is True, \
        "the legitimate direction (ledger text inside a provider envelope) must keep working"
    path = bind(tmp_path)
    ledger_user("PREFIX shared phrase long enough SUFFIX")
    write_jsonl(path, chain(
        rec("user", body="shared phrase long enough"),
        rec("assistant", [text_block("must never release on a truncated prompt")]),
    ))
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 0
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("shared phrase long enough")   # the byte-true committed turn releases it
    tick2()
    assert "must never release on a truncated prompt" in chat_text(chatdir)


def test_a_source_only_user_section_without_a_seq_authorizes_nothing(chatdir, tmp_path):
    """Re-audit #2 REPRO B: input_seq is ptyd's committed delivery id — a user section with a
    door marker but NO seq has no ledger behind it (append_user_message's own contract) and
    cannot authorize a provider reply, even with byte-identical text."""
    path = bind(tmp_path)
    out = store.append_user_message(_pane(), "the exact prompt text",
                                    source="observatory_sendbox", input_seq=None)
    assert out.get("appended") is True
    write_jsonl(path, chain(
        rec("user", body="the exact prompt text"),
        rec("assistant", [text_block("must not be written on a seq-less turn")]),
    ))
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 0
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("the exact prompt text")     # a COMMITTED turn releases it
    tick2()
    assert "must not be written on a seq-less turn" in chat_text(chatdir)


def test_a_rewrite_of_an_EXCLUDED_record_still_health_stops(chatdir, tmp_path):
    """Re-audit #2 finding 2: the consumed-prefix digest covers every parsed character — a
    tool_use input swap (equal size, same uuids, never shown in Conversation) is still a
    rewrite under the cursor."""
    path = bind(tmp_path)
    ledger_user("one")
    def session(command):
        return chain(
            rec("user", body="one", uuid="eeeeeeee-0000-4000-8000-000000000001"),
            rec("assistant", [text_block("starting")],
                uuid="eeeeeeee-0000-4000-8000-000000000002"),
            rec("assistant", [{"type": "tool_use", "id": "t1", "name": "Bash",
                               "input": {"command": command}}],
                uuid="eeeeeeee-0000-4000-8000-000000000003"),
            rec("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "done"}],
                uuid="eeeeeeee-0000-4000-8000-000000000004"),
            rec("assistant", [text_block("finished")],
                uuid="eeeeeeee-0000-4000-8000-000000000005"),
            rec("user", body="two", uuid="eeeeeeee-0000-4000-8000-000000000006"),
        )
    write_jsonl(path, session("AAAA"))
    tick2()
    assert "starting" in chat_text(chatdir) and "finished" in chat_text(chatdir)
    size_before = path.stat().st_size
    write_jsonl(path, session("BBBB"))
    assert path.stat().st_size == size_before, "fixture sanity: equal size, uuids preserved"
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "transcript_rewritten_under_cursor" in rec_["health"]["diagnostic"]
    assert "BBBB" not in chat_text(chatdir)


def test_an_equal_size_rewrite_under_the_cursor_health_stops(chatdir, tmp_path):
    """The audit's byte-for-byte swap: same file size, different session content. Size alone
    cannot see it; the cursor's own uuids can — every prompt/member uuid the cursor has seen
    must still be in the file, or the lane stops with what was written intact."""
    path = bind(tmp_path)
    ledger_user("one")
    original = chain(
        rec("user", body="one", uuid="aaaaaaaa-0000-4000-8000-000000000001"),
        rec("assistant", [text_block("AAAA-the-original-reply")],
            uuid="aaaaaaaa-0000-4000-8000-000000000002"),
        rec("user", body="two", uuid="aaaaaaaa-0000-4000-8000-000000000003"),
    )
    write_jsonl(path, original)
    tick2()
    assert "AAAA-the-original-reply" in chat_text(chatdir)
    swapped = chain(
        rec("user", body="one", uuid="cccccccc-0000-4000-8000-000000000001"),
        rec("assistant", [text_block("BBBB-the-swapped-reply!")],
            uuid="cccccccc-0000-4000-8000-000000000002"),
        rec("user", body="two", uuid="cccccccc-0000-4000-8000-000000000003"),
    )
    size_before = path.stat().st_size
    write_jsonl(path, swapped)
    assert path.stat().st_size == size_before, "fixture sanity: the swap is byte-for-byte equal"
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "transcript_rewritten_under_cursor" in rec_["health"]["diagnostic"]
    text = chat_text(chatdir)
    assert "AAAA-the-original-reply" in text, "what was written stays intact"
    assert "BBBB-the-swapped-reply!" not in text, "never guess past a rewrite"


# ================================================================ 2026-08-16: the reply-loss card
#
# THE CARD'S SEQUENCE, and THIS LANE'S ACTUAL DROP. The sequence the card names — greeting,
# `tell me a long story about a lighthouse`, short follow-up, sent through BOTH ingress doors —
# does not lose a reply here (live-proven 2026-08-16 05:00–05:07 on two scratch claude 2.1.233
# panes, byte-checked against their own transcripts); it is pinned below so it never starts to.
# What DOES lose one is the ownership pass: claude may write a record BEFORE the record it names
# as its parent, and the shipped forward pass then dropped it and its whole subtree. Measured
# through the coordinator's OWN reader over the 586 consumable claude transcripts on this box —
# 19 records name a later parent, all 19 `system`/`scheduled_task_fire`, and 62 assistant `text`
# records end up owned nowhere across 4 sessions; the fix takes that to 0 — and reproduced live
# twice (panes 83785e26d371 at 05:18:26 and 18e38b783a88 at 05:32:37), where a scheduled task
# firing as a turn closed cost the `BEACON` reply in silence.

_SIDE = {"n": 0}


def sidecar(rtype, parent, **extra):
    """One of claude's non-conversational sidecar records, in the real field shape (`system`
    with a subtype, `attachment`, `ai-title`, …). They carry no text but they ARE links in the
    one parentUuid list claude threads through a session — which is why their ORDER matters."""
    _SIDE["n"] += 1
    r = {"type": rtype, "uuid": f"5eca0000-0000-4000-8000-{_SIDE['n']:012d}",
         "parentUuid": parent, "sessionId": SESSION, "isSidechain": False,
         "timestamp": f"2026-08-16T02:18:{_SIDE['n'] % 60:02d}.000Z"}
    r.update(extra)
    return r


def md_sections(chatdir):
    """``[(role, marker, body)]`` for the served chat — the byte-check surface, the same shape
    the live `bytecheck.py` in the run dir's evidence/ compares against the transcript."""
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


LIGHTHOUSE = ("# The Keeper of Small Corrections\n\n"
              + "\n\n".join(f"Paragraph {i} of a reply long enough that the CLI streams it for "
                            f"a minute and a half before the text record is appended."
                            for i in range(1, 40)))


def test_the_cards_both_doors_story_sequence_lands_COMPLETE(chatdir, tmp_path):
    """THE CARD'S SEQUENCE, both ingress doors, pinned end to end.

    Greeting through the send-box, the long story typed straight into the pane, the short
    follow-up typed too — the exact shape whose reply the operator saw vanish on codex on
    2026-08-15. Live re-run here on 2026-08-16 (panes 81bd99a252e6 and 761aed395498) came back
    byte-identical both ways round; this is that run, frozen. Note the sidecar records around
    every turn: they are the real shape (measured on the live panes) and every one of them is a
    link in the chain the grouping walks.
    """
    path = bind(tmp_path)
    greet = chain(
        rec("user", body="hi"),
        rec("assistant", [text_block("Hi! What would you like to work on?")]),
    )
    story = chain(
        rec("user", body="tell me a long story about a lighthouse"),
        rec("assistant", [{"type": "thinking", "thinking": "planning the story"}]),
        rec("assistant", [text_block(LIGHTHOUSE)]),          # appended only at completion
    )
    thanks = chain(
        rec("user", body="okey thanks"),
        rec("assistant", [text_block("Glad you enjoyed it.")]),
    )
    story[0]["parentUuid"] = greet[-1]["uuid"]
    thanks[0]["parentUuid"] = story[-1]["uuid"]

    # DRIVEN IN TIME, the way the live pair was: each door commits its line, the consumer
    # stores the user turn, the CLI answers, the coordinator catches up. Anything else would
    # pin a batch, not the sequence.
    ledger_user("hi")                                            # door 1: the send-box
    on_disk = greet + [sidecar("attachment", greet[0]["uuid"])]
    write_jsonl(path, on_disk)
    tick2()
    ledger_user("tell me a long story about a lighthouse",       # door 2: typed into the pane
                source="direct_terminal")
    write_jsonl(path, on_disk + story[:2])                       # 90 s of stream, no text record
    assert tick2()[PANE]["wrote"] == 0, "a streaming reply must not be published half-written"
    on_disk = on_disk + story + [sidecar("ai-title", None), sidecar("last-prompt", None)]
    write_jsonl(path, on_disk)
    tick2()
    ledger_user("okey thanks", source="direct_terminal")         # door 2 again
    write_jsonl(path, on_disk + thanks)
    report = tick2()

    secs = md_sections(chatdir)
    assert [r for r, _m, _t in secs] == ["user", "assistant"] * 3, \
        f"the sequence is not prompt/reply three times over: {[(r, m) for r, m, _ in secs]}"
    assert [t for r, _m, t in secs if r == "user"] == [
        "hi", "tell me a long story about a lighthouse", "okey thanks"]
    replies = [(m, t) for r, m, t in secs if r == "assistant"]
    assert replies == [("provider_claude#0", "Hi! What would you like to work on?"),
                       ("provider_claude#1", LIGHTHOUSE),
                       ("provider_claude#2", "Glad you enjoyed it.")], \
        "a reply is missing, duplicated, out of order, or not byte-identical"
    assert "planning the story" not in chat_text(chatdir)
    assert report[PANE]["hold_reason"] == "", "nothing may be held in the healthy sequence"
    assert report[PANE]["unowned_replies"] == 0

    before = chat_text(chatdir)
    tick2()
    assert chat_text(chatdir) == before, "a quiet re-tick re-appended something"


def test_a_follow_up_typed_MID_STREAM_keeps_both_replies_exactly_once(chatdir, tmp_path):
    """The measured live shape (pane 761aed395498, 05:06): the follow-up is submitted while the
    story still streams, so its LEDGER turn is stored before the story's reply record exists.
    The Conversation legitimately reads prompt, prompt, reply, reply — content-complete, each
    reply under its own turn marker, neither one lost and neither one doubled."""
    path = bind(tmp_path)
    ledger_user("tell me a long story about a lighthouse")
    ledger_user("okey thanks", source="direct_terminal")     # typed 45 s into the stream
    write_jsonl(path, chain(
        rec("user", body="tell me a long story about a lighthouse"),
        rec("assistant", [text_block(LIGHTHOUSE)]),
        rec("user", body="okey thanks"),
        rec("assistant", [text_block("Glad you enjoyed it.")]),
    ))
    tick2()
    replies = [(m, t) for r, m, t in md_sections(chatdir) if r == "assistant"]
    assert replies == [("provider_claude#0", LIGHTHOUSE),
                       ("provider_claude#1", "Glad you enjoyed it.")]


def test_a_record_written_BEFORE_its_parent_never_orphans_what_follows(chatdir, tmp_path):
    """THE DROP, live-reproduced on pane 83785e26d371 at 05:18:26 and frozen here.

    A scheduled task firing exactly as a turn closes makes claude write its
    `system`/`scheduled_task_fire` record ONE LINE BEFORE the `system`/`turn_duration` record it
    names as its parent (19 such records over the 586 consumable transcripts on this box, and
    every single one of them is a `scheduled_task_fire`). The shipped forward pass could not
    own a record whose parent it had not seen yet — and since claude threads ONE linked list
    through a whole session, everything after it was orphaned too. Live, that cost the `BEACON`
    reply while the pane rendered it on screen and `/api/session_log` reported a healthy
    provider lane.
    """
    path = bind(tmp_path)
    ledger_user("tell me a long story about a lighthouse")
    story = chain(
        rec("user", body="tell me a long story about a lighthouse"),
        rec("assistant", [text_block(LIGHTHOUSE)]),
    )
    stop_hook = sidecar("system", story[-1]["uuid"], subtype="stop_hook_summary")
    turn_duration = sidecar("system", stop_hook["uuid"], subtype="turn_duration")
    fire = sidecar("system", turn_duration["uuid"], subtype="scheduled_task_fire",
                   content="Running scheduled task (Aug 16 5:18am)")
    injected = rec("user", body="say the word BEACON and nothing else",
                   parent=fire["uuid"], isMeta=True)
    beacon = rec("assistant", [text_block("BEACON")], parent=injected["uuid"])
    # THE ORDER ON DISK: the fire lands BEFORE the record it points at.
    write_jsonl(path, story + [stop_hook, fire, turn_duration, injected, beacon])

    groups = pc.group_turns(pc._read_transcript(path)[0])
    assert len(groups) == 1, "the injected meta prompt is nobody's typed prompt"
    assert "BEACON" in "\n\n".join(groups[0]["texts"]), \
        "the reply after an out-of-order record fell out of every turn"
    tick2()
    assert "BEACON" in chat_text(chatdir), "the scheduled task's reply never reached the panel"
    assert psr.lookup(PANE).get("hold_reason") is None, "nothing is held once it is owned"


def test_the_out_of_order_record_does_not_disturb_a_well_ordered_file(chatdir, tmp_path):
    """The same records IN ORDER group identically — the fix is order-independence, not new
    semantics: an in-order scheduled fire already extended the turn it chains from (measured on
    the live pane's 05:14 fire, which did not race), and it still does."""
    path = bind(tmp_path)
    story = chain(rec("user", body="a prompt"), rec("assistant", [text_block("a reply")]))
    stop_hook = sidecar("system", story[-1]["uuid"], subtype="stop_hook_summary")
    turn_duration = sidecar("system", stop_hook["uuid"], subtype="turn_duration")
    fire = sidecar("system", turn_duration["uuid"], subtype="scheduled_task_fire")
    injected = rec("user", body="the injected prompt", parent=fire["uuid"], isMeta=True)
    beacon = rec("assistant", [text_block("BEACON")], parent=injected["uuid"])
    tail = [stop_hook, turn_duration, fire, injected, beacon]

    write_jsonl(path, story + tail)
    in_order = pc.group_turns(pc._read_transcript(path)[0])
    raced = [stop_hook, fire, turn_duration, injected, beacon]
    write_jsonl(path, story + raced)
    out_of_order = pc.group_turns(pc._read_transcript(path)[0])
    assert [g["texts"] for g in in_order] == [g["texts"] for g in out_of_order]
    assert [g["uuids"] for g in in_order] == [g["uuids"] for g in out_of_order]


def test_a_sidechain_ancestor_still_keeps_subagent_traffic_out(chatdir, tmp_path):
    """The full-file walk must not become a way IN for subagent traffic: a chain that passes
    through an `isSidechain` record owns nothing, exactly as the forward pass refused it.

    AND THE CENSUS MUST AGREE WITH IT (2026-08-16 audit, rework #1 finding 2). The lineage below
    a sidechain record is excluded ON PURPOSE, not dropped, so counting it as an unowned reply
    would put a false "you are missing a reply" in the operator's payload. A hold reason that
    cries wolf is worth no more than the silence it replaced, so the whole excluded lineage —
    the marked record and everything under it — must leave `hold_reason` empty.
    """
    path = bind(tmp_path)
    ledger_user("main question")
    main = chain(rec("user", body="main question"),
                 rec("assistant", [text_block("Visible answer.")]))
    side_root = rec("assistant", [text_block("SUBAGENT-REPLY")], sidechain=True,
                    parent=main[-1]["uuid"])
    below = rec("assistant", [text_block("SUBAGENT-CONTINUATION")], parent=side_root["uuid"])
    deeper = rec("assistant", [text_block("SUBAGENT-GRANDCHILD")], parent=below["uuid"])
    write_jsonl(path, main + [side_root, below, deeper])
    records = pc._read_transcript(path)[0]
    groups = pc.group_turns(records)
    assert "\n\n".join(groups[0]["texts"]) == "Visible answer."
    assert pc.unowned_replies(records, groups) == [], \
        "excluded subagent traffic was reported as a missing main-chain reply"
    report = tick2()
    text = chat_text(chatdir)
    assert "SUBAGENT-REPLY" not in text and "SUBAGENT-CONTINUATION" not in text
    assert "SUBAGENT-GRANDCHILD" not in text
    assert report[PANE]["unowned_replies"] == 0
    assert report[PANE]["hold_reason"] == ""
    assert psr.lookup(PANE).get("hold_reason") is None
    assert psr.lookup(PANE)["health"]["stopped"] is False


# ------------------------------------------- rework #1 finding 1: a uuid is not a unique key

def test_the_census_counts_OCCURRENCES_not_uuids(chatdir, tmp_path):
    """THE AUDIT'S REPRO, at the census. A later assistant record may reuse an already-owned
    uuid while naming a different parent: `group_turns` rightly refuses to own that occurrence,
    and a census that asked "is this UUID owned?" answered yes and hid it — the exact silent
    drop this card exists to end, reintroduced one layer up. The census is keyed on the FILE's
    own row numbers (`text_indexes`), so the orphan occurrence is reported however its uuid is
    spelled."""
    owned_uuid = "dddddddd-0000-4000-8000-000000000002"
    prompt_uuid = "aaaaaaaa-0000-4000-8000-000000000001"
    records = [
        rec("user", body="the prompt", uuid=prompt_uuid),
        rec("assistant", [text_block("the owned reply")], uuid=owned_uuid, parent=prompt_uuid),
        # the SAME uuid again, a different parent, different words
        rec("assistant", [text_block("SILENT-ORPHAN")], uuid=owned_uuid,
            parent="ffffffff-0000-4000-8000-999999999999"),
    ]
    groups = pc.group_turns(records)
    assert [g["texts"] for g in groups] == [["the owned reply"]]
    assert [g["text_indexes"] for g in groups] == [[1]], "ownership is per ROW, not per uuid"
    stray = pc.unowned_replies(records, groups)
    assert [text for _uid, text in stray] == ["SILENT-ORPHAN"]
    assert "SILENT-ORPHAN" in pc._unowned_reason(stray)


def test_a_CONFLICTING_duplicate_uuid_stops_the_lane_visibly(chatdir, tmp_path):
    """…and the same evidence stops the lane one door earlier, because the ambiguity is not
    only about the duplicate record: EVERY child naming that uuid as its parent has two
    different records to mean, and the ownership walk would silently pick one. A writer must
    not guess past that. What was already written stays; the payload says why."""
    prompt_uuid = "aaaaaaaa-0000-4000-8000-000000000011"
    owned_uuid = "dddddddd-0000-4000-8000-000000000012"
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("the prompt")
    base = [rec("user", body="the prompt", uuid=prompt_uuid),
            rec("assistant", [text_block("the owned reply")], uuid=owned_uuid,
                parent=prompt_uuid)]
    write_jsonl(path, base)
    tick2()
    assert "the owned reply" in chat_text(chatdir)

    write_jsonl(path, base + [rec("assistant", [text_block("SILENT-ORPHAN")], uuid=owned_uuid,
                                  parent="ffffffff-0000-4000-8000-999999999999")])
    report = pc.tick([_pane()])              # ONE tick: the gate fires on the first look
    assert report[PANE] == {"failed": "duplicate_record_identity:dddddddd"}
    assert pc.tick([_pane()])[PANE] == {"skipped": "health_stopped"}, "a frozen lane is not retried"
    entry = psr.lookup(PANE)
    assert entry["health"] == {"stopped": True,
                               "diagnostic": "duplicate_record_identity:dddddddd"}
    assert entry["effective_source"] == "provider", "a frozen lane is not a screen fallback"
    text = chat_text(chatdir)
    assert "the owned reply" in text, "what was written stays"
    assert "SILENT-ORPHAN" not in text, "an ambiguous identity is never guessed in"
    # …and the payload the operator actually reads carries the diagnostic
    from api import pane_live
    info = pane_live._provider_source_info(PANE)
    assert info["provider_health"] == {"stopped": True,
                                       "diagnostic": "duplicate_record_identity:dddddddd"}


def _ambiguous_sidecar_file():
    """The re-audit's repro shape: TWO `system` sidecars sharing one uuid, naming DIFFERENT
    parents, with a reply hanging off the later one and written BEFORE it.

    This is the record class the whole card is about — a `scheduled_task_fire` is a `system`
    sidecar, and it is written out of order — so an identity gate that read only `user` /
    `assistant` rows left the graph ambiguous exactly where claude is least orderly. Returns
    the records in FILE order and the shared uuid.
    """
    dup = "dddddddd-0000-4000-8000-00000000000d"
    u1 = rec("user", body="one", uuid="11111111-0000-4000-8000-000000000001")
    a1 = rec("assistant", [text_block("FIRST")], parent=u1["uuid"],
             uuid="22222222-0000-4000-8000-000000000002")
    link_a = sidecar("system", a1["uuid"], uuid=dup, subtype="turn_duration")
    u2 = rec("user", body="two", parent=dup, uuid="33333333-0000-4000-8000-000000000003")
    reply = rec("assistant", [text_block("AMBIGUOUS-BEFORE-LATER-PARENT")], parent=dup,
                uuid="44444444-0000-4000-8000-000000000004")
    link_b = sidecar("system", u2["uuid"], uuid=dup, subtype="scheduled_task_fire")
    return [u1, a1, link_a, u2, reply, link_b], dup


def test_a_CONFLICTING_duplicate_SIDECAR_uuid_stops_the_lane_before_it_guesses(chatdir,
                                                                              tmp_path):
    """THE RE-AUDIT'S REPRO. `group_turns` indexes EVERY uuid-bearing record, so the gate has to
    as well: with two `system` links wearing one uuid, `by_uuid` resolves every child through
    whichever came first, and the reply that hangs off the LATER one is appended to the earlier
    human turn — under `provider_claude#0`, with no second turn ever written, `unowned_replies`
    0, `hold_reason` "" and a healthy payload. A reply in the wrong turn is a lost reply wearing
    a disguise, so the lane must stop BEFORE it appends anything."""
    records, dup = _ambiguous_sidecar_file()
    assert pc.format_health(records, SESSION) == f"duplicate_record_identity:{dup[:8]}"

    path = bind(tmp_path)                       # BEFORE the first reply: a visible fallback
    ledger_user("one"); ledger_user("two")
    write_jsonl(path, records)
    assert pc.tick([_pane()])[PANE] == {"failed": f"duplicate_record_identity:{dup[:8]}"}
    entry = psr.lookup(PANE)
    assert entry["effective_source"] == "screen"
    assert entry["fallback_reason"] == f"duplicate_record_identity:{dup[:8]}"
    assert chat_text(chatdir).count("provider_claude#") == 0, \
        "a reply was appended under a turn the ownership graph could not name"
    assert "AMBIGUOUS-BEFORE-LATER-PARENT" not in chat_text(chatdir)


def test_the_same_ambiguous_sidecar_AFTER_a_written_reply_health_stops(chatdir, tmp_path):
    """The other half of the one-evidence-two-outcomes door, with what was written intact: the
    lane freezes, `effective_source` stays provider, and the diagnostic reaches the payload the
    operator reads."""
    records, dup = _ambiguous_sidecar_file()
    path = bind(tmp_path)
    ledger_user("one"); ledger_user("two")
    write_jsonl(path, records[:2])              # the clean first turn lands…
    tick2()
    assert "FIRST" in chat_text(chatdir)
    assert psr.lookup(PANE)["first_reply_written"] is True

    write_jsonl(path, records)                  # …then the ambiguous links arrive
    assert pc.tick([_pane()])[PANE] == {"failed": f"duplicate_record_identity:{dup[:8]}"}
    entry = psr.lookup(PANE)
    assert entry["health"] == {"stopped": True,
                               "diagnostic": f"duplicate_record_identity:{dup[:8]}"}
    assert entry["effective_source"] == "provider", "a frozen lane is not a screen fallback"
    text = chat_text(chatdir)
    assert "FIRST" in text, "what was written stays"
    assert "AMBIGUOUS-BEFORE-LATER-PARENT" not in text
    from api import pane_live
    assert pane_live._provider_source_info(PANE)["provider_health"] == {
        "stopped": True, "diagnostic": f"duplicate_record_identity:{dup[:8]}"}


def test_a_sidecar_uuid_that_repeats_IDENTICALLY_is_not_a_conflict(chatdir, tmp_path):
    """Repetition is not the defect — ambiguity is. Two links wearing one uuid that agree on
    where they hang resolve every child the same way whichever is read, so the lane keeps
    reading. (Nothing on this box does this today; the pin is what keeps the gate from
    hardening into "a uuid may never appear twice", which the live `user` rows would fail.)"""
    dup = "dddddddd-0000-4000-8000-00000000000e"
    prompt = rec("user", body="the prompt", uuid="55555555-0000-4000-8000-000000000005")
    link = sidecar("system", prompt["uuid"], uuid=dup, subtype="turn_duration")
    twin = sidecar("system", prompt["uuid"], uuid=dup, subtype="turn_duration")
    reply = rec("assistant", [text_block("the reply")], parent=dup)
    assert pc.format_health([prompt, link, twin, reply], SESSION) == ""
    path = bind(tmp_path)
    ledger_user("the prompt")
    write_jsonl(path, [prompt, link, twin, reply])
    report = tick2()
    assert psr.lookup(PANE)["health"]["stopped"] is False
    assert report[PANE]["hold_reason"] == ""
    assert "the reply" in chat_text(chatdir)


def test_the_METADATA_only_duplicate_uuid_that_LIVE_files_contain_keeps_working(chatdir,
                                                                               tmp_path):
    """The gate above must not blanket-reject repetition. Measured 2026-08-16 over the 586
    consumable claude transcripts on this box: exactly four uuids repeat, all on `user` rows,
    every one of them differing ONLY in `cwd` / `promptId` / `slug` — a resumed prompt
    re-stamped with the new session's metadata. Conversationally they are the same record, both
    occurrences resolve to the same turn, and the lane must keep reading."""
    prompt_uuid = "aaaaaaaa-0000-4000-8000-000000000021"
    path = bind(tmp_path)
    # two `user` ROWS are two turns to align — the operator did submit that text twice, which
    # is how the same uuid comes to be re-stamped in the first place
    ledger_user("the resumed prompt")
    ledger_user("the resumed prompt")
    first = rec("user", body="the resumed prompt", uuid=prompt_uuid,
                cwd="/home/user", promptId="969d9647", slug=None)
    again = rec("user", body="the resumed prompt", uuid=prompt_uuid,
                cwd="/home/user/elsewhere", promptId="a2926556", slug="cuddly-tumbling-turing")
    reply = rec("assistant", [text_block("the reply")], parent=prompt_uuid)
    assert pc.format_health([first, again, reply], SESSION) == "", \
        "the duplicate shape live transcripts already contain was rejected"
    write_jsonl(path, [first, again, reply])
    report = tick2()
    assert psr.lookup(PANE)["health"]["stopped"] is False
    assert report[PANE]["hold_reason"] == ""
    assert "the reply" in chat_text(chatdir)


def test_a_link_cycle_is_survived_not_spun_on(chatdir, tmp_path):
    """A parentUuid loop owns nothing and terminates — a corrupt link may cost a reply (visibly,
    below), never the lane."""
    a = rec("assistant", [text_block("LOOPED")], uuid="beefbeef-0000-4000-8000-000000000001")
    b = rec("assistant", [text_block("ALSO-LOOPED")],
            uuid="beefbeef-0000-4000-8000-000000000002", parent=a["uuid"])
    a["parentUuid"] = b["uuid"]
    groups = pc.group_turns([a, b])
    assert groups == []
    assert len(pc.unowned_replies([a, b], groups)) == 2


# ------------------------------------------------------- the visible reason for a dropped reply

def test_reply_text_that_belongs_to_NO_turn_is_VISIBLE_never_silent(chatdir, tmp_path):
    """THE FAIL-CLOSED HALF. Grouping refuses to guess a reply onto a neighbouring turn — and
    when that refusal costs the Conversation a reply — no shape on this box still does, which is
    exactly why the net has to exist before the next one appears — the payload must SAY so. This
    is the codex card's visible-hold mandate one step earlier in the lane's life: the same
    `hold_reason` field, its own clause."""
    path = bind(tmp_path)
    ledger_user("the prompt that is here")
    write_jsonl(path, [
        rec("user", body="the prompt that is here", uuid="dddddddd-0000-4000-8000-000000000001"),
        rec("assistant", [text_block("the reply that is fine")],
            parent="dddddddd-0000-4000-8000-000000000001"),
        # a chain whose root is in a PREVIOUS file (a resumed session)
        rec("assistant", [text_block("the reply nobody can place")],
            uuid="eeeeeeee-0000-4000-8000-000000000009",
            parent="ffffffff-0000-4000-8000-999999999999"),
    ])
    report = tick2()
    text = chat_text(chatdir)
    assert "the reply that is fine" in text
    assert "the reply nobody can place" not in text, "an unplaceable reply must not be guessed in"
    assert report[PANE]["unowned_replies"] == 1
    reason = psr.lookup(PANE)["hold_reason"]
    assert reason.startswith("reply_unowned:1 reply record(s) belong to no turn;")
    assert "record=eeeeeeee" in reason
    assert "'the reply nobody can place'" in reason


def test_the_unowned_clause_retires_when_the_missing_LINK_lands(chatdir, tmp_path):
    """Measured per tick, not sticky.

    This is the out-of-order race caught mid-flush — the honest retirement path for an
    append-only file: the child record is on disk while the record it names as its parent is
    still in flight, so for that tick the reply belongs to no turn and the payload says so; the
    next flush appends the link and the field clears itself with the reply in the panel."""
    path = bind(tmp_path)
    ledger_user("hello there")
    prompt = rec("user", body="hello there", uuid="dddddddd-0000-4000-8000-000000000021")
    link = rec("system", uuid="dddddddd-0000-4000-8000-000000000022",
               parent=prompt["uuid"], subtype="turn_duration")
    reply = rec("assistant", [text_block("the late-linked reply")], parent=link["uuid"])
    write_jsonl(path, [prompt, reply])                  # `link` has not been flushed yet
    tick2()
    assert psr.lookup(PANE)["hold_reason"].startswith("reply_unowned:1")
    assert "the late-linked reply" not in chat_text(chatdir)
    write_jsonl(path, [prompt, reply, link])            # ... appended, one line late
    report = tick2()
    assert report[PANE]["hold_reason"] == ""
    assert psr.lookup(PANE).get("hold_reason") is None, "a cleared hold is REMOVED, not blanked"
    assert "the late-linked reply" in chat_text(chatdir)


def test_the_count_the_cap_and_the_elision_of_the_unowned_clause(chatdir, tmp_path):
    """A diagnostic line, never a second copy of the conversation: the count first, at most
    three records named, the text head elided — the same rule the settled-turn clause follows."""
    path = bind(tmp_path)
    ledger_user("anchor")
    records = [rec("user", body="anchor", uuid="dddddddd-0000-4000-8000-000000000031"),
               rec("assistant", [text_block("anchored reply")],
                   parent="dddddddd-0000-4000-8000-000000000031")]
    for i in range(5):
        records.append(rec("assistant", [text_block("X" * 400 + f" #{i}")],
                           parent=f"ffffffff-0000-4000-8000-00000000000{i}"))
    write_jsonl(path, records)
    tick2()
    reason = psr.lookup(PANE)["hold_reason"]
    assert reason.startswith("reply_unowned:5 reply record(s) belong to no turn;")
    assert reason.count("record=") == pc._HOLD_NAMED_MAX
    assert reason.endswith("; and 2 more")
    assert "…'" in reason, "a long reply head must be elided, not pasted"
    assert len(reason) < 400


def test_a_held_turn_and_an_unowned_reply_compose_in_ONE_reason(chatdir, tmp_path):
    """Both clauses at once — one field answers "is the Conversation showing me everything the
    CLI said, and if not, why not", however many ways it is not."""
    path = bind(tmp_path)                                # no ledger turn at all -> held
    write_jsonl(path, [
        rec("user", body="a prompt the ledger quarantined",
            uuid="dddddddd-0000-4000-8000-000000000041"),
        rec("assistant", [text_block("its held reply")],
            parent="dddddddd-0000-4000-8000-000000000041"),
        rec("assistant", [text_block("an unplaceable reply")],
            parent="ffffffff-0000-4000-8000-777777777777"),
    ])
    tick2()
    reason = psr.lookup(PANE)["hold_reason"]
    assert reason.startswith("reply_held:1 settled turn(s) not written;")
    assert " · reply_unowned:1 reply record(s) belong to no turn;" in reason


def test_only_the_lanes_that_MEASURED_their_store_pay_the_census(chatdir, tmp_path):
    """A lane claims the hook on its OWN card, against its OWN measured store — the kimi card's
    rule for every adapter field this family adds, and the reason the default is None.

    claude claimed it on 2026-08-16 (62 orphaned replies across 4 of 586 transcripts); qwen
    claimed it the same day on its own reply-loss card (178 chat files swept: zero unowned
    chains, and the wrapper-owned replies its `notification` traffic strands); grok claimed it
    the same day too (140 chat files swept: zero orphans, and 21 numbered-machine-turn groups
    holding 3,430 characters of answered-out-loud prose); opencode the same day as well (the
    whole live store swept — 398 sessions / 7,331 messages / 30,286 parts: zero unknown-parent
    orphans, and 3 compaction wrapper groups holding 18,763 characters of answered-out-loud
    prose); hermes the same day on ITS card (the whole live store swept — 123 sessions / 12,902
    messages: zero assistant rows ahead of their session's first user row, and 58 machine-injected
    user rows — background-process completions, the compaction handoff, the preserved task list,
    the iteration cap — stranding 744 assistant rows / 334,253 characters of answered-out-loud
    prose); antigravity the same day on ITS card (the whole live corpus swept — 188
    transcript_full files / 10,258 rows: 71 content rows standing above their file's first
    prompt, 21,125 characters, across 8 conversations). The remaining two have measured nothing
    and must keep byte-identical code paths.

    ``source_note`` is hermes-only for the same reason, one field over: it exists because THIS
    store rotates its session id under a bound cursor, and no other lane has been measured for
    anything of the kind.
    """
    from chat_history import provider_adapters as pa
    for adapter in (pa.CODEX, pa.KIMI):
        assert adapter.unowned_replies is None, adapter.cli
    assert pa.ANTIGRAVITY.unowned_replies is pa.unowned_replies_antigravity
    assert pc._CLAUDE_ADAPTER.unowned_replies is pc.unowned_replies
    assert pa.QWEN.unowned_replies is pa.unowned_replies_qwen
    assert pa.GROK.unowned_replies is pa.unowned_replies_grok
    assert pa.OPENCODE.unowned_replies is pa.unowned_replies_opencode
    assert pa.HERMES.unowned_replies is pa.unowned_replies_hermes
    for adapter in (pc._CLAUDE_ADAPTER, pa.CODEX, pa.KIMI, pa.QWEN, pa.GROK, pa.OPENCODE,
                    pa.ANTIGRAVITY):
        assert adapter.source_note is None, adapter.cli
    assert pa.HERMES.source_note is pa.source_note_hermes


# ------------------------------------------------ orchestrator-driven panes (crew / train)
# A crew or train pane is prompted by the orchestrator: its briefing and "your turn" nudges
# are sent with no human source, so ptyd's ledger records nothing. `spawn_crew_agent` stamps
# the record `prompt_authority: orchestrator`; the coordinator then makes the provider's own
# prompt record the user turn. Live 2026-10-02 (run 2026-10-02_0002): without this the whole
# coder session parked as `no_ledger_user_turn` and the store stayed empty.

def bind_orchestrated(tmp_path) -> Path:
    path = bind(tmp_path)
    data = psr.lookup(PANE)
    psr.record_spawn(PANE, dict(data, prompt_authority=pc.ORCHESTRATOR))
    return path


def test_orchestrator_pane_publishes_brief_and_reply_without_a_ledger_turn(chatdir, tmp_path):
    path = bind_orchestrated(tmp_path)
    write_jsonl(path, chain(
        rec("user", body="You have joined coding session X as the coder."),
        rec("assistant", [text_block("Reading the card.")]),
        rec("assistant", [text_block("Card done.")]),
    ))
    report = tick2()
    text = chat_text(chatdir)
    assert report[PANE]["held_for_alignment"] == 0 and report[PANE]["parked"] == 0
    assert text.count("- user") == 1 and "You have joined coding session X" in text
    assert "Reading the card." in text and "Card done." in text
    assert text.index("- user") < text.index("- assistant"), "reply lands AFTER its user turn"
    assert (psr.lookup(PANE).get("hold_reason") or "") == ""
    # idempotent: more ticks, and a lost in-memory cache, add nothing
    store._DEDUP_CACHE.clear()
    tick2()
    again = chat_text(chatdir)
    assert again.count("- user") == 1 and again.count("- assistant") == 1


def test_orchestrator_pane_reopens_a_hold_parked_under_the_ledger_rule(chatdir, tmp_path):
    """The live pane's exact state: parked BEFORE the flag existed, flag added afterwards."""
    path = bind(tmp_path)
    write_jsonl(path, chain(
        rec("user", body="the briefing"),
        rec("assistant", [text_block("the reply")]),
    ))
    report = tick2()
    assert chat_text(chatdir) == "" and report[PANE]["held_for_alignment"] == 1
    state = pc._load_state(PANE, SESSION)          # park it, as four complete-ledger ticks do
    assert len(state["holds"]) == 1
    for hold in state["holds"].values():
        assert hold["reason"] == "no_ledger_user_turn"
        hold["state"] = "parked"
    pc._save_state(state)
    assert pc.tick([_pane()])[PANE]["parked"] == 1 and chat_text(chatdir) == ""
    psr.record_spawn(PANE, dict(psr.lookup(PANE), prompt_authority=pc.ORCHESTRATOR))
    tick2()
    text = chat_text(chatdir)
    assert "the briefing" in text and "the reply" in text
    assert (psr.lookup(PANE).get("hold_reason") or "") == ""


def test_orchestrator_pane_keeps_a_human_ledger_turn_and_never_duplicates_it(chatdir, tmp_path):
    path = bind_orchestrated(tmp_path)
    ledger_user("hi")                        # a person used the send box on a train pane
    write_jsonl(path, chain(
        rec("user", body="hi"),
        rec("assistant", [text_block("hello")]),
    ))
    tick2()
    text = chat_text(chatdir)
    assert text.count("- user") == 1 and "observatory_sendbox" in text
    assert "hello" in text


def test_orchestrator_pane_skips_wrappers_interrupts_and_binary_prompts(chatdir, tmp_path):
    path = bind_orchestrated(tmp_path)
    write_jsonl(path, chain(
        rec("user", body="<command-name>/model</command-name>"),
        rec("user", body="[Request interrupted by user for tool use]"),
        rec("user", body="�PNG�� pasted blob"),
        rec("assistant", [text_block("I see the image.")]),
        rec("user", body="the real brief"),
        rec("assistant", [text_block("done")]),
    ))
    tick2()
    text = chat_text(chatdir)
    assert "/model" not in text and "Request interrupted" not in text and "PNG" not in text
    assert "I see the image." in text, "the reply to an unstorable prompt is still published"
    assert "the real brief" in text and "done" in text


def test_a_plain_provider_pane_still_holds_without_a_ledger_turn(chatdir, tmp_path):
    """The `+` button's rule is untouched: no flag, no ledger turn, no write."""
    path = bind(tmp_path)
    write_jsonl(path, chain(rec("user", body="p"), rec("assistant", [text_block("r")])))
    report = tick2()
    assert chat_text(chatdir) == "" and report[PANE]["held_for_alignment"] == 1


def test_streaming_is_opt_in_per_adapter(chatdir, tmp_path):
    """Lanes whose tail is rewritten at turn close keep the wait (the adapter default)."""
    from chat_history.adapters._shared import Adapter
    assert pc._CLAUDE_ADAPTER.tail_streams is True
    assert Adapter.__dataclass_fields__["tail_streams"].default is False
    # claude 2026-10-02; codex the same day, after a live rollout measurement.
    # opencode streams only its SEALED messages (`stream_final`).
    assert sorted(a.cli for a in pc._ADAPTERS.values() if a.tail_streams) == \
        ["antigravity", "claude", "codex", "grok", "hermes", "kimi", "opencode", "qwen"]
    # kimi keeps its OTHER rule: a quiet open tail is never declared a finished reply.
    assert pc._ADAPTERS["kimi"].tail_stall_settles is False
    assert [a.cli for a in pc._ADAPTERS.values() if a.stream_final] == ["opencode"]


def test_a_task_notification_turn_that_absorbed_an_operator_message_is_written(chatdir, tmp_path):
    """2026-10-25 (claude 2.1.306): a background task's <task-notification> opens a turn by
    itself; the operator's message sent while it ran is ABSORBED into it (queued_command,
    humanTurn: true) and the turn's reply answers it. As a wrapper turn the reply was never
    written, so HologramChat had nothing to speak."""
    path = bind(tmp_path)
    ledger_user("first question")
    ledger_user("Well now the reply was instant.")
    absorbed = rec("attachment", attachment={
        "type": "queued_command", "prompt": "Well now the reply was instant.",
        "commandMode": "prompt", "humanTurn": True, "origin": {"kind": "human"}})
    notice = rec("attachment", attachment={
        "type": "queued_command", "prompt": "<task-notification>x</task-notification>",
        "commandMode": "task-notification"})
    write_jsonl(path, chain(
        rec("user", body="first question"),
        rec("assistant", [text_block("First answer.")]),
        rec("system", subtype="turn_duration"),
        rec("user", body="<task-notification>\n<task-id>b1</task-id>\n</task-notification>"),
        notice, absorbed,
        rec("assistant", [text_block("Good to hear it was instant.")]),
    ))
    tick2()
    text = chat_text(chatdir)
    assert "First answer." in text and "Good to hear it was instant." in text


def test_a_task_notification_turn_without_an_operator_message_stays_unwritten(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("first question")
    write_jsonl(path, chain(
        rec("user", body="first question"),
        rec("assistant", [text_block("First answer.")]),
        rec("system", subtype="turn_duration"),
        rec("user", body="<task-notification>\n<task-id>b1</task-id>\n</task-notification>"),
        rec("assistant", [text_block("The recorder finished.")]),
    ))
    tick2()
    text = chat_text(chatdir)
    assert "First answer." in text and "The recorder finished." not in text
