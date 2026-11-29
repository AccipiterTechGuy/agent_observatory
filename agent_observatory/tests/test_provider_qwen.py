"""The qwen provider lane — the 2026-08-14 card, over SYNTHETIC qwen chat JSONL.

FIXTURES, NOT REAL FILES. Record shapes follow the real 0.21.10 chat stream (every record
carrying uuid/sessionId/parentUuid/timestamp — 3,296/3,296 measured; `message.parts` as the
payload; `{text, thought: true}` reasoning parts mixed with plain `{text}` reply parts in the
SAME assistant record — 360 measured; `functionCall`/`functionResponse` tool parts and the
`tool_result` record type; `system` telemetry flushing after the reply — 134/160 files end on
one) but every byte of content is invented here — operator transcripts stay out of Git history
entirely, by standing rule.

THE QWEN TRAP IS WHY THE CARD EXISTS. 390 measured `{text, thought: true}` parts hold the
model's reasoning IN the text field; a hidden-kind regression renders them as assistant prose.
The exclusion is PER PART on the part's own `thought` flag — pinned here at the parser
(`vendor_turns.HIDDEN_KINDS`), the grouper, and the durable Conversation.

THE QUOTING TEST IS THE OTHER HALF (same as the three earlier lanes): a reply whose prose
QUOTES a qwen tool row and a real `functionCall`/`tool_result` record are the same text to a
screen. Here they are two different typed shapes, and the test pins both directions at once.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from observatory import actions, config
from chat_history import provider_adapters as pa
from chat_history import provider_coordinator as pc
from chat_history import provider_session_registry as psr
from chat_history import store
from chat_history import vendor_binding
from chat_history import vendor_ingest
from chat_history import vendor_qwen
from chat_history import vendor_turns


SESSION = "de79eb07-f9e9-4c58-a742-86f480921980"
PANE = "qw3nf00d154aa"

_CTR = {"n": 0}
_SEQ = {"n": 0}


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
            "runtime": "qwen", "command": "qwen", "cwd": "/tmp/x"}


def _nid() -> str:
    _CTR["n"] += 1
    return f"uuid-{_CTR['n']:04d}"


def _ts() -> str:
    return f"2026-08-14T10:{_CTR['n'] % 60:02d}:{_CTR['n'] % 60:02d}.000Z"


def rec(rtype, parts, *, parent, uid=None, sid=SESSION, subtype=None):
    """One qwen chat record — the measured envelope: uuid/sessionId/parentUuid/timestamp on
    every record, `message.parts` as the payload."""
    out = {"type": rtype, "uuid": uid or _nid(), "parentUuid": parent, "sessionId": sid,
           "timestamp": _ts(), "cwd": "/tmp/x", "gitBranch": "main", "version": "0.21.10",
           "message": {"role": {"assistant": "model"}.get(rtype, "user"), "parts": parts}}
    if subtype:
        out["subtype"] = subtype
    return out


def system_rec(parent, *, uid=None):
    """A telemetry record — the commonest record in the corpus, and the one 134/160 files
    END on. Carries `systemPayload`, never `message.parts`."""
    return {"type": "system", "subtype": "ui_telemetry", "uuid": uid or _nid(),
            "parentUuid": parent, "sessionId": SESSION, "timestamp": _ts(), "cwd": "/tmp/x",
            "version": "0.21.10", "systemPayload": {"uiEvent": {"model": "qwen3-coder-plus"}}}


def text_part(text):
    return {"text": text}


def thought_part(text):
    return {"text": text, "thought": True}


def call_part(name="write_file", path="/tmp/x/notes.txt"):
    return {"functionCall": {"name": name, "args": {"file_path": path, "content": "…"}}}


def response_part(name="write_file"):
    return {"functionResponse": {"name": name, "response": {"output": "SECRET-TOOL-OUTPUT"}}}


def chat_path(tmp_path: Path, session=SESSION) -> Path:
    return tmp_path / ".qwen" / "projects" / "-tmp-x" / "chats" / f"{session}.jsonl"


def write_chat(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def chain(*records) -> list:
    """Link the records parentUuid → uuid in order (the first keeps its own parent, None)."""
    out = []
    previous = None
    for r in records:
        if previous is not None:
            r = dict(r, parentUuid=previous["uuid"])
        out.append(r)
        previous = r
    return out


def bind(tmp_path, pane_id=PANE, session=SESSION, first_reply_written=False) -> Path:
    """A BOUND qwen provider pane record (post-discovery state) pointing at a tmp chat."""
    path = chat_path(tmp_path, session)
    psr.record_spawn(pane_id, {
        "cli": "qwen", "session_uuid": session, "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "fd",
        "cwd": "/tmp/x", "transcript_path": str(path),
        "minted_at": "2026-08-14T10:00:00+03:00",
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": first_reply_written,
    })
    return path


def bind_pending(pane_id=PANE, *, minted_at="2099-01-01T00:00:00+03:00") -> None:
    """An UNBOUND qwen provider pane record (as plan_spawn writes it at spawn)."""
    psr.record_spawn(pane_id, {
        "cli": "qwen", "session_uuid": "", "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "pending",
        "cwd": "/tmp/x", "transcript_path": "",
        "minted_at": minted_at,
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": False,
    })


def tick2(panes=None, **kw):
    pc.tick(panes or [_pane()], **kw)
    return pc.tick(panes or [_pane()], **kw)


def ledger_user(text, pane_id=PANE, pid=4242, *, source="observatory_sendbox"):
    """One committed ledger turn. ``source`` names the DOOR it came through — the two human
    ones ptyd records (`observatory_sendbox`, `direct_terminal`); the card's sequence uses
    both."""
    _SEQ["n"] += 1
    out = store.append_user_message(_pane(pane_id, pid=pid), text,
                                    source=source, input_seq=_SEQ["n"])
    assert out.get("appended") is True, out
    return out


def chat_text(chatdir) -> str:
    files = sorted(chatdir.glob("*.md"))
    return files[0].read_text(encoding="utf-8") if files else ""


# ------------------------------------------------------------------------ THE QWEN TRAP

def test_the_hidden_kind_exclusion_is_pinned_at_the_parser_and_the_lane(chatdir, tmp_path):
    """THE CARD'S HEADLINE. (a) `thought` is in `vendor_turns.HIDDEN_KINDS` and the vendor
    parser marks a thought part hidden — the regression the card measures (331 thought parts
    at parser-writing time, 390 now) is impossible while both hold; (b) end to end through
    the lane: an assistant record mixing thought+text stores ONLY the visible text."""
    assert "thought" in vendor_turns.HIDDEN_KINDS, "qwen's own word fell out of the hidden set"
    turns = vendor_qwen.turns([
        rec("assistant", [thought_part("SECRET-REASONING"), text_part("the visible reply")],
            parent=None)])
    kinds = {(t.owner, t.kind, t.hidden) for t in turns}
    assert (vendor_turns.ASSISTANT, "thought", True) in kinds
    assert (vendor_turns.ASSISTANT, "text", False) in kinds
    path = bind(tmp_path)
    ledger_user("hi")
    write_chat(path, chain(
        rec("user", [text_part("hi")], parent=None),
        system_rec("placeholder"),
        rec("assistant", [thought_part("The user said hi — I should greet them. SECRET-REASONING"),
                          text_part("Hi! How can I help you today?")], parent="placeholder"),
    ))
    tick2()
    text = chat_text(chatdir)
    assert "Hi! How can I help you today?" in text
    assert "SECRET-REASONING" not in text, "a thought part rendered as assistant prose"
    assert "I should greet them" not in text
    assert text.count("- assistant") == 1


def test_quoted_tool_rows_survive_and_real_tool_records_never_appear(chatdir, tmp_path):
    """(a) prose QUOTING a qwen tool row is kept verbatim; (b) the real functionCall /
    functionResponse parts and tool_result records contribute NOTHING — the two leaks the
    card names for qwen's screen lane (tool records, failed-edit results)."""
    quoted = ("Your screen shows my call as a row like\n"
              "✓ write_file /tmp/x/notes.txt\n"
              "and a failed edit as\n"
              "✗ replace failed: old_str not found\n"
              "— both are prose here, and my parser must keep them.")
    path = bind(tmp_path)
    ledger_user("explain the screen ambiguity")
    prompt = rec("user", [text_part("explain the screen ambiguity")], parent=None)
    call = rec("assistant", [thought_part("SECRET-THINK"), text_part(quoted),
                             call_part("replace")], parent=prompt["uuid"])
    result = rec("tool_result", [response_part("replace")], parent=call["uuid"])
    closing = rec("assistant", [text_part("Done — that is the whole trick.")],
                  parent=result["uuid"])
    write_chat(path, [prompt, call, result, closing, system_rec(closing["uuid"])])
    tick2()
    text = chat_text(chatdir)
    assert "✓ write_file /tmp/x/notes.txt" in text, "quoted prose was eaten"
    assert "✗ replace failed: old_str not found" in text
    assert "Done — that is the whole trick." in text
    assert "SECRET-TOOL-OUTPUT" not in text       # the real tool result record
    assert "SECRET-THINK" not in text             # the hidden kind
    assert "functionCall" not in text             # the real call's envelope
    assert "functionResponse" not in text


# ------------------------------------------------------------------------------ turn grouping

def test_a_multi_record_reply_groups_to_ONE_reply_in_stream_order(chatdir, tmp_path):
    """One prompt, a reply spanning THREE assistant records (narration → tool → narration),
    telemetry records interleaved — ONE logical reply, visible texts in stream order."""
    path = bind(tmp_path)
    ledger_user("tell me a story")
    prompt = rec("user", [text_part("tell me a story")], parent=None)
    a1 = rec("assistant", [thought_part("SECRET-THINK-1"), text_part("Part one.")],
             parent=prompt["uuid"])
    s1 = system_rec(a1["uuid"])
    a2 = rec("assistant", [call_part("read_file", "/tmp/x/notes.txt")], parent=s1["uuid"])
    r2 = rec("tool_result", [response_part("read_file")], parent=a2["uuid"])
    a3 = rec("assistant", [thought_part("SECRET-THINK-2"),
                           text_part("Part two."), text_part("Part three.")],
             parent=r2["uuid"])
    write_chat(path, [prompt, a1, s1, a2, r2, a3, system_rec(a3["uuid"])])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "one prompt = ONE logical reply"
    body = text.split("- assistant", 1)[1]
    assert body.index("Part one.") < body.index("Part two.") < body.index("Part three.")
    assert "SECRET-THINK" not in text and "SECRET-TOOL-OUTPUT" not in text


