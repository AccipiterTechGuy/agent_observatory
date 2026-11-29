"""The kimi provider lane — the 2026-08-14 card, over SYNTHETIC kimi-code wire JSONL.

FIXTURES, NOT REAL FILES. Record shapes follow the real 0.34.0 wire stream (`metadata`
preamble with protocol_version and no `time`; `turn.prompt` with input/origin; the
`context.append_loop_event` stream of step.begin/content.part/tool.call/tool.result/step.end
carrying uuid+turnId / parentUuid+toolCallId; `turn.ended` with a record-level int turnId;
ms-epoch `time` at the record root) but every byte of content is invented here — operator
transcripts stay out of Git history entirely, by standing rule.

THE STORE IS THE POST-MIGRATION ONE. `~/.kimi/sessions/*/*/wire.jsonl` (protocol 1.10,
`vendor_kimi`'s shapes) froze on 2026-07-21; kimi 0.34.0 writes
`~/.kimi-code/sessions/wd_*/session_*/agents/main/wire.jsonl`. The measurement trail is in
`provider_adapters`' kimi box.

THE QUOTING TEST IS WHY THE CARD EXISTS (same as claude's and codex's): a reply whose prose
QUOTES a kimi tool row and a real `tool.call` record are byte-identical to the screen after
stripping. Here they are two different typed records, and the test pins both directions at
once. And the card's headline: the screen path truncates kimi's longest replies (measured
3,046 of 6,345 chars); the wire holds them whole — the long-reply test pins the whole text
landing, byte-exact.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from observatory import actions, config
from chat_history import provider_adapters as pa
from chat_history import provider_coordinator as pc
from chat_history import provider_session_registry as psr
from chat_history import store
from chat_history import vendor_ingest


SESSION = "session_019fffff-0000-7000-8000-0000000000aa"
PANE = "k1m1f00d154aa"


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "pane_logs" / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    # HERMETIC STORE ROOT: the mis-bind card's overlap gate scans session-dir ctimes under
    # `_KIMI_STORE`, so a test must never scan the developer's real ~/.kimi-code.
    monkeypatch.setattr(pa, "_KIMI_STORE", str(tmp_path / ".kimi-code" / "sessions"))
    store._DEDUP_CACHE.clear()
    pc._DIVERGENCE_WARNED.clear()
    pc._FD_REVERIFIED.clear()
    pa._KIMI_BIND_MEMO.clear()
    yield d
    store._DEDUP_CACHE.clear()
    pc._DIVERGENCE_WARNED.clear()
    pc._FD_REVERIFIED.clear()
    pa._KIMI_BIND_MEMO.clear()


def _pane(pane_id=PANE, pid=4242):
    return {"pane_id": pane_id, "addr": pane_id, "pid": pid,
            "process_start_time": 1718524530.0, "created_at": 1718524530.0,
            "runtime": "kimi", "command": "kimi", "cwd": "/tmp/x"}


_CTR = {"n": 0}


def _nid() -> str:
    _CTR["n"] += 1
    return f"uuid-{_CTR['n']:04d}"


def _ts() -> float:
    """ms epoch, like the real stream's `time`."""
    return 1786717300000.0 + _CTR["n"] * 1000.0


def meta():
    return {"type": "metadata", "protocol_version": "1.5", "created_at": 1786717300000}


def prompt(text, *, origin="user"):
    return {"type": "turn.prompt", "input": [{"type": "text", "text": text}],
            "origin": {"kind": origin}, "time": _ts()}


def text_part(text, *, turn="0", uid=None):
    return {"type": "context.append_loop_event", "time": _ts(),
            "event": {"type": "content.part", "uuid": uid or _nid(), "turnId": turn,
                      "step": 1, "stepUuid": _nid(),
                      "part": {"type": "text", "text": text}}}


def think_part(text="secret reasoning", *, turn="0"):
    return {"type": "context.append_loop_event", "time": _ts(),
            "event": {"type": "content.part", "uuid": _nid(), "turnId": turn, "step": 1,
                      "stepUuid": _nid(), "part": {"type": "think", "think": text}}}


def tool_call(command, *, turn="0", uid=None):
    cid = uid or f"tool_{_nid()}"
    return {"type": "context.append_loop_event", "time": _ts(),
            "event": {"type": "tool.call", "uuid": cid, "turnId": turn, "step": 1,
                      "stepUuid": _nid(), "toolCallId": cid, "name": "Bash",
                      "args": {"command": command}}}


def tool_result(output, *, call_uid):
    return {"type": "context.append_loop_event", "time": _ts(),
            "event": {"type": "tool.result", "parentUuid": call_uid,
                      "toolCallId": call_uid, "result": {"output": output}}}


def step_end(turn="0"):
    return {"type": "context.append_loop_event", "time": _ts(),
            "event": {"type": "step.end", "uuid": _nid(), "turnId": turn, "step": 1,
                      "finishReason": "end_turn"}}


def turn_ended(turn=0, reason="completed"):
    return {"type": "turn.ended", "turnId": turn, "reason": reason,
            "durationMs": 1000, "time": _ts()}


def usage():
    return {"type": "usage.record", "time": _ts(), "model": "kimi-code/k3",
            "usage": {"inputOther": 1}, "usageScope": "turn"}


