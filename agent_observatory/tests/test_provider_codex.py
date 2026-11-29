"""The codex provider lane — the 2026-08-14 extension, over SYNTHETIC codex rollout JSONL.

FIXTURES, NOT REAL FILES. Record shapes follow the real 0.147.0 rollout (session_meta preamble
with payload.id; response_item payloads of message/reasoning/function_call(+output)/
custom_tool_call(+output); the event_msg TUI mirror; ISO timestamps at the record root; string
payload ids) but every byte of content is invented here — operator transcripts stay out of Git
history entirely, by standing rule.

THE QUOTING TEST IS WHY THE CARD EXISTS (same as claude's): a reply whose prose QUOTES a codex
tool row and a real `function_call` record are byte-identical to the screen after stripping.
Here they are two different typed records, and the test pins both directions at once.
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
from chat_history import vendor_ingest


SESSION = "019fffff-0000-7000-8000-0000000000aa"
PANE = "c0de5f00d154"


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
            "runtime": "codex", "command": "codex", "cwd": "/tmp/x"}


_CTR = {"n": 0}


def _nid() -> str:
    _CTR["n"] += 1
    return f"rec-{_CTR['n']:04d}"


def _ts() -> str:
    return f"2026-08-14T08:{_CTR['n'] % 60:02d}:00.000Z"


def meta(session=SESSION):
    return {"timestamp": _ts(), "type": "session_meta",
            "payload": {"id": session, "cwd": "/tmp/x", "cli_version": "0.147.0",
                        "originator": "codex-tui"}}


def msg(role, text, *, rid=None):
    """One wire-stream message record, the real 0.147.0 shape (input_text for the operator's
    roles, output_text for the assistant; a string payload id codex itself assigned)."""
    part = "output_text" if role == "assistant" else "input_text"
    return {"timestamp": _ts(), "type": "response_item",
            "payload": {"type": "message", "role": role, "id": rid or _nid(),
                        "content": [{"type": part, "text": text}]}}


def reasoning(summary="", *, rid=None):
    payload = {"type": "reasoning", "id": rid or _nid(), "summary": [], "content": None,
               "encrypted_content": "ENCRYPTED-BLOB"}
    if summary:
        payload["summary"] = [{"type": "summary_text", "text": summary}]
    return {"timestamp": _ts(), "type": "response_item", "payload": payload}


def call(command, *, rid=None, name="exec"):
    return {"timestamp": _ts(), "type": "response_item",
            "payload": {"type": "function_call", "id": rid or _nid(), "name": name,
                        "arguments": json.dumps({"command": command}, separators=(",", ":"))}}


def patch_call(paths_line, *, rid=None):
    return {"timestamp": _ts(), "type": "response_item",
            "payload": {"type": "custom_tool_call", "id": rid or _nid(), "name": "apply_patch",
                        "input": f"*** Begin Patch\n{paths_line}\nSECRET-PATCH-BODY\n*** End Patch"}}


def call_output(text, *, rid=None):
    return {"timestamp": _ts(), "type": "response_item",
            "payload": {"type": "function_call_output", "id": rid or _nid(),
                        "call_id": "call_x", "output": text}}


def event(ptype, text=""):
    """The TUI's own event stream — the MIRROR of the wire stream, never a second copy."""
    return {"timestamp": _ts(), "type": "event_msg",
            "payload": {"type": ptype, "message": text}}