def test_subtyped_user_records_neither_align_nor_appear_nor_corrupt(chatdir, tmp_path):
    """qwen's subtyped user records ride the user record type with a `subtype`
    (mid_turn_user_message / notification — the two measured shapes): real turn boundaries that
    must not attach to either operator turn, and whose replies may not be written when NO human
    door committed the prompt they answer.

    UPDATED 2026-08-16 by this lane's reply-loss card. What was wrong here was never the
    refusal, it was that both refusals looked identical and both were SILENT. They are
    different facts and the payload now says which is which: a mid-turn message that no ledger
    turn carries is a settled turn HELD (`reply_held:`, and it writes itself the moment the
    ledger turn lands — see the mid-turn tests at the end of this file), while a `notification`
    is qwen's own injection whose reply no turn can ever carry (`reply_unowned:`). Everything
    the original test guarded still holds, assertion for assertion.
    """
    path = bind(tmp_path)
    ledger_user("first question"); ledger_user("second question")
    p1 = rec("user", [text_part("first question")], parent=None)
    a1 = rec("assistant", [text_part("First answer.")], parent=p1["uuid"])
    inject = rec("user", [text_part("\n[User message received during tool execution]: "
                                    "SECRET-MID-TURN-INJECTION")],
                 parent=a1["uuid"], subtype="mid_turn_user_message")
    a2 = rec("assistant", [text_part("SECRET-MACHINE-REPLY")], parent=inject["uuid"])
    notice = rec("user", [text_part("<task-notification>SECRET-TASK-NOTICE</task-notification>")],
                 parent=a2["uuid"], subtype="notification")
    a3 = rec("assistant", [text_part("SECRET-NOTICE-REPLY")], parent=notice["uuid"])
    p2 = rec("user", [text_part("second question")], parent=a3["uuid"])
    a4 = rec("assistant", [text_part("Second answer.")], parent=p2["uuid"])
    write_chat(path, [p1, a1, inject, a2, notice, a3, p2, a4])
    report = tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 2, "the machine turns must not join either reply"
    assert "First answer." in text and "Second answer." in text
    assert "SECRET-MACHINE-REPLY" not in text and "SECRET-NOTICE-REPLY" not in text
    assert "SECRET-MID-TURN-INJECTION" not in text and "SECRET-TASK-NOTICE" not in text
    assert text.count("- user") == 2, "exactly the ledger's user turns"
    assert "[provider_qwen#0]" in text and "[provider_qwen#3]" in text, \
        "the injections took seqs 1 and 2 (real turn boundaries) but were never written"
    assert report[PANE]["held_for_alignment"] == 1, "the mid-turn message no door sent is HELD"
    assert report[PANE]["unowned_replies"] == 1, "qwen's own notification reply is counted"
    reason = report[PANE]["hold_reason"]
    assert "turn=1,reason=no_ledger_user_turn,prompt='SECRET-MID-TURN-INJECTION'" in reason, \
        "the envelope is qwen's own and must not reach the reason"
    assert "reply_unowned:1" in reason and "SECRET-NOTICE-REPLY" in reason


def test_a_wrapper_text_prompt_is_excluded(chatdir, tmp_path):
    """`vendor_binding`'s qwen boilerplate (measured: `<task-notification>` is qwen's one
    wrapper opener) applies to UNSUBTYPED user records too — a wrapper turn is not
    conversation and aligns to nothing."""
    path = bind(tmp_path)
    ledger_user("the real question")
    write_chat(path, chain(
        rec("user", [text_part("<task-notification>SECRET-WRAPPER</task-notification>")],
            parent=None),
        rec("assistant", [text_part("SECRET-WRAPPER-REPLY")], parent="placeholder"),
        rec("user", [text_part("the real question")], parent="placeholder"),
        rec("assistant", [text_part("The real answer.")], parent="placeholder"),
    ))
    report = tick2()
    text = chat_text(chatdir)
    assert "The real answer." in text
    assert report[PANE]["held_for_alignment"] == 0
    assert "SECRET-WRAPPER" not in text
    assert text.count("- assistant") == 1


def test_repeated_identical_replies_are_BOTH_stored(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("say ok"); ledger_user("say it again")
    p1 = rec("user", [text_part("say ok")], parent=None)
    a1 = rec("assistant", [text_part("OK, done.")], parent=p1["uuid"])
    p2 = rec("user", [text_part("say it again")], parent=a1["uuid"])
    a2 = rec("assistant", [text_part("OK, done.")], parent=p2["uuid"])
    write_chat(path, [p1, a1, p2, a2])
    tick2()
    text = chat_text(chatdir)
    assert text.count("OK, done.") == 2
    assert text.count("- assistant") == 2
    assert "[provider_qwen#0]" in text and "[provider_qwen#1]" in text, "qwen's own provenance"


def test_the_full_reply_lands_byte_exactly(chatdir, tmp_path):
    """A long reply (the lighthouse-story class the live proof drives) lands WHOLE — the
    provider lane holds what a screen capture truncates."""
    path = bind(tmp_path)
    ledger_user("tell me a long story about a lighthouse")
    story = "\n\n".join(f"Paragraph {i} of the lighthouse story — the beam swept the dark "
                        f"water, and the keeper climbed the stairs again. " * 2
                        for i in range(40)).strip()
    assert len(story) > 6_300, "fixture sanity: the truncation class"
    write_chat(path, chain(
        rec("user", [text_part("tell me a long story about a lighthouse")], parent=None),
        rec("assistant", [thought_part("SECRET-PLAN"), text_part(story)], parent="placeholder"),
    ))
    tick2()
    text = chat_text(chatdir)
    assert story in text, "the Conversation lost part of a long reply"
    assert "SECRET-PLAN" not in text


def test_restart_reappends_nothing(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one"); ledger_user("two")
    p1 = rec("user", [text_part("one")], parent=None)
    a1 = rec("assistant", [text_part("first reply")], parent=p1["uuid"])
    p2 = rec("user", [text_part("two")], parent=a1["uuid"])
    a2 = rec("assistant", [text_part("second reply")], parent=p2["uuid"])
    write_chat(path, [p1, a1, p2, a2])
    tick2()
    before = chat_text(chatdir)
    assert before.count("- assistant") == 2
    store._DEDUP_CACHE.clear()               # the restart: all process-local state gone
    pc._FD_REVERIFIED.clear()
    pc.tick([_pane()]); pc.tick([_pane()])
    assert chat_text(chatdir) == before, "a restart re-appended provider turns"


def test_an_orphaned_record_joins_nothing(chatdir, tmp_path):
    """claude's unknown-parent rule on qwen's chain: an assistant record whose parentUuid no
    earlier record owns is left out rather than guessed into a turn."""
    path = bind(tmp_path)
    ledger_user("hi")
    records = chain(
        rec("user", [text_part("hi")], parent=None),
        rec("assistant", [text_part("the real reply")], parent="placeholder"),
    )
    records.append(rec("assistant", [text_part("SECRET-ORPHAN")], parent="uuid-never-seen"))
    write_chat(path, records)
    tick2()
    text = chat_text(chatdir)
    assert "the real reply" in text
    assert "SECRET-ORPHAN" not in text


# --------------------------------------------------------------------------- the settle rule

def test_open_turn_streams_finished_text_and_settles_on_the_text_ending(chatdir, tmp_path):
    """Was `test_tail_waits_while_mid_tool…`. A chat record is appended whole, so since
    2026-10-02 (`Adapter.tail_streams`) its text is shown while the turn is open — one section
    throughout. The SETTLE shape is unchanged — qwen has no close record: the settle shape is the last non-system record being an
    assistant with visible text and no functionCall. Telemetry after the reply settles it
    (134/160 files end on system records)."""
    path = bind(tmp_path)
    ledger_user("do the thing")
    prompt = rec("user", [text_part("do the thing")], parent=None)
    a1 = rec("assistant", [text_part("Starting.")], parent=prompt["uuid"])
    a2 = rec("assistant", [call_part("run_shell_command", "/tmp/x")], parent=a1["uuid"])
    write_chat(path, [prompt, a1, a2])
    pc.tick([_pane()])
    early = chat_text(chatdir)
    assert early.count("- assistant") == 1 and "Starting." in early
    assert "run_shell_command" not in early, "a tool call is never conversation"
    assert pc._load_state(PANE, SESSION)["tail_pending"] is True, "still in flight"
    pc.tick([_pane()]); pc.tick([_pane()])
    assert chat_text(chatdir) == early, "idle ticks on an open turn rewrite nothing"
    r2 = rec("tool_result", [response_part("run_shell_command")], parent=a2["uuid"])
    a3 = rec("assistant", [text_part("Finished cleanly.")], parent=r2["uuid"])
    write_chat(path, [prompt, a1, a2, r2, a3, system_rec(a3["uuid"]),
                      system_rec("placeholder")])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1
    assert "Starting." in text and "Finished cleanly." in text


def test_an_interrupted_turn_still_lands_via_the_stall_door(chatdir, tmp_path):
    """qwen KEEPS the stall release (`tail_stall_settles=True`): an Esc mid-tool leaves the
    completed shape minus its final text, and the partial is still a reply the operator saw
    — claude and codex's door, the opposite of kimi's always-closing wire."""
    path = bind(tmp_path)
    ledger_user("go")
    write_chat(path, chain(
        rec("user", [text_part("go")], parent=None),
        rec("assistant", [text_part("Half an answer, then Esc.")], parent="placeholder"),
        rec("assistant", [call_part("run_shell_command", "/tmp/x")], parent="placeholder"),
    ))
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])
    assert "Half an answer, then Esc." in chat_text(chatdir)


def test_a_reply_growing_after_settle_stays_ONE_reply(chatdir, tmp_path):
    """The extend door, kept for qwen: a reply resuming behind a long tool run extends the
    SAME section rather than appending a second one — claude's rule, which kimi bans and
    qwen keeps (qwen has no always-written close record to wait for)."""
    path = bind(tmp_path)
    ledger_user("story please")
    first = chain(
        rec("user", [text_part("story please")], parent=None),
        rec("assistant", [text_part("Chapter one.")], parent="placeholder"),
    )
    write_chat(path, first)
    tick2()
    assert chat_text(chatdir).count("- assistant") == 1
    more = rec("assistant", [text_part("Chapter two.")], parent=first[-1]["uuid"])
    write_chat(path, first + [more, system_rec(more["uuid"])])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "the grown turn must stay ONE reply"
    assert "Chapter one." in text and "Chapter two." in text
    assert text.count("[provider_qwen#0]") == 1


# --------------------------------------------------------------------------- ledger alignment

def test_no_reply_is_written_until_its_ledger_user_turn_exists(chatdir, tmp_path):
    path = bind(tmp_path)
    write_chat(path, chain(
        rec("user", [text_part("the typed prompt")], parent=None),
        rec("assistant", [text_part("the reply")], parent="placeholder"),
    ))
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
    write_chat(path, chain(
        rec("user", [text_part("provider prompt")], parent=None),
        rec("assistant", [text_part("a reply that must stay held")], parent="placeholder"),
    ))
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 0
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("provider prompt")
    tick2()
    assert "a reply that must stay held" in chat_text(chatdir)


# ------------------------------------------------------------------ fallback + format health