def write_wire(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def session_dir(tmp_path: Path, session=SESSION) -> Path:
    return tmp_path / ".kimi-code" / "sessions" / "wd_x_ab12cd34ef56" / session


def wire_path(tmp_path: Path, session=SESSION) -> Path:
    return session_dir(tmp_path, session) / "agents" / "main" / "wire.jsonl"


def write_state(tmp_path: Path, session=SESSION, *, sid=None) -> None:
    d = session_dir(tmp_path, session)
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(
        json.dumps({"id": sid if sid is not None else session, "version": 2,
                    "cwd": "/tmp/x"}), encoding="utf-8")


def bind(tmp_path, pane_id=PANE, session=SESSION, first_reply_written=False) -> Path:
    """A BOUND kimi provider pane record (post-discovery state) pointing at a tmp wire."""
    path = wire_path(tmp_path, session)
    psr.record_spawn(pane_id, {
        "cli": "kimi", "session_uuid": session, "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "fd",
        "cwd": "/tmp/x", "transcript_path": str(path),
        "minted_at": "2026-08-14T10:00:00+03:00",
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": first_reply_written,
    })
    return path


def bind_pending(pane_id=PANE, *, minted_at="2099-01-01T00:00:00+03:00") -> None:
    """An UNBOUND kimi provider pane record (as plan_spawn writes it at spawn)."""
    psr.record_spawn(pane_id, {
        "cli": "kimi", "session_uuid": "", "requested_source": "provider",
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


def ledger_user(text, pane_id=PANE, pid=4242):
    _SEQ["n"] += 1
    out = store.append_user_message(_pane(pane_id, pid=pid), text,
                                    source="observatory_sendbox", input_seq=_SEQ["n"])
    assert out.get("appended") is True, out
    return out


def chat_text(chatdir) -> str:
    files = sorted(chatdir.glob("*.md"))
    return files[0].read_text(encoding="utf-8") if files else ""


# ------------------------------------------------------------------ the quoting test, both ways

def test_quoted_tool_rows_survive_and_real_tool_records_never_appear(chatdir, tmp_path):
    """(a) prose QUOTING a kimi tool row (`$ git status`, a write diff) is kept verbatim;
    (b) the real tool.call / tool.result records contribute NOTHING."""
    quoted = ("The terminal renders that call as a row like\n"
              "$ Bash git status\n"
              "and a file write as a diff opening with\n"
              "*** Update File: notes.txt\n"
              "— both are prose here, and my parser must keep them.")
    call = tool_call("git status", uid="tool_quoted1")
    path = bind(tmp_path)
    ledger_user("explain the screen ambiguity")
    write_wire(path, [
        meta(),
        prompt("explain the screen ambiguity"),
        think_part("SECRET-THINK-BLOB"),
        text_part(quoted),
        call,
        tool_result("SECRET-TOOL-OUTPUT", call_uid="tool_quoted1"),
        step_end(),
        text_part("Done — that is the whole trick."),
        turn_ended(),
        usage(),
    ])
    tick2()
    text = chat_text(chatdir)
    assert "$ Bash git status" in text, "quoted prose was eaten — the screen defect, reborn"
    assert "*** Update File: notes.txt" in text
    assert "SECRET-TOOL-OUTPUT" not in text       # the real tool result
    assert "SECRET-THINK-BLOB" not in text        # the hidden kind
    assert '"command"' not in text                # the real call's arguments envelope
    assert "Done — that is the whole trick." in text
    assert text.count("that is the whole trick") == 1


# ------------------------------------------------------------------------------ turn grouping

def test_a_multi_part_reply_groups_to_ONE_reply_in_stream_order(chatdir, tmp_path):
    """kimi narrates between tool calls: one prompt, MANY content.part text events (up to 148
    measured in one turn), interleaved with calls/results — ONE logical reply, stream order."""
    call = tool_call("cat notes.txt", uid="tool_multi1")
    path = bind(tmp_path)
    ledger_user("tell me a story")
    write_wire(path, [
        meta(),
        prompt("tell me a story"),
        text_part("Part one."),
        call,
        tool_result("SECRET-NOTES-BODY", call_uid="tool_multi1"),
        think_part("SECRET-THINK"),
        text_part("Part two."),
        step_end(),
        text_part("Part three."),
        turn_ended(),
    ])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "one prompt = ONE logical reply"
    body = text.split("- assistant", 1)[1]
    assert body.index("Part one.") < body.index("Part two.") < body.index("Part three.")
    assert "SECRET-THINK" not in text and "SECRET-NOTES-BODY" not in text


def test_machine_origin_turns_neither_align_nor_appear_nor_corrupt(chatdir, tmp_path):
    """A `task`-origin turn (a background notification kimi runs as a REAL turn between the
    operator's turns — measured shape) opens nothing writable: its reply must not append to
    the previous operator turn, must not consume an alignment slot, and must not appear."""
    path = bind(tmp_path)
    ledger_user("first question"); ledger_user("second question")
    write_wire(path, [
        meta(),
        prompt("first question"),
        text_part("First answer.", turn="0"),
        turn_ended(0),
        prompt("<notification id=\"task:bash-x:completed\">SECRET-TASK-NOTICE</notification>",
               origin="task"),
        text_part("SECRET-MACHINE-REPLY", turn="1"),
        turn_ended(1),
        prompt("second question"),
        text_part("Second answer.", turn="2"),
        turn_ended(2),
    ])
    report = tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 2, "the machine turn must not join either reply"
    assert "First answer." in text and "Second answer." in text
    assert "SECRET-MACHINE-REPLY" not in text
    assert "SECRET-TASK-NOTICE" not in text
    assert report[PANE]["held_for_alignment"] == 0
    assert text.count("- user") == 2, "exactly the ledger's user turns"
    assert "[provider_kimi#0]" in text and "[provider_kimi#2]" in text, \
        "the machine turn took seq 1 (a real turn boundary) but was never written"


def test_a_wrapper_text_prompt_under_the_user_origin_is_excluded(chatdir, tmp_path):
    """`vendor_binding._WRAPPER` (incl. the Compaction bracket) applies to user-origin prompts
    exactly as the vendor lane measures: a `<system>…compacted…` turn is not conversation and
    aligns to nothing."""
    path = bind(tmp_path)
    ledger_user("the real question")
    write_wire(path, [
        meta(),
        prompt("<system>Previous context has been compacted. SECRET-COMPACTION</system>"),
        text_part("SECRET-COMPACTION-REPLY", turn="0"),
        turn_ended(0),
        prompt("the real question"),
        text_part("The real answer.", turn="1"),
        turn_ended(1),
    ])
    report = tick2()
    text = chat_text(chatdir)
    assert "The real answer." in text
    assert report[PANE]["held_for_alignment"] == 0
    assert "SECRET-COMPACTION" not in text
    assert text.count("- assistant") == 1


def test_repeated_identical_replies_are_BOTH_stored(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("say ok"); ledger_user("say it again")
    write_wire(path, [
        meta(),
        prompt("say ok"),
        text_part("OK, done.", turn="0"),
        turn_ended(0),
        prompt("say it again"),
        text_part("OK, done.", turn="1"),
        turn_ended(1),
    ])
    tick2()
    text = chat_text(chatdir)
    assert text.count("OK, done.") == 2
    assert text.count("- assistant") == 2
    assert "[provider_kimi#0]" in text and "[provider_kimi#1]" in text, "kimi's own provenance"


def test_the_full_reply_lands_byte_exactly_while_the_screen_truncates(chatdir, tmp_path):
    """THE CARD'S HEADLINE. The recorded kimi corpus shows the screen path losing the tail of
    long replies (3,046 of 6,345 chars — BLIND_CAPTURE_TRUNCATION). The wire holds the whole
    reply: one content.part text of ~6,400 chars must land BYTE-EXACT in the Conversation."""
    path = bind(tmp_path)
    ledger_user("tell me a long story about a lighthouse")
    story = "\n\n".join(f"Paragraph {i} of the lighthouse story — the beam swept the dark "
                        f"water, and the keeper climbed the stairs again. " * 2
                        for i in range(40)).strip()
    assert len(story) > 6_300, "fixture sanity: this is the truncation class being retired"
    write_wire(path, [
        meta(),
        prompt("tell me a long story about a lighthouse"),
        text_part(story),
        turn_ended(),
    ])
    tick2()
    text = chat_text(chatdir)
    assert story in text, "the Conversation lost part of a long reply — the defect survives"
    assert text.count("Paragraph 39 of") == 2, "the tail paragraph, both repetitions, intact"


def test_restart_reappends_nothing(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one"); ledger_user("two")
    write_wire(path, [
        meta(),
        prompt("one"), text_part("first reply", turn="0"), turn_ended(0),
        prompt("two"), text_part("second reply", turn="1"), turn_ended(1),
    ])
    tick2()
    before = chat_text(chatdir)
    assert before.count("- assistant") == 2
    store._DEDUP_CACHE.clear()               # the restart: all process-local state gone
    pc._FD_REVERIFIED.clear()
    pc.tick([_pane()]); pc.tick([_pane()])
    assert chat_text(chatdir) == before, "a restart re-appended provider turns"


# --------------------------------------------------------------------------- the settle rule

def test_tail_waits_while_mid_tool_and_writes_on_turn_ended(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("do the thing")
    base = [meta(),
            prompt("do the thing"),
            text_part("Starting."),
            tool_call("sleep 60", uid="tool_settle1")]
    write_wire(path, base)
    pc.tick([_pane()])
    early = chat_text(chatdir)
    assert early.count("- assistant") == 1 and "Starting." in early, \
        "finished text of an open turn is shown as it lands (tail_streams, 2026-10-02)"
    assert "sleep 60" not in early, "a tool call is never conversation"
    pc.tick([_pane()]); pc.tick([_pane()])
    assert chat_text(chatdir) == early, "idle ticks on an open turn rewrite nothing"
    write_wire(path, base + [tool_result("done", call_uid="tool_settle1"),
                             text_part("Finished cleanly."), step_end(), turn_ended()])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1
    assert "Starting." in text and "Finished cleanly." in text


def test_an_interrupted_turn_still_lands(chatdir, tmp_path):
    """turn.cancel + turn.ended(reason=cancelled) is kimi's own record of an Esc: the partial
    text before it is still a reply the operator saw (codex's `<turn_aborted>` rule)."""
    path = bind(tmp_path)
    ledger_user("go")
    write_wire(path, [
        meta(),
        prompt("go"),
        text_part("Half an answer, then Esc."),
        {"type": "turn.cancel", "turnId": 0, "reason": "user_cancelled", "time": _ts()},
        turn_ended(0, reason="cancelled"),
    ])
    tick2()
    text = chat_text(chatdir)
    assert "Half an answer, then Esc." in text


def test_an_unclosed_tail_is_shown_as_it_lands_but_never_declared_finished(chatdir, tmp_path):
    """Was `test_an_unclosed_tail_is_NEVER_written_partial_then_rewritten` (audit rework #1),
    which banned ANY early write on the kimi lane: with the generic stall release the only
    early door, a partial would have been published as a SETTLED turn and then rewritten.

    REVERSED ON PURPOSE 2026-10-02, for the display half only. A kimi turn runs for minutes
    (median 516 s over the 72 newest real wires, first text on record 509 s before the close),
    so holding it left a pane showing only its briefing. A record-by-record replay of those
    wires (165 turns, 7,352 snapshots) found no snapshot whose earlier texts or ids changed,
    so the open turn's text is now shown as it lands (`tail_streams`) and grows in ONE section.

    WHAT THE CARD'S RULE STILL GUARANTEES: a quiet, unclosed kimi tail is never declared a
    finished reply — no stall release, no recorded-turn fact, `tail_pending` stays set."""
    path = bind(tmp_path)
    ledger_user("story please")
    first = [meta(), prompt("story please"), text_part("Chapter one.")]
    write_wire(path, first)
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1 and "Chapter one." in text
    assert "last_provider_turn_recorded" not in psr.lookup(PANE), \
        "an unclosed kimi tail was declared a finished reply"
    assert pc._load_state(PANE, SESSION)["tail_pending"] is True
    write_wire(path, first + [text_part("Chapter two."), turn_ended()])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "the closed turn is ONE reply"
    assert text.index("Chapter one.") < text.index("Chapter two.")
    assert "[provider_kimi#0]" in text
    assert psr.lookup(PANE).get("last_provider_turn_recorded"), "the close publishes the fact"


def test_a_late_prompt_closes_the_previous_turn_without_a_rewrite(chatdir, tmp_path, monkeypatch):
    """The non-tail door: a turn whose close record never arrived (a crash) is still released
    by the FOLLOWING prompt — the boundary, not a stall — and the first turn writes whole,
    once, again without the extend/replace door."""
    replace_calls = []
    real_replace = store._replace_last_assistant_section

    def _replace_spy(*a, **k):
        replace_calls.append((a, k))
        return real_replace(*a, **k)

    monkeypatch.setattr(store, "_replace_last_assistant_section", _replace_spy)
    path = bind(tmp_path)
    ledger_user("first"); ledger_user("second")
    write_wire(path, [meta(), prompt("first"), text_part("whole first reply", turn="0"),
                      prompt("second"), text_part("whole second reply", turn="1"),
                      turn_ended(1)])          # turn 0's close never arrived
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 2
    assert "whole first reply" in text and "whole second reply" in text
    assert "[provider_kimi#0]" in text and "[provider_kimi#1]" in text
    assert replace_calls == []


# --------------------------------------------------------------------------- ledger alignment

def test_no_reply_is_written_until_its_ledger_user_turn_exists(chatdir, tmp_path):
    path = bind(tmp_path)
    write_wire(path, [meta(), prompt("the typed prompt"),
                      text_part("the reply"), turn_ended()])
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
    write_wire(path, [meta(), prompt("provider prompt"),
                      text_part("a reply that must stay held"), turn_ended()])
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 0
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("provider prompt")
    tick2()
    assert "a reply that must stay held" in chat_text(chatdir)


# ------------------------------------------------------------------ fallback + format health

def test_a_missing_event_uuid_stops_writes_after_first_reply(chatdir, tmp_path):
    """kimi's conversational identity is the content.part event's own uuid (4,339/4,339
    measured). If a self-update drops it, the lane stops rather than falling back to
    content-hash dedup — and what was written stays."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    good = [meta(), prompt("one"), text_part("kept reply"), turn_ended(0),
            prompt("two")]
    write_wire(path, good)
    tick2()
    assert "kept reply" in chat_text(chatdir)
    drifted = text_part("post-drift reply", turn="1")
    del drifted["event"]["uuid"]               # the self-updated binary dropped the identifier
    write_wire(path, good + [drifted])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"] == "required_identifier_missing:uuid"
    assert rec_["effective_source"] == "provider", "written turns remain the Conversation"
    assert "post-drift reply" not in chat_text(chatdir)


def test_a_record_without_time_is_fail_closed(chatdir, tmp_path):
    """Every record except `metadata` carries a ms-epoch `time` (162,285/162,285 measured)."""
    path = bind(tmp_path)
    ledger_user("hi")
    bad = prompt("hi")
    del bad["time"]
    write_wire(path, [meta(), bad, text_part("MUST-NOT-STORE")])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:time"
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_a_turn_prompt_without_an_origin_is_fail_closed(chatdir, tmp_path):
    """Without origin.kind the user/machine discrimination is impossible — never guess it."""
    path = bind(tmp_path)
    ledger_user("hi")
    bad = prompt("hi")
    del bad["origin"]
    write_wire(path, [meta(), bad, text_part("MUST-NOT-STORE"), turn_ended()])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:origin.kind"


def test_unknown_event_types_past_the_threshold_stop_writes(chatdir, tmp_path):
    """The format-drift gate, kimi side: the conversational content rides the loop events, so
    a flood of novel event types freezes the lane instead of being parsed past."""
    path = bind(tmp_path, first_reply_written=True)
    records = [meta(), prompt("one"), text_part("r"), turn_ended(0)]
    records += [{"type": "context.append_loop_event", "time": _ts(),
                 "event": {"type": f"wormhole_event_{i}", "uuid": _nid(), "turnId": "1"}}
                for i in range(10)]
    write_wire(path, records)
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("unknown_record_types")


def test_a_file_shrinking_under_the_cursor_stops_writes(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one")
    full = [meta(), prompt("one"),
            text_part("a perfectly fine reply, long enough to notice"), turn_ended(0),
            prompt("two")]
    write_wire(path, full)
    tick2()
    assert "perfectly fine reply" in chat_text(chatdir)
    write_wire(path, full[:2])
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "transcript_shrank_under_cursor" in rec_["health"]["diagnostic"]
    assert "perfectly fine reply" in chat_text(chatdir)


def test_a_malformed_MIDDLE_line_is_a_binding_failure(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("hi")
    good = [meta(), prompt("hi"), text_part("MUST-NOT-STORE")]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(good[0]) + "\n" + json.dumps(good[1]) + "\n{bad-json\n"
                    + json.dumps(good[2]) + "\n", encoding="utf-8")
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"].startswith("malformed_record_line:3")
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_the_cursor_prefix_is_measured_in_RAW_BYTES(chatdir, tmp_path):
    """Multi-byte content makes the unit visible: the sealed prefix length must equal the
    file's BYTE count and its digest the bytes' sha1 — a character count would be smaller."""
    path = bind(tmp_path)
    ledger_user("tell me a story")
    story = "Thé lïghthouse — a story with multi-byte characters " * 4
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                            for r in [meta(), prompt("tell me a story"),
                                      text_part(story), turn_ended()]), encoding="utf-8")
    tick2()
    assert "Thé lïghthouse" in chat_text(chatdir)
    state = pc._load_state(PANE, SESSION)
    raw = path.read_bytes()
    assert state["prefix_kind"] == "bytes"
    assert state["prefix_len"] == len(raw)
    assert state["prefix_sha"] == hashlib.sha1(raw).hexdigest()
    assert len(raw) > len(raw.decode("utf-8")), "fixture sanity: bytes ≠ chars here"


# --------------------------------------------------------------------- discovery: fd primary

def test_fd_discovery_binds_the_one_held_session_dir_durably(chatdir, tmp_path, monkeypatch):
    """THE PRIMARY PATH: the pane's kimi process tree holds exactly one session dir open
    (transiently, mid-write — the only time 0.34.0 holds anything per-session): that is the
    pane's transcript, recorded durably, and the lane reads it from the next tick."""
    bind_pending()
    path = wire_path(tmp_path)
    write_state(tmp_path)
    write_wire(path, [meta(), prompt("hi"), text_part("hello there"), turn_ended()])
    ledger_user("hi")
    monkeypatch.setattr(pa, "kimi_session_fds",
                        lambda pid: {"session_dirs": [str(session_dir(tmp_path))]})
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
    assert "[provider_kimi#0]" in text


def test_fd_discovery_waits_while_nothing_is_held(chatdir, tmp_path, monkeypatch):
    """Zero held session dirs is kimi's STEADY STATE between writes (measured on live
    processes), not a verdict: before the timeout the pane simply waits, screen-demoted,
    nothing fallen back."""
    bind_pending()
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: {"session_dirs": []})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_evidence_held_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider"
    assert rec_["transcript_path"] == ""


def test_fd_discovery_waits_when_proc_is_unreadable(chatdir, tmp_path, monkeypatch):
    bind_pending()
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: None)
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "proc_unreadable"}
    assert psr.lookup(PANE)["effective_source"] == "provider"


def test_fd_discovery_waits_until_the_wire_is_written(chatdir, tmp_path, monkeypatch):
    """The session dir is held (a state.json flush) before the wire exists — kimi writes the
    wire from the first exchange, not at spawn. Discovery waits, honestly named, and binds
    the moment both the file and the corroborating state are there."""
    bind_pending()
    write_state(tmp_path)
    monkeypatch.setattr(pa, "kimi_session_fds",
                        lambda pid: {"session_dirs": [str(session_dir(tmp_path))]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "wire_not_written_yet"}
    assert psr.lookup(PANE)["effective_source"] == "provider", "waiting, never guessed"
    path = wire_path(tmp_path)
    ledger_user("hi")
    write_wire(path, [meta(), prompt("hi"), text_part("hello"), turn_ended()])
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd"}
    tick2()
    assert "hello" in chat_text(chatdir)


def test_a_dir_disagreeing_with_its_state_is_refused(chatdir, tmp_path, monkeypatch):
    """Positive contradictory evidence — the held dir names one session, its state.json says
    another — is a visible permanent fallback, never an averaged guess."""
    bind_pending()
    path = wire_path(tmp_path)
    write_state(tmp_path, sid="session_019fffff-0000-7000-8000-ffffffffffff")
    write_wire(path, [meta(), prompt("hi")])
    monkeypatch.setattr(pa, "kimi_session_fds",
                        lambda pid: {"session_dirs": [str(session_dir(tmp_path))]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "fd_discovery_conflict:dir_vs_state"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "fd_discovery_conflict:dir_vs_state"


def test_fd_ambiguity_is_separated_by_the_ledger_or_refused(chatdir, tmp_path, monkeypatch):
    """Two session dirs held in ONE tree: never guess — the ledger prompt binder gets exactly
    those candidates. Separable → bound (via fd+ledger), but only on the SECOND agreeing tick
    (the mis-bind card's stability rule: one-tick uniqueness is flush-lag noise). A tie against
    a same-cwd sibling pane → pending with a VISIBLE reason, awaiting a distinctive prompt —
    the card retired the silent terminal refusal for exactly this shape."""
    a_session = "session_019fffff-0000-7000-8000-0000000000a1"
    b_session = "session_019fffff-0000-7000-8000-0000000000b2"
    # separable: the ledger's sends match only one of the held files
    bind_pending()
    for sess, records in ((a_session, [meta(s) if False else meta(), prompt("hi"),
                                       prompt("tell me a story")]),
                          (b_session, [meta(), prompt("hi")])):
        write_state(tmp_path, sess)
        write_wire(wire_path(tmp_path, sess), records)
    monkeypatch.setattr(pa, "kimi_session_fds",
                        lambda pid: {"session_dirs": [str(session_dir(tmp_path, a_session)),
                                                      str(session_dir(tmp_path, b_session))]})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi", "tell me a story"),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "binding_candidate_unconfirmed"}, \
        "a one-tick unique candidate must not bind — the live mis-bind committed on one"
    assert psr.lookup(PANE)["session_uuid"] == ""
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd+ledger"}
    assert psr.lookup(PANE)["session_uuid"] == a_session

    # a tie — this system's own `hi` protocol, twice, with the FIRST pane a same-cwd sibling
    # minted in the window — REFUSES to bind and says why, pending a distinctive prompt
    bind_pending("p2k1m1f00d155b")
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    report = pc.tick([_pane("p2k1m1f00d155b")])
    assert report["p2k1m1f00d155b"] == {"waiting": "binding_not_distinctive"}
    rec2 = psr.lookup("p2k1m1f00d155b")
    assert rec2["effective_source"] == "provider", "still a claimant, not condemned"
    assert rec2["session_uuid"] == "" and rec2["transcript_path"] == "", "nothing was guessed"
    assert rec2["binding"] == "pending"
    assert "awaiting distinctive prompt" in rec2["binding_pending_reason"]
    assert rec2["requested_source"] == "provider"


def test_ledger_fallback_binds_at_the_timeout_when_fds_stay_empty(chatdir, tmp_path, monkeypatch):
    """THE FALLBACK PATH: fd enumeration kept finding kimi's steady-state nothing for the whole
    bind window, so the ledger binder decides over wires written inside this pane's lifetime."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")       # ancient: past the bind timeout
    path = wire_path(tmp_path)
    write_state(tmp_path)
    write_wire(path, [meta(), prompt("a quite distinctive typed prompt"),
                      text_part("bound late, honestly"), turn_ended()])
    ledger_user("a quite distinctive typed prompt")
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(pa, "_windowed_wire_candidates", lambda since: [str(path)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(
                            sends=("a quite distinctive typed prompt",), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "binding_candidate_unconfirmed"}, \
        "one tick of uniqueness is flush-lag noise, never a bind (the mis-bind card)"
    rec_ = psr.lookup(PANE)
    assert rec_["session_uuid"] == "" and rec_["binding_pending_reason"], \
        "the wait is visible, not a blank panel"
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "ledger"}
    rec_ = psr.lookup(PANE)
    assert rec_["session_uuid"] == SESSION
    assert "binding_pending_reason" not in rec_, "bound: the pending reason is retired"


def test_ledger_fallback_refuses_a_tie_and_never_picks_the_newest(chatdir, tmp_path, monkeypatch):
    """AMBIGUOUS at the timeout is a PERMANENT, VISIBLE screen fallback — the binder's measured
    refusal, not a guess at the most recent file."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    a_session = "session_019fffff-0000-7000-8000-0000000000a1"
    b_session = "session_019fffff-0000-7000-8000-0000000000b2"
    for sess in (a_session, b_session):
        write_state(tmp_path, sess)
        write_wire(wire_path(tmp_path, sess), [meta(), prompt("hi")])
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(pa, "_windowed_wire_candidates",
                        lambda since: [str(wire_path(tmp_path, a_session)),
                                       str(wire_path(tmp_path, b_session))])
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
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_evidence_held_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider" and rec_["binding_pending_reason"]


# --------------------------------------------------- the 2026-08-15 mis-bind card (live leak)

def test_the_two_pane_misbind_repro_never_binds_until_a_distinctive_prompt(chatdir, tmp_path,
                                                                           monkeypatch):
    """THE EXACT REPRO FROM THE LIVE BOX (2026-08-15 23:32): two kimi panes, same cwd, minted
    ~100s apart, both ledgers `[hi]`; the true candidate's wire flushes late, so a one-tick
    candidate scan sees exactly one `[hi]` session — the WRONG one — and the shipped binder
    called that unambiguous and served the other pane's conversation. Required now: NO bind
    while the key is not distinctive; after a distinctive second prompt in one pane, THAT pane
    binds the RIGHT session (asserted by wire content) and the other stays pending with a
    visible reason instead of tonight's blank panel."""
    pane_b = "p2k1m1f00d155b"
    sess_true = "session_019fffff-0000-7000-8000-0000000005eb"   # pane A's real session
    sess_other = "session_019fffff-0000-7000-8000-000000006151"  # pane B's — the one A stole
    bind_pending(PANE, minted_at="2026-08-14T08:00:00+03:00")     # both past the bind timeout
    bind_pending(pane_b, minted_at="2026-08-14T08:01:37+03:00")
    write_state(tmp_path, sess_other)
    write_wire(wire_path(tmp_path, sess_other),
               [meta(), prompt("hi"), text_part("Hi! What can I help you with?"),
                turn_ended()])
    write_state(tmp_path, sess_true)          # the dir exists; its wire has NOT flushed yet
    keys = {PANE: ("hi",), pane_b: ("hi",)}
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=keys[str(pane_id)],
                                                                since=1718524530.0))
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: {"session_dirs": []})
    panes = [_pane(), _pane(pane_b, pid=4243)]
    for _ in range(3):                        # ticks past the timeout: the shipped code bound here
        report = pc.tick(panes)
    for pid_ in (PANE, pane_b):
        assert report[pid_] == {"waiting": "binding_not_distinctive"}
        rec_ = psr.lookup(pid_)
        assert rec_["session_uuid"] == "" and rec_["transcript_path"] == "", \
            "a non-distinctive [hi] must NEVER bind — tonight's leak"
        assert rec_["binding"] == "pending" and rec_["effective_source"] == "provider"
        assert "awaiting distinctive prompt" in rec_["binding_pending_reason"], \
            "the wait must be visible — a blank panel is the other half of tonight's bug"
    # the operator types a DISTINCTIVE second prompt into pane A; its true wire flushes both
    keys[PANE] = ("hi", "now tell me about the lighthouse keeper")
    write_wire(wire_path(tmp_path, sess_true),
               [meta(), prompt("hi"), text_part("Hello from the true session."), turn_ended(0),
                prompt("now tell me about the lighthouse keeper"),
                text_part("THE-LIGHTHOUSE-REPLY"), turn_ended(1)])
    r1 = pc.tick(panes)
    assert r1[PANE] == {"waiting": "binding_candidate_unconfirmed"}, \
        "even a distinctive unique match waits for the confirming tick"
    r2 = pc.tick(panes)
    assert r2[PANE] == {"bound": "ledger"}
    rec_a = psr.lookup(PANE)
    assert rec_a["session_uuid"] == sess_true, "bound the RIGHT session"
    wire_text = Path(pa._untilde(rec_a["transcript_path"])).read_text(encoding="utf-8")
    assert "THE-LIGHTHOUSE-REPLY" in wire_text, "the bound wire holds THIS pane's traffic"
    assert "binding_pending_reason" not in rec_a
    rec_b = psr.lookup(pane_b)
    assert rec_b["binding"] == "pending" and rec_b["session_uuid"] == ""
    assert rec_b["effective_source"] == "provider"
    assert "awaiting distinctive prompt" in rec_b["binding_pending_reason"], \
        "the other pane stays pending WITH a visible reason"


def test_retired_unbound_siblings_do_not_block_a_later_same_cwd_bind(chatdir, tmp_path,
                                                                     monkeypatch):
    """The 2026-08-17 supervisor repro: a crash and a normal close leave intentionally durable
    provider rows.  Both rows retired unbound, so neither is a live claimant for a Kimi pane
    spawned later in the same cwd.  Before this regression fix their empty transcript paths made
    them permanently ``pending`` and the new pane stayed at ``same_cwd_siblings=2`` even after a
    distinctive prompt and two complete provider replies existed on its one candidate wire.
    """
    crashed = "retiredcrash01"
    closed = "retiredclose01"
    for pane_id, reason in ((crashed, "pane_crashed"), (closed, "observatory_close")):
        bind_pending(pane_id, minted_at="2026-08-17T18:00:00+03:00")
        monkeypatch.setattr(psr, "now_local_iso", lambda: "2026-08-17T18:05:00+03:00")
        psr.mark_retired(pane_id, reason)

    bind_pending(PANE, minted_at="2026-08-17T18:10:00+03:00")
    ledger_user("hi")
    ledger_user("tell the distinctive lighthouse story")
    path = wire_path(tmp_path)
    write_state(tmp_path)
    write_wire(path, [
        meta(), prompt("hi"), text_part("Hello from the later pane."), turn_ended(0),
        prompt("tell the distinctive lighthouse story"),
        text_part("The later pane owns this reply."), turn_ended(1),
    ])
    current_key = vendor_ingest.LedgerKey(
        sends=("hi", "tell the distinctive lighthouse story"),
        since=pa._epoch("2026-08-17T18:10:00+03:00"))
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: current_key if pane_id == PANE else None)
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(pa, "_windowed_wire_candidates", lambda since: [str(path)])

    first = pc.tick([_pane()])
    assert first[PANE] == {"waiting": "binding_candidate_unconfirmed"}, first
    assert "same_cwd_siblings" not in psr.lookup(PANE)["binding_pending_reason"]
    second = pc.tick([_pane()])
    assert second[PANE] == {"bound": "ledger"}, second
    pc.tick([_pane()])
    pc.tick([_pane()])                 # settled replies advance one owned turn per sweep

    record = psr.lookup(PANE)
    text = chat_text(chatdir)
    assert record["session_uuid"] == SESSION and record["fallback_reason"] == ""
    assert text.count("- user") == 2 and text.count("- assistant") == 2
    assert text.count("Hello from the later pane.") == 1
    assert text.count("The later pane owns this reply.") == 1


def test_one_tick_uniqueness_is_flush_lag_noise_never_a_bind(chatdir, tmp_path, monkeypatch):
    """Stability alone (no sibling record, no dir yet — the belt under the braces): tick 1
    sees exactly one [hi] wire because the true session's dir AND wire land one tick late.
    The shipped code bound that snapshot; now it must hold, and when the flush lands the tie
    is refused — the wrong session is never committed."""
    other = "session_019fffff-0000-7000-8000-0000000000b2"
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    write_state(tmp_path, other)
    write_wire(wire_path(tmp_path, other), [meta(), prompt("hi")])
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "binding_candidate_unconfirmed"}
    assert psr.lookup(PANE)["session_uuid"] == "", "one-tick uniqueness must not commit"
    # the true session flushes one tick late — and the snapshot's 'unique' evaporates
    write_state(tmp_path)
    write_wire(wire_path(tmp_path), [meta(), prompt("hi")])
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "ledger_bind:ambiguous"}, \
        "the flushed store shows the tie the first tick could not see"
    assert psr.lookup(PANE)["session_uuid"] == "", "nothing was ever guessed"