def write_rollout(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def rollout_path(tmp_path: Path, session=SESSION) -> Path:
    return tmp_path / ".codex" / "sessions" / "2026" / "08" / "14" / f"rollout-2026-08-14T08-00-00-{session}.jsonl"


def bind(tmp_path, pane_id=PANE, session=SESSION, first_reply_written=False) -> Path:
    """A BOUND codex provider pane record (post-discovery state) pointing at a tmp rollout."""
    path = rollout_path(tmp_path, session)
    psr.record_spawn(pane_id, {
        "cli": "codex", "session_uuid": session, "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "fd",
        "cwd": "/tmp/x", "transcript_path": str(path),
        "minted_at": "2026-08-14T10:00:00+03:00",
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": first_reply_written,
    })
    return path


def bind_pending(pane_id=PANE, *, minted_at="2099-01-01T00:00:00+03:00") -> None:
    """An UNBOUND codex provider pane record (as plan_spawn writes it at spawn)."""
    psr.record_spawn(pane_id, {
        "cli": "codex", "session_uuid": "", "requested_source": "provider",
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
    _SEQ["n"] += 1
    out = store.append_user_message(_pane(pane_id, pid=pid), text,
                                    source=source, input_seq=_SEQ["n"])
    assert out.get("appended") is True, out
    return out


def chat_text(chatdir) -> str:
    files = sorted(chatdir.glob("*.md"))
    return files[0].read_text(encoding="utf-8") if files else ""


# ------------------------------------------------------------------ the quoting test, both ways

def test_quoted_tool_rows_survive_and_real_tool_records_never_appear(chatdir, tmp_path):
    """(a) prose QUOTING a codex tool row (`• exec …`, a patch envelope) is kept verbatim;
    (b) the real function_call / custom_tool_call / output records contribute NOTHING."""
    quoted = ("The terminal renders that call as a row like\n"
              "• exec git status\n"
              "and the patch tool as an envelope opening with\n"
              "*** Update File: notes.txt\n"
              "— both are prose here, and my parser must keep them.")
    path = bind(tmp_path)
    ledger_user("explain the screen ambiguity")
    write_rollout(path, [
        meta(),
        msg("user", "explain the screen ambiguity"),
        msg("assistant", quoted),
        call("git status"),
        call_output("SECRET-EXEC-OUTPUT"),
        patch_call("*** Update File: notes.txt"),
        event("agent_message", quoted),          # the mirror of the same reply
        msg("assistant", "Done — that is the whole trick."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert "• exec git status" in text, "quoted prose was eaten — the screen defect, reborn"
    assert "*** Update File: notes.txt" in text
    assert "SECRET-EXEC-OUTPUT" not in text      # the real tool output
    assert "SECRET-PATCH-BODY" not in text       # the real apply_patch input
    assert '"command"' not in text               # the real call's arguments envelope
    assert "Done — that is the whole trick." in text
    assert text.count("that is the whole trick") == 1, "the event mirror wrote a second copy"


# ------------------------------------------------------------------------------ turn grouping

def test_a_multi_record_reply_groups_to_ONE_reply_in_stream_order(chatdir, tmp_path):
    """codex narrates between tool calls: one prompt, many assistant messages, interleaved with
    calls/outputs/reasoning — ONE logical reply, stream order preserved."""
    path = bind(tmp_path)
    ledger_user("tell me a story")
    write_rollout(path, [
        meta(),
        msg("user", "tell me a story"),
        msg("assistant", "Part one."),
        call("cat notes.txt"),
        call_output("notes body"),
        reasoning("thinking about part two"),
        msg("assistant", "Part two."),
        patch_call("*** Add File: draft.txt"),
        msg("assistant", "Part three."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "one prompt = ONE logical reply"
    body = text.split("- assistant", 1)[1]
    assert body.index("Part one.") < body.index("Part two.") < body.index("Part three.")
    assert "thinking about part two" not in text, "reasoning is a hidden kind, never prose"
    assert "notes body" not in text and "SECRET-PATCH-BODY" not in text


def test_injections_neither_align_nor_appear(chatdir, tmp_path):
    """environment_context / AGENTS.md / user_instructions are codex writing to ITSELF in the
    user role: no Conversation text, and NO alignment slot — one ledger turn covers the one
    real prompt that follows them (claude's wrapper rule, codex's measured heads)."""
    path = bind(tmp_path)
    ledger_user("the real question")
    write_rollout(path, [
        meta(),
        msg("user", "<environment_context><cwd>/tmp/x</cwd>SECRET-ENV-BLOB</environment_context>"),
        msg("user", "# AGENTS.md instructions for /tmp/x\n<INSTRUCTIONS>SECRET-AGENTS-MD</INSTRUCTIONS>"),
        msg("user", "<user_instructions>SECRET-USER-INSTRUCTIONS</user_instructions>"),
        msg("user", "the real question"),
        reasoning(),
        msg("assistant", "The real answer."),
    ])
    report = tick2()
    text = chat_text(chatdir)
    assert "The real answer." in text, "an injection consumed the real prompt's alignment slot"
    assert report[PANE]["held_for_alignment"] == 0
    assert "SECRET-ENV-BLOB" not in text
    assert "SECRET-AGENTS-MD" not in text
    assert "SECRET-USER-INSTRUCTIONS" not in text
    assert text.count("- user") == 1, "exactly the ledger's user turn — injections write nothing"


def test_developer_messages_and_turn_context_never_appear(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("q")
    write_rollout(path, [
        meta(),
        msg("developer", "SECRET-PERMISSION-SCAFFOLD"),
        {"timestamp": _ts(), "type": "turn_context", "payload": {"cwd": "/tmp/x", "model": "m"}},
        msg("user", "q"),
        msg("assistant", "a"),
    ])
    tick2()
    text = chat_text(chatdir)
    assert "a" in text
    assert "SECRET-PERMISSION-SCAFFOLD" not in text


def test_repeated_identical_replies_are_BOTH_stored(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("say ok"); ledger_user("say it again")
    write_rollout(path, [
        meta(),
        msg("user", "say ok"),
        msg("assistant", "OK, done."),
        msg("user", "say it again"),
        msg("assistant", "OK, done."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert text.count("OK, done.") == 2
    assert text.count("- assistant") == 2
    assert "[provider_codex#0]" in text and "[provider_codex#1]" in text, "codex's own provenance"


def test_restart_reappends_nothing(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one"); ledger_user("two")
    write_rollout(path, [
        meta(),
        msg("user", "one"), msg("assistant", "first reply"),
        msg("user", "two"), msg("assistant", "second reply"),
    ])
    tick2()
    before = chat_text(chatdir)
    assert before.count("- assistant") == 2
    store._DEDUP_CACHE.clear()               # the restart: all process-local state gone
    pc._FD_REVERIFIED.clear()
    pc.tick([_pane()]); pc.tick([_pane()])
    assert chat_text(chatdir) == before, "a restart re-appended provider turns"


# --------------------------------------------------------------------------- the settle rule

def test_open_turn_streams_finished_text_and_stays_ONE_reply(chatdir, tmp_path):
    """Was `test_tail_waits_while_mid_tool…`. A rollout message is complete when written, so
    since 2026-10-02 (`Adapter.tail_streams`) it is shown while the turn is still open; the
    turn stays ONE section and the tool call never becomes conversation."""
    path = bind(tmp_path)
    ledger_user("do the thing")
    base = [meta(),
            msg("user", "do the thing"),
            msg("assistant", "Starting."),
            call("sleep 60")]
    write_rollout(path, base)
    pc.tick([_pane()])
    early = chat_text(chatdir)
    assert early.count("- assistant") == 1 and "Starting." in early
    assert "sleep 60" not in early, "a tool call is never conversation"
    pc.tick([_pane()]); pc.tick([_pane()])
    assert chat_text(chatdir) == early, "idle ticks on an open turn rewrite nothing"
    write_rollout(path, base + [call_output("done"), msg("assistant", "Finished cleanly.")])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1
    assert "Starting." in text and "Finished cleanly." in text


def test_an_interrupted_tail_still_lands(chatdir, tmp_path):
    """`<turn_aborted>` is codex's own record of an Esc: the partial text before it is still a
    reply the operator saw."""
    path = bind(tmp_path)
    ledger_user("go")
    write_rollout(path, [
        meta(),
        msg("user", "go"),
        msg("assistant", "Half an answer, then Esc."),
        msg("user", "<turn_aborted>SECRET-ABORT-NOTICE the user interrupted the previous turn</turn_aborted>"),
    ])
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])
    text = chat_text(chatdir)
    assert "Half an answer, then Esc." in text
    assert "SECRET-ABORT-NOTICE" not in text


def test_a_reply_growing_after_settle_stays_ONE_reply(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("story please")
    first = [meta(), msg("user", "story please"), msg("assistant", "Chapter one.")]
    write_rollout(path, first)
    tick2()
    assert chat_text(chatdir).count("- assistant") == 1
    write_rollout(path, first + [msg("assistant", "Chapter two.")])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "the grown turn must stay ONE reply"
    assert "Chapter one." in text and "Chapter two." in text


# --------------------------------------------------------------------------- ledger alignment

def test_no_reply_is_written_until_its_ledger_user_turn_exists(chatdir, tmp_path):
    path = bind(tmp_path)
    write_rollout(path, [meta(), msg("user", "the typed prompt"),
                         msg("assistant", "the reply")])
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
    write_rollout(path, [meta(), msg("user", "provider prompt"),
                         msg("assistant", "a reply that must stay held")])
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 0
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("provider prompt")
    tick2()
    assert "a reply that must stay held" in chat_text(chatdir)


# ------------------------------------------------- the 2026-08-16 reply-loss card: the sequence
#
# LIVE, on this lane, 2026-08-15 23:33–23:38 (pane e56299a4ddb6): a send-box `hi` was answered
# and rendered; a DIRECT-TERMINAL `tell a long story` was answered and the reply NEVER reached the
# Conversation; the short turn after it rendered normally. Re-measured 2026-08-16 03:41–03:50 on a
# scratch codex 0.147.0 pair (pane 5282398d8661), the two halves of that shape separate:
#
#   * codex flushes a turn's `response_item message assistant` record ONLY at turn completion —
#     the lighthouse story streamed to the screen for 102 s with nothing but a `reasoning` record
#     on disk, and the follow-up's LEDGER turn (03:47:36) was durable a minute before the story's
#     reply record was (03:48:39). The Conversation therefore stores prompt, prompt, reply, reply —
#     content-complete, chronologically honest — and both replies still land under their OWN
#     `provider_codex#<seq>` markers. That half is CORRECT and is pinned below so it stays correct.
#   * a prompt whose LEDGER turn never existed (the measured cause: a mixed-provenance submission,
#     quarantined by the ledger consumer) leaves its reply held for alignment FOREVER, and before
#     this card the hold was a `log.info` and nothing else — every field an operator can see said
#     the lane was healthy while the panel skipped a turn. That is the defect this card fixes.

def test_the_both_doors_story_sequence_lands_complete_and_in_order(chatdir, tmp_path):
    """The card's acceptance sequence, both ingress doors, with codex's measured late flush:
    send-box greeting → direct-terminal long story → direct-terminal follow-up whose ledger turn
    is durable BEFORE the story's reply record is. Every reply present exactly once, in order,
    under its own turn marker; nothing held."""
    path = bind(tmp_path)
    story = "# The Lighthouse\n\n" + ("It rose from a black cliff above the sea. " * 40)

    # 1. the send-box greeting, answered and stored
    ledger_user("hi", source="observatory_sendbox")
    base = [meta(), msg("user", "hi"), msg("assistant", "Hi! What are we working on today?")]
    write_rollout(path, base)
    tick2()
    assert chat_text(chatdir).count("- assistant") == 1

    # 2. the direct-terminal story prompt: codex has the prompt and a reasoning record on disk,
    #    the reply is still streaming to the screen and NOT in the rollout.
    ledger_user("tell me a long story about a lighthouse", source="direct_terminal")
    streaming = base + [msg("user", "tell me a long story about a lighthouse"), reasoning()]
    write_rollout(path, streaming)
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 1, "an unflushed reply must not be invented"
    assert report[PANE]["held_for_alignment"] == 0, "a turn in flight is not a HOLD"
    assert report[PANE]["hold_reason"] == ""

    # 3. the operator's follow-up: its LEDGER turn is durable first (measured live), then codex
    #    flushes the story reply, the queued prompt and the short reply — in that order.
    ledger_user("okey thanks a lot", source="direct_terminal")
    write_rollout(path, streaming + [msg("assistant", story),
                                     msg("user", "okey thanks a lot"),
                                     msg("assistant", "You're very welcome!")])
    report = tick2()

    text = chat_text(chatdir)
    assert report[PANE]["hold_reason"] == "", "nothing may be held in the healthy sequence"
    assert text.count("- assistant") == 3, "every reply present, exactly once"
    assert text.count(story.splitlines()[0]) == 1
    assert text.count("You're very welcome!") == 1
    # …each under its OWN provider turn, in provider order — the pairing survives the late flush
    markers = [line.split("[")[1].rstrip("]\n")
               for line in text.splitlines() if line.startswith("## ") and "assistant" in line]
    assert markers == ["provider_codex#0", "provider_codex#1", "provider_codex#2"]
    assert psr.lookup(PANE).get("hold_reason") is None


def test_a_reply_whose_prompt_has_no_ledger_turn_is_held_WITH_A_VISIBLE_REASON(chatdir, tmp_path):
    """The defect, and its fix: the middle turn's reply is withheld (correctly — no ledger-owned
    user turn carries that prompt) and the pane's record now SAYS SO, naming the turn, the
    refusal and the prompt. The turns around it keep flowing, which is exactly what made the
    live loss look like nothing was wrong."""
    path = bind(tmp_path)
    ledger_user("hi")
    ledger_user("okey thanks")            # the quarantined prompt has NO ledger turn between them
    write_rollout(path, [
        meta(),
        msg("user", "hi"), msg("assistant", "Hi! What are we working on today?"),
        msg("user", "in one sentence, tell me about the sea"),
        msg("assistant", "The sea is a restless blue wilderness."),
        msg("user", "okey thanks"), msg("assistant", "You're welcome!"),
    ])
    report = tick2()

    text = chat_text(chatdir)
    assert "The sea is a restless blue wilderness." not in text, "the held reply must not leak"
    assert "Hi! What are we working on today?" in text and "You're welcome!" in text, \
        "the turns around the hold still flow — the shape that hid the live loss"
    assert report[PANE]["held_for_alignment"] == 1

    reason = psr.lookup(PANE)["hold_reason"]
    assert reason.startswith("reply_held:1 settled turn(s) not written;")
    assert "turn=1" in reason, "the reason names WHICH provider turn is missing"
    assert "reason=no_ledger_user_turn" in reason
    assert "in one sentence, tell me about the sea" in reason
    assert report[PANE]["hold_reason"] == reason


def test_the_hold_reason_retires_the_moment_the_reply_lands(chatdir, tmp_path):
    """A hold is a WAIT, not a verdict: the ledger turn arriving late clears the field, so the
    payload can never show a stale hold over a complete Conversation."""
    path = bind(tmp_path)
    write_rollout(path, [meta(), msg("user", "the typed prompt"),
                         msg("assistant", "the reply")])
    tick2()
    assert psr.lookup(PANE)["hold_reason"].startswith("reply_held:1")

    ledger_user("the typed prompt")
    report = tick2()
    assert "the reply" in chat_text(chatdir)
    assert report[PANE]["hold_reason"] == ""
    assert psr.lookup(PANE).get("hold_reason") is None, "a cleared hold is REMOVED, not blanked"


def test_several_held_turns_are_counted_and_the_list_is_capped(chatdir, tmp_path):
    """The reason is a diagnostic line, not a second copy of the conversation: the count is
    exact, the named turns are capped, and a long prompt is elided."""
    path = bind(tmp_path)
    long_prompt = "please summarise " + ("the whole repository " * 10)
    recs = [meta()]
    for i in range(5):
        recs += [msg("user", f"{long_prompt} #{i}"), msg("assistant", f"reply {i}")]
    write_rollout(path, recs)
    tick2()

    reason = psr.lookup(PANE)["hold_reason"]
    assert reason.startswith("reply_held:5 settled turn(s) not written;")
    assert reason.count("reason=no_ledger_user_turn") == pc._HOLD_NAMED_MAX
    assert reason.endswith(f"and {5 - pc._HOLD_NAMED_MAX} more")
    assert "…" in reason, "a long prompt is elided, never quoted whole"
    assert len(reason) < 600


@pytest.fixture
def real_ptyd(monkeypatch, posix_tty):
    """ptyd's own app, in-process, under the real client — the one seam is ``ptyd_client._c``.
    Same harness as tests/test_ledger_consumer.py; it is here so THIS lane can pin the whole
    chain (a real submitted line → the real input ledger → the real consumer → this
    coordinator) rather than assert about a hand-written chat file."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pty_terminal"))
    from fastapi.testclient import TestClient

    from ptyd import daemon
    from ptyd import session as ptyd_session
    from observatory import ptyd_client

    monkeypatch.setattr(daemon, "KILL_CHILDREN_ON_EXIT", True)
    monkeypatch.setattr(ptyd_session, "DEFAULT_WRITE_DEADLINE", 2.0)
    monkeypatch.setattr(config, "PTYD_BASE", "http://127.0.0.1:1")   # never the live daemon
    for var in ("PTYD_BASE", "PTYD_PORT", "PTYD_HOST", "PTYD_MAX_SESSIONS",
                "OBSERVATORY_PORT", "WEB_PORT", "WEB_URL"):
        monkeypatch.delenv(var, raising=False)
    ptyd_client.reset()
    try:
        with TestClient(daemon.app) as client:
            monkeypatch.setattr(ptyd_client, "_c", lambda: client)
            spawned: list = []

            def spawn(argv, **kw):
                info = ptyd_client.spawn(argv, cwd="/tmp", **kw)
                spawned.append(info["id"])
                return info["id"]

            try:
                yield client, spawn
            finally:
                for sid in spawned:
                    client.delete(f"/sessions/{sid}", params={"force": 1})
    finally:
        daemon.manager.shutdown(kill_children=True)
        daemon.manager._sessions.clear()
        daemon.manager._loop = None
        ptyd_client.reset()
        sys.path.remove(str(Path(__file__).resolve().parents[2] / "pty_terminal"))


def test_the_live_mixed_submission_loses_a_codex_reply_and_now_SAYS_SO(chatdir, tmp_path,
                                                                      monkeypatch, real_ptyd):
    """END TO END, through the real input ledger and the real consumer — the live 2026-08-16
    03:50 repro on pane 5282398d8661, mechanised.

    A machine write left its text in the CLI's line editor without submitting it; the operator
    typed the rest and pressed Enter. ptyd commits ONE submitted line whose characters came from
    two human doors and marks it ``mixed``; the consumer quarantines it, so the chat gains no user
    turn for that prompt — while codex answers it perfectly well and records the reply. Before this
    card the coordinator held that reply and said nothing an operator could reach.
    """
    from chat_history import ledger_consumer
    from observatory import actions, holo_terminal

    client, spawn = real_ptyd
    sid = spawn(["/bin/cat"], label="codex")
    monkeypatch.setattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ("codex", "shell"))
    path = bind(tmp_path, pane_id=sid)

    # a clean turn first — the one that renders, and proves the lane is working
    actions.send_to_pane_by_id(sid, text="hi", source="observatory_sendbox", enter=True)
    # then the mixed submission: machine bytes with no Enter, the operator finishes the line
    actions.send_to_pane_by_id(sid, text="in one sentence, ")
    client.post(f"/sessions/{sid}/input",
                json={"data": "tell me about the sea\r", "source": "direct_terminal",
                      "atomic": False})
    events = client.get(f"/sessions/{sid}/input_log").json()["events"]
    assert events[-1]["mixed"] is True, "the harness must produce the measured mixed event"
    assert events[-1]["text"] == "in one sentence, tell me about the sea"

    ledger_consumer.consume_panes(holo_terminal.list_panes_rich())

    # codex's own record of that exchange — it received the merged prompt and answered it
    write_rollout(path, [
        meta(),
        msg("user", "hi"), msg("assistant", "Hi! What are we working on today?"),
        msg("user", "in one sentence, tell me about the sea"),
        msg("assistant", "The sea is a restless blue wilderness."),
    ])
    # the REAL pane row (the ledger consumer's own chat identity is keyed on it)
    pane = next(p for p in holo_terminal.list_panes_rich() if p["pane_id"] == sid)
    pc.tick([pane]); report = pc.tick([pane])

    text = chat_text(chatdir)
    assert "Hi! What are we working on today?" in text, "the clean turn still lands"
    assert "in one sentence, tell me about the sea" not in text, \
        "a mixed submission is not the operator's words and never becomes a user turn"
    assert "The sea is a restless blue wilderness." not in text, \
        "…so its reply stays held rather than attaching to somebody else's prompt"
    assert report[sid]["held_for_alignment"] == 1

    reason = psr.lookup(sid)["hold_reason"]
    assert reason.startswith("reply_held:1 settled turn(s) not written;")
    assert "reason=no_ledger_user_turn" in reason
    assert "in one sentence, tell me about the sea" in reason, \
        "the operator must be able to tell WHICH turn is missing"


def test_a_store_refused_write_is_held_with_a_visible_reason_too(chatdir, tmp_path, monkeypatch):
    """The OTHER silent path in this lane: an aligned, settled reply the store door refuses (the
    measured one is a full chat that could not roll). Nothing durable happened, so the cursor
    must not move — and the refusal must not be silent either."""
    path = bind(tmp_path)
    ledger_user("do the thing")
    write_rollout(path, [meta(), msg("user", "do the thing"), msg("assistant", "the answer")])
    real_append = store.append_provider_assistant_message
    monkeypatch.setattr(store, "append_provider_assistant_message",
                        lambda *a, **k: {"ok": True, "appended": False, "skipped": "size_cap"})
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 0
    reason = psr.lookup(PANE)["hold_reason"]
    assert "reason=store_refused:size_cap" in reason and "turn=0" in reason
    assert report[PANE]["hold_reason"] == reason

    monkeypatch.setattr(store, "append_provider_assistant_message", real_append)
    report = tick2()
    assert "the answer" in chat_text(chatdir), "the retry lands once the door reopens"
    assert report[PANE]["hold_reason"] == ""


# ------------------------------------------------------------------ fallback + format health

def test_a_session_meta_id_mismatch_falls_back_before_first_reply(chatdir, tmp_path):
    """codex's answer to claude's sessionId gate: the file's own session_meta.id must equal the
    bound id, every tick."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_rollout(path, [meta(session="019fffff-0000-7000-8000-ffffffffffff"),
                         msg("user", "hi"), msg("assistant", "MUST-NOT-STORE")])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"].startswith("session_id_mismatch")
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_a_rollout_without_session_meta_is_unreadable_shape(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("hi")
    write_rollout(path, [msg("user", "hi"), msg("assistant", "MUST-NOT-STORE")])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:session_meta"


def test_a_message_without_an_id_stops_writes_after_first_reply(chatdir, tmp_path):
    """codex's conversational identity is the message payload's own id (47/47 measured). If a
    self-update drops it, the lane stops rather than falling back to content-hash dedup — and
    what was written stays."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    good = [meta(), msg("user", "one"), msg("assistant", "kept reply"), msg("user", "two")]
    write_rollout(path, good)
    tick2()
    assert "kept reply" in chat_text(chatdir)
    drifted = msg("assistant", "post-drift reply")
    del drifted["payload"]["id"]               # the self-updated binary dropped the identifier
    write_rollout(path, good + [drifted])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"] == "required_identifier_missing:id"
    assert rec_["effective_source"] == "provider", "written turns remain the Conversation"
    assert "post-drift reply" not in chat_text(chatdir)


def test_unknown_payload_types_past_the_threshold_stop_writes(chatdir, tmp_path):
    """The format-drift gate, codex side: the extractor rotted once before when record shapes
    changed, so a flood of novel payload types freezes the lane instead of being parsed past."""
    path = bind(tmp_path, first_reply_written=True)
    records = [meta(), msg("user", "one"), msg("assistant", "r")]
    records += [{"timestamp": _ts(), "type": "response_item",
                 "payload": {"type": f"wormhole_frame_{i}", "id": _nid()}} for i in range(10)]
    write_rollout(path, records)
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("unknown_record_types")


def test_a_file_shrinking_under_the_cursor_stops_writes(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one")
    full = [meta(), msg("user", "one"),
            msg("assistant", "a perfectly fine reply, long enough to notice"),
            msg("user", "two")]
    write_rollout(path, full)
    tick2()
    assert "perfectly fine reply" in chat_text(chatdir)
    write_rollout(path, full[:2])
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "transcript_shrank_under_cursor" in rec_["health"]["diagnostic"]
    assert "perfectly fine reply" in chat_text(chatdir)


def test_a_malformed_MIDDLE_line_is_a_binding_failure(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("hi")
    good = [meta(), msg("user", "hi"), msg("assistant", "MUST-NOT-STORE")]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(good[0]) + "\n" + json.dumps(good[1]) + "\n{bad-json\n"
                    + json.dumps(good[2]) + "\n", encoding="utf-8")
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"].startswith("malformed_record_line:3")
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_invalid_utf8_in_a_complete_record_is_malformed_never_silently_consumed(chatdir, tmp_path):
    """Rework #1, the auditor's REPRO shape on the codex lane: the reader once opened the file
    with errors="replace", so a complete record holding raw byte FF parsed as U+FFFD with NO
    diagnostic — and FF vs FE at the same offset fingerprinted identically. The reader is
    byte-strict now: undecodable bytes in a complete line are malformed before any write."""
    path = bind(tmp_path)
    ledger_user("hi")
    blob = (json.dumps(meta()) + "\n" + json.dumps(msg("user", "hi")) + "\n").encode()
    blob += (b'{"timestamp":"2026-08-14T08:00:03.000Z","type":"response_item",'
             b'"payload":{"type":"message","role":"assistant","id":"bad-utf8",'
             b'"content":[{"type":"output_text","text":"\xff\xfe"}]}}' + b"\n")
    blob += (json.dumps(msg("assistant", "MUST-NOT-STORE")) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob)
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "malformed_record_line:3"
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_the_reader_rejects_both_sides_of_the_auditors_byte_swap(tmp_path):
    """The exact REPRO bytes: b'{"x":"\\xff"}' and b'{"x":"\\xfe"}' — neither may parse
    silently, and the consumed prefix of a rejected file is empty (nothing was consumed)."""
    probe = tmp_path / "probe.jsonl"
    for raw in (b'{"x":"\xff"}\n', b'{"x":"\xfe"}\n'):
        probe.write_bytes(raw)
        records, diag, consumed = pc._read_transcript(probe)
        assert records == [] and diag == "malformed_record_line:1"
        assert consumed == b"", "a rejected line consumed bytes"


def test_the_cursor_prefix_is_measured_in_RAW_BYTES(chatdir, tmp_path):
    """Multi-byte content makes the unit visible: the sealed prefix length must equal the
    file's BYTE count and its digest the bytes' sha1 — a character count would be smaller."""
    import hashlib
    path = bind(tmp_path)
    ledger_user("tell me a story")
    story = "Thé lïghthouse — a story with multi-byte characters " * 4
    # ensure_ascii=False: real rollout/claude JSONL carries raw UTF-8, not \uXXXX escapes —
    # which is exactly the content where a byte count and a character count diverge.
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                            for r in [meta(), msg("user", "tell me a story"),
                                      msg("assistant", story)]), encoding="utf-8")
    tick2()
    assert "Thé lïghthouse" in chat_text(chatdir)
    state = pc._load_state(PANE, SESSION)
    raw = path.read_bytes()
    assert state["prefix_kind"] == "bytes"
    assert state["prefix_len"] == len(raw)
    assert state["prefix_sha"] == hashlib.sha1(raw).hexdigest()
    assert len(raw) > len(raw.decode("utf-8")), "fixture sanity: bytes ≠ chars here"


def _legacy_cursor(chatdir, path):
    """Rewrite the pane's byte-sealed cursor into a PRE-REWORK one: the same seal measured in
    decoded CHARACTERS (the old unit), no prefix_kind marker."""
    state_file = next((chatdir / pc._STATE_DIR).glob("*.json"))
    state = json.loads(state_file.read_text(encoding="utf-8"))
    decoded = path.read_bytes().decode("utf-8")
    state["prefix_len"] = len(decoded)          # characters, as the pre-rework build counted
    state["prefix_sha"] = hashlib.sha1(decoded.encode("utf-8")).hexdigest()
    del state["prefix_kind"]
    state_file.write_text(json.dumps(state), encoding="utf-8")


def test_an_honest_legacy_cursor_validates_in_chars_then_converts_to_bytes(chatdir, tmp_path):
    """The upgrade path that must NOT false-stop: a correct pre-rework seal over an unchanged
    file validates in its own character unit, converts to a raw-byte seal, and the lane keeps
    writing."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_rollout(path, [meta(), msg("user", "hi"), msg("assistant", "képt reply")])
    tick2()
    assert "képt reply" in chat_text(chatdir)
    _legacy_cursor(chatdir, path)
    store._DEDUP_CACHE.clear()
    report = tick2()                             # validates in chars, converts, stays healthy
    assert "failed" not in report.get(PANE, {}), report
    state = pc._load_state(PANE, SESSION)
    assert state["prefix_kind"] == "bytes" and state["prefix_len"] == len(path.read_bytes())
    assert psr.lookup(PANE)["effective_source"] == "provider"
    assert "képt reply" in chat_text(chatdir)


def test_a_legacy_cursor_with_a_same_size_EXCLUDED_record_rewrite_health_stops(chatdir, tmp_path):
    """REWORK #2, the auditor's exact REPRO: a legacy seal must be VALIDATED before conversion
    — a same-size rewrite of an excluded tool record during the upgrade tick is covered by no
    per-group digest, so the prefix comparison is the only gate. It must fire."""
    path = bind(tmp_path)
    ledger_user("one")

    def session(command):
        return [meta(),
                msg("user", "one", rid="rid-prompt-1"),
                msg("assistant", "starting", rid="rid-asst-1"),
                call(command, rid="rid-call-1"),
                call_output("done", rid="rid-out-1"),
                msg("assistant", "finished", rid="rid-asst-2"),
                msg("user", "two", rid="rid-prompt-2")]
    write_rollout(path, session("AAAA"))
    tick2()
    assert "finished" in chat_text(chatdir)
    _legacy_cursor(chatdir, path)                # the upgrade: a character-measured seal
    size_before = path.stat().st_size
    write_rollout(path, session("BBBB"))         # same-size rewrite of the EXCLUDED tool args
    assert path.stat().st_size == size_before, "fixture sanity: the rewrite is byte-for-byte equal"
    before = json.loads(next((chatdir / pc._STATE_DIR).glob("*.json")).read_text(encoding="utf-8"))
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "transcript_rewritten_under_cursor"}
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "transcript_rewritten_under_cursor" in rec_["health"]["diagnostic"]
    assert rec_["effective_source"] == "provider", "written turns remain the Conversation"
    after = pc._load_state(PANE, SESSION)
    assert after["prefix_kind"] != "bytes" or after["prefix_len"] == before["prefix_len"], \
        "the rewrite was resealed as healthy — the fail-open window the auditor found"
    text = chat_text(chatdir)
    assert "finished" in text and "BBBB" not in text


def test_a_rewrite_of_an_EXCLUDED_record_still_health_stops(chatdir, tmp_path):
    """The consumed-prefix digest covers every parsed byte: an equal-size swap inside a tool
    call's arguments — never shown in the Conversation — is still a rewrite under the cursor."""
    path = bind(tmp_path)
    ledger_user("one")

    def session(command):
        return [meta(),
                msg("user", "one", rid="rid-prompt-1"),
                msg("assistant", "starting", rid="rid-asst-1"),
                call(command, rid="rid-call-1"),
                call_output("done", rid="rid-out-1"),
                msg("assistant", "finished", rid="rid-asst-2"),
                msg("user", "two", rid="rid-prompt-2")]
    write_rollout(path, session("AAAA"))
    tick2()
    assert "finished" in chat_text(chatdir)
    size_before = path.stat().st_size
    write_rollout(path, session("BBBB"))
    assert path.stat().st_size == size_before, "fixture sanity: byte-for-byte equal"
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert "transcript_rewritten_under_cursor" in rec_["health"]["diagnostic"]
    assert "BBBB" not in chat_text(chatdir)


# --------------------------------------------------------------------- discovery: fd primary

def test_fd_discovery_binds_the_one_held_rollout_durably(chatdir, tmp_path, monkeypatch):
    """THE PRIMARY PATH: the pane's codex process tree holds exactly one rollout open — that is
    the pane's transcript, recorded durably, and the lane reads it from the next tick."""
    bind_pending()
    path = rollout_path(tmp_path)
    write_rollout(path, [meta(), msg("user", "hi"), msg("assistant", "hello there")])
    ledger_user("hi")
    monkeypatch.setattr(pa, "codex_session_fds", lambda pid: {"rollouts": [str(path)], "lock_sids": [SESSION]})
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
    assert "[provider_codex#0]" in text


def test_fd_discovery_waits_while_nothing_is_held(chatdir, tmp_path, monkeypatch):
    """Zero open rollouts is a REAL STATE (this box has a codex process holding none), not a
    verdict: before the timeout the pane simply waits, screen-demoted, nothing fallen back."""
    bind_pending()
    monkeypatch.setattr(pa, "codex_session_fds", lambda pid: {"rollouts": [], "lock_sids": []})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_evidence_held_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider"
    assert rec_["transcript_path"] == ""


def test_fd_discovery_waits_when_proc_is_unreadable(chatdir, tmp_path, monkeypatch):
    bind_pending()
    monkeypatch.setattr(pa, "codex_session_fds", lambda pid: None)
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "proc_unreadable"}
    assert psr.lookup(PANE)["effective_source"] == "provider"


def test_fd_ambiguity_is_separated_by_the_ledger_or_refused(chatdir, tmp_path, monkeypatch):
    """Two rollouts held in ONE tree: never guess — the ledger prompt binder gets exactly those
    two candidates. Separable → bound (via fd+ledger). A genuine tie → permanent visible screen."""
    # separable: the ledger's sends match only one of the held files
    bind_pending()
    a = rollout_path(tmp_path, "019fffff-0000-7000-8000-0000000000a1")
    b = rollout_path(tmp_path, "019fffff-0000-7000-8000-0000000000b2")
    write_rollout(a, [meta("019fffff-0000-7000-8000-0000000000a1"),
                      msg("user", "hi"), msg("user", "tell me a story")])
    write_rollout(b, [meta("019fffff-0000-7000-8000-0000000000b2"), msg("user", "hi")])
    monkeypatch.setattr(pa, "codex_session_fds", lambda pid: {"rollouts": [str(a), str(b)], "lock_sids": []})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi", "tell me a story"),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd+ledger"}
    assert psr.lookup(PANE)["session_uuid"] == "019fffff-0000-7000-8000-0000000000a1"

    # a genuine tie — this system's own `hi` protocol, twice — is REFUSED, visibly
    bind_pending("p2c0de5f00d155")
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",), since=1718524530.0))
    report = pc.tick([_pane("p2c0de5f00d155")])
    assert report["p2c0de5f00d155"] == {"failed": "fd_discovery_ambiguous:ambiguous"}
    rec2 = psr.lookup("p2c0de5f00d155")
    assert rec2["effective_source"] == "screen"
    assert rec2["fallback_reason"] == "fd_discovery_ambiguous:ambiguous"
    assert rec2["requested_source"] == "provider"


def test_ledger_fallback_binds_at_the_timeout_when_fds_stay_empty(chatdir, tmp_path, monkeypatch):
    """THE FALLBACK PATH: fd enumeration kept finding nothing for the whole bind window, so the
    ledger binder decides over rollouts written inside this pane's lifetime."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")       # ancient: past the bind timeout
    path = rollout_path(tmp_path)
    write_rollout(path, [meta(), msg("user", "a quite distinctive typed prompt"),
                         msg("assistant", "bound late, honestly")])
    ledger_user("a quite distinctive typed prompt")
    monkeypatch.setattr(pa, "codex_session_fds", lambda pid: {"rollouts": [], "lock_sids": []})
    monkeypatch.setattr(pa, "_windowed_rollout_candidates", lambda since: [str(path)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(
                            sends=("a quite distinctive typed prompt",), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "ledger"}
    assert psr.lookup(PANE)["session_uuid"] == SESSION


def test_ledger_fallback_refuses_a_tie_and_never_picks_the_newest(chatdir, tmp_path, monkeypatch):
    """AMBIGUOUS at the timeout is a PERMANENT, VISIBLE screen fallback — the binder's measured
    refusal, not a guess at the most recent file."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    a = rollout_path(tmp_path, "019fffff-0000-7000-8000-0000000000a1")
    b = rollout_path(tmp_path, "019fffff-0000-7000-8000-0000000000b2")
    for p, sid in ((a, "019fffff-0000-7000-8000-0000000000a1"),
                   (b, "019fffff-0000-7000-8000-0000000000b2")):
        write_rollout(p, [meta(sid), msg("user", "hi")])
    monkeypatch.setattr(pa, "codex_session_fds", lambda pid: {"rollouts": [], "lock_sids": []})
    monkeypatch.setattr(pa, "_windowed_rollout_candidates", lambda since: [str(a), str(b)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "ledger_bind:ambiguous"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "ledger_bind:ambiguous"
    assert rec_["session_uuid"] == "" and rec_["transcript_path"] == "", "nothing was guessed"


def test_a_pane_never_typed_into_stays_pending_past_the_old_spawn_timeout(chatdir, tmp_path, monkeypatch):
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    monkeypatch.setattr(pa, "codex_session_fds", lambda pid: {"rollouts": [], "lock_sids": []})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_evidence_held_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider" and rec_["binding_pending_reason"]


def test_two_codex_panes_in_one_cwd_bind_their_OWN_files(chatdir, tmp_path, monkeypatch):
    """The cwd-collision case the whole binding design exists for: two live codex panes, one
    directory. Each pane's OWN process tree holds its OWN rollout — per-pane fd discovery
    resolves them where prompts could not."""
    bind_pending("paneA00c0de501")
    bind_pending("paneB00c0de502")
    pa_path = rollout_path(tmp_path, "019fffff-0000-7000-8000-0000000000a1")
    pb_path = rollout_path(tmp_path, "019fffff-0000-7000-8000-0000000000b2")
    write_rollout(pa_path, [meta("019fffff-0000-7000-8000-0000000000a1"),
                            msg("user", "hi"), msg("assistant", "reply for A")])
    write_rollout(pb_path, [meta("019fffff-0000-7000-8000-0000000000b2"),
                            msg("user", "hi"), msg("assistant", "reply for B")])
    ledger_user("hi", "paneA00c0de501", pid=101); ledger_user("hi", "paneB00c0de502", pid=202)
    by_pid = {101: {"rollouts": [str(pa_path)], "lock_sids": ["019fffff-0000-7000-8000-0000000000a1"]},
              202: {"rollouts": [str(pb_path)], "lock_sids": ["019fffff-0000-7000-8000-0000000000b2"]}}
    monkeypatch.setattr(pa, "codex_session_fds", lambda pid: by_pid[pid])
    panes = [_pane("paneA00c0de501", pid=101), _pane("paneB00c0de502", pid=202)]
    report = pc.tick(panes)
    assert report["paneA00c0de501"] == {"bound": "fd"}
    assert report["paneB00c0de502"] == {"bound": "fd"}
    assert psr.lookup("paneA00c0de501")["session_uuid"].endswith("a1")
    assert psr.lookup("paneB00c0de502")["session_uuid"].endswith("b2")
    pc.tick(panes); pc.tick(panes)
    texts = {f.read_text(encoding="utf-8") for f in chatdir.glob("*.md")}
    joined = "\n".join(texts)
    assert "reply for A" in joined and "reply for B" in joined
    for t in texts:
        assert not ("reply for A" in t and "reply for B" in t), "a pane read the other's rollout"


def test_restart_reattach_reverification_only_condemns_positive_evidence(chatdir, tmp_path, monkeypatch):
    """The bound session is re-verified against the pane's advertised fds once per coordinator
    process. A non-empty advertised set that EXCLUDES the recorded session id is a verdict; an
    empty set (a real state on this box) is not."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_rollout(path, [meta(), msg("user", "hi"), msg("assistant", "the reply")])
    # positive mismatch: the pane holds a DIFFERENT session's rollout — the recorded one is dead
    other = rollout_path(tmp_path, "019fffff-0000-7000-8000-0000000000b2")
    monkeypatch.setattr(pa, "codex_session_fds",
                        lambda pid: {"rollouts": [str(other)], "lock_sids": []})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "bound_transcript_not_held_by_pane"}
    assert psr.lookup(PANE)["effective_source"] == "screen"
    assert "the reply" not in chat_text(chatdir)


def test_restart_reattach_tolerates_an_empty_held_set(chatdir, tmp_path, monkeypatch):
    path = bind(tmp_path)
    ledger_user("hi")
    write_rollout(path, [meta(), msg("user", "hi"), msg("assistant", "still written")])
    monkeypatch.setattr(pa, "codex_session_fds", lambda pid: {"rollouts": [], "lock_sids": []})
    tick2()
    assert "still written" in chat_text(chatdir)
    assert psr.lookup(PANE)["effective_source"] == "provider"


# ------------------------------------------------------------- the /proc enumerator, for real

def test_codex_session_fds_walks_the_real_proc_tree(tmp_path):
    """No mocks: this very process holds a rollout-shaped and a lock-shaped tmp file open; the
    enumerator must find BOTH through the real /proc, and only while paths match the declared
    shapes."""
    real = rollout_path(tmp_path)
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_text("{}\n", encoding="utf-8")
    lock = tmp_path / ".codex" / "thread-writer-locks" / f"{SESSION}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("", encoding="utf-8")
    other = tmp_path / "not-a-rollout.jsonl"
    other.write_text("{}\n", encoding="utf-8")
    with open(real, "r", encoding="utf-8") as held, open(lock, encoding="utf-8") as held_lock, \
            open(other, "r", encoding="utf-8") as noise:
        found = pa.codex_session_fds(os.getpid())
        assert found == {"rollouts": [str(real)], "lock_sids": [SESSION]}, found
    assert pa.codex_session_fds(None) is None
    assert pa.codex_session_fds("not-a-pid") is None


def test_held_session_ids_unions_both_shapes(monkeypatch):
    monkeypatch.setattr(pa, "codex_session_fds",
                        lambda pid: {"rollouts": ["/home/x/.codex/sessions/2026/08/14/"
                                                  "rollout-2026-08-14T08-00-00-"
                                                  "019fffff-0000-7000-8000-0000000000cc.jsonl"],
                                     "lock_sids": [SESSION]})
    assert pa.held_session_ids({"pid": 1}) == {SESSION,
                                               "019fffff-0000-7000-8000-0000000000cc"}
    monkeypatch.setattr(pa, "codex_session_fds", lambda pid: None)
    assert pa.held_session_ids({"pid": 1}) is None


def test_the_lock_names_the_session_before_the_rollout_exists(chatdir, tmp_path, monkeypatch):
    """The 0.147.0 shape the live proof found: from spawn to first exchange the pane holds ONLY
    its thread-writer lock. Discovery waits (honestly named), then binds the moment the file
    exists — the lock's name and the file's own meta must agree."""
    bind_pending()
    monkeypatch.setattr(pa, "codex_session_fds",
                        lambda pid: {"rollouts": [], "lock_sids": [SESSION]})
    monkeypatch.setattr(pa, "_rollout_path_for_sid", lambda sid: None)
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "rollout_not_written_yet"}
    assert psr.lookup(PANE)["effective_source"] == "provider", "waiting, never guessed"
    # the first exchange lands: the file appears, the meta confirms the lock's name
    path = rollout_path(tmp_path)
    ledger_user("hi")
    write_rollout(path, [meta(), msg("user", "hi"), msg("assistant", "hello")])
    monkeypatch.setattr(pa, "_rollout_path_for_sid",
                        lambda sid: str(path) if sid == SESSION else None)
    monkeypatch.setattr(pa, "codex_session_fds",
                        lambda pid: {"rollouts": [str(path)], "lock_sids": [SESSION]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd"}
    assert psr.lookup(PANE)["session_uuid"] == SESSION
    tick2()
    assert "hello" in chat_text(chatdir)


def test_a_lock_disagreeing_with_the_rollout_meta_is_refused(chatdir, tmp_path, monkeypatch):
    """Positive contradictory fd evidence — the held rollout's meta says one session, the held
    lock names another — is a visible permanent fallback, never an averaged guess."""
    bind_pending()
    path = rollout_path(tmp_path)
    write_rollout(path, [meta(), msg("user", "hi")])
    monkeypatch.setattr(pa, "codex_session_fds",
                        lambda pid: {"rollouts": [str(path)],
                                     "lock_sids": ["019fffff-0000-7000-8000-0000000000b2"]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "fd_discovery_conflict:rollout_meta_vs_lock"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "fd_discovery_conflict:rollout_meta_vs_lock"


def test_rollout_session_id_reads_the_first_meta(tmp_path):
    path = rollout_path(tmp_path)
    write_rollout(path, [meta(), msg("user", "hi")])
    assert pa.rollout_session_id(str(path)) == SESSION
    empty = tmp_path / ".codex" / "sessions" / "2026" / "08" / "14" / "rollout-x-empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert pa.rollout_session_id(str(empty)) is None


# ----------------------------------------------------------------------- the pure record seam

def test_tail_settle_shape_matches_the_wire_stream():
    """Measured on 0.147.0: a completed turn ENDS on the assistant message; mid-tool the file
    ends on the call/output; a fresh prompt ends on it."""
    assert pa.tail_ends_on_text_codex([meta(), msg("user", "hi")]) is False
    assert pa.tail_ends_on_text_codex(
        [meta(), msg("user", "hi"), msg("assistant", "answer")]) is True
    assert pa.tail_ends_on_text_codex(
        [meta(), msg("user", "hi"), msg("assistant", "Starting."), call("ls")]) is False
    assert pa.tail_ends_on_text_codex(
        [meta(), msg("user", "hi"), call("ls"), call_output("x")]) is False
    # an injection after the reply does not unsettle the finished turn
    assert pa.tail_ends_on_text_codex(
        [meta(), msg("user", "hi"), msg("assistant", "answer"),
         msg("user", "<turn_aborted>interrupted</turn_aborted>")]) is True


def test_usable_prompt_unwraps_strips_and_drops_the_measured_heads():
    assert pa._usable_prompt("<environment_context><cwd>/x</cwd></environment_context>") == ""
    assert pa._usable_prompt("<user_instructions>do not</user_instructions>") == ""
    assert pa._usable_prompt("# AGENTS.md instructions for /x\n<INSTRUCTIONS>y</INSTRUCTIONS>") == ""
    assert pa._usable_prompt("<image>\n</image> the typed words") == "the typed words"
    wrapped = "# Context from my IDE setup:\nopen files\n## My request for Codex:\nthe real ask"
    assert pa._usable_prompt(wrapped) == "the real ask"
    assert pa._usable_prompt("plain words") == "plain words"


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


def test_codex_spawn_under_provider_records_a_pending_binding_and_changes_NO_argv(settings, spawns):
    """codex has no mint flag: the spawn argv is byte-for-byte today's, and the pane's record is
    a PENDING provider binding the coordinator's discovery branch resolves after spawn."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r = actions.spawn_agent_pane("codex")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("codex"), "no flag appended — none exists to append"
    rec = psr.lookup(r["pane_id"])
    assert rec is not None, "codex is governed by the setting now"
    assert rec["cli"] == "codex"
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "provider"
    assert rec["session_uuid"] == "" and rec["transcript_path"] == "", "bound AFTER spawn"
    assert rec["binding"] == "pending"
    assert psr.provider_panes()[r["pane_id"]], "screen-demoted from spawn, like claude"


def test_codex_spawn_under_screen_stays_byte_for_byte_today(settings, spawns):
    r = actions.spawn_agent_pane("codex")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("codex")
    assert psr.lookup(r["pane_id"]) is None


def test_a_codex_resume_spawn_is_out_of_scope_and_says_so(settings, spawns, monkeypatch):
    """`codex resume`/`fork` owns the session identity — claude's identity-flag rule on codex's
    subcommand vocabulary: no provider record worth reading, permanent visible screen."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    base = config.agent_argv("codex")
    monkeypatch.setattr(config, "agent_argv",
                        lambda agent: [*base, "resume", "--last"] if agent == "codex" else base)
    r = actions.spawn_agent_pane("codex")
    rec = psr.lookup(r["pane_id"])
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "screen"
    assert "spawn_argv_carries_identity_flag" in rec["fallback_reason"]
    assert "resume" in rec["fallback_reason"]
    assert not psr.provider_panes()


def test_a_running_codex_pane_keeps_its_source_when_the_setting_flips(settings, spawns):
    r_screen = actions.spawn_agent_pane("codex")
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r_provider = actions.spawn_agent_pane("codex")
    settings.save({"chat_history": {"transcript_source": "screen"}})
    r_screen2 = actions.spawn_agent_pane("codex")
    assert psr.lookup(r_screen["pane_id"]) is None
    assert psr.lookup(r_screen2["pane_id"]) is None
    assert psr.lookup(r_provider["pane_id"])["effective_source"] == "provider"