def test_a_missing_uuid_stops_writes_after_first_reply(chatdir, tmp_path):
    """qwen's conversational identity is the record's own uuid (3,296/3,296 measured). If a
    self-update drops it, the lane stops rather than falling back to content-hash dedup —
    and what was written stays."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    good = chain(
        rec("user", [text_part("one")], parent=None),
        rec("assistant", [text_part("kept reply")], parent="placeholder"),
        rec("user", [text_part("two")], parent="placeholder"),
    )
    write_chat(path, good)
    tick2()
    assert "kept reply" in chat_text(chatdir)
    drifted = rec("assistant", [text_part("post-drift reply")], parent=good[-1]["uuid"])
    del drifted["uuid"]                        # the self-updated binary dropped the identifier
    write_chat(path, good + [drifted])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"] == "required_identifier_missing:uuid"
    assert rec_["effective_source"] == "provider", "written turns remain the Conversation"
    assert "post-drift reply" not in chat_text(chatdir)


def test_a_record_without_sessionId_is_fail_closed(chatdir, tmp_path):
    """Every record carries a non-empty sessionId (3,296/3,296 measured) — an empty one is
    exactly as unbindable as a missing one (claude's fail-closed rule)."""
    path = bind(tmp_path)
    ledger_user("hi")
    bad = rec("assistant", [text_part("MUST-NOT-STORE")], parent="placeholder")
    bad["sessionId"] = ""
    write_chat(path, chain(
        rec("user", [text_part("hi")], parent=None), bad))
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:sessionId"
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_a_record_without_the_parentUuid_key_is_fail_closed(chatdir, tmp_path):
    """parentUuid alone may be null — the first record's legitimately is — but the KEY must
    exist (claude's gate, verbatim): the chain is unverifiable without it."""
    path = bind(tmp_path)
    ledger_user("hi")
    prompt = rec("user", [text_part("hi")], parent=None)
    bad = rec("assistant", [text_part("MUST-NOT-STORE")], parent=prompt["uuid"])
    del bad["parentUuid"]
    write_chat(path, [prompt, bad])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:parentUuid"


def test_a_session_mismatch_is_fail_closed(chatdir, tmp_path):
    """The bound session id is re-proved against every record's sessionId on every tick —
    the path is never believed on the registry's word alone (160/160 files name the
    filename's uuid)."""
    path = bind(tmp_path)
    ledger_user("hi")
    bad = rec("assistant", [text_part("MUST-NOT-STORE")], parent="placeholder",
              sid="93a1ab6f-302e-4708-89ec-36241a2a3bb3")
    write_chat(path, chain(
        rec("user", [text_part("hi")], parent=None), bad))
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"].startswith("session_id_mismatch:93a1ab6f!=")


def test_unknown_record_types_past_the_threshold_stop_writes(chatdir, tmp_path):
    """The format-drift gate: the record-type census is user/assistant/tool_result/system —
    a flood of novel types freezes the lane instead of being parsed past."""
    path = bind(tmp_path, first_reply_written=True)
    records = chain(
        rec("user", [text_part("one")], parent=None),
        rec("assistant", [text_part("kept reply")], parent="placeholder"),
    )
    records += [{"type": f"wormhole_{i}", "uuid": _nid(), "parentUuid": records[-1]["uuid"],
                 "sessionId": SESSION, "timestamp": _ts()} for i in range(10)]
    write_chat(path, records)
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("unknown_record_types")


def test_unmeasured_part_shapes_past_the_threshold_stop_writes(chatdir, tmp_path):
    """The part-shape gate: the measured shapes are text(+thought) on user/assistant,
    functionCall on assistant, functionResponse on tool_result. A qwen version that starts
    carrying reply text in a NEW shape would be dropped silently by the grouper — the gate
    makes the drift visible instead."""
    path = bind(tmp_path, first_reply_written=True)
    records = chain(
        rec("user", [text_part("one")], parent=None),
        rec("assistant", [text_part("kept reply")], parent="placeholder"),
    )
    records += [rec("assistant", [{"inlineData": {"mimeType": "image/png", "data": "AA"}}],
                    parent=records[-1]["uuid"], uid=_nid()) for _ in range(6)]
    write_chat(path, records)
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("unknown_record_types")


def test_a_file_shrinking_under_the_cursor_stops_writes(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one")
    full = chain(
        rec("user", [text_part("one")], parent=None),
        rec("assistant", [text_part("a perfectly fine reply, long enough to notice")],
            parent="placeholder"),
        rec("user", [text_part("two")], parent="placeholder"),
    )
    write_chat(path, full)
    tick2()
    assert "perfectly fine reply" in chat_text(chatdir)
    write_chat(path, full[:1])
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "transcript_shrank_under_cursor" in rec_["health"]["diagnostic"]
    assert "perfectly fine reply" in chat_text(chatdir)


def test_a_malformed_MIDDLE_line_is_a_binding_failure(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("hi")
    good = chain(
        rec("user", [text_part("hi")], parent=None),
        rec("assistant", [text_part("MUST-NOT-STORE")], parent="placeholder"),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(good[0]) + "\n{bad-json\n" + json.dumps(good[1]) + "\n",
                    encoding="utf-8")
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"].startswith("malformed_record_line:2")
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_the_cursor_prefix_is_measured_in_RAW_BYTES(chatdir, tmp_path):
    """Multi-byte content makes the unit visible: the sealed prefix length must equal the
    file's BYTE count and its digest the bytes' sha1 — a character count would be smaller."""
    path = bind(tmp_path)
    ledger_user("tell me a story")
    story = "Thé lïghthouse — a story with multi-byte characters " * 4
    records = chain(
        rec("user", [text_part("tell me a story")], parent=None),
        rec("assistant", [text_part(story)], parent="placeholder"),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records),
                    encoding="utf-8")
    tick2()
    assert "Thé lïghthouse" in chat_text(chatdir)
    state = pc._load_state(PANE, SESSION)
    raw = path.read_bytes()
    assert state["prefix_kind"] == "bytes"
    assert state["prefix_len"] == len(raw)
    assert state["prefix_sha"] == hashlib.sha1(raw).hexdigest()
    assert len(raw) > len(raw.decode("utf-8")), "fixture sanity: bytes ≠ chars here"


# --------------------------------------------------------------------- discovery: fd primary

def test_fd_discovery_binds_the_one_held_chat_durably(chatdir, tmp_path, monkeypatch):
    """THE PRIMARY PATH: the pane's qwen process tree holds exactly one chat JSONL open
    (transiently, mid-flush — the only time 0.21.10 holds it, measured live): that is the
    pane's transcript, corroborated by the records' own sessionId equalling the filename,
    recorded durably, and the lane reads it from the next tick."""
    bind_pending()
    path = chat_path(tmp_path)
    write_chat(path, chain(
        rec("user", [text_part("hi")], parent=None),
        rec("assistant", [text_part("hello there")], parent="placeholder"),
    ))
    ledger_user("hi")
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd"}
    rec_ = psr.lookup(PANE)
    # the registry persists the ~-collapsed form (`~/` + forward slashes) whenever the file sits
    # under the home — always on Windows CI, whose tmp_path is under %USERPROFILE%
    assert rec_["transcript_path"] == pa._tilde(str(path))
    assert rec_["session_uuid"] == SESSION
    assert rec_["binding"] == "fd" and rec_["bound_at"]
    tick2()                                    # bound lane: read, settle, write
    text = chat_text(chatdir)
    assert "hello there" in text
    assert "[provider_qwen#0]" in text


def test_fd_discovery_waits_while_nothing_is_held(chatdir, tmp_path, monkeypatch):
    """Zero held chats is qwen's STEADY STATE between flushes (measured live), not a
    verdict: before the timeout the pane simply waits, screen-demoted, nothing fallen
    back."""
    bind_pending()
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_evidence_held_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider"
    assert rec_["transcript_path"] == ""


def test_fd_discovery_waits_when_proc_is_unreadable(chatdir, tmp_path, monkeypatch):
    bind_pending()
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: None)
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "proc_unreadable"}
    assert psr.lookup(PANE)["effective_source"] == "provider"


def test_fd_discovery_waits_until_the_first_record_lands(chatdir, tmp_path, monkeypatch):
    """The chat file exists (held mid-flush) before its first record is readable — a torn
    early write waits, honestly named, and binds the moment the records name their
    session."""
    bind_pending()
    path = chat_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "chat_meta_not_readable_yet"}
    assert psr.lookup(PANE)["effective_source"] == "provider", "waiting, never guessed"
    ledger_user("hi")
    write_chat(path, chain(
        rec("user", [text_part("hi")], parent=None),
        rec("assistant", [text_part("hello")], parent="placeholder"),
    ))
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd"}
    tick2()
    assert "hello" in chat_text(chatdir)


def test_a_filename_disagreeing_with_its_records_is_refused(chatdir, tmp_path, monkeypatch):
    """Positive contradictory evidence — the held file is NAMED one session and its records
    say ANOTHER — is a visible permanent fallback, never an averaged guess."""
    bind_pending()
    path = chat_path(tmp_path)
    write_chat(path, chain(
        rec("user", [text_part("hi")], parent=None,
            sid="93a1ab6f-302e-4708-89ec-36241a2a3bb3"),
    ))
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "fd_discovery_conflict:filename_vs_record"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "fd_discovery_conflict:filename_vs_record"


def test_a_prompt_less_held_chat_is_UNBINDABLE_never_bound(chatdir, tmp_path, monkeypatch):
    """THE CARD'S NAMED RISK ON THE PRIMARY PATH: a large share of qwen session files carry
    NO prompt at all. An fd-held chat whose records are valid (sessionId == filename) but
    yield no usable prompt must NOT bind — the ledger alignment door could never match, so
    the Conversation would hold every reply forever. The absence WAITS (the first user
    record may still be mid-first-write) and becomes a permanent visible screen fallback at
    the bind timeout."""
    bind_pending()
    path = chat_path(tmp_path)
    write_chat(path, [system_rec(None, uid=_nid()),     # a pure-telemetry session: valid
                      system_rec("placeholder", uid=_nid())])   # records, zero prompts
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_usable_prompts_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider", "waiting, never bound on fd evidence alone"
    assert rec_["transcript_path"] == ""
    # the bind timeout makes the absence terminal — permanent, visible, nothing guessed
    rec_["minted_at"] = "2026-08-14T08:00:00+03:00"
    psr.record_spawn(PANE, rec_)
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "fd_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "fd_bind:unbindable"
    assert rec_["transcript_path"] == "" and rec_["session_uuid"] == "", \
        "a prompt-less file was never bound"


def test_a_held_chat_that_gains_its_first_prompt_binds(chatdir, tmp_path, monkeypatch):
    """The wait's purpose: qwen creates the chat before the first exchange, so a prompt-less
    held chat can be mid-first-write. When the first user record lands, the same fd evidence
    binds — the gate is a wait, not a condemnation."""
    bind_pending()
    path = chat_path(tmp_path)
    write_chat(path, [system_rec(None, uid=_nid())])
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": [str(path)]})
    assert pc.tick([_pane()])[PANE] == {"waiting": "no_usable_prompts_yet"}
    ledger_user("hi")
    write_chat(path, [system_rec(None, uid=_nid())] + chain(
        rec("user", [text_part("hi")], parent=None),
        rec("assistant", [text_part("hello there")], parent="placeholder"),
    ))
    assert pc.tick([_pane()])[PANE] == {"bound": "fd"}
    tick2()
    assert "hello there" in chat_text(chatdir)
    assert "[provider_qwen#0]" in chat_text(chatdir)