def test_an_unflushed_same_cwd_session_dir_blocks_the_bind_until_it_flushes(chatdir, tmp_path,
                                                                            monkeypatch):
    """A same-cwd session dir created in the window whose wire yields no prompt yet is an
    INVISIBLE candidate — 'exactly one visible match' is not uniqueness while it exists (the
    card's 'even when only one candidate is currently VISIBLE'). The block resolves the
    moment the store flushes."""
    other = "session_019fffff-0000-7000-8000-0000000000b2"
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    write_state(tmp_path)
    write_wire(wire_path(tmp_path), [meta(), prompt("the one distinctive prompt")])
    write_state(tmp_path, other)              # created in-window, wire empty: unflushed
    write_wire(wire_path(tmp_path, other), [])
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(
                            sends=("the one distinctive prompt",), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "binding_not_distinctive"}
    rec_ = psr.lookup(PANE)
    assert rec_["session_uuid"] == ""
    assert "unflushed_same_cwd_sessions=1" in rec_["binding_pending_reason"]
    # the other session flushes — and holds someone else's prompt, so ours is unique for real
    write_wire(wire_path(tmp_path, other), [meta(), prompt("a completely different opener")])
    r1 = pc.tick([_pane()])
    assert r1[PANE] == {"waiting": "binding_candidate_unconfirmed"}
    r2 = pc.tick([_pane()])
    assert r2[PANE] == {"bound": "ledger"}
    assert psr.lookup(PANE)["session_uuid"] == SESSION