def test_a_wrapper_only_held_chat_is_UNBINDABLE_too(chatdir, tmp_path, monkeypatch):
    """Usable means usable: a held chat whose only user text is our own wrapper
    (`<task-notification>` — qwen's measured wrapper opener) has no key to align on, so it
    takes the same UNBINDABLE door as a prompt-less file at the timeout."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = chat_path(tmp_path)
    write_chat(path, chain(
        rec("user", [text_part("<task-notification>background task done</task-notification>")],
            parent=None),
    ))
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "fd_bind:unbindable"}
    assert psr.lookup(PANE)["effective_source"] == "screen"


def test_discover_qwen_binding_prompt_less_doors_directly(tmp_path, monkeypatch):
    """The auditor's REPRO shape, pinned at the adapter seam: one fd-held, identity-valid,
    prompt-less chat is a wait before the bind timeout and an UNBINDABLE fallback after —
    never `bind`."""
    path = chat_path(tmp_path)
    write_chat(path, [system_rec(None, uid=_nid())])
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": [str(path)]})
    pane = {"pane_id": "probe", "pid": 1}
    record = {"minted_at": "2026-08-14T00:00:00+03:00"}
    assert pa.discover_qwen_binding(pane, record, age_s=60, timeout_s=120) == \
        {"wait": "no_usable_prompts_yet"}
    assert pa.discover_qwen_binding(pane, record, age_s=121, timeout_s=120) == \
        {"fallback": "fd_bind:unbindable"}


#: The measured `mid_turn_user_message` shape: its text does NOT open with one of our wrapper
#: tags, so the binder's text filter keeps it — while the lane's typed rule refuses it by
#: TYPE. The divergence this rework-#2 finding is about.
MID_TURN_TEXT = ("\n[User message received during tool execution]: crew turn briefing — "
                 "run the next step now")


def test_a_subtype_only_held_chat_is_UNBINDABLE_through_both_doors(chatdir, tmp_path, monkeypatch):
    """THE REWORK-#2 FINDING, PINNED END TO END. A held chat whose ONLY user record is a
    subtyped machine injection (`mid_turn_user_message`) has no ledger-alignable operator
    prompt: the binder's flattened extractor would keep its text (asserted below — that is
    the trap), the lane's typed rule refuses it. The fd gate must use the typed rule: wait
    pre-timeout, permanent visible fallback at the timeout."""
    injection = rec("user", [text_part(MID_TURN_TEXT)], parent=None,
                    subtype="mid_turn_user_message")
    # the two rules disagree on this record, and the pin must say so — a future "simplification"
    # back to the flattened extractor breaks this test, not just the behaviour
    assert pa._usable_prompt_qwen(injection) == "", "the typed rule must refuse the subtype"
    assert vendor_binding.usable_prompts([MID_TURN_TEXT], "qwen"), \
        "fixture sanity: the raw text DOES pass the text filter — that is the trap"
    bind_pending()
    path = chat_path(tmp_path)
    write_chat(path, [injection,
                      rec("assistant", [text_part("SECRET-MACHINE-REPLY")],
                          parent=injection["uuid"])])
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": [str(path)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_usable_prompts_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider", "waiting, never bound on fd evidence alone"
    assert rec_["transcript_path"] == ""
    # the bind timeout makes the absence terminal — permanent, visible, nothing guessed
    rec_["minted_at"] = "2026-08-14T08:00:00+03:00"
    psr.record_spawn(PANE, rec_)
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "fd_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "fd_bind:unbindable"
    assert rec_["transcript_path"] == "" and rec_["session_uuid"] == ""
    assert "SECRET-MACHINE-REPLY" not in chat_text(chatdir)


def test_discover_qwen_binding_subtype_only_doors_directly(tmp_path, monkeypatch):
    """The auditor's rework-#2 REPRO shape at the seam: one fd-held, identity-valid chat
    whose only user record is a subtyped injection — wait before the timeout, UNBINDABLE
    fallback after, never `bind`."""
    path = chat_path(tmp_path)
    write_chat(path, [rec("user", [text_part(MID_TURN_TEXT)], parent=None,
                          subtype="mid_turn_user_message")])
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": [str(path)]})
    pane = {"pane_id": "probe", "pid": 1}
    record = {"minted_at": "2026-08-14T00:00:00+03:00"}
    assert pa.discover_qwen_binding(pane, record, age_s=60, timeout_s=120) == \
        {"wait": "no_usable_prompts_yet"}
    assert pa.discover_qwen_binding(pane, record, age_s=121, timeout_s=120) == \
        {"fallback": "fd_bind:unbindable"}


def test_fd_ambiguity_is_separated_by_the_ledger_or_refused(chatdir, tmp_path, monkeypatch):
    """Two chats held in ONE tree: never guess — the ledger prompt binder gets exactly those
    candidates. Separable → bound (via fd+ledger). A genuine tie → permanent visible
    screen."""
    a_session = "aaaaaaaa-0000-4000-8000-0000000000a1"
    b_session = "bbbbbbbb-0000-4000-8000-0000000000b2"
    # separable: the ledger's sends match only one of the held files
    bind_pending()
    write_chat(chat_path(tmp_path, a_session), chain(
        rec("user", [text_part("hi")], parent=None, sid=a_session),
        rec("user", [text_part("tell me a story")], parent="placeholder", sid=a_session),
    ))
    write_chat(chat_path(tmp_path, b_session), chain(
        rec("user", [text_part("hi")], parent=None, sid=b_session),
    ))
    monkeypatch.setattr(pa, "qwen_session_fds",
                        lambda pid: {"chats": [str(chat_path(tmp_path, a_session)),
                                               str(chat_path(tmp_path, b_session))]})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi", "tell me a story"),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd+ledger"}
    assert psr.lookup(PANE)["session_uuid"] == a_session

    # a genuine tie — this system's own `hi` protocol, twice — is REFUSED, visibly
    bind_pending("p2qwnf00d155b")
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    report = pc.tick([_pane("p2qwnf00d155b")])
    assert report["p2qwnf00d155b"] == {"failed": "fd_discovery_ambiguous:ambiguous"}
    rec2 = psr.lookup("p2qwnf00d155b")
    assert rec2["effective_source"] == "screen"
    assert rec2["fallback_reason"] == "fd_discovery_ambiguous:ambiguous"
    assert rec2["requested_source"] == "provider"


def test_ledger_fallback_binds_at_the_timeout_when_fds_stay_empty(chatdir, tmp_path, monkeypatch):
    """THE FALLBACK PATH: fd enumeration kept finding qwen's steady-state nothing for the
    whole bind window, so the ledger binder decides over chats written inside this pane's
    lifetime."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")       # ancient: past the bind timeout
    path = chat_path(tmp_path)
    write_chat(path, chain(
        rec("user", [text_part("a quite distinctive typed prompt")], parent=None),
        rec("assistant", [text_part("bound late, honestly")], parent="placeholder"),
    ))
    ledger_user("a quite distinctive typed prompt")
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates", lambda since: [str(path)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(
                            sends=("a quite distinctive typed prompt",), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "ledger"}
    assert psr.lookup(PANE)["session_uuid"] == SESSION


def test_ledger_fallback_refuses_a_tie_and_never_picks_the_newest(chatdir, tmp_path, monkeypatch):
    """AMBIGUOUS at the timeout is a PERMANENT, VISIBLE screen fallback — the binder's
    measured refusal, not a guess at the most recent file."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    a_session = "aaaaaaaa-0000-4000-8000-0000000000a1"
    b_session = "bbbbbbbb-0000-4000-8000-0000000000b2"
    for sess in (a_session, b_session):
        write_chat(chat_path(tmp_path, sess), chain(
            rec("user", [text_part("hi")], parent=None, sid=sess),
        ))
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates",
                        lambda since: [str(chat_path(tmp_path, a_session)),
                                       str(chat_path(tmp_path, b_session))])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "ledger_bind:ambiguous"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "ledger_bind:ambiguous"
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == "", "nothing was guessed"


def test_a_pane_never_typed_into_stays_pending_past_the_old_spawn_timeout(chatdir, tmp_path, monkeypatch):
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_evidence_held_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider" and rec_["binding_pending_reason"]


def test_a_prompt_less_candidate_pool_is_UNBINDABLE_never_a_guess(chatdir, tmp_path, monkeypatch):
    """THE CARD'S NAMED RISK: a large share of qwen session files carry NO user prompt at
    all (machine-driven sessions). A window whose candidates are all prompt-less gives the
    binder no key — UNBINDABLE, a permanent visible screen fallback, never the newest
    file."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    quiet_a = "aaaaaaaa-0000-4000-8000-0000000000a1"
    quiet_b = "bbbbbbbb-0000-4000-8000-0000000000b2"
    for sess in (quiet_a, quiet_b):
        write_chat(chat_path(tmp_path, sess), [
            system_rec(None, uid=_nid()),          # a session of pure telemetry, zero prompts
        ])
        # the system fixture stamps SESSION; re-stamp the session id per file
        path = chat_path(tmp_path, sess)
        records = [dict(json.loads(line), sessionId=sess)
                   for line in path.read_text(encoding="utf-8").splitlines()]
        write_chat(path, records)
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates",
                        lambda since: [str(chat_path(tmp_path, quiet_a)),
                                       str(chat_path(tmp_path, quiet_b))])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "ledger_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "ledger_bind:unbindable"
    assert rec_["transcript_path"] == "", "a prompt-less file was never guessed at"


def test_ledger_fallback_refuses_a_subtype_only_candidate_end_to_end(chatdir, tmp_path, monkeypatch):
    """THE REWORK-#3 FINDING, PINNED END TO END. The binder's flattened extractor keeps a
    subtyped injection's text, so a subtype-only MACHINE session can match the ledger key
    and win a BOUND verdict — but it has no lane-usable operator prompt, so the bind-door
    guard converts it to a permanent visible `ledger_bind:unbindable` and no provider reply
    is ever written. The candidates stay flattened on purpose (the prefix match needs the
    steer positions); the refusal lives at the bind door."""
    machine = rec("user", [text_part(MID_TURN_TEXT)], parent=None,
                  subtype="mid_turn_user_message")
    assert pa._usable_prompt_qwen(machine) == "", "the typed rule must refuse the subtype"
    assert vendor_binding.usable_prompts([MID_TURN_TEXT], "qwen"), \
        "fixture sanity: the flattened extractor DOES keep it — that is the trap"
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = chat_path(tmp_path)
    write_chat(path, [machine,
                      rec("assistant", [text_part("SECRET-MACHINE-REPLY")],
                          parent=machine["uuid"])])
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates", lambda since: [str(path)])
    # the ledger carries the same briefing text — the crew engine's sends ARE ledger-sent,
    # so the flattened candidate MATCHES and the binder returns BOUND
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(MID_TURN_TEXT,),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "ledger_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "ledger_bind:unbindable"
    assert rec_["transcript_path"] == "" and rec_["session_uuid"] == ""
    assert "SECRET-MACHINE-REPLY" not in chat_text(chatdir)


def test_ledger_fallback_binds_a_mixed_session_with_a_mid_turn_steer(chatdir, tmp_path, monkeypatch):
    """THE REGRESSION THE BIND-DOOR GUARD AVOIDS: qwen's 'Enter to steer' records operator
    input DURING a tool run as a `mid_turn_user_message`, so a real interactive chat
    interleaves plain prompts and subtyped steers — and the ledger holds both (the steer
    was sent through the sendbox). The flattened candidate matches positionally; the bound
    file HAS lane-usable prompts, so the guard lets it through. A type-filtered candidate
    sequence would drift at the steer and condemn this healthy pane."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = chat_path(tmp_path)
    p0 = rec("user", [text_part("first question")], parent=None)
    a0 = rec("assistant", [text_part("First answer.")], parent=p0["uuid"])
    steer = rec("user", [text_part(MID_TURN_TEXT)], parent=a0["uuid"],
                subtype="mid_turn_user_message")
    a1 = rec("assistant", [text_part("SECRET-STEER-REPLY")], parent=steer["uuid"])
    p2 = rec("user", [text_part("second question")], parent=a1["uuid"])
    a2 = rec("assistant", [text_part("Second answer.")], parent=p2["uuid"])
    write_chat(path, [p0, a0, steer, a1, p2, a2])
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates", lambda since: [str(path)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(
                            sends=("first question", MID_TURN_TEXT, "second question"),
                            since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "ledger"}, "a healthy steer-mid-turn pane must still bind"
    ledger_user("first question"); ledger_user("second question")
    tick2()
    text = chat_text(chatdir)
    assert "First answer." in text and "Second answer." in text
    assert "SECRET-STEER-REPLY" not in text, "the steer's machine turn is never conversation"
    assert "[provider_qwen#0]" in text and "[provider_qwen#2]" in text, \
        "the steer took seq 1 (a real boundary) but was never written"


def test_discover_qwen_binding_ledger_subtype_only_doors_directly(tmp_path, monkeypatch):
    """The auditor's rework-#3 REPRO shape at the seam: no fds, the only windowed candidate
    a subtype-only machine session matching the ledger key — BOUND by the binder, refused
    at the bind door as `ledger_bind:unbindable`."""
    path = chat_path(tmp_path)
    write_chat(path, [rec("user", [text_part(MID_TURN_TEXT)], parent=None,
                          subtype="mid_turn_user_message")])
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates", lambda since: [str(path)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(MID_TURN_TEXT,),
                                                                since=1718524530.0))
    pane = {"pane_id": "probe", "pid": 1}
    record = {"minted_at": "2026-08-14T00:00:00+03:00"}
    assert pa.discover_qwen_binding(pane, record, age_s=121, timeout_s=120) == \
        {"fallback": "ledger_bind:unbindable"}


def test_ledger_fallback_refuses_a_subtype_match_with_unrelated_typed_prompts(chatdir, tmp_path, monkeypatch):
    """THE REWORK-#4 FINDING, PINNED END TO END. The candidate holds a subtyped steer (which
    flattens into the binder's match) FOLLOWED BY an unrelated operator prompt (someone
    else's session continued in the same file). The binder BOUNDs on the steer; the guard
    must not be satisfied by mere prompt EXISTENCE — the file's lane-usable prompts do not
    align with THIS pane's ledger sends, so the verdict is a permanent visible
    `ledger_bind:unbindable` and no provider reply is ever written."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = chat_path(tmp_path)
    steer = rec("user", [text_part(MID_TURN_TEXT)], parent=None,
                subtype="mid_turn_user_message")
    a1 = rec("assistant", [text_part("SECRET-STEER-REPLY")], parent=steer["uuid"])
    other = rec("user", [text_part("an unrelated operator prompt from another pane")],
                parent=a1["uuid"])
    a2 = rec("assistant", [text_part("SECRET-OTHER-REPLY")], parent=other["uuid"])
    write_chat(path, [steer, a1, other, a2])
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates", lambda since: [str(path)])
    # this pane's ledger carries ONLY the shared steer text — the flattened candidate's
    # prefix matches, so the binder returns BOUND; the file's typed prompts do not align
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(MID_TURN_TEXT,),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "ledger_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "ledger_bind:unbindable"
    assert rec_["transcript_path"] == "" and rec_["session_uuid"] == ""
    assert "SECRET-STEER-REPLY" not in chat_text(chatdir)
    assert "SECRET-OTHER-REPLY" not in chat_text(chatdir)


def test_discover_qwen_binding_ledger_unrelated_typed_doors_directly(tmp_path, monkeypatch):
    """The auditor's rework-#4 REPRO shape at the seam: a subtype match carrying an
    unrelated typed prompt — BOUND by the binder, refused on ALIGNMENT, not existence."""
    path = chat_path(tmp_path)
    write_chat(path, [
        rec("user", [text_part(MID_TURN_TEXT)], parent=None, subtype="mid_turn_user_message"),
        rec("user", [text_part("an unrelated operator prompt from another pane")],
            parent="placeholder"),
    ])
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates", lambda since: [str(path)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(MID_TURN_TEXT,),
                                                                since=1718524530.0))
    pane = {"pane_id": "probe", "pid": 1}
    record = {"minted_at": "2026-08-14T00:00:00+03:00"}
    assert pa.discover_qwen_binding(pane, record, age_s=121, timeout_s=120) == \
        {"fallback": "ledger_bind:unbindable"}


def test_the_ordered_subsequence_relation_itself():
    """The guard's alignment rule, pinned directly: the coordinator's subsequence relation —
    unrelated sends are scanned past, an unmatched prompt fails the whole check."""
    assert pa._ordered_subsequence(["a", "c"], ["a", "b", "c"]) is True
    assert pa._ordered_subsequence(["a"], ["b", "a"]) is True
    assert pa._ordered_subsequence(["a", "b"], ["b", "a"]) is False
    assert pa._ordered_subsequence(["x"], ["a", "b"]) is False
    assert pa._ordered_subsequence([], ["a"]) is True, "vacuous — the caller requires non-empty"
    assert pa._ordered_subsequence(["a"], []) is False


SAME_TEXT = "[User message received during tool execution]: shared crew briefing"


def test_ledger_fallback_refuses_a_typed_occurrence_beyond_the_matched_prefix(chatdir, tmp_path, monkeypatch):
    """THE REWORK-#5 FINDING, PINNED END TO END. The candidate holds the SAME text twice: a
    subtyped machine record at position 0 (which is what the flattened binder's positional
    match actually evidences against the one-send ledger) and a plain typed record at
    position 1 — beyond the matched prefix. Crediting that later typed occurrence recycles
    the ledger occurrence the machine record already occupies: a confident wrong bind. The
    guard must refuse — permanent visible fallback, empty binding fields, zero provider
    writes."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = chat_path(tmp_path)
    machine = rec("user", [text_part(SAME_TEXT)], parent=None,
                  subtype="mid_turn_user_message")
    a1 = rec("assistant", [text_part("SECRET-MACHINE-REPLY")], parent=machine["uuid"])
    typed = rec("user", [text_part(SAME_TEXT)], parent=a1["uuid"])
    a2 = rec("assistant", [text_part("SECRET-TYPED-REPLY")], parent=typed["uuid"])
    write_chat(path, [machine, a1, typed, a2])
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates", lambda since: [str(path)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(SAME_TEXT,),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "ledger_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "ledger_bind:unbindable"
    assert rec_["transcript_path"] == "" and rec_["session_uuid"] == ""
    text = chat_text(chatdir)
    assert "SECRET-MACHINE-REPLY" not in text
    assert "SECRET-TYPED-REPLY" not in text, "the recycled occurrence must never author a reply"


def test_discover_qwen_binding_ledger_same_text_beyond_prefix_doors_directly(tmp_path, monkeypatch):
    """The auditor's rework-#5 REPRO shape at the seam: [machine SAME, typed SAME] against
    a one-SAME ledger — BOUND by the binder on position 0, refused at the bind door."""
    path = chat_path(tmp_path)
    write_chat(path, [
        rec("user", [text_part(SAME_TEXT)], parent=None, subtype="mid_turn_user_message"),
        rec("user", [text_part(SAME_TEXT)], parent="placeholder"),
    ])
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates", lambda since: [str(path)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(SAME_TEXT,),
                                                                since=1718524530.0))
    pane = {"pane_id": "probe", "pid": 1}
    record = {"minted_at": "2026-08-14T00:00:00+03:00"}
    assert pa.discover_qwen_binding(pane, record, age_s=121, timeout_s=120) == \
        {"fallback": "ledger_bind:unbindable"}


def test_the_prefix_window_rule_itself(tmp_path):
    """`_lane_prompts_align_in_prefix`, pinned directly: typed evidence counts only INSIDE
    the matched prefix (the first min(flattened, key) prompt occurrences), and must also
    align to the ledger in order."""
    path = chat_path(tmp_path)
    machine = rec("user", [text_part(SAME_TEXT)], parent=None,
                  subtype="mid_turn_user_message")
    typed = rec("user", [text_part(SAME_TEXT)], parent=machine["uuid"])
    write_chat(path, [machine, typed])
    # key covers ONE occurrence: the machine record at position 0 — typed evidence at
    # position 1 is beyond the prefix
    assert pa._lane_prompts_align_in_prefix(str(path), [SAME_TEXT]) is False
    # a key covering BOTH occurrences finds the typed one inside the prefix
    assert pa._lane_prompts_align_in_prefix(str(path), [SAME_TEXT, SAME_TEXT]) is True
    healthy = chat_path(tmp_path, "aaaaaaaa-0000-4000-8000-0000000000a1")
    write_chat(healthy, chain(
        rec("user", [text_part("first")], parent=None, sid="aaaaaaaa-0000-4000-8000-0000000000a1"),
        rec("user", [text_part("second")], parent="placeholder",
            sid="aaaaaaaa-0000-4000-8000-0000000000a1"),
    ))
    assert pa._lane_prompts_align_in_prefix(str(healthy), ["first", "second"]) is True
    assert pa._lane_prompts_align_in_prefix(str(healthy), ["first"]) is True, \
        "a shorter key (the file is ahead of the ledger) still binds"
    assert pa._lane_prompts_align_in_prefix(str(healthy), ["second"]) is False, \
        "no positional evidence for a key the file does not open with"
    assert pa._lane_prompts_align_in_prefix(str(healthy), []) is False


WRAPPER_TEXT = "<task-notification>background task done</task-notification>"


def test_ledger_fallback_binds_a_wrapper_then_typed_session(chatdir, tmp_path, monkeypatch):
    """THE REWORK-#6 FINDING, PINNED END TO END. The binder matches on the FILTERED sequence
    (wrappers dropped from both sides), so a healthy session that opens with a
    `<task-notification>` record and continues with a real prompt occupies ONE binder
    position — the typed prompt. The guard's window must be built over the same filtered
    sequence (a raw window sees only the wrapper and refuses a healthy bind): the pane
    binds and the typed reply lands."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = chat_path(tmp_path)
    wrapper = rec("user", [text_part(WRAPPER_TEXT)], parent=None)
    typed = rec("user", [text_part("a distinctive operator prompt")], parent=wrapper["uuid"])
    a2 = rec("assistant", [text_part("The typed reply, landed.")], parent=typed["uuid"])
    write_chat(path, [wrapper, typed, a2])
    assert vendor_binding.usable_prompts([WRAPPER_TEXT, "a distinctive operator prompt"],
                                         "qwen") == ["a distinctive operator prompt"], \
        "fixture sanity: the binder's candidate sequence has ONE position — the typed prompt"
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates", lambda since: [str(path)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(
                            sends=(WRAPPER_TEXT, "a distinctive operator prompt"),
                            since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "ledger"}, "a wrapper-then-typed session must bind"
    ledger_user("a distinctive operator prompt")
    tick2()
    text = chat_text(chatdir)
    assert "The typed reply, landed." in text
    assert "[provider_qwen#1]" in text, "the wrapper took seq 0 (a boundary), the reply seq 1"
    assert text.count("- assistant") == 1, "the wrapper's group was never written"