def test_a_foreign_prompt_in_the_bound_wire_health_stops_the_lane(chatdir, tmp_path,
                                                                  monkeypatch):
    """THE MIS-BIND DETECTOR (requirement 4, belt and braces): after a bind, a user prompt in
    'our' wire that this pane's ledger never sent is positive evidence the binding names
    someone else's session — health-stop `bound_session_diverged`, written turns intact,
    diagnostic visible."""
    path = bind(tmp_path)
    ledger_user("hi")
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    good = [meta(), prompt("hi"), text_part("the kept reply"), turn_ended(0)]
    write_wire(path, good)
    tick2()
    assert "the kept reply" in chat_text(chatdir)
    # another pane's operator types into "our" session — the reverse of alignment
    write_wire(path, good + [prompt("what is the weather on the island"),
                             text_part("FOREIGN-REPLY", turn="1"), turn_ended(1)])
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("bound_session_diverged:foreign_prompt")
    assert rec_["effective_source"] == "provider", "written turns remain the Conversation"
    assert "the kept reply" in chat_text(chatdir), "what was written stays"
    assert "FOREIGN-REPLY" not in chat_text(chatdir)


def test_divergence_BEFORE_the_first_reply_is_still_a_health_stop_never_screen(chatdir,
                                                                               tmp_path,
                                                                               monkeypatch):
    """Audit rework #1 finding 2: requirement 4 mandates a HEALTH STOP after ANY bind — the
    first version routed divergence through `_fail`, whose pre-first-reply door is a screen
    FALLBACK, i.e. it handed a provably mis-bound pane to the screen writer. A bound pane
    whose wire shows a foreign prompt before we ever wrote a reply freezes with
    `bound_session_diverged`, stays provider, and writes nothing."""
    path = bind(tmp_path)                       # bound, first_reply_written=False
    ledger_user("hi")
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    write_wire(path, [meta(), prompt("hi"), text_part("Hi! What can I help you with?"),
                      turn_ended(0),
                      prompt("someone else's prompt entirely"),
                      text_part("FOREIGN-REPLY", turn="1"), turn_ended(1)])
    report = pc.tick([_pane()])
    assert report[PANE]["failed"].startswith("bound_session_diverged:foreign_prompt")
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True, "a mis-bind after a bind is ALWAYS a health stop"
    assert rec_["health"]["diagnostic"].startswith("bound_session_diverged:foreign_prompt")
    assert rec_["effective_source"] == "provider", \
        "never handed to the screen writer — that door could serve the wrong session"
    assert rec_["fallback_reason"] == ""
    text = chat_text(chatdir)                   # holds only the ledger's own user turn
    assert "- assistant" not in text, "nothing was written from the stolen session"
    assert "FOREIGN-REPLY" not in text and "Hi! What can I help you with?" not in text