def test_the_prefix_window_is_over_the_FILTERED_sequence(tmp_path):
    """The rework-#6 rule, pinned at the seam: a dropped wrapper occupies no binder position,
    so the typed prompt after it is position 0 of the window — guard True. The rework-#5
    positional refusal survives alongside: a SAME text that PASSES the filter still windows
    the machine record first."""
    path = chat_path(tmp_path)
    wrapper = rec("user", [text_part(WRAPPER_TEXT)], parent=None)
    typed = rec("user", [text_part("a distinctive operator prompt")], parent=wrapper["uuid"])
    write_chat(path, [wrapper, typed])
    assert pa._lane_prompts_align_in_prefix(str(path), ["a distinctive operator prompt"]) is True
    # rework #5's case, re-asserted against the filtered window: both SAME texts pass the
    # filter, so position 0 is still the machine record
    same_path = chat_path(tmp_path, "bbbbbbbb-0000-4000-8000-0000000000b2")
    machine = rec("user", [text_part(SAME_TEXT)], parent=None,
                  subtype="mid_turn_user_message",
                  sid="bbbbbbbb-0000-4000-8000-0000000000b2")
    typed2 = rec("user", [text_part(SAME_TEXT)], parent=machine["uuid"],
                 sid="bbbbbbbb-0000-4000-8000-0000000000b2")
    write_chat(same_path, [machine, typed2])
    assert pa._lane_prompts_align_in_prefix(str(same_path), [SAME_TEXT]) is False


def test_restart_reattach_reverification_only_condemns_positive_evidence(chatdir, tmp_path, monkeypatch):
    """The bound session is re-verified against the pane's advertised fds once per
    coordinator process. A non-empty advertised set that EXCLUDES the recorded session id
    is a verdict; qwen's steady-state empty set is not."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_chat(path, chain(
        rec("user", [text_part("hi")], parent=None),
        rec("assistant", [text_part("the reply")], parent="placeholder"),
    ))
    other = chat_path(tmp_path, "bbbbbbbb-0000-4000-8000-0000000000b2")
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": [str(other)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "bound_transcript_not_held_by_pane"}
    assert psr.lookup(PANE)["effective_source"] == "screen"
    assert "the reply" not in chat_text(chatdir)


def test_restart_reattach_tolerates_an_empty_held_set(chatdir, tmp_path, monkeypatch):
    path = bind(tmp_path)
    ledger_user("hi")
    write_chat(path, chain(
        rec("user", [text_part("hi")], parent=None),
        rec("assistant", [text_part("still written")], parent="placeholder"),
    ))
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: {"chats": []})
    tick2()
    assert "still written" in chat_text(chatdir)
    assert psr.lookup(PANE)["effective_source"] == "provider"


# ------------------------------------------------------------- the /proc enumerator, for real

def test_qwen_session_fds_walks_the_real_proc_tree(tmp_path):
    """No mocks: this very process holds a chat-shaped fd open; the enumerator must find it
    through the real /proc, exactly once, and only while paths match the declared shape."""
    chat = chat_path(tmp_path)
    chat.parent.mkdir(parents=True, exist_ok=True)
    chat.write_text("{}\n", encoding="utf-8")
    other = tmp_path / "not-a-chat" / "session.jsonl"
    other.parent.mkdir()
    other.write_text("{}\n", encoding="utf-8")
    with open(chat, "r", encoding="utf-8") as held, open(other, "r", encoding="utf-8") as noise:
        found = pa.qwen_session_fds(os.getpid())
        assert found == {"chats": [str(chat)]}, found
    assert pa.qwen_session_fds(None) is None
    assert pa.qwen_session_fds("not-a-pid") is None


def test_held_session_ids_qwen_reports_chat_filenames(monkeypatch):
    monkeypatch.setattr(pa, "qwen_session_fds",
                        lambda pid: {"chats": ["/home/x/.qwen/projects/-tmp-x/chats/"
                                               "de79eb07-f9e9-4c58-a742-86f480921980.jsonl"]})
    assert pa.held_session_ids_qwen({"pid": 1}) == {"de79eb07-f9e9-4c58-a742-86f480921980"}
    monkeypatch.setattr(pa, "qwen_session_fds", lambda pid: None)
    assert pa.held_session_ids_qwen({"pid": 1}) is None


# ----------------------------------------------------------------------- the pure record seam

def test_tail_settle_shape_matches_the_chat_stream():
    """Measured on 0.21.10: a finished turn's last non-system record is an assistant with
    visible text and no functionCall; mid-tool ends on a functionCall or a tool_result; a
    fresh prompt ends on it; telemetry answers nothing."""
    p = rec("user", [text_part("hi")], parent=None)
    assert pa.tail_ends_on_text_qwen([p]) is False
    a = rec("assistant", [text_part("answer")], parent=p["uuid"])
    assert pa.tail_ends_on_text_qwen([p, a]) is True
    assert pa.tail_ends_on_text_qwen([p, a, system_rec(a["uuid"])]) is True, \
        "134/160 files end on telemetry — the reply still settles"
    thinking = rec("assistant", [thought_part("hmm")], parent=a["uuid"])
    assert pa.tail_ends_on_text_qwen([p, thinking]) is False
    calling = rec("assistant", [text_part("Starting."), call_part()], parent=a["uuid"])
    assert pa.tail_ends_on_text_qwen([p, calling]) is False, \
        "narration before a tool call is not an ending"
    result = rec("tool_result", [response_part()], parent=calling["uuid"])
    assert pa.tail_ends_on_text_qwen([p, calling, result]) is False
    done = rec("assistant", [text_part("done")], parent=result["uuid"])
    assert pa.tail_ends_on_text_qwen([p, calling, result, done]) is True


def test_usable_prompt_qwen_types_the_injections_and_strips_wrappers():
    assert pa._usable_prompt_qwen(rec("user", [text_part("hello there")], parent=None)) \
        == "hello there"
    assert pa._usable_prompt_qwen(
        rec("user", [text_part("SECRET")], parent=None, subtype="mid_turn_user_message")) == ""
    assert pa._usable_prompt_qwen(
        rec("user", [text_part("SECRET")], parent=None, subtype="notification")) == ""
    assert pa._usable_prompt_qwen(
        rec("user", [text_part("<task-notification>SECRET</task-notification>")],
            parent=None)) == ""
    # assistant and tool_result records are never prompts
    assert pa._usable_prompt_qwen(rec("assistant", [text_part("hi")], parent=None)) == ""
    assert pa._usable_prompt_qwen(rec("tool_result", [response_part()], parent=None)) == ""


# --------------------------------------------------------------------------- spawn planning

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


def test_qwen_spawn_under_provider_records_a_pending_binding_and_changes_NO_argv(settings, spawns):
    """qwen has no mint flag (probed on 0.21.10: `-c`/`-r` are resume-only): the spawn argv
    is byte-for-byte today's `qwen --yolo`, and the pane's record is a PENDING provider
    binding the coordinator's discovery branch resolves after spawn."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r = actions.spawn_agent_pane("qwen")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("qwen"), "no flag appended — none exists to append"
    assert argv[-1] == "--yolo", "the yolo flag the card says to leave alone"
    rec = psr.lookup(r["pane_id"])
    assert rec is not None, "qwen is governed by the setting now"
    assert rec["cli"] == "qwen"
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "provider"
    assert rec["session_uuid"] == "" and rec["transcript_path"] == "", "bound AFTER spawn"
    assert rec["binding"] == "pending"
    assert psr.provider_panes()[r["pane_id"]], "screen-demoted from spawn, like claude"


def test_qwen_spawn_under_screen_stays_byte_for_byte_today(settings, spawns):
    r = actions.spawn_agent_pane("qwen")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("qwen")
    assert psr.lookup(r["pane_id"]) is None


def test_a_qwen_resume_spawn_is_out_of_scope_and_says_so(settings, spawns, monkeypatch):
    """`qwen -r <id>` / `--continue` own the session identity — claude's identity-flag rule
    on qwen's flag vocabulary: no provider record worth reading, permanent visible
    screen."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    base = config.agent_argv("qwen")
    monkeypatch.setattr(config, "agent_argv",
                        lambda agent: [*base, "--resume", "93a1ab6f"] if agent == "qwen" else base)
    r = actions.spawn_agent_pane("qwen")
    rec = psr.lookup(r["pane_id"])
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "screen"
    assert "spawn_argv_carries_identity_flag" in rec["fallback_reason"]
    assert "--resume" in rec["fallback_reason"]
    assert not psr.provider_panes()


def test_a_running_qwen_pane_keeps_its_source_when_the_setting_flips(settings, spawns):
    r_screen = actions.spawn_agent_pane("qwen")
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r_provider = actions.spawn_agent_pane("qwen")
    settings.save({"chat_history": {"transcript_source": "screen"}})
    r_screen2 = actions.spawn_agent_pane("qwen")
    assert psr.lookup(r_screen["pane_id"]) is None
    assert psr.lookup(r_screen2["pane_id"]) is None
    assert psr.lookup(r_provider["pane_id"])["effective_source"] == "provider"


# ============================================================ THE 2026-08-16 REPLY-LOSS CARD
#
# The card: "qwen: replies lost in the panel Conversation — the story test, verify and fix".
# Measured live on scratch qwen 0.21.12 panes on 2026-08-16, both ingress doors, byte-checked
# against the panes' own chat files (evidence in the run dir).
#
#   * THE CARD'S SEQUENCE DOES NOT LOSE A REPLY HERE. Greeting → `tell me a long story about a
#     lighthouse` (streamed to completion) → short follow-up, run through both doors each way
#     round (panes 91d81d04dfc8 and 6186208622e0) came back byte-identical: every reply present
#     exactly once, in provider order, each under its own `provider_qwen#<seq>` marker. The one
#     shape behind "it never appeared": qwen appends a turn's assistant record ONLY at turn
#     completion — the 40k-char story streamed to the screen for 73 s with nothing but telemetry
#     on disk.
#   * WHAT DOES LOSE ONE, and did, live (pane 142b0a3f1a5e, 10:53): a prompt delivered while the
#     turn is still RUNNING. qwen records it as a `mid_turn_user_message`; the lane counted that
#     subtype as a machine injection, so its group was a WRAPPER and a wrapper group's reply is
#     never written. The operator's send-box prompt got its answer on screen and in the file, and
#     the Conversation served three prompts and two replies with `effective_source=provider`,
#     `fallback_reason=""` and nothing held.
#
# Fixtures below are synthetic, in the measured record shapes — no operator transcript content.

STORY = ("# The Lantern at World's Edge\n\n"
         + "\n\n".join(f"Paragraph {i} of a reply long enough that qwen streams it to the "
                       f"screen for over a minute before the assistant record is appended."
                       for i in range(1, 40)))

#: qwen's own delivery envelope on the 0.18 line: the part text is prefixed, and `displayText`
#: holds the sender's words as the ledger committed them (measured on both recorded shapes).
_MID_TURN_ENVELOPE = "\n[User message received during tool execution]: "


def mid_turn_rec(text, *, parent, provenance="real_user", display=None, enveloped=False):
    """A `mid_turn_user_message` record — a message that reached the CLI from OUTSIDE while a
    turn was running (the operator typing, or the send-box posting, during a tool call)."""
    out = rec("user", [text_part(_MID_TURN_ENVELOPE + text if enveloped else text)],
              parent=parent, subtype="mid_turn_user_message")
    out["systemPayload"] = {"displayText": text if display is None else display}
    if provenance:
        out["provenance"] = provenance
    return out


def notification_rec(*, parent, task="sleep 90"):
    """qwen injecting into its OWN session: a `<task-notification>` about its own background
    shell — `provenance: system`, carried by no ingress door, measured live."""
    out = rec("user", [text_part(f"<task-notification>\n<kind>shell</kind>\n"
                                 f"<command>{task}</command>\n</task-notification>")],
              parent=parent, subtype="notification")
    out["systemPayload"] = {"displayText": f'Background shell "{task}" completed.'}
    out["provenance"] = "system"
    return out


def md_sections(chatdir):
    """``[(role, marker, body)]`` for the served chat — the byte-check surface, the same shape
    the run dir's `bytecheck.py` compared against the live chat files."""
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