def test_the_divergence_detector_units(monkeypatch):
    """Machine-origin and wrapper prompts never trip it; an incomplete or unreadable ledger
    proves nothing and condemns nothing (a wire prompt from the retention-discarded head
    would read foreign); a genuinely foreign prompt does."""
    foreign = [meta(), prompt("hi"), prompt("what is the weather in tokyo")]
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",), since=0.0))
    assert pa.wire_diverges_kimi(PANE, foreign).startswith(
        "bound_session_diverged:foreign_prompt")
    benign = [meta(), prompt("hi"),
              prompt("<notification id='task:x'>done</notification>", origin="task"),
              prompt("<system-reminder>SECRET</system-reminder>")]
    assert pa.wire_diverges_kimi(PANE, benign) == ""
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(), since=0.0,
                                                                complete=False, gap=2))
    assert pa.wire_diverges_kimi(PANE, foreign) == ""
    monkeypatch.setattr(vendor_ingest, "ledger_sends", lambda pane_id: None)
    assert pa.wire_diverges_kimi(PANE, foreign) == ""


def test_waiting_states_carry_a_visible_pending_reason(chatdir, tmp_path, monkeypatch):
    """Requirement 3: while unbound, the registry record (and so the payload) says WHY —
    tonight's pane sat in exactly this state with an EMPTY fallback_reason and an empty
    diagnostic: an operator-visible blank panel."""
    bind_pending()
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: {"session_dirs": []})
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["binding_pending_reason"] == "binding_pending:no_session_evidence_held_yet"
    assert rec_["effective_source"] == "provider"
    assert rec_["fallback_reason"] == "", "pending is not fallback"