def test_the_cards_both_doors_story_sequence_lands_COMPLETE(chatdir, tmp_path):
    """THE CARD'S SEQUENCE, both ingress doors, pinned end to end and DRIVEN IN TIME.

    Send-box greeting, the long story typed straight into the pane, the short follow-up typed
    too — the exact shape whose reply an operator saw vanish. Live re-run on 2026-08-16 came
    back byte-identical both ways round; this is that run, frozen. Note the telemetry sidecars
    around every turn (134 of 160 corpus files END on one): each is a link in the chain the
    grouping walks, and the reply record lands only at turn completion.
    """
    path = bind(tmp_path)
    greet = chain(
        rec("user", [text_part("hi")], parent=None),
        system_rec("placeholder"),
        rec("assistant", [thought_part("a greeting — keep it short"),
                          text_part("Hi! What can I help you with today?")], parent=None),
        system_rec("placeholder"),
    )
    story = chain(
        rec("user", [text_part("tell me a long story about a lighthouse")], parent=None),
        system_rec("placeholder"),
        rec("assistant", [thought_part("planning the story"), text_part(STORY)], parent=None),
        system_rec("placeholder"),
    )
    thanks = chain(
        rec("user", [text_part("okey thanks")], parent=None),
        system_rec("placeholder"),
        rec("assistant", [thought_part("a terse thanks"), text_part("You're welcome!")],
            parent=None),
    )
    story[0]["parentUuid"] = greet[-1]["uuid"]
    thanks[0]["parentUuid"] = story[-1]["uuid"]

    ledger_user("hi")                                             # door 1: the send-box
    write_chat(path, greet)
    tick2()
    ledger_user("tell me a long story about a lighthouse",        # door 2: typed into the pane
                source="direct_terminal")
    write_chat(path, greet + story[:2])       # 73 s of stream: the prompt and telemetry only
    assert tick2()[PANE]["wrote"] == 0, "a streaming reply must not be published half-written"
    write_chat(path, greet + story)
    tick2()
    ledger_user("okey thanks", source="direct_terminal")          # door 2 again
    write_chat(path, greet + story + thanks)
    report = tick2()

    secs = md_sections(chatdir)
    assert [r for r, _m, _t in secs] == ["user", "assistant"] * 3, \
        f"the sequence is not prompt/reply three times over: {[(r, m) for r, m, _ in secs]}"
    assert [t for r, _m, t in secs if r == "user"] == [
        "hi", "tell me a long story about a lighthouse", "okey thanks"]
    assert [(m, t) for r, m, t in secs if r == "assistant"] == [
        ("provider_qwen#0", "Hi! What can I help you with today?"),
        ("provider_qwen#1", STORY),
        ("provider_qwen#2", "You're welcome!")], \
        "a reply is missing, duplicated, out of order, or not byte-identical"
    assert "planning the story" not in chat_text(chatdir), "THE QWEN TRAP: reasoning leaked"
    assert report[PANE]["hold_reason"] == "", "nothing may be held in the healthy sequence"
    assert report[PANE]["unowned_replies"] == 0

    before = chat_text(chatdir)
    tick2()
    assert chat_text(chatdir) == before, "a quiet re-tick re-appended something"


def test_a_prompt_delivered_MID_TURN_keeps_its_reply(chatdir, tmp_path):
    """THE DROP, live-reproduced on pane 142b0a3f1a5e at 10:53:33 and frozen here.

    The send-box prompt landed while `run_shell_command` was still running, so qwen recorded it
    as a `mid_turn_user_message` — and the lane called that a machine injection, made the group
    a wrapper, and never wrote the reply qwen had already given on screen and in the file. The
    subtype now decides only that the boundary is real; the LEDGER decides the reply.
    """
    path = bind(tmp_path)
    turn = chain(
        rec("user", [text_part("run a shell command and tell me what it printed")], parent=None),
        system_rec("placeholder"),
        rec("assistant", [text_part("Running it now."), call_part("run_shell_command")],
            parent=None),
        rec("tool_result", [response_part("run_shell_command")], parent=None),
    )
    mid = mid_turn_rec("also, in one sentence, what is a lighthouse for?",
                       parent=turn[-1]["uuid"])
    answer = rec("assistant", [thought_part("a one-liner will do"),
                               text_part("A lighthouse guides ships and warns them of rocks.")],
                 parent=mid["uuid"])
    ledger_user("run a shell command and tell me what it printed", source="direct_terminal")
    ledger_user("also, in one sentence, what is a lighthouse for?")   # the send-box, mid-turn
    write_chat(path, turn + [mid, answer])

    groups = pa.group_turns_qwen(pa.vendor_ingest.read_records(str(path)))
    assert [g["wrapper"] for g in groups] == [False, False], \
        "a mid-turn message is somebody's real prompt, not a wrapper"
    assert groups[1]["prompt_text"] == "also, in one sentence, what is a lighthouse for?"

    report = tick2()
    assert [(m, t) for r, m, t in md_sections(chatdir) if r == "assistant"] == [
        ("provider_qwen#0", "Running it now."),
        ("provider_qwen#1", "A lighthouse guides ships and warns them of rocks.")], \
        "the mid-turn reply is the one that vanished live"
    assert report[PANE]["hold_reason"] == "", "nothing is held once the prompt is a real turn"
    assert psr.lookup(PANE).get("hold_reason") in (None, ""), "and the payload says so"


def test_the_mid_turn_ENVELOPE_is_stripped_so_the_ledger_can_match_it(chatdir, tmp_path):
    """qwen 0.18.4 prepends its own delivery envelope to the part text
    (`"[User message received during tool execution]: …"`) and keeps the sender's words in
    `systemPayload.displayText`. The ledger committed them WITHOUT the envelope, so an
    enveloped prompt matches no ledger turn under `_prompt_matches_ledger`'s equality door and
    the reply would be held for ever. displayText is the door."""
    path = bind(tmp_path)
    first = chain(
        rec("user", [text_part("start something long")], parent=None),
        rec("assistant", [text_part("Working on it."), call_part("run_shell_command")],
            parent=None),
    )
    mid = mid_turn_rec("what is the ETA?", parent=first[-1]["uuid"],
                       provenance=None, enveloped=True)          # the 0.18 shape, no provenance
    assert mid["message"]["parts"][0]["text"].startswith(_MID_TURN_ENVELOPE), "fixture sanity"
    answer = rec("assistant", [text_part("About a minute.")], parent=mid["uuid"])
    assert pa._turn_prompt_qwen(mid) == "what is the ETA?", \
        "the envelope is qwen's, not the sender's"
    ledger_user("start something long")
    ledger_user("what is the ETA?", source="direct_terminal")
    write_chat(path, first + [mid, answer])
    tick2()
    assert "About a minute." in chat_text(chatdir), "the enveloped prompt matched no ledger turn"


def test_a_mid_turn_message_NO_HUMAN_DOOR_SENT_is_HELD_with_a_visible_reason(chatdir, tmp_path):
    """The other half of the same door, and why the subtype may not simply be trusted. A crew
    briefing, a conveyor command or a `/model` switch reaches the pane through the same PTY but
    declares NO human source, so ptyd records it nowhere and no user turn is ever written for
    it. Its reply may not be quoted as the answer to a turn that does not exist — so it is
    HELD, and the payload says which turn and why, instead of the silence this card retires."""
    path = bind(tmp_path)
    first = chain(
        rec("user", [text_part("do the long thing")], parent=None),
        rec("assistant", [text_part("On it."), call_part("run_shell_command")], parent=None),
    )
    mid = mid_turn_rec("Your turn on crew 2026-06-20_0001 (coder). Run the status command.",
                       parent=first[-1]["uuid"])
    answer = rec("assistant", [text_part("I'm the Coder. Checking the crew log now.")],
                 parent=mid["uuid"])
    ledger_user("do the long thing")                 # the ONLY turn any human door committed
    write_chat(path, first + [mid, answer])
    report = tick2()

    assert "I'm the Coder" not in chat_text(chatdir), \
        "a reply may never be written without its own durable user turn"
    reason = report[PANE]["hold_reason"]
    assert reason.startswith("reply_held:1 settled turn(s) not written;"), reason
    assert "turn=1" in reason and "reason=no_ledger_user_turn" in reason
    assert "Your turn on crew" in reason, "the reason must name the turn on screen"
    assert psr.lookup(PANE)["hold_reason"] == reason, "persisted for the payload"
    from api import pane_live
    assert pane_live._provider_source_info(PANE)["hold_reason"] == reason, \
        "/api/session_log's payload must carry it"

    # …and it retires itself the moment the missing ledger turn lands.
    ledger_user("Your turn on crew 2026-06-20_0001 (coder). Run the status command.")
    assert tick2()[PANE]["hold_reason"] == ""
    assert "I'm the Coder. Checking the crew log now." in chat_text(chatdir)
    assert "hold_reason" not in pane_live._provider_source_info(PANE)


def test_qwens_OWN_notification_reply_is_counted_never_dropped(chatdir, tmp_path):
    """`notification` really IS qwen injecting into its own session — a `<task-notification>`
    about its own background shell, `provenance: system`, carried by no ingress door. Its group
    stays a wrapper and its reply is never written: correct. What was wrong was that the
    Conversation simply lacked a reply the CLI had said out loud. It is now COUNTED into the
    same visible field (live: pane 142b0a3f1a5e's "Background sleep finished cleanly")."""
    path = bind(tmp_path)
    first = chain(
        rec("user", [text_part("kick off the background job")], parent=None),
        rec("assistant", [text_part("Started it."), call_part("run_shell_command")],
            parent=None),
    )
    note = notification_rec(parent=first[-1]["uuid"])
    answer = rec("assistant", [text_part("Background sleep finished cleanly (exit 0).")],
                 parent=note["uuid"])
    ledger_user("kick off the background job")
    write_chat(path, first + [note, answer])
    report = tick2()

    groups = pa.group_turns_qwen(pa.vendor_ingest.read_records(str(path)))
    assert [g["wrapper"] for g in groups] == [False, True], "qwen's own injection is a wrapper"
    assert "Background sleep finished cleanly" not in chat_text(chatdir), \
        "a wrapper prompt authorises no turn"
    assert report[PANE]["unowned_replies"] == 1
    reason = report[PANE]["hold_reason"]
    assert reason.startswith("reply_unowned:1 reply record(s) belong to no turn;"), reason
    assert f"record={answer['uuid'][:8]}" in reason
    assert "Background sleep finished cleanly (exit 0)." in reason
    from api import pane_live
    assert pane_live._provider_source_info(PANE)["hold_reason"] == reason
    assert psr.lookup(PANE)["fallback_reason"] == "", "a counted reply is not a binding failure"
    assert psr.lookup(PANE)["health"]["stopped"] is False, "…and not a health stop either"