def test_EVERY_kimi_wait_door_carries_a_visible_pending_reason(chatdir, tmp_path, monkeypatch):
    """Audit rework #1 finding 1, generalised: requirement 3 admits no silent wait — every
    door that leaves the pane unbound must persist a `binding_pending:<why>`. The torn-state
    door (a held dir whose state.json has not landed) was the one that slipped."""
    # the unit the audit's repro named: a WAIT out of _bind_wire_path carries its reason
    out = pa._bind_wire_path(str(tmp_path / "nowhere" / "agents" / "main" / "wire.jsonl"),
                             "fd", conflict="x")
    assert out == {"wait": "session_state_not_readable_yet",
                   "pending": "binding_pending:session_state_not_readable_yet"}
    # and end to end, one registry row per wait door
    held_dir = session_dir(tmp_path)
    two_dirs = [str(session_dir(tmp_path, s)) for s in
                ("session_019fffff-0000-7000-8000-0000000000a1",
                 "session_019fffff-0000-7000-8000-0000000000b2")]
    doors = [
        ("proc_unreadable", lambda: monkeypatch.setattr(
            pa, "kimi_session_fds", lambda pid: None)),
        ("no_session_evidence_held_yet", lambda: monkeypatch.setattr(
            pa, "kimi_session_fds", lambda pid: {"session_dirs": []})),
        ("wire_not_written_yet", lambda: (
            held_dir.mkdir(parents=True, exist_ok=True),
            monkeypatch.setattr(pa, "kimi_session_fds",
                                lambda pid: {"session_dirs": [str(held_dir)]}))),
        ("session_state_not_readable_yet", lambda: (
            write_wire(wire_path(tmp_path), [meta(), prompt("hi")]),   # wire, NO state.json
            monkeypatch.setattr(pa, "kimi_session_fds",
                                lambda pid: {"session_dirs": [str(held_dir)]}))),
        ("ledger_unreadable", lambda: (
            [write_state(tmp_path, os.path.basename(d)) or
             write_wire(wire_path(tmp_path, os.path.basename(d)), [meta(), prompt("hi")])
             for d in two_dirs],
            monkeypatch.setattr(pa, "kimi_session_fds",
                                lambda pid: {"session_dirs": list(two_dirs)}),
            monkeypatch.setattr(vendor_ingest, "ledger_sends", lambda pane_id: None))),
        ("no_usable_prompts_yet", lambda: (
            monkeypatch.setattr(pa, "kimi_session_fds",
                                lambda pid: {"session_dirs": list(two_dirs)}),
            monkeypatch.setattr(vendor_ingest, "ledger_sends",
                                lambda pane_id: vendor_ingest.LedgerKey(
                                    sends=(), since=1718524530.0)))),
    ]
    for i, (wait, arrange) in enumerate(doors):
        pane_id = f"waitdoor{i:02d}aaaa"
        bind_pending(pane_id)                       # minted in 2099: every door pre-timeout
        arrange()
        report = pc.tick([_pane(pane_id)])
        assert report[pane_id] == {"waiting": wait}, (wait, report)
        rec_ = psr.lookup(pane_id)
        assert rec_["binding_pending_reason"] == f"binding_pending:{wait}", \
            f"the {wait!r} door left a blank panel"
        assert rec_["effective_source"] == "provider" and rec_["session_uuid"] == ""


def test_restart_reattach_reverification_only_condemns_positive_evidence(chatdir, tmp_path, monkeypatch):
    """The bound session is re-verified against the pane's advertised fds once per coordinator
    process. A non-empty advertised set that EXCLUDES the recorded session id is a verdict;
    kimi's steady-state empty set is not."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_wire(path, [meta(), prompt("hi"), text_part("the reply"), turn_ended()])
    other = session_dir(tmp_path, "session_019fffff-0000-7000-8000-0000000000b2")
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: {"session_dirs": [str(other)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "bound_transcript_not_held_by_pane"}
    assert psr.lookup(PANE)["effective_source"] == "screen"
    assert "the reply" not in chat_text(chatdir)


def test_restart_reattach_tolerates_an_empty_held_set(chatdir, tmp_path, monkeypatch):
    path = bind(tmp_path)
    ledger_user("hi")
    write_wire(path, [meta(), prompt("hi"), text_part("still written"), turn_ended()])
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: {"session_dirs": []})
    tick2()
    assert "still written" in chat_text(chatdir)
    assert psr.lookup(PANE)["effective_source"] == "provider"


# ------------------------------------------------------------- the /proc enumerator, for real

def test_kimi_session_fds_walks_the_real_proc_tree(tmp_path):
    """No mocks: this very process holds a session-dir-shaped fd and a file under it open; the
    enumerator must find the session dir through the real /proc, exactly once, and only while
    paths match the declared shape."""
    real_dir = session_dir(tmp_path)
    (real_dir / "agents" / "main").mkdir(parents=True)
    wire = real_dir / "agents" / "main" / "wire.jsonl"
    wire.write_text("{}\n", encoding="utf-8")
    state = real_dir / "state.json"
    state.write_text(json.dumps({"id": SESSION}), encoding="utf-8")
    other = tmp_path / "not-a-session" / "wire.jsonl"
    other.parent.mkdir()
    other.write_text("{}\n", encoding="utf-8")
    # A held DIRECTORY fd is a POSIX mechanism (Windows' os.open refuses a directory with
    # EACCES, and psutil lists regular files only): there, the file under the dir alone names it.
    dir_fd = None if sys.platform == "win32" else os.open(str(real_dir), os.O_RDONLY)
    try:
        with open(wire, "r", encoding="utf-8") as held, open(other, "r", encoding="utf-8") as noise:
            found = pa.kimi_session_fds(os.getpid())
            assert found == {"session_dirs": [str(real_dir)]}, found
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
    assert pa.kimi_session_fds(None) is None
    assert pa.kimi_session_fds("not-a-pid") is None


def test_held_session_ids_kimi_reports_dir_names(monkeypatch):
    monkeypatch.setattr(pa, "kimi_session_fds",
                        lambda pid: {"session_dirs": ["/home/x/.kimi-code/sessions/wd_y_1a2b/"
                                                      "session_019fffff-0000-7000-8000-0000000000cc"]})
    assert pa.held_session_ids_kimi({"pid": 1}) == \
        {"session_019fffff-0000-7000-8000-0000000000cc"}
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: None)
    assert pa.held_session_ids_kimi({"pid": 1}) is None


def test_wire_session_id_requires_the_state_to_agree(tmp_path):
    write_state(tmp_path)
    assert pa.wire_session_id(str(session_dir(tmp_path))) == SESSION
    write_state(tmp_path, sid="session_someone-else")
    assert pa.wire_session_id(str(session_dir(tmp_path))) is None
    empty = tmp_path / ".kimi-code" / "sessions" / "wd_z_99887766" / "session_019fffff-0000-7000-8000-0000000000dd"
    empty.mkdir(parents=True)
    assert pa.wire_session_id(str(empty)) is None, "no state.json yet: a torn early write waits"


# ----------------------------------------------------------------------- the pure record seam

def test_tail_settle_shape_matches_the_wire_stream():
    """Measured on 0.34.0: a closed turn ENDS on `turn.ended`; mid-turn the file ends on a loop
    event; a fresh prompt ends on it. Sidecars answer nothing."""
    assert pa.tail_ends_on_text_kimi([meta(), prompt("hi")]) is False
    assert pa.tail_ends_on_text_kimi(
        [meta(), prompt("hi"), text_part("answer"), turn_ended()]) is True
    assert pa.tail_ends_on_text_kimi(
        [meta(), prompt("hi"), text_part("Starting."), tool_call("ls", uid="tool_t1")]) is False
    assert pa.tail_ends_on_text_kimi(
        [meta(), prompt("hi"), text_part("answer"), turn_ended(), usage()]) is True
    assert pa.tail_ends_on_text_kimi(
        [meta(), prompt("hi"), text_part("answer"),
         {"type": "turn.cancel", "turnId": 0, "reason": "user_cancelled", "time": _ts()}]) is False


def test_usable_prompt_kimi_types_the_machine_origins_and_strips_wrappers():
    assert pa._usable_prompt_kimi(prompt("hello there")) == "hello there"
    assert pa._usable_prompt_kimi(prompt("<notification id='task:x'>done</notification>",
                                         origin="task")) == ""
    assert pa._usable_prompt_kimi(prompt("system wake", origin="system_trigger")) == ""
    # our own wrapper text riding in under the user origin is still not the operator's words
    assert pa._usable_prompt_kimi(prompt("<system-reminder>SECRET-REMINDER</system-reminder>")) == ""
    assert pa._usable_prompt_kimi(prompt("<system>Previous context has been compacted</system>")) == ""
    # an image-only prompt has no operator words to align on (3 of 516 measured)
    no_text = prompt("")
    no_text["input"] = [{"type": "image_url", "image_url": "data:image/png;base64,AA"}]
    assert pa._usable_prompt_kimi(no_text) == ""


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


def test_kimi_spawn_under_provider_records_a_pending_binding_and_changes_NO_argv(settings, spawns):
    """kimi has no mint flag (probed: `-S <fresh>` exits 1 "Session not found"): the spawn argv
    is byte-for-byte today's, and the pane's record is a PENDING provider binding the
    coordinator's discovery branch resolves after spawn."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r = actions.spawn_agent_pane("kimi")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("kimi"), "no flag appended — none exists to append"
    rec = psr.lookup(r["pane_id"])
    assert rec is not None, "kimi is governed by the setting now"
    assert rec["cli"] == "kimi"
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "provider"
    assert rec["session_uuid"] == "" and rec["transcript_path"] == "", "bound AFTER spawn"
    assert rec["binding"] == "pending"
    assert psr.provider_panes()[r["pane_id"]], "screen-demoted from spawn, like claude"