def test_an_UNOWNED_chain_is_counted_too_and_the_census_stays_quiet_otherwise(chatdir, tmp_path):
    """The grouper's other exclusion: a record whose parentUuid chain reaches no prompt. Zero
    occurrences over all 178 chat files on this box (qwen's chain is one contiguous linked list
    per file), which is why the walk is left as a single forward pass — but it can no longer
    happen quietly. A healthy file counts NOTHING, so the field never cries wolf."""
    path = bind(tmp_path)
    healthy = chain(
        rec("user", [text_part("hi")], parent=None),
        rec("assistant", [text_part("Hi there!")], parent=None),
    )
    ledger_user("hi")
    write_chat(path, healthy)
    assert tick2()[PANE]["unowned_replies"] == 0, "a healthy file must count nothing"
    assert psr.lookup(PANE).get("hold_reason") in (None, "")

    orphan = rec("assistant", [text_part("A reply whose chain reaches no prompt.")],
                 parent="uuid-that-is-in-no-file")
    write_chat(path, healthy + [orphan])
    report = tick2()
    assert report[PANE]["unowned_replies"] == 1
    assert "A reply whose chain reaches no prompt." in report[PANE]["hold_reason"]
    assert "Hi there!" in chat_text(chatdir), "the owned reply is untouched by the census"


def test_the_BINDERS_rule_stays_narrower_than_the_GROUPERS_by_exactly_one_door(tmp_path):
    """The two questions are different and the answers must stay different (the reasoning is in
    `_turn_prompt_qwen`'s docstring). The grouper asks "is this a real turn boundary?" — yes for
    a mid-turn message. The bind gate asks "can this file, ON ITS OWN, be recognised as an
    interactive session of this pane?" — no: that is exactly the shape a crew engine's write
    leaves in a machine-driven session, and binding a file whose only prompts are those would
    trade a working screen Conversation for an empty provider one."""
    plain = rec("user", [text_part("hello there")], parent=None)
    mid = mid_turn_rec("a mid-turn steer", parent=None)
    note = notification_rec(parent=None)
    assert pa._usable_prompt_qwen(plain) == pa._turn_prompt_qwen(plain) == "hello there"
    assert pa._usable_prompt_qwen(mid) == "", "the binder's typed rule is unchanged"
    assert pa._turn_prompt_qwen(mid) == "a mid-turn steer", "the grouper's is one door wider"
    assert pa._usable_prompt_qwen(note) == pa._turn_prompt_qwen(note) == "", "both refuse it"
    # …and the fd bind gate still refuses a file whose only user records are mid-turn messages
    path = chat_path(tmp_path, "cccccccc-0000-4000-8000-0000000000c1")
    write_chat(path, [dict(mid, sessionId="cccccccc-0000-4000-8000-0000000000c1")])
    assert pa._usable_prompts_of_chat(str(path)) == []


def test_the_PROVENANCE_field_is_believed_over_the_subtype(tmp_path):
    """`provenance` is qwen's own word for who wrote a record (the 0.21 line; absent on 0.18-
    0.20, where 170 of the corpus' plain user records carry no such key). Present and not
    `real_user` REFUSES the record whatever its subtype says — grok's `synthetic_reason` rule
    in qwen's vocabulary. Absent, nothing is inferred from the text."""
    machine_mid = mid_turn_rec("looks like a prompt", parent=None, provenance="system")
    assert pa._turn_prompt_qwen(machine_mid) == "", "qwen said this was not the operator"
    old_mid = mid_turn_rec("a 0.18-era steer", parent=None, provenance=None)
    assert pa._turn_prompt_qwen(old_mid) == "a 0.18-era steer", "absence is not evidence"
    machine_plain = dict(rec("user", [text_part("looks like a prompt")], parent=None),
                         provenance="assistant_output")
    assert pa._turn_prompt_qwen(machine_plain) == ""
    real_plain = dict(rec("user", [text_part("a real prompt")], parent=None),
                      provenance="real_user")
    assert pa._turn_prompt_qwen(real_plain) == "a real prompt"


def test_an_UNPUBLISHED_cursor_entry_never_hides_a_reply_after_the_upgrade(chatdir, tmp_path,
                                                                          monkeypatch):
    """THE UPGRADE PATH, measured live on pane 142b0a3f1a5e and frozen here.

    A pane that ran under the shipped build recorded the mid-turn group in its cursor as
    "settled, nothing to write" (`text_len: 0`) and sealed its prompt as the empty string. On
    the first tick after the upgrade, TWO shipped guards then turned the fix into a worse bug
    than the drop: the identity skip refused to look at the group again, and — measured first,
    live — the prompt seal read the changed prompt as a rewritten transcript and HEALTH-STOPPED
    the whole lane. Neither may outrank reply text: an entry that published nothing has no
    quoted prompt to protect.
    """
    path = bind(tmp_path)
    turn = chain(
        rec("user", [text_part("do the long thing")], parent=None),
        rec("assistant", [text_part("On it."), call_part("run_shell_command")], parent=None),
    )
    mid = mid_turn_rec("what is a lighthouse for?", parent=turn[-1]["uuid"])
    answer = rec("assistant", [text_part("It guides ships.")], parent=mid["uuid"])
    ledger_user("do the long thing")
    ledger_user("what is a lighthouse for?")
    write_chat(path, turn + [mid, answer])

    # THE SHIPPED BUILD's tick: the mid-turn subtype is a machine injection, so the group is a
    # wrapper and the cursor remembers it as published-nothing. Scoped, because `monkeypatch`
    # is ONE instance per test and a bare undo() would take the chatdir fixture's patches with
    # it.
    with monkeypatch.context() as shipped:
        shipped.setattr(pa, "_turn_prompt_qwen", pa._usable_prompt_qwen)
        tick2()
    assert "It guides ships." not in chat_text(chatdir), "fixture sanity: the drop, reproduced"

    report = tick2()                                    # the upgraded build, same file, same cursor
    assert psr.lookup(PANE)["health"]["stopped"] is False, \
        "a build reading the same bytes differently is not a rewritten transcript"
    assert report[PANE].get("failed") is None, report[PANE]
    assert "It guides ships." in chat_text(chatdir), "the stale cursor hid the recovered reply"
    assert [(m, t) for r, m, t in md_sections(chatdir) if r == "assistant"] == [
        ("provider_qwen#0", "On it."), ("provider_qwen#1", "It guides ships.")]
    before = chat_text(chatdir)
    tick2()
    assert chat_text(chatdir) == before, "the recovered turn re-appended on the next tick"


def test_a_REAL_rewrite_under_the_cursor_still_stops_the_lane(chatdir, tmp_path):
    """The relaxation above is scoped to entries that published NOTHING. A turn whose reply IS
    in the Conversation keeps every seal it had.

    Proven twice over, because the two seals are independent. First as an operator would meet
    it: swapping a published prompt's bytes stops the lane on the consumed-byte digest — the
    guard the relaxed one now leans on, and the reason the relaxation costs no detection.
    Then the PROMPT seal alone: the cursor is re-sealed over the new bytes (a legacy cursor, or
    any future reader that consumes differently) so the byte digest passes, and the prompt seal
    still catches the swap on its own.
    """
    path = bind(tmp_path, first_reply_written=True)
    turn = chain(
        rec("user", [text_part("a prompt")], parent=None),
        rec("assistant", [text_part("a reply")], parent=None),
    )
    ledger_user("a prompt")
    write_chat(path, turn)
    tick2()
    assert "a reply" in chat_text(chatdir)
    swapped = [dict(turn[0], message={"role": "user", "parts": [text_part("a DIFFERENT prompt")]}),
               turn[1]]
    write_chat(path, swapped)
    report = pc.tick([_pane()])
    assert report[PANE]["failed"] == "transcript_rewritten_under_cursor"
    assert psr.lookup(PANE)["health"]["stopped"] is True

    # the prompt seal on its own, with the byte digest re-sealed over the swapped file
    psr.record_spawn(PANE, dict(psr.lookup(PANE), health={"stopped": False, "diagnostic": ""}))
    state = pc._load_state(PANE, SESSION)
    raw = path.read_bytes()
    state["last_size"], state["prefix_len"] = len(raw), len(raw)
    state["prefix_sha"], state["prefix_kind"] = pc._sha_bytes(raw), "bytes"
    pc._save_state(state)
    entry = state["written"][turn[0]["uuid"]]
    assert entry["text_len"], "fixture sanity: this entry PUBLISHED a reply"
    report = pc.tick([_pane()])
    assert report[PANE]["failed"] == "transcript_rewritten_under_cursor"
    assert psr.lookup(PANE)["health"]["diagnostic"] == "transcript_rewritten_under_cursor:prompt"


# ---------------------------------------------- orchestrator-driven panes bind by WINDOW
# Live 2026-10-02 (train run 2026-10-02_0017): a train pane stayed unbound while its chat
# file — every record naming the pane's own cwd — already held the briefing and two replies.

def test_orchestrator_pane_binds_the_one_chat_in_its_cwd_after_two_ticks(tmp_path, monkeypatch):
    import time as _time
    from datetime import datetime, timezone
    from chat_history.adapters import qwen as Q
    work = tmp_path / "work"; work.mkdir()
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def chat(sid, cwd):
        p = tmp_path / f"{sid}.jsonl"
        p.write_text(json.dumps({"uuid": "u1", "sessionId": sid, "type": "user", "cwd": cwd,
                                 "timestamp": now_iso,
                                 "message": {"parts": [{"text": "brief"}]}}) + "\n",
                     encoding="utf-8")
        return str(p)

    mine, other = chat("aaaa-mine", str(work)), chat("bbbb-other", str(tmp_path / "elsewhere"))
    monkeypatch.setattr(Q, "_windowed_chat_candidates", lambda since: [other, mine])
    monkeypatch.setattr(psr, "pane_records", lambda: {})
    Q._QWEN_WINDOW_MEMO.clear()
    record = {"prompt_authority": "orchestrator", "cwd": str(work),
              "minted_epoch": _time.time() - 30, "cli": "qwen"}
    assert Q._window_decide_qwen("p1", record) == {"wait": "orchestrator_window_confirming"}
    out = Q._window_decide_qwen("p1", record)
    assert out["bind"]["session_uuid"] == "aaaa-mine" and out["bind"]["via"] == "window"
    monkeypatch.setattr(psr, "pane_records",
                        lambda: {"sib": {"cli": "qwen", "session_uuid": "aaaa-mine"}})
    assert Q._window_decide_qwen("p1", record) == {"wait": "orchestrator_window_empty"}


def test_an_orphan_think_close_tag_is_never_reply_text():
    """A reasoning model's literal `</think>` lands in an UNFLAGGED text part (live
    2026-10-02: the Conversation opened "</think> I'll build…")."""
    from chat_history.adapters import qwen as Q
    assert Q._visible_text_qwen({"text": "</think>"}) == ""
    assert Q._visible_text_qwen({"text": "  </think>\n\nHello"}) == "Hello"
    assert Q._visible_text_qwen({"text": "Close it with </think> here"}) == \
        "Close it with </think> here"