def test_kimi_spawn_under_screen_stays_byte_for_byte_today(settings, spawns):
    r = actions.spawn_agent_pane("kimi")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("kimi")
    assert psr.lookup(r["pane_id"]) is None


def test_a_kimi_resume_spawn_is_out_of_scope_and_says_so(settings, spawns, monkeypatch):
    """`kimi -S <id>` / `-c` / `-r` own the session identity — claude's identity-flag rule on
    kimi's flag vocabulary: no provider record worth reading, permanent visible screen."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    base = config.agent_argv("kimi")
    monkeypatch.setattr(config, "agent_argv",
                        lambda agent: [*base, "--session", "session_abc"] if agent == "kimi" else base)
    r = actions.spawn_agent_pane("kimi")
    rec = psr.lookup(r["pane_id"])
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "screen"
    assert "spawn_argv_carries_identity_flag" in rec["fallback_reason"]
    assert "--session" in rec["fallback_reason"]
    assert not psr.provider_panes()


def test_a_running_kimi_pane_keeps_its_source_when_the_setting_flips(settings, spawns):
    r_screen = actions.spawn_agent_pane("kimi")
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r_provider = actions.spawn_agent_pane("kimi")
    settings.save({"chat_history": {"transcript_source": "screen"}})
    r_screen2 = actions.spawn_agent_pane("kimi")
    assert psr.lookup(r_screen["pane_id"]) is None
    assert psr.lookup(r_screen2["pane_id"]) is None
    assert psr.lookup(r_provider["pane_id"])["effective_source"] == "provider"


# ---------------------------------------------- orchestrator-driven panes bind by WINDOW
# A crew/train pane has no ledger key and its binding window never opens. Live 2026-10-02
# (train run 2026-10-02_0015): the pane sat `no_session_evidence_held_yet` for six minutes
# beside a session dir whose own state.json named its cwd.

def _kimi_session(root: Path, name: str, cwd: str) -> Path:
    d = root / "wd_x_0000" / name
    (d / "agents" / "main").mkdir(parents=True)
    (d / "state.json").write_text(json.dumps({"id": name, "cwd": cwd}), encoding="utf-8")
    (d / "agents" / "main" / "wire.jsonl").write_text(
        json.dumps({"type": "metadata", "protocol_version": "1.5"}) + "\n", encoding="utf-8")
    return d


def test_orchestrator_pane_binds_the_one_session_in_its_cwd_after_two_ticks(tmp_path, monkeypatch):
    from chat_history.adapters import kimi as K
    root = tmp_path / "kimi-sessions"
    monkeypatch.setattr(pa, "_KIMI_STORE", str(root))
    monkeypatch.setattr(psr, "pane_records", lambda: {})
    K._KIMI_BIND_MEMO.clear()
    minted = __import__("time").time() - 5
    record = {"prompt_authority": "orchestrator", "cwd": str(tmp_path / "work"),
              "minted_epoch": minted, "cli": "kimi"}
    (tmp_path / "work").mkdir()
    assert K._window_decide_kimi("p1", record)["wait"] == "orchestrator_window_empty"
    _kimi_session(root, "session_elsewhere", str(tmp_path / "other"))
    mine = _kimi_session(root, "session_mine", str(tmp_path / "work"))
    assert K._window_decide_kimi("p1", record)["wait"] == "orchestrator_window_confirming"
    out = K._window_decide_kimi("p1", record)
    assert out["bind"]["session_uuid"] == "session_mine" and out["bind"]["via"] == "window"
    assert out["bind"]["transcript_path"].endswith("session_mine/agents/main/wire.jsonl")
    # a session another pane already claimed is never taken
    monkeypatch.setattr(psr, "pane_records",
                        lambda: {"sib": {"cli": "kimi", "session_uuid": "session_mine"}})
    assert K._window_decide_kimi("p1", record)["wait"] == "orchestrator_window_empty"
    assert mine.is_dir()


def test_a_plain_kimi_pane_never_takes_the_window_door(monkeypatch):
    from chat_history.adapters import kimi as K
    called = []
    monkeypatch.setattr(K, "_window_decide_kimi", lambda *a, **k: called.append(a) or {})
    monkeypatch.setattr(pa, "kimi_session_fds", lambda pid: {"session_dirs": []})
    out = pa.discover_kimi_binding({"pane_id": "p", "pid": 1}, {"cwd": "/tmp/x"},
                                   age_s=0, timeout_s=120)
    assert out["wait"] == "no_session_evidence_held_yet" and called == []
