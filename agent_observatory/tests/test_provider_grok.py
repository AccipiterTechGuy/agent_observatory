"""The grok provider lane — the 2026-08-14 gated card, over SYNTHETIC grok chat JSONL.

FIXTURES, NOT REAL FILES. Record shapes follow the real 0.2.103 chat_history stream, every one
measured over ALL 132 corpus files for this card's Phase-0 gate: `user` records carry a parts
LIST `content` (a `{type, text}` part, optionally a `{type, url}` attachment beside it) plus
`prompt_index` (the operator-prompt ordinal — exactly 0..n-1 over its carriers in EVERY file)
or `synthetic_reason` (system_reminder / project_instructions / task_completed — the last ALSO
carries prompt_index, 21 measured) or neither (`<user_info>` scaffolding, 113 measured, zero
surviving the boilerplate filter); `assistant` records carry a str `content` plus FLAT
`tool_calls` (`{id, name, arguments}` — id AND name non-empty on 4,587/4,587); `reasoning`
carries `id`/`status`/`summary`/`encrypted_content` — the ONLY encrypted field in the corpus
(zero exceptions — the encrypted quarter the gate names); `tool_result` carries
`tool_call_id`; `system` is grok's one-per-file preamble; `backend_tool_call` is provider-side
search. NO record carries a session id, a uuid, or a timestamp. Every byte of CONTENT here is
invented — operator transcripts stay out of Git history entirely, by standing rule.

THE ENCRYPTED QUARTER IS WHY THE CARD IS GATED. The exclusion is BY TYPE — `reasoning` has
been in `vendor_turns.HIDDEN_KINDS` since vendor step 6 — pinned here at the parser, the
grouper, and the durable Conversation, encrypted-body AND plaintext-summary dialects alike.

THE ORDINAL IS THE OTHER HALF. `prompt_index` makes ledger alignment ordinal-CHECKED: a broken
sequence is a health stop, and group seq == grok's own ordinal by construction.

THE QUOTING TEST IS THE THIRD HALF (same as the four earlier lanes): a reply whose prose
QUOTES a grok tool row and a real `tool_calls`/`tool_result` record are the same text to a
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
from chat_history import vendor_grok
from chat_history import vendor_ingest
from chat_history import vendor_turns


SESSION = "019ff50c-cea1-7c72-a984-00f164784f86"          # uuidv7-shaped, like the corpus
PANE = "gk3nf00d154aa"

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
            "runtime": "grok", "command": "grok", "cwd": "/tmp/x"}


def _nid() -> str:
    _CTR["n"] += 1
    return f"uuid-{_CTR['n']:04d}"


def wrap(text: str) -> str:
    """The `<user_query>` transport wrap — 388 of 858 measured openers ride it, and the
    boilerplate filter's unwrap is what makes the stored prompt equal to the ledger's send."""
    return f"<user_query>\n{text}\n</user_query>"


def user_rec(text, pi, *, synthetic=None, interrupt=None):
    """One grok user record — the measured envelope: parts-list content; `prompt_index` on
    operator prompts (and on task_completed machine turns); `synthetic_reason` on machine
    traffic; `prior_turn_interrupt` on an Esc-interrupting real prompt."""
    out = {"type": "user",
           "content": ([{"type": "text", "text": text}] if text is not None else
                       [{"type": "url", "url": "https://example.invalid/img.png"}])}
    if pi is not None:
        out["prompt_index"] = pi
    if synthetic:
        out["synthetic_reason"] = synthetic
    if interrupt:
        out["prior_turn_interrupt"] = interrupt
    return out


def assistant_rec(text, *, calls=()):
    """One grok assistant record — str content plus FLAT tool_calls ({id, name, arguments}
    with arguments a JSON STRING, measured)."""
    out = {"type": "assistant", "content": text, "model_id": "grok-4.5",
           "model_fingerprint": "fp-1", "reasoning_effort": "high",
           "tool_calls": [{"id": f"call-{_nid()}", "name": name,
                           "arguments": json.dumps(args)}
                          for name, args in calls]}
    return out


def reasoning_rec(summary="SECRET-REASONING-SUMMARY", *, dialect=None):
    """The encrypted quarter: id/status/summary/encrypted_content. `dialect="tco_"` is the
    no-summary shape (164 measured) — encrypted and summary-less both."""
    out = {"type": "reasoning", "id": f"rs_{_nid()}", "status": "completed",
           "encrypted_content": "ENCRYPTED-BLOB-SECRET"}
    if dialect == "tco_":
        out["summary"] = []
    else:
        out["summary"] = [{"type": "text", "text": summary}]
    return out


def tool_result_rec(call_id="call-x"):
    return {"type": "tool_result", "tool_call_id": call_id, "content": "SECRET-TOOL-OUTPUT"}


def system_rec():
    """grok's own preamble — exactly one per file (132/132 measured)."""
    return {"type": "system", "content": "You are Grok — the system prompt scaffolding."}


def backend_tool_call_rec():
    return {"type": "backend_tool_call", "kind": {"tool_type": "web_search"}}


def session_dir(tmp_path: Path, session=SESSION) -> Path:
    return tmp_path / ".grok" / "sessions" / "%2Ftmp%2Fx" / session


def chat_path(tmp_path: Path, session=SESSION) -> Path:
    return session_dir(tmp_path, session) / "chat_history.jsonl"


def write_chat(path: Path, records, *, events=True) -> None:
    """Write the chat file AND its sibling events.jsonl — the bind-time corroboration axis
    (turn_started.session_id == the directory name, 123/123 with zero mismatches measured;
    `events=False` is the pre-first-turn shape, 9 measured)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    if events:
        sid = path.parent.name
        (path.parent / "events.jsonl").write_text(
            json.dumps({"ts": "2026-08-14T10:00:00.000Z", "type": "turn_started",
                        "turn_number": 1, "model_id": "grok-4.5", "session_id": sid,
                        "schema_version": "1.0"}) + "\n", encoding="utf-8")


def bind(tmp_path, pane_id=PANE, session=SESSION, first_reply_written=False) -> Path:
    """A BOUND grok provider pane record (post-discovery state) pointing at a tmp chat."""
    path = chat_path(tmp_path, session)
    psr.record_spawn(pane_id, {
        "cli": "grok", "session_uuid": session, "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "fd",
        "cwd": "/tmp/x", "transcript_path": str(path),
        "minted_at": "2026-08-14T10:00:00+03:00",
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": first_reply_written,
    })
    return path


def bind_pending(pane_id=PANE, *, minted_at="2099-01-01T00:00:00+03:00") -> None:
    """An UNBOUND grok provider pane record (as plan_spawn writes it at spawn)."""
    psr.record_spawn(pane_id, {
        "cli": "grok", "session_uuid": "", "requested_source": "provider",
        "effective_source": "provider", "fallback_reason": "", "binding": "pending",
        "cwd": "/tmp/x", "transcript_path": "",
        "minted_at": minted_at,
        "health": {"stopped": False, "diagnostic": ""},
        "first_reply_written": False,
    })


def tick2(panes=None, **kw):
    pc.tick(panes or [_pane()], **kw)
    return pc.tick(panes or [_pane()], **kw)


def ledger_user(text, pane_id=PANE, pid=4242, source="observatory_sendbox"):
    """One ledger-owned user turn. ``source`` is the ingress DOOR — the two the ledger records
    are `observatory_sendbox` (the observatory's send box) and `direct_terminal` (typed into
    the pane); the card's sequence is driven through BOTH."""
    _SEQ["n"] += 1
    out = store.append_user_message(_pane(pane_id, pid=pid), text,
                                    source=source, input_seq=_SEQ["n"])
    assert out.get("appended") is True, out
    return out


def chat_text(chatdir) -> str:
    files = sorted(chatdir.glob("*.md"))
    return files[0].read_text(encoding="utf-8") if files else ""


# ------------------------------------------------------------------- THE ENCRYPTED QUARTER

def test_the_reasoning_exclusion_is_pinned_at_the_parser_and_the_lane(chatdir, tmp_path):
    """THE GATE'S HEADLINE. (a) `reasoning` is in `vendor_turns.HIDDEN_KINDS` and the vendor
    parser marks it hidden — the summary-as-prose defect (qwen's 331 thought parts) is
    impossible while both hold; (b) end to end through the lane: reasoning records — summary
    AND summary-less `tco_` dialect — contribute ZERO bytes, encrypted body or plaintext
    summary alike, and the assistant reply lands whole."""
    assert "reasoning" in vendor_turns.HIDDEN_KINDS, "grok's own word fell out of the hidden set"
    turns = vendor_grok.turns([reasoning_rec("SECRET-SUMMARY"), reasoning_rec(dialect="tco_")])
    kinds = {(t.owner, t.kind, t.hidden) for t in turns}
    assert (vendor_turns.ASSISTANT, "reasoning", True) in kinds
    # the tco_ dialect (no plaintext at all) is the vendor parser's VISIBLE census marker —
    # owned UNKNOWN with kind `encrypted` and EMPTY text: never conversation (the owner is
    # not USER/ASSISTANT), never dropped silently either
    assert (vendor_grok.UNKNOWN, "encrypted", False) in kinds
    assert not vendor_turns.conversation(turns), "neither dialect is conversation"
    path = bind(tmp_path)
    ledger_user("hi")
    write_chat(path, [
        system_rec(),
        user_rec(wrap("hi"), 0),
        reasoning_rec("The user greeted me — I should greet back. SECRET-SUMMARY"),
        reasoning_rec(dialect="tco_"),
        assistant_rec("Hi! How can I help you today?"),
    ])
    tick2()
    text = chat_text(chatdir)
    assert "Hi! How can I help you today?" in text
    assert "SECRET-SUMMARY" not in text, "a reasoning summary rendered as assistant prose"
    assert "ENCRYPTED-BLOB-SECRET" not in text, "an encrypted body leaked"
    assert text.count("- assistant") == 1


def test_quoted_tool_rows_survive_and_real_tool_records_never_appear(chatdir, tmp_path):
    """(a) prose QUOTING a grok tool row is kept verbatim; (b) the real flat `tool_calls`,
    the `tool_result` and the provider-side `backend_tool_call` contribute NOTHING — the two
    directions the screen lane cannot tell apart."""
    quoted = ("Your screen shows my call as a row like\n"
              "● write(/tmp/x/notes.txt)\n"
              "and its result as\n"
              "  ✓ wrote 3 lines\n"
              "— both are prose here, and my parser must keep them.")
    path = bind(tmp_path)
    ledger_user("explain the screen ambiguity")
    call = assistant_rec(quoted, calls=[("write", {"file_path": "/tmp/x/notes.txt"})])
    write_chat(path, [
        user_rec(wrap("explain the screen ambiguity"), 0),
        reasoning_rec("SECRET-THINK"),
        call,
        tool_result_rec(call["tool_calls"][0]["id"]),
        backend_tool_call_rec(),
        assistant_rec("Done — that is the whole trick."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert "● write(/tmp/x/notes.txt)" in text, "quoted prose was eaten"
    assert "✓ wrote 3 lines" in text
    assert "Done — that is the whole trick." in text
    assert "SECRET-TOOL-OUTPUT" not in text       # the real tool result record
    assert "SECRET-THINK" not in text             # the hidden kind
    assert "tool_calls" not in text               # the real call's envelope
    assert "web_search" not in text               # the provider-side call


# ------------------------------------------------------------------------------ turn grouping

def test_a_multi_record_reply_groups_to_ONE_reply_in_stream_order(chatdir, tmp_path):
    """One prompt, a reply spanning THREE assistant records (narration → tool → narration)
    with reasoning and tool_result records interleaved — ONE logical reply, visible texts in
    stream order."""
    path = bind(tmp_path)
    ledger_user("tell me a story")
    call = assistant_rec("", calls=[("read_file", {"file_path": "/tmp/x/notes.txt"})])
    write_chat(path, [
        user_rec(wrap("tell me a story"), 0),
        reasoning_rec("SECRET-THINK-1"),
        assistant_rec("Part one."),
        call,
        tool_result_rec(call["tool_calls"][0]["id"]),
        reasoning_rec("SECRET-THINK-2"),
        assistant_rec("Part two."),
        assistant_rec("Part three."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "one prompt = ONE logical reply"
    body = text.split("- assistant", 1)[1]
    assert body.index("Part one.") < body.index("Part two.") < body.index("Part three.")
    assert "SECRET-THINK" not in text and "SECRET-TOOL-OUTPUT" not in text


def test_ordinal_less_synthetic_records_neither_open_nor_break_a_turn(chatdir, tmp_path):
    """grok's UNNUMBERED machine traffic (system_reminder / project_instructions — 358
    measured, no prompt_index) opens NO group and breaks NONE: 287 measured sit between two
    user records and 38 have assistant text after them INSIDE the open turn. The reply must
    land whole across the injection."""
    path = bind(tmp_path)
    ledger_user("the question")
    write_chat(path, [
        user_rec(wrap("the question"), 0),
        user_rec("<system-reminder>SECRET-REMINDER-1</system-reminder>", None,
                 synthetic="system_reminder"),
        assistant_rec("First half."),
        user_rec("project instructions blob SECRET-INSTRUCTIONS", None,
                 synthetic="project_instructions"),
        user_rec("<system-reminder>SECRET-REMINDER-2</system-reminder>", None,
                 synthetic="system_reminder"),
        assistant_rec("Second half."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "the reminders must not split the reply"
    body = text.split("- assistant", 1)[1]
    assert body.index("First half.") < body.index("Second half.")
    assert "SECRET-REMINDER" not in text and "SECRET-INSTRUCTIONS" not in text
    assert "[provider_grok#0]" in text


def test_a_numbered_machine_turn_opens_a_WRAPPER_group(chatdir, tmp_path):
    """task_completed carries prompt_index (21 measured) — grok numbered the turn, so its
    reply is a REAL boundary that must not attach to either operator turn, is never aligned
    and never written, and CONSUMES ITS ORDINAL (seq == prompt_index by construction)."""
    path = bind(tmp_path)
    ledger_user("first question"); ledger_user("second question")
    write_chat(path, [
        user_rec(wrap("first question"), 0),
        assistant_rec("First answer."),
        user_rec("<system-reminder>Background task done. SECRET-TASK</system-reminder>", 1,
                 synthetic="task_completed"),
        assistant_rec("SECRET-MACHINE-REPLY"),
        user_rec(wrap("second question"), 2),
        assistant_rec("Second answer."),
    ])
    report = tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 2, "the machine turn must not join either reply"
    assert "First answer." in text and "Second answer." in text
    assert "SECRET-MACHINE-REPLY" not in text and "SECRET-TASK" not in text
    assert report[PANE]["held_for_alignment"] == 0
    assert text.count("- user") == 2, "exactly the ledger's user turns"
    assert "[provider_grok#0]" in text and "[provider_grok#2]" in text, \
        "the machine turn took seq 1 (grok's own ordinal) but was never written"


def test_user_info_scaffolding_opens_nothing(chatdir, tmp_path):
    """The 113 measured user records with NEITHER prompt_index NOR synthetic_reason are
    `<user_info>`/`<git_status>` scaffolding — zero survive the boilerplate filter. They open
    no group and align to nothing."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_chat(path, [
        user_rec("<user_info>\nOS Version: linux\nShell: /bin/bash\n</user_info>\n\n"
                 "<git_status>…</git_status>\n", None),
        user_rec(wrap("hi"), 0),
        assistant_rec("Hello."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert "Hello." in text
    assert "user_info" not in text and "git_status" not in text
    assert text.count("- assistant") == 1


def test_a_wrapper_text_on_a_numbered_record_is_excluded(chatdir, tmp_path):
    """A prompt_index record whose TEXT is one of our wrappers (a numbered system-reminder —
    the ordinal door passes, the text filter refuses) opens a wrapper group: a real
    boundary, never aligned, never written."""
    path = bind(tmp_path)
    ledger_user("the real question")
    write_chat(path, [
        user_rec("<system-reminder>SECRET-WRAPPER</system-reminder>", 0),
        assistant_rec("SECRET-WRAPPER-REPLY"),
        user_rec(wrap("the real question"), 1),
        assistant_rec("The real answer."),
    ])
    report = tick2()
    text = chat_text(chatdir)
    assert "The real answer." in text
    assert report[PANE]["held_for_alignment"] == 0
    assert "SECRET-WRAPPER" not in text
    assert text.count("- assistant") == 1
    assert "[provider_grok#1]" in text, "the wrapper took seq 0 (grok numbered it)"


def test_an_interrupting_prompt_is_a_normal_group(chatdir, tmp_path):
    """`prior_turn_interrupt` (12 measured: mid_turn_abort / permission_cancelled) rides a
    NON-synthetic prompt_index record — the operator Esc-interrupted and typed again. The
    interrupted turn's partial is a reply the operator saw; the new prompt is an ordinary
    group."""
    path = bind(tmp_path)
    ledger_user("first try"); ledger_user("second try")
    write_chat(path, [
        user_rec(wrap("first try"), 0),
        assistant_rec("Half an answer, then Esc."),
        user_rec(wrap("second try"), 1, interrupt="mid_turn_abort"),
        assistant_rec("Second answer, whole."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert "Half an answer, then Esc." in text
    assert "Second answer, whole." in text
    assert text.count("- assistant") == 2
    assert "[provider_grok#0]" in text and "[provider_grok#1]" in text


def test_repeated_identical_replies_are_BOTH_stored(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("say ok"); ledger_user("say it again")
    write_chat(path, [
        user_rec(wrap("say ok"), 0),
        assistant_rec("OK, done."),
        user_rec(wrap("say it again"), 1),
        assistant_rec("OK, done."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert text.count("OK, done.") == 2
    assert text.count("- assistant") == 2
    assert "[provider_grok#0]" in text and "[provider_grok#1]" in text, "grok's own provenance"


def test_the_full_reply_lands_byte_exactly(chatdir, tmp_path):
    """A long reply (the lighthouse-story class the live proof drives, and the screen lane's
    known grok defect — a story truncated at the HEAD) lands WHOLE: head AND tail."""
    path = bind(tmp_path)
    ledger_user("tell me a long story about a lighthouse")
    head = "STORY-HEAD the keeper climbed the spiral stairs."
    tail = "STORY-TAIL the lamp was lit, and the keeper slept."
    story = "\n\n".join([head] + [f"Paragraph {i} of the lighthouse story — the beam swept "
                                  f"the dark water. " * 2 for i in range(48)] + [tail])
    assert len(story) > 6_300, "fixture sanity: the truncation class"
    write_chat(path, [
        user_rec(wrap("tell me a long story about a lighthouse"), 0),
        reasoning_rec("SECRET-PLAN"),
        assistant_rec(story),
    ])
    tick2()
    text = chat_text(chatdir)
    assert story in text, "the Conversation lost part of a long reply"
    assert head in text and tail in text
    assert "SECRET-PLAN" not in text


def test_restart_reappends_nothing(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one"); ledger_user("two")
    write_chat(path, [
        user_rec(wrap("one"), 0),
        assistant_rec("first reply"),
        user_rec(wrap("two"), 1),
        assistant_rec("second reply"),
    ])
    tick2()
    before = chat_text(chatdir)
    assert before.count("- assistant") == 2
    store._DEDUP_CACHE.clear()               # the restart: all process-local state gone
    pc._FD_REVERIFIED.clear()
    pc.tick([_pane()]); pc.tick([_pane()])
    assert chat_text(chatdir) == before, "a restart re-appended provider turns"


def test_an_orphaned_record_joins_nothing(chatdir, tmp_path):
    """claude's unknown-parent rule on grok's sequential stream: an assistant record before
    ANY prompt_index record (pre-prompt traffic) is left out rather than guessed into a
    turn."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_chat(path, [
        system_rec(),
        assistant_rec("SECRET-ORPHAN"),
        user_rec(wrap("hi"), 0),
        assistant_rec("the real reply"),
    ])
    tick2()
    text = chat_text(chatdir)
    assert "the real reply" in text
    assert "SECRET-ORPHAN" not in text


# ------------------------------------ THE CARD'S SEQUENCE, AND THIS LANE'S OWN DROP
#
# The 2026-08-16 grok reply-loss card, reproduced and pinned. Live evidence: scratch grok
# 0.2.103 panes bc8559de0695 / 88cd891d0645 / 821d934cce80 / 35f945dfb71f, 2026-08-16
# 12:03-12:22, both ingress doors, byte-checked against each pane's OWN chat_history.jsonl.
#
# RE-PROVEN LIVE 2026-08-16 19:04-19:12 (the verification pass that card never got — its own
# final live probe died on grok's free-usage limit mid-sequence). Scratch grok 0.2.103 panes
# eda4df864df9 (send-box greeting, direct-terminal story + follow-up, 14,773-char story) and
# 915645fc95ec (the doors the other way round, 15,512-char story): three prompts, three
# replies, each byte-identical to the pane's own chat_history.jsonl, exactly once, in order,
# `provider_grok#0..#2`, `hold_reason` absent throughout, no quota wall. Pane 3333ad3da0e8
# ran the machine-turn probe: a `sleep 100` finished 97 s INTO the story turn, grok numbered
# it (record 15, `task_completed`, prompt_index 2) and answered it at record 17 — served
# turns #0/#1/#3 stayed byte-identical and the drop was NAMED in `/api/session_log` ten
# seconds later, `record=index:17` whole. Pane 4de73795f9d9 ran the same shape DEEP in the
# stream (machine turn at record 132, answer at 134, `record=index:134` served whole), which
# is the live half of the locator pin below.

def test_the_cards_both_doors_story_sequence_lands_COMPLETE(chatdir, tmp_path):
    """THE CARD'S SEQUENCE, PINNED IN TIME — and it does NOT lose a reply on this lane.

    Greeting → `tell me a long story about a lighthouse` (streamed to completion) → short
    follow-up, driven through BOTH ingress doors (send box and direct terminal). Live-proven
    on two scratch panes each way round: three prompts, three replies, every reply
    byte-identical to the chat file's own record, exactly once, in order, under
    `provider_grok#0..#2` (pane bc8559de0695: send-box greeting + direct story + direct
    follow-up, 13,309-char story; pane 88cd891d0645: the doors the other way round with the
    follow-up submitted 45 s INTO the stream, 16,191-char story).

    THE MEASURED SHAPE BEHIND THE OPERATOR'S "IT NEVER APPEARED" is grok's LATE FLUSH, which
    the mid-stream state below pins: the assistant record is appended at turn COMPLETION, so
    while the story streams the chat file holds the prompt and nothing after it (measured
    live at 12:05:22-12:06:18 — the story's 13,309 characters reached the screen with no
    assistant record on disk at all). A trailing user record is `tail_ends_on_text_grok`'s
    "reply not arrived", so the lane WAITS instead of settling an empty turn, and the reply
    lands whole on the tick after the flush.
    """
    path = bind(tmp_path)
    story = "\n\n".join(
        ["The lighthouse at Greyhook Point had been built for weather, not for company."]
        + [f"Paragraph {i} — the beam swept the dark water and found nothing. " * 3
           for i in range(40)]
        + ["And in the morning the keeper slept, and the lamp was cold."])
    assert len(story) > 6_000, "fixture sanity: the long streaming reply the card names"

    # 1. the greeting, through the SEND BOX door.
    ledger_user("hi", source="observatory_sendbox")
    greeting = [system_rec(), user_rec(wrap("hi"), 0), reasoning_rec("SECRET-PLAN-1"),
                assistant_rec("Hi — what do you want to work on?")]
    write_chat(path, greeting)
    tick2()
    assert "Hi — what do you want to work on?" in chat_text(chatdir)

    # 2. the story prompt, through the DIRECT TERMINAL door — mid-stream, grok has flushed
    #    NOTHING but the prompt (append-only: the consumed prefix is byte-sealed).
    ledger_user("tell me a long story about a lighthouse", source="direct_terminal")
    streaming = greeting + [user_rec(wrap("tell me a long story about a lighthouse"), 1)]
    write_chat(path, streaming)
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, \
        "a trailing user record is a reply not yet arrived — nothing may settle"
    assert "[provider_grok#1]" not in text

    # 3. the flush at turn close: the whole story, in one record.
    flushed = streaming + [reasoning_rec("SECRET-PLAN-2"), assistant_rec(story)]
    write_chat(path, flushed)                  # APPEND-ONLY: the same records plus the flush
    tick2()
    text = chat_text(chatdir)
    assert story in text, "the long reply that follows a DIRECT-TERMINAL prompt was lost"

    # 4. the short follow-up, back through the DIRECT TERMINAL door.
    ledger_user("okey thanks", source="direct_terminal")
    write_chat(path, flushed + [user_rec(wrap("okey thanks"), 2),
                                assistant_rec("You're welcome!")])
    report = tick2()
    text = chat_text(chatdir)

    assert text.count("- assistant") == 3, "every reply present, exactly once"
    assert text.count("[provider_grok#0]") == 1
    assert text.count("[provider_grok#1]") == 1
    assert text.count("[provider_grok#2]") == 1
    assert (text.index("Hi — what do you want to work on?") < text.index(story)
            < text.index("You're welcome!")), "in provider order"
    assert "SECRET-PLAN-1" not in text and "SECRET-PLAN-2" not in text
    assert report[PANE]["held_for_alignment"] == 0
    assert report[PANE]["unowned_replies"] == 0
    assert report[PANE]["hold_reason"] == "", "a complete Conversation withholds nothing"
    assert psr.lookup(PANE)["health"]["stopped"] is False


def test_groks_OWN_numbered_machine_turn_reply_is_COUNTED_never_dropped(chatdir, tmp_path):
    """THE DROP THIS CARD FOUND, reproduced live on scratch pane 821d934cce80 (12:08-12:11).

    A background command finishes and grok records the completion as a `user` record carrying
    BOTH `synthetic_reason: task_completed` AND its own `prompt_index` — a numbered machine
    turn. Nobody typed it, it aligns to no ledger turn, so its group is a WRAPPER and its
    reply is never written: correct, and it stays. What was WRONG is that the Conversation
    simply lacked prose grok had said out loud, with `effective_source=provider`,
    `fallback_reason=""` and nothing held anywhere. Live: the pane's screen carried "The
    background command finished: `LIGHTHOUSE-BEACON-DONE`." at 12:10, chat record 20 held it,
    and `/api/session_log` served four turns and never mentioned the fifth. Measured over all
    140 chat files on this box: 21 such turns, 3,430 characters of assistant prose, silent.
    """
    assert pa.GROK.unowned_replies is pa.unowned_replies_grok, "the lane must claim the hook"
    path = bind(tmp_path)
    ledger_user("run sleep 100 in the background", source="direct_terminal")
    ledger_user("okey thanks", source="observatory_sendbox")
    reminder = ('<system-reminder>\nBackground task "01a009d4-514d-7942-b5b5-9bc5c4436f2d" '
                'completed (exit code: 0).\nCommand: sleep 100; echo LIGHTHOUSE-BEACON-DONE\n'
                '</system-reminder>')
    write_chat(path, [
        user_rec(wrap("run sleep 100 in the background"), 0),
        assistant_rec("Starting it in the background now.",
                      calls=[("run_terminal_command", {"command": "sleep 100"})]),
        tool_result_rec(),
        assistant_rec("The command is running in the background."),
        user_rec(reminder, 1, synthetic="task_completed"),
        reasoning_rec("SECRET-PLAN"),
        assistant_rec("The background command finished: `LIGHTHOUSE-BEACON-DONE`."),
        user_rec(wrap("okey thanks"), 2),
        assistant_rec("You're welcome!"),
    ])
    report = tick2()

    text = chat_text(chatdir)
    assert "The background command finished" not in text, \
        "a machine turn's prompt authorises no turn — the refusal stays"
    assert "Starting it in the background now." in text and "You're welcome!" in text
    assert "[provider_grok#0]" in text and "[provider_grok#2]" in text
    assert "[provider_grok#1]" not in text, "the machine turn took grok's own ordinal 1"

    assert report[PANE]["unowned_replies"] == 1
    reason = report[PANE]["hold_reason"]
    assert reason.startswith("reply_unowned:1 reply record(s) belong to no turn;"), reason
    assert "record=index:6" in reason, "the stream index is grok's only record key"
    assert "The background command finished: `LIGHTHOUSE-BEACON-DONE`." in reason
    assert psr.lookup(PANE)["hold_reason"] == reason, "persisted for the payload"
    from api import pane_live
    assert pane_live._provider_source_info(PANE)["hold_reason"] == reason, \
        "/api/session_log's payload must carry it"
    assert psr.lookup(PANE)["fallback_reason"] == "", "a counted reply is not a binding failure"
    assert psr.lookup(PANE)["health"]["stopped"] is False, "…and not a health stop either"


def test_the_visible_locator_names_the_WHOLE_index_deep_in_a_LONG_session(chatdir, tmp_path):
    """AND THE LOCATOR MUST NAME THE RECORD IT MEANS — the 2026-08-16_0009 verification pass.

    grok records carry no conversational id, so this lane's record key is the stream INDEX,
    and a capped key is a locator only while the cap outlives the number. It did not: the cap
    was 8 (a claude-uuid width), so `index:170`, `index:171` and `index:173` all rendered as
    `record=index:17` — a locator pointing at a record that does not hold the missing reply.
    The opencode card widened `_HOLD_RECORD_CAP` to 16; nothing in THIS lane held that open,
    and the pins above sit at `index:1`/`index:6`, where any cap looks right.

    So this one goes deep. 34 real turns of a long session put the machine turn's answer past
    record 100 — where this box's own grok corpus keeps most of them: re-measured 2026-08-16
    through the shipped adapter, 27 unowned replies over 155 chat files, 16 of them at stream
    index >= 100, the deepest at index:374, every locator now rendering whole. Proven live the
    same day too, on scratch pane 4de73795f9d9: a machine turn fired at record 132, its answer
    at record 134, and `/api/session_log` named `record=index:134` — the whole number, where
    the old cap would have printed `index:13`.
    """
    path = bind(tmp_path)
    records = [system_rec()]
    for n in range(34):                       # a long session, driven through BOTH doors
        ledger_user(f"prompt number {n}",
                    source="direct_terminal" if n % 2 else "observatory_sendbox")
        records += [user_rec(wrap(f"prompt number {n}"), n),
                    reasoning_rec(f"SECRET-PLAN-{n}"),
                    assistant_rec(f"reply number {n}")]
    reminder = ('<system-reminder>\nBackground task "01a00b56-ca2a-77e3-afff-2e3fa8d6c898" '
                'completed (exit code: 0).\nCommand: sleep 100; echo LIGHTHOUSE-BEACON-DONE\n'
                '</system-reminder>')
    records += [user_rec(reminder, 34, synthetic="task_completed"),
                reasoning_rec("SECRET-PLAN-BG"),
                assistant_rec("The background command finished: `LIGHTHOUSE-BEACON-DONE`.")]
    write_chat(path, records)
    stray_index = len(records) - 1
    assert stray_index >= 100, "fixture sanity: the drop must sit where the cap can bite"

    report = tick2()
    reason = report[PANE]["hold_reason"]
    assert report[PANE]["unowned_replies"] == 1
    assert f"record=index:{stray_index},text=" in reason, \
        f"the locator must name record {stray_index} WHOLE, not a truncated prefix: {reason}"
    assert "…," not in reason, "an elided record key names the wrong record"
    from api import pane_live
    assert pane_live._provider_source_info(PANE)["hold_reason"] == reason, \
        "/api/session_log's payload must carry the whole locator, not just the registry"

    # the renderer at its own door: an index key is short, and it is never the thing elided.
    assert pc._record_key(f"index:{stray_index}") == f"index:{stray_index}"
    assert pc._record_key("index:374") == "index:374", "the deepest occurrence on this box"
    assert pc._record_key("index:99999") == "index:99999"

    text = chat_text(chatdir)
    assert text.count("- assistant") == 34, "every operator turn's reply, still written"
    assert "The background command finished" not in text, "…and the refusal still holds"


def test_the_census_stays_QUIET_on_a_healthy_file(chatdir, tmp_path):
    """A file whose every reply belongs to a written turn counts NOTHING, so the field never
    cries wolf — the whole reason a hold reason is worth reading at all."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_chat(path, [system_rec(), user_rec(wrap("hi"), 0), assistant_rec("Hi there!")])
    report = tick2()
    assert report[PANE]["unowned_replies"] == 0, "a healthy file must count nothing"
    assert report[PANE]["hold_reason"] == ""
    from api import pane_live
    assert "hold_reason" not in pane_live._provider_source_info(PANE)


def test_an_ORPHANED_reply_is_COUNTED_too(chatdir, tmp_path):
    """The grouper's other exclusion: an assistant record that reaches NO open group, i.e.
    text before the file's first `prompt_index` record. Zero occurrences over all 140 chat
    files on this box (grok's stream opens with `system` + scaffolding and no reply precedes
    the first ordinal), which is why the single forward pass is left alone — but it can no
    longer happen quietly."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_chat(path, [
        system_rec(),
        assistant_rec("SECRET-ORPHAN said before any ordinal existed."),
        user_rec(wrap("hi"), 0),
        assistant_rec("the real reply"),
    ])
    report = tick2()
    assert "the real reply" in chat_text(chatdir)
    assert "SECRET-ORPHAN" not in chat_text(chatdir), "the grouper still guesses nothing"
    assert report[PANE]["unowned_replies"] == 1
    reason = report[PANE]["hold_reason"]
    assert reason.startswith("reply_unowned:1 reply record(s) belong to no turn;"), reason
    assert "record=index:1" in reason and "SECRET-ORPHAN" in reason


def test_a_HELD_turns_reply_is_never_double_counted_by_the_census(chatdir, tmp_path):
    """The census speaks only for text NO WRITABLE turn carries. A real prompt whose ledger
    turn has not landed is HELD — a whole exchange this tick could not write and may write
    next tick — and the `reply_held:` clause already owns it. Counting it in the unowned
    clause as well would double-report the same missing prose, and a reason that cries wolf
    is worth no more than the silence it replaced."""
    path = bind(tmp_path)
    write_chat(path, [
        user_rec(wrap("the typed prompt"), 0),
        assistant_rec("The answer nobody has a ledger turn for yet."),
    ])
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
    ignores tool-call-only assistant records (no visible text) and the hidden `reasoning`
    kind, and it never counts text a real turn owns — written or held."""
    records = [
        system_rec(),
        assistant_rec("ORPHAN"),
        user_rec(wrap("real prompt"), 0),
        reasoning_rec("SECRET-REASONING"),
        assistant_rec("", calls=[("read_file", {"file_path": "/tmp/x/a"})]),
        tool_result_rec(),
        assistant_rec("owned reply"),
        user_rec("<system-reminder>Background task done.</system-reminder>", 1,
                 synthetic="task_completed"),
        assistant_rec("machine-turn reply"),
    ]
    groups = pa.group_turns_grok(records)
    assert [g["wrapper"] for g in groups] == [False, True]
    stray = pa.unowned_replies_grok(records, groups)
    assert stray == [("index:1", "ORPHAN"), ("index:8", "machine-turn reply")]
    assert pa.unowned_replies_grok([], []) == []


# --------------------------------------------------------------------------- the settle rule

def test_tail_waits_while_mid_tool_and_writes_on_the_text_ending(chatdir, tmp_path):
    """grok has no close record: the settle shape is the last non-system record being an
    assistant with visible text and NO tool_calls. A call-carrying assistant tail — narrated
    or not (525 measured with text) — is mid-turn, and so are reasoning/tool_result tails."""
    path = bind(tmp_path)
    ledger_user("do the thing")
    opening = [
        user_rec(wrap("do the thing"), 0),
        assistant_rec("Starting.", calls=[("run_terminal_command", {"command": "ls"})]),
    ]
    write_chat(path, opening)                  # the mid-tool shape: narration + a live call
    pc.tick([_pane()])
    early = chat_text(chatdir)
    assert early.count("- assistant") == 1 and "Starting." in early, \
        "finished text of an open turn is shown as it lands (tail_streams, 2026-10-02)"
    pc.tick([_pane()]); pc.tick([_pane()])
    assert chat_text(chatdir) == early, "idle ticks on an open turn rewrite nothing"
    write_chat(path, opening + [               # APPEND-ONLY — the consumed prefix is byte-sealed
        tool_result_rec(),
        reasoning_rec("SECRET-THINK"),
        assistant_rec("Finished cleanly."),
        system_rec(),
    ])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1
    assert "Starting." in text and "Finished cleanly." in text


def test_an_interrupted_turn_still_lands_via_the_stall_door(chatdir, tmp_path):
    """grok KEEPS the stall release (`tail_stall_settles=True`): an Esc mid-tool leaves the
    completed shape minus its final text (16 measured files end on a user record), and the
    partial is still a reply the operator saw — claude/codex/qwen's door, the opposite of
    kimi's always-closing wire."""
    assert pa.GROK.tail_stall_settles is True
    path = bind(tmp_path)
    ledger_user("go")
    write_chat(path, [
        user_rec(wrap("go"), 0),
        assistant_rec("Half an answer, then Esc.",
                      calls=[("run_terminal_command", {"command": "ls"})]),
    ])
    for _ in range(pc._STALL_TICKS + 2):
        pc.tick([_pane()])
    assert "Half an answer, then Esc." in chat_text(chatdir)


def test_a_reply_growing_after_settle_stays_ONE_reply(chatdir, tmp_path):
    """The extend door, kept for grok: a reply resuming behind a long tool run extends the
    SAME section rather than appending a second one — claude's rule, which kimi bans and
    grok keeps (grok has no always-written close record to wait for)."""
    path = bind(tmp_path)
    ledger_user("story please")
    write_chat(path, [
        user_rec(wrap("story please"), 0),
        assistant_rec("Chapter one."),
    ])
    tick2()
    assert chat_text(chatdir).count("- assistant") == 1
    write_chat(path, [
        user_rec(wrap("story please"), 0),
        assistant_rec("Chapter one."),
        assistant_rec("", calls=[("read_file", {"file_path": "/tmp/x/notes.txt"})]),
        tool_result_rec(),
        assistant_rec("Chapter two."),
    ])
    tick2()
    text = chat_text(chatdir)
    assert text.count("- assistant") == 1, "the grown turn must stay ONE reply"
    assert "Chapter one." in text and "Chapter two." in text
    assert text.count("[provider_grok#0]") == 1


# --------------------------------------------------------------------------- ledger alignment

def test_no_reply_is_written_until_its_ledger_user_turn_exists(chatdir, tmp_path):
    path = bind(tmp_path)
    write_chat(path, [
        user_rec(wrap("the typed prompt"), 0),
        assistant_rec("the reply"),
    ])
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
    write_chat(path, [
        user_rec(wrap("provider prompt"), 0),
        assistant_rec("a reply that must stay held"),
    ])
    report = tick2()
    assert chat_text(chatdir).count("- assistant") == 0
    assert report[PANE]["held_for_alignment"] == 1
    ledger_user("provider prompt")
    tick2()
    assert "a reply that must stay held" in chat_text(chatdir)


def test_the_ordinal_is_the_group_seq_by_construction():
    """THE ALIGNMENT GIFT, mechanised: every prompt_index-carrying record opens a group, in
    stream order, and the ordinal gate guarantees the carriers tile 0..n-1 — so a group's
    seq IS grok's own prompt_index, and the ledger claim order is ordinal-checked, stronger
    than text matching alone."""
    records = [
        user_rec("<user_info>scaffolding</user_info>", None),      # no ordinal, no group
        user_rec(wrap("first"), 0),
        user_rec("<system-reminder>machine</system-reminder>", 1,  # numbered machine turn
                 synthetic="task_completed"),
        user_rec(wrap("second"), 2),
    ]
    groups = pa.group_turns_grok(records)
    assert [g["seq"] for g in groups] == [0, 1, 2]
    assert [g["prompt_text"] for g in groups] == ["first", "", "second"]
    assert [g["wrapper"] for g in groups] == [False, True, False]
    assert groups[0]["prompt_uuid"] == f"index:{1}"


# ------------------------------------------------------------------ fallback + format health

def test_a_broken_prompt_index_sequence_stops_writes(chatdir, tmp_path):
    """THE ORDINAL GATE: the prompt_index carriers tile 0..n-1 in every one of the 132
    measured files. A gap, a duplicate or a reorder is the file saying its own alignment key
    no longer means what this build measured — a health stop, never a guess."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    write_chat(path, [
        user_rec(wrap("one"), 0),
        assistant_rec("kept reply"),
        user_rec(wrap("two"), 1),
    ])
    tick2()
    assert "kept reply" in chat_text(chatdir)
    write_chat(path, [
        user_rec(wrap("one"), 0),
        assistant_rec("kept reply"),
        user_rec(wrap("two"), 1),
        user_rec(wrap("three"), 3),              # the gap: 2 never landed
        assistant_rec("MUST-NOT-STORE"),
    ])
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"] == "prompt_index_sequence_broken:3!=2"
    assert rec_["effective_source"] == "provider", "written turns remain the Conversation"
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_a_non_int_prompt_index_is_fail_closed(chatdir, tmp_path):
    """A present prompt_index is an int (498/498 measured) — a string one is drift, exactly
    as unbindable as a missing one (claude's fail-closed rule on grok's field)."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_chat(path, [
        user_rec(wrap("hi"), "0"),               # drifted type
        assistant_rec("MUST-NOT-STORE"),
    ])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:prompt_index"
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_a_user_record_with_non_list_content_is_fail_closed(chatdir, tmp_path):
    """user content is a parts LIST (969/969 measured) — a bare string is a shape this build
    does not know how to own."""
    path = bind(tmp_path)
    ledger_user("hi")
    bad = {"type": "user", "content": "hi", "prompt_index": 0}
    write_chat(path, [bad, assistant_rec("MUST-NOT-STORE")])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:user.content"


def test_a_tool_call_without_identity_stops_writes(chatdir, tmp_path):
    """Every measured tool call carries a non-empty id AND name (4,587/4,587) — the
    toolCallId correlation identity the card names. A self-update dropping it freezes the
    lane rather than pairing results by guess."""
    path = bind(tmp_path, first_reply_written=True)
    ledger_user("one")
    write_chat(path, [
        user_rec(wrap("one"), 0),
        assistant_rec("kept reply"),
    ])
    tick2()
    assert "kept reply" in chat_text(chatdir)
    drifted = assistant_rec("post-drift", calls=[("write", {"file_path": "/tmp/x"})])
    del drifted["tool_calls"][0]["id"]           # the self-updated binary dropped the id
    write_chat(path, [
        user_rec(wrap("one"), 0),
        assistant_rec("kept reply"),
        drifted,
    ])
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"] == "required_identifier_missing:tool_calls.id"


def test_a_reasoning_record_without_id_is_fail_closed(chatdir, tmp_path):
    """reasoning.id is 2,731/2,731 — even the HIDDEN kind is fail-closed on identity,
    because a shape change on the encrypted quarter is exactly where a leak would enter."""
    path = bind(tmp_path)
    ledger_user("hi")
    bad = reasoning_rec()
    del bad["id"]
    write_chat(path, [
        user_rec(wrap("hi"), 0), bad, assistant_rec("MUST-NOT-STORE"),
    ])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:reasoning.id"
    assert "MUST-NOT-STORE" not in chat_text(chatdir)


def test_a_tool_result_without_tool_call_id_is_fail_closed(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("hi")
    bad = tool_result_rec()
    del bad["tool_call_id"]
    write_chat(path, [
        user_rec(wrap("hi"), 0),
        assistant_rec("calling", calls=[("write", {"file_path": "/tmp/x"})]),
        bad,
    ])
    tick2()
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "required_identifier_missing:tool_call_id"


def test_unknown_record_types_past_the_threshold_stop_writes(chatdir, tmp_path):
    """The format-drift gate: the record-type census is user/assistant/reasoning/
    tool_result/system/backend_tool_call — a flood of novel types freezes the lane instead
    of being parsed past."""
    path = bind(tmp_path, first_reply_written=True)
    records = [user_rec(wrap("one"), 0), assistant_rec("kept reply")]
    records += [{"type": f"wormhole_{i}", "content": "x"} for i in range(10)]
    write_chat(path, records)
    pc.tick([_pane()])
    rec_ = psr.lookup(PANE)
    assert rec_["health"]["stopped"] is True
    assert rec_["health"]["diagnostic"].startswith("unknown_record_types")


def test_a_file_shrinking_under_the_cursor_stops_writes(chatdir, tmp_path):
    path = bind(tmp_path)
    ledger_user("one")
    full = [user_rec(wrap("one"), 0),
            assistant_rec("a perfectly fine reply, long enough to notice"),
            user_rec(wrap("two"), 1)]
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
    good = [user_rec(wrap("hi"), 0), assistant_rec("MUST-NOT-STORE")]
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
    records = [user_rec(wrap("tell me a story"), 0), assistant_rec(story)]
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

def test_fd_discovery_binds_the_one_held_session_dir_durably(chatdir, tmp_path, monkeypatch):
    """THE PRIMARY PATH: the pane's grok process tree holds exactly one session dir open
    (the chat JSONL, its `.lock` sidecar, events.jsonl — anything under the dir names the
    same one session): that is the pane's transcript, the session id is the DIRECTORY name
    (uuidv7 — no chat record carries one, measured) corroborated by the session's own events
    stream, recorded durably, and the lane reads it from the next tick."""
    bind_pending()
    path = chat_path(tmp_path)
    write_chat(path, [
        user_rec(wrap("hi"), 0),
        assistant_rec("hello there"),
    ])
    ledger_user("hi")
    monkeypatch.setattr(pa, "grok_session_fds",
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
    assert "[provider_grok#0]" in text


def test_fd_discovery_waits_while_nothing_is_held(chatdir, tmp_path, monkeypatch):
    """Zero held session dirs is a real state, not a verdict: before the timeout the pane
    simply waits, screen-demoted, nothing fallen back."""
    bind_pending()
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": []})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_evidence_held_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider"
    assert rec_["transcript_path"] == ""


def test_fd_discovery_waits_when_proc_is_unreadable(chatdir, tmp_path, monkeypatch):
    bind_pending()
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: None)
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "proc_unreadable"}
    assert psr.lookup(PANE)["effective_source"] == "provider"


def test_fd_discovery_waits_until_the_first_turn_started_lands(chatdir, tmp_path, monkeypatch):
    """The chat file exists (held mid-flush) before the session's events stream names it —
    a torn early write waits, honestly named, and binds the moment turn_started corroborates
    the directory name (9 of 132 measured sessions are pre-first-turn, a real shape)."""
    bind_pending()
    path = chat_path(tmp_path)
    write_chat(path, [user_rec(wrap("hi"), 0)], events=False)
    monkeypatch.setattr(pa, "grok_session_fds",
                        lambda pid: {"session_dirs": [str(session_dir(tmp_path))]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "session_events_not_readable_yet"}
    assert psr.lookup(PANE)["effective_source"] == "provider", "waiting, never guessed"
    ledger_user("hi")
    write_chat(path, [user_rec(wrap("hi"), 0), assistant_rec("hello")], events=True)
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd"}
    tick2()
    assert "hello" in chat_text(chatdir)


def test_fd_discovery_waits_while_the_chat_file_is_unwritten(chatdir, tmp_path, monkeypatch):
    """The session dir is held (events flushed first) before its chat_history exists — grok
    writes it from the first exchange, kimi's wire rule: a wait, honestly named."""
    bind_pending()
    sdir = session_dir(tmp_path)
    sdir.mkdir(parents=True)
    (sdir / "events.jsonl").write_text(
        json.dumps({"type": "turn_started", "session_id": SESSION,
                    "schema_version": "1.0"}) + "\n", encoding="utf-8")
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": [str(sdir)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "chat_history_not_written_yet"}
    assert psr.lookup(PANE)["effective_source"] == "provider"


def test_a_dir_disagreeing_with_its_events_stream_is_refused(chatdir, tmp_path, monkeypatch):
    """Positive contradictory evidence — the held session is NAMED one id by its directory
    and ANOTHER by its own events stream — is a visible permanent fallback, never an
    averaged guess."""
    bind_pending()
    path = chat_path(tmp_path)
    write_chat(path, [user_rec(wrap("hi"), 0)])
    (path.parent / "events.jsonl").write_text(
        json.dumps({"type": "turn_started",
                    "session_id": "019ff508-7626-7592-bd21-1c8947018c9e",
                    "schema_version": "1.0"}) + "\n", encoding="utf-8")
    monkeypatch.setattr(pa, "grok_session_fds",
                        lambda pid: {"session_dirs": [str(session_dir(tmp_path))]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "fd_discovery_conflict:dir_vs_events"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "fd_discovery_conflict:dir_vs_events"


def test_a_prompt_less_held_chat_is_UNBINDABLE_never_bound(chatdir, tmp_path, monkeypatch):
    """THE MACHINE-SESSION REFUSAL ON THE PRIMARY PATH: an fd-held chat whose records are
    valid (dir name == events id) but yield no LANE-usable prompt must NOT bind — the ledger
    alignment door could never match, so the Conversation would hold every reply forever.
    The absence WAITS (the first prompt_index record may still be mid-first-write) and
    becomes a permanent visible screen fallback at the bind timeout."""
    bind_pending()
    path = chat_path(tmp_path)
    write_chat(path, [system_rec(),           # a session grok opened and never typed into:
                      reasoning_rec()])       # valid records, zero prompts
    monkeypatch.setattr(pa, "grok_session_fds",
                        lambda pid: {"session_dirs": [str(session_dir(tmp_path))]})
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
    """The wait's purpose: grok creates the session files at spawn, so a prompt-less held
    chat can be mid-first-write. When the first prompt_index record lands, the same fd
    evidence binds — the gate is a wait, not a condemnation."""
    bind_pending()
    path = chat_path(tmp_path)
    write_chat(path, [system_rec()])
    monkeypatch.setattr(pa, "grok_session_fds",
                        lambda pid: {"session_dirs": [str(session_dir(tmp_path))]})
    assert pc.tick([_pane()])[PANE] == {"waiting": "no_usable_prompts_yet"}
    ledger_user("hi")
    write_chat(path, [system_rec(), user_rec(wrap("hi"), 0), assistant_rec("hello there")])
    assert pc.tick([_pane()])[PANE] == {"bound": "fd"}
    tick2()
    assert "hello there" in chat_text(chatdir)
    assert "[provider_grok#0]" in chat_text(chatdir)


def test_a_wrapper_only_held_chat_is_UNBINDABLE_too(chatdir, tmp_path, monkeypatch):
    """Usable means usable: a held chat whose only numbered user text is our own wrapper has
    no key to align on, so it takes the same UNBINDABLE door as a prompt-less file at the
    timeout."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = chat_path(tmp_path)
    write_chat(path, [
        user_rec("<system-reminder>background task done</system-reminder>", 0),
    ])
    monkeypatch.setattr(pa, "grok_session_fds",
                        lambda pid: {"session_dirs": [str(session_dir(tmp_path))]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "fd_bind:unbindable"}
    assert psr.lookup(PANE)["effective_source"] == "screen"


#: The constructed drift shape the typed door exists for: a `task_completed` whose text is
#: NOT wrapper-shaped (all 21 measured ones are `<system-reminder>`-wrapped and drop at the
#: text filter — but the synthetic marker, not the text, is the authoritative signal, and
#: the door must hold when the text stops cooperating).
MACHINE_TEXT = "Background task finished: crew turn briefing — run the next step now"


def test_a_synthetic_only_held_chat_is_UNBINDABLE_through_both_doors(chatdir, tmp_path, monkeypatch):
    """THE TYPED DOOR, PINNED END TO END. A held chat whose ONLY numbered user record is a
    synthetic machine turn (`task_completed`) has no ledger-alignable operator prompt: the
    binder's flattened extractor keeps its bare text (asserted below — that is the trap),
    the lane's typed rule refuses it by `synthetic_reason`. The fd gate must use the typed
    rule: wait pre-timeout, permanent visible fallback at the timeout."""
    machine = user_rec(MACHINE_TEXT, 0, synthetic="task_completed")
    # the two rules disagree on this record, and the pin must say so — a future
    # "simplification" back to the flattened extractor breaks this test, not just the behaviour
    assert pa._usable_prompt_grok(machine) == "", "the typed rule must refuse the synthetic"
    assert vendor_binding.usable_prompts([MACHINE_TEXT], "grok"), \
        "fixture sanity: the raw text DOES pass the text filter — that is the trap"
    bind_pending()
    path = chat_path(tmp_path)
    write_chat(path, [machine, assistant_rec("SECRET-MACHINE-REPLY")])
    monkeypatch.setattr(pa, "grok_session_fds",
                        lambda pid: {"session_dirs": [str(session_dir(tmp_path))]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_usable_prompts_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider", "waiting, never bound on fd evidence alone"
    assert rec_["transcript_path"] == ""
    rec_["minted_at"] = "2026-08-14T08:00:00+03:00"
    psr.record_spawn(PANE, rec_)
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "fd_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "fd_bind:unbindable"
    assert rec_["transcript_path"] == "" and rec_["session_uuid"] == ""
    assert "SECRET-MACHINE-REPLY" not in chat_text(chatdir)


def test_discover_grok_binding_prompt_less_doors_directly(tmp_path, monkeypatch):
    """The auditor's REPRO shape, pinned at the adapter seam: one fd-held, identity-valid,
    prompt-less chat is a wait before the bind timeout and an UNBINDABLE fallback after —
    never `bind`."""
    path = chat_path(tmp_path)
    write_chat(path, [system_rec()])
    monkeypatch.setattr(pa, "grok_session_fds",
                        lambda pid: {"session_dirs": [str(session_dir(tmp_path))]})
    pane = {"pane_id": "probe", "pid": 1}
    record = {"minted_at": "2026-08-14T00:00:00+03:00"}
    assert pa.discover_grok_binding(pane, record, age_s=60, timeout_s=120) == \
        {"wait": "no_usable_prompts_yet"}
    assert pa.discover_grok_binding(pane, record, age_s=121, timeout_s=120) == \
        {"fallback": "fd_bind:unbindable"}


def test_fd_ambiguity_is_separated_by_the_ledger_or_refused(chatdir, tmp_path, monkeypatch):
    """Two session dirs held in ONE tree: never guess — the ledger prompt binder gets
    exactly those candidates. Separable → bound (via fd+ledger). A genuine tie → permanent
    visible screen."""
    a_session = "019ff50c-0000-7000-8000-0000000000a1"
    b_session = "019ff50c-0000-7000-8000-0000000000b2"
    # separable: the ledger's sends match only one of the held files
    bind_pending()
    write_chat(chat_path(tmp_path, a_session), [
        user_rec(wrap("hi"), 0),
        user_rec(wrap("tell me a story"), 1),
    ])
    write_chat(chat_path(tmp_path, b_session), [
        user_rec(wrap("hi"), 0),
    ])
    monkeypatch.setattr(pa, "grok_session_fds",
                        lambda pid: {"session_dirs": [str(session_dir(tmp_path, a_session)),
                                                      str(session_dir(tmp_path, b_session))]})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi", "tell me a story"),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "fd+ledger"}
    assert psr.lookup(PANE)["session_uuid"] == a_session

    # a genuine tie — this system's own `hi` protocol, twice — is REFUSED, visibly
    bind_pending("p2grkf00d155b")
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=("hi",),
                                                                since=1718524530.0))
    report = pc.tick([_pane("p2grkf00d155b")])
    assert report["p2grkf00d155b"] == {"failed": "fd_discovery_ambiguous:ambiguous"}
    rec2 = psr.lookup("p2grkf00d155b")
    assert rec2["effective_source"] == "screen"
    assert rec2["fallback_reason"] == "fd_discovery_ambiguous:ambiguous"
    assert rec2["requested_source"] == "provider"


def test_ledger_fallback_binds_at_the_timeout_when_fds_stay_empty(chatdir, tmp_path, monkeypatch):
    """THE FALLBACK PATH: fd enumeration kept finding nothing for the whole bind window, so
    the ledger binder decides over chats written inside this pane's lifetime."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")       # ancient: past the bind timeout
    path = chat_path(tmp_path)
    write_chat(path, [
        user_rec(wrap("a quite distinctive typed prompt"), 0),
        assistant_rec("bound late, honestly"),
    ])
    ledger_user("a quite distinctive typed prompt")
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates_grok", lambda since: [str(path)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(
                            sends=("a quite distinctive typed prompt",), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"bound": "ledger"}
    assert psr.lookup(PANE)["session_uuid"] == SESSION


def test_ledger_fallback_refuses_a_tie_and_never_picks_the_newest(chatdir, tmp_path, monkeypatch):
    """AMBIGUOUS at the timeout is a PERMANENT, VISIBLE screen fallback — the binder's
    measured refusal, not a guess at the most recent file. Same-cwd sessions with
    overlapping lifetimes are the card's named ambiguity, and grok's 65-bucket corpus has
    them."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    a_session = "019ff50c-0000-7000-8000-0000000000a1"
    b_session = "019ff50c-0000-7000-8000-0000000000b2"
    for sess in (a_session, b_session):
        write_chat(chat_path(tmp_path, sess), [user_rec(wrap("hi"), 0)])
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates_grok",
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
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(), since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"waiting": "no_session_evidence_held_yet"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "provider" and rec_["binding_pending_reason"]


def test_a_prompt_less_candidate_pool_is_UNBINDABLE_never_a_guess(chatdir, tmp_path, monkeypatch):
    """A window whose candidates are all prompt-less (machine-driven sessions — valid
    records, zero prompts) gives the binder no key: UNBINDABLE, a permanent visible screen
    fallback, never the newest file."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    quiet_a = "019ff50c-0000-7000-8000-0000000000a1"
    quiet_b = "019ff50c-0000-7000-8000-0000000000b2"
    for sess in (quiet_a, quiet_b):
        write_chat(chat_path(tmp_path, sess), [system_rec(), reasoning_rec()])
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates_grok",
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


def test_ledger_fallback_refuses_a_synthetic_only_candidate_end_to_end(chatdir, tmp_path, monkeypatch):
    """THE BIND-DOOR GUARD, PINNED END TO END. The binder's flattened extractor keeps a
    synthetic record's bare text, so a synthetic-only MACHINE session can match the ledger
    key and win a BOUND verdict — but it has no lane-usable operator prompt, so the guard
    converts it to a permanent visible `ledger_bind:unbindable` and no provider reply is
    ever written. The candidates stay flattened on purpose (the binder's measured grok row
    stands on them); the refusal lives at the bind door."""
    machine = user_rec(MACHINE_TEXT, 0, synthetic="task_completed")
    assert pa._usable_prompt_grok(machine) == "", "the typed rule must refuse the synthetic"
    assert vendor_binding.usable_prompts([MACHINE_TEXT], "grok"), \
        "fixture sanity: the flattened extractor DOES keep it — that is the trap"
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = chat_path(tmp_path)
    write_chat(path, [machine, assistant_rec("SECRET-MACHINE-REPLY")])
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates_grok", lambda since: [str(path)])
    # the ledger carries the same briefing text — the crew engine's sends ARE ledger-sent,
    # so the flattened candidate MATCHES and the binder returns BOUND
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(MACHINE_TEXT,),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "ledger_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "ledger_bind:unbindable"
    assert rec_["transcript_path"] == "" and rec_["session_uuid"] == ""
    assert "SECRET-MACHINE-REPLY" not in chat_text(chatdir)


def test_discover_grok_binding_ledger_synthetic_only_doors_directly(tmp_path, monkeypatch):
    """The REPRO shape at the seam: no fds, the only windowed candidate a synthetic-only
    machine session matching the ledger key — BOUND by the binder, refused at the bind door
    as `ledger_bind:unbindable`."""
    path = chat_path(tmp_path)
    write_chat(path, [user_rec(MACHINE_TEXT, 0, synthetic="task_completed")])
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates_grok", lambda since: [str(path)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(MACHINE_TEXT,),
                                                                since=1718524530.0))
    pane = {"pane_id": "probe", "pid": 1}
    record = {"minted_at": "2026-08-14T00:00:00+03:00"}
    assert pa.discover_grok_binding(pane, record, age_s=121, timeout_s=120) == \
        {"fallback": "ledger_bind:unbindable"}


def test_ledger_fallback_refuses_a_synthetic_match_with_unrelated_typed_prompts(chatdir, tmp_path, monkeypatch):
    """The candidate holds a synthetic machine record (which flattens into the binder's
    match) FOLLOWED BY an unrelated operator prompt (someone else's session continuing in
    the same file). The binder BOUNDs on the machine text; the guard must not be satisfied
    by mere prompt EXISTENCE — the file's lane-usable prompts do not align with THIS pane's
    ledger sends, so the verdict is a permanent visible `ledger_bind:unbindable` and no
    provider reply is ever written."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = chat_path(tmp_path)
    write_chat(path, [
        user_rec(MACHINE_TEXT, 0, synthetic="task_completed"),
        assistant_rec("SECRET-MACHINE-REPLY"),
        user_rec(wrap("an unrelated operator prompt from another pane"), 1),
        assistant_rec("SECRET-OTHER-REPLY"),
    ])
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates_grok", lambda since: [str(path)])
    # this pane's ledger carries ONLY the shared machine text — the flattened candidate's
    # prefix matches, so the binder returns BOUND; the file's typed prompts do not align
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(sends=(MACHINE_TEXT,),
                                                                since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "ledger_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "ledger_bind:unbindable"
    assert rec_["transcript_path"] == "" and rec_["session_uuid"] == ""
    assert "SECRET-MACHINE-REPLY" not in chat_text(chatdir)
    assert "SECRET-OTHER-REPLY" not in chat_text(chatdir)


def test_the_ordered_subsequence_relation_itself():
    """The guard's alignment rule, pinned directly: the coordinator's subsequence relation —
    unrelated sends are scanned past, an unmatched prompt fails the whole check."""
    assert pa._ordered_subsequence(["a", "c"], ["a", "b", "c"]) is True
    assert pa._ordered_subsequence(["a"], ["b", "a"]) is True
    assert pa._ordered_subsequence(["a", "b"], ["b", "a"]) is False
    assert pa._ordered_subsequence(["x"], ["a", "b"]) is False
    assert pa._ordered_subsequence([], ["a"]) is True, "vacuous — the caller requires non-empty"
    assert pa._ordered_subsequence(["a"], []) is False


SAME_TEXT = "Background task finished: shared crew briefing"


def test_ledger_fallback_refuses_a_typed_occurrence_beyond_the_matched_prefix(chatdir, tmp_path, monkeypatch):
    """The candidate holds the SAME text twice: a synthetic machine record at position 0
    (which is what the flattened binder's positional match actually evidences against the
    one-send ledger) and a plain typed record at position 1 — beyond the matched prefix.
    Crediting that later typed occurrence recycles the ledger occurrence the machine record
    already occupies: a confident wrong bind. The guard must refuse — permanent visible
    fallback, empty binding fields, zero provider writes."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = chat_path(tmp_path)
    write_chat(path, [
        user_rec(SAME_TEXT, 0, synthetic="task_completed"),
        assistant_rec("SECRET-MACHINE-REPLY"),
        user_rec(wrap(SAME_TEXT), 1),
        assistant_rec("SECRET-TYPED-REPLY"),
    ])
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates_grok", lambda since: [str(path)])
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


def test_the_prefix_window_rule_itself(tmp_path):
    """`_lane_prompts_align_in_prefix_grok`, pinned directly: typed evidence must back EVERY
    occurrence inside the matched prefix (the first min(flattened, key) prompt occurrences)
    and align to the ledger in order. grok's `synthetic_reason` is authoritative "not the
    operator", so a machine-backed prefix position refuses even when typed evidence exists
    BESIDE it in the window (rework #1) — stricter than qwen's rule, deliberately."""
    path = chat_path(tmp_path)
    write_chat(path, [
        user_rec(SAME_TEXT, 0, synthetic="task_completed"),
        user_rec(wrap(SAME_TEXT), 1),
    ], events=False)
    # key covers ONE occurrence: the machine record at position 0 — typed evidence at
    # position 1 is beyond the prefix
    assert pa._lane_prompts_align_in_prefix_grok(str(path), [SAME_TEXT]) is False
    # a key covering BOTH occurrences sees position 0 machine-backed — the strengthened
    # every-position rule refuses it too (the typed occurrence cannot cover the ledger's
    # first SAME, which grok itself says the operator never sent in this session)
    assert pa._lane_prompts_align_in_prefix_grok(str(path), [SAME_TEXT, SAME_TEXT]) is False
    healthy = chat_path(tmp_path, "019ff50c-0000-7000-8000-0000000000a1")
    write_chat(healthy, [
        user_rec(wrap("first"), 0),
        user_rec(wrap("second"), 1),
    ], events=False)
    assert pa._lane_prompts_align_in_prefix_grok(str(healthy), ["first", "second"]) is True
    assert pa._lane_prompts_align_in_prefix_grok(str(healthy), ["first"]) is True, \
        "a shorter key (the file is ahead of the ledger) still binds"
    assert pa._lane_prompts_align_in_prefix_grok(str(healthy), ["second"]) is False, \
        "no positional evidence for a key the file does not open with"
    assert pa._lane_prompts_align_in_prefix_grok(str(healthy), []) is False


WRAPPER_TEXT = "<system-reminder>background task done</system-reminder>"


def test_ledger_fallback_refuses_a_machine_supplied_prefix_position(chatdir, tmp_path, monkeypatch):
    """THE REWORK-#1 FINDING, PINNED END TO END. The candidate holds a synthetic
    `task_completed` carrying the ledger's first text (bare — it passes the flattened
    filter) at prompt_index 0, and a REAL operator prompt with the ledger's second text at
    prompt_index 1. The binder's filtered match is FULL ([A, B] == [A, B]) so it BOUNDs —
    but prompt_index and synthetic_reason are grok's own proof that the first ledger send
    never reached THIS session as operator input. A typed prompt BESIDE the machine record
    is not coverage: the verdict must be a permanent visible `ledger_bind:unbindable`, the
    binding fields stay empty, and neither reply is ever written."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = chat_path(tmp_path)
    write_chat(path, [
        user_rec(MACHINE_TEXT, 0, synthetic="task_completed"),
        assistant_rec("SECRET-MACHINE-REPLY"),
        user_rec(wrap("the operator-looking second prompt"), 1),
        assistant_rec("SECRET-TYPED-REPLY"),
    ])
    # the trap, pinned: the flattened binder DOES bind this file against the two-send ledger
    assert vendor_binding.bind({str(path): [MACHINE_TEXT, wrap("the operator-looking second prompt")]},
                               [MACHINE_TEXT, "the operator-looking second prompt"],
                               cli="grok").status == vendor_binding.BOUND, \
        "fixture sanity: the positional match is full — the guard is the only door"
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates_grok", lambda since: [str(path)])
    monkeypatch.setattr(vendor_ingest, "ledger_sends",
                        lambda pane_id: vendor_ingest.LedgerKey(
                            sends=(MACHINE_TEXT, "the operator-looking second prompt"),
                            since=1718524530.0))
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "ledger_bind:unbindable"}
    rec_ = psr.lookup(PANE)
    assert rec_["effective_source"] == "screen"
    assert rec_["fallback_reason"] == "ledger_bind:unbindable"
    assert rec_["transcript_path"] == "" and rec_["session_uuid"] == ""
    text = chat_text(chatdir)
    assert "SECRET-MACHINE-REPLY" not in text
    assert "SECRET-TYPED-REPLY" not in text, \
        "a reply whose earlier prefix position was machine-supplied must never be written"


def test_the_guard_refuses_a_machine_supplied_prefix_position_directly(tmp_path):
    """The auditor's REPRO shape at the seam: [synthetic task_completed(A, pi 0), typed(B,
    pi 1)] against a two-send ledger [A, B]. The binder BOUNDs on the flattened sequence;
    the guard refuses because position 0 is machine-backed. The ALL-typed healthy session
    passes beside it."""
    path = chat_path(tmp_path)
    write_chat(path, [
        user_rec(MACHINE_TEXT, 0, synthetic="task_completed"),
        user_rec(wrap("B"), 1),
    ], events=False)
    assert pa._lane_prompts_align_in_prefix_grok(str(path), [MACHINE_TEXT, "B"]) is False
    healthy = chat_path(tmp_path, "019ff50c-0000-7000-8000-0000000000a1")
    write_chat(healthy, [user_rec(wrap(MACHINE_TEXT), 0), user_rec(wrap("B"), 1)],
               events=False)
    assert pa._lane_prompts_align_in_prefix_grok(str(healthy), [MACHINE_TEXT, "B"]) is True, \
        "the same two texts, BOTH operator-typed, bind — the marker, not the text, decides"


def test_ledger_fallback_binds_a_wrapper_then_typed_session(chatdir, tmp_path, monkeypatch):
    """The binder matches on the FILTERED sequence (wrappers dropped from both sides), so a
    healthy session that opens with an UNNUMBERED `<system-reminder>` record and continues
    with a real prompt occupies ONE binder position — the typed prompt. The guard's window
    is built over the same filtered sequence (a raw window sees only the wrapper and refuses
    a healthy bind): the pane binds and the typed reply lands."""
    bind_pending(minted_at="2026-08-14T08:00:00+03:00")
    path = chat_path(tmp_path)
    write_chat(path, [
        user_rec(WRAPPER_TEXT, None, synthetic="system_reminder"),
        user_rec(wrap("a distinctive operator prompt"), 0),
        assistant_rec("The typed reply, landed."),
    ])
    assert vendor_binding.usable_prompts([WRAPPER_TEXT, wrap("a distinctive operator prompt")],
                                         "grok") == ["a distinctive operator prompt"], \
        "fixture sanity: the binder's candidate sequence has ONE position — the typed prompt"
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": []})
    monkeypatch.setattr(pa, "_windowed_chat_candidates_grok", lambda since: [str(path)])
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
    assert "[provider_grok#0]" in text
    assert text.count("- assistant") == 1, "the unnumbered wrapper opened no group at all"


def test_the_prefix_window_is_over_the_FILTERED_sequence(tmp_path):
    """The filtered-window rule, pinned at the seam: a dropped wrapper occupies no binder
    position, so the typed prompt after it is position 0 of the window — guard True. The
    positional refusal survives alongside: a SAME text that PASSES the filter still windows
    the machine record first."""
    path = chat_path(tmp_path)
    write_chat(path, [
        user_rec(WRAPPER_TEXT, None, synthetic="system_reminder"),
        user_rec(wrap("a distinctive operator prompt"), 0),
    ], events=False)
    assert pa._lane_prompts_align_in_prefix_grok(str(path),
                                                 ["a distinctive operator prompt"]) is True
    # the SAME-text case, re-asserted against the filtered window: both SAME texts pass the
    # filter, so position 0 is still the machine record
    same_path = chat_path(tmp_path, "019ff50c-0000-7000-8000-0000000000b2")
    write_chat(same_path, [
        user_rec(SAME_TEXT, 0, synthetic="task_completed"),
        user_rec(wrap(SAME_TEXT), 1),
    ], events=False)
    assert pa._lane_prompts_align_in_prefix_grok(str(same_path), [SAME_TEXT]) is False


def test_restart_reattach_reverification_only_condemns_positive_evidence(chatdir, tmp_path, monkeypatch):
    """The bound session is re-verified against the pane's advertised fds once per
    coordinator process. A non-empty advertised set that EXCLUDES the recorded session id
    is a verdict; an empty set is not."""
    path = bind(tmp_path)
    ledger_user("hi")
    write_chat(path, [
        user_rec(wrap("hi"), 0),
        assistant_rec("the reply"),
    ])
    other = session_dir(tmp_path, "019ff50c-0000-7000-8000-0000000000b2")
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": [str(other)]})
    report = pc.tick([_pane()])
    assert report[PANE] == {"failed": "bound_transcript_not_held_by_pane"}
    assert psr.lookup(PANE)["effective_source"] == "screen"
    assert "the reply" not in chat_text(chatdir)


def test_restart_reattach_tolerates_an_empty_held_set(chatdir, tmp_path, monkeypatch):
    path = bind(tmp_path)
    ledger_user("hi")
    write_chat(path, [
        user_rec(wrap("hi"), 0),
        assistant_rec("still written"),
    ])
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: {"session_dirs": []})
    tick2()
    assert "still written" in chat_text(chatdir)
    assert psr.lookup(PANE)["effective_source"] == "provider"


# ------------------------------------------------------------- the /proc enumerator, for real

def test_grok_session_fds_walks_the_real_proc_tree(tmp_path):
    """No mocks: this very process holds session-dir-shaped fds open; the enumerator must
    find the session dir through the real /proc, exactly once, whether the held file is the
    chat JSONL or its `.lock` sidecar, and only while paths match the declared shape."""
    sdir = session_dir(tmp_path)
    sdir.mkdir(parents=True)
    chat = sdir / "chat_history.jsonl"
    chat.write_text("{}\n", encoding="utf-8")
    lock = sdir / "chat_history.jsonl.lock"
    lock.write_text("", encoding="utf-8")
    other = tmp_path / "not-a-session" / "chat_history.jsonl"
    other.parent.mkdir()
    other.write_text("{}\n", encoding="utf-8")
    with open(chat, "r", encoding="utf-8") as held, open(lock, "r", encoding="utf-8") as sidecar, \
            open(other, "r", encoding="utf-8") as noise:
        found = pa.grok_session_fds(os.getpid())
        assert found == {"session_dirs": [str(sdir)]}, found
    assert pa.grok_session_fds(None) is None
    assert pa.grok_session_fds("not-a-pid") is None


def test_held_session_ids_grok_reports_session_dir_names(monkeypatch):
    monkeypatch.setattr(pa, "grok_session_fds",
                        lambda pid: {"session_dirs": ["/home/x/.grok/sessions/%2Ftmp%2Fx/"
                                                      "019ff50c-cea1-7c72-a984-00f164784f86"]})
    assert pa.held_session_ids_grok({"pid": 1}) == {"019ff50c-cea1-7c72-a984-00f164784f86"}
    monkeypatch.setattr(pa, "grok_session_fds", lambda pid: None)
    assert pa.held_session_ids_grok({"pid": 1}) is None


# ----------------------------------------------------------------------- the pure record seam

def test_tail_settle_shape_matches_the_chat_stream():
    """Measured on 0.2.103 over all 132 files: a finished turn's last non-system record is
    an assistant with visible text and NO tool_calls; mid-tool ends on a call-carrying
    assistant (narrated or not) or a tool_result; reasoning is thinking in flight; a fresh
    prompt ends on a user record; the one-per-file system preamble answers nothing."""
    p = user_rec(wrap("hi"), 0)
    assert pa.tail_ends_on_text_grok([p]) is False
    a = assistant_rec("answer")
    assert pa.tail_ends_on_text_grok([p, a]) is True
    assert pa.tail_ends_on_text_grok([p, a, system_rec()]) is True, \
        "the preamble answers nothing — the reply still settles"
    assert pa.tail_ends_on_text_grok([p, reasoning_rec()]) is False, "thinking in flight"
    calling = assistant_rec("Starting.", calls=[("write", {"file_path": "/tmp/x"})])
    assert pa.tail_ends_on_text_grok([p, calling]) is False, \
        "narration before a tool call is not an ending"
    assert pa.tail_ends_on_text_grok([p, calling, tool_result_rec()]) is False
    assert pa.tail_ends_on_text_grok([p, backend_tool_call_rec()]) is False, \
        "a provider-side search is in flight"
    done = assistant_rec("done")
    assert pa.tail_ends_on_text_grok([p, calling, tool_result_rec(), done]) is True


def test_usable_prompt_grok_types_the_injections_and_unwraps_the_query():
    assert pa._usable_prompt_grok(user_rec(wrap("hello there"), 0)) == "hello there", \
        "the <user_query> unwrap is what makes the stored prompt equal to the ledger's send"
    assert pa._usable_prompt_grok(user_rec("bare text prompt", 0)) == "bare text prompt"
    # the synthetic door — whatever the text
    assert pa._usable_prompt_grok(user_rec("SECRET", 0, synthetic="task_completed")) == ""
    assert pa._usable_prompt_grok(user_rec("<system-reminder>SECRET</system-reminder>", None,
                                           synthetic="system_reminder")) == ""
    # the ordinal door — a user record without prompt_index is not a prompt
    assert pa._usable_prompt_grok(user_rec("SECRET", None)) == ""
    assert pa._usable_prompt_grok(
        user_rec("<user_info>\nOS Version: linux\n</user_info>", None)) == ""
    # the wrapper filter on a numbered record
    assert pa._usable_prompt_grok(user_rec("<system-reminder>SECRET</system-reminder>", 0)) == ""
    # assistant and tool_result records are never prompts
    assert pa._usable_prompt_grok(assistant_rec("hi")) == ""
    assert pa._usable_prompt_grok(tool_result_rec()) == ""


def test_record_when_grok_is_none_because_no_record_carries_a_timestamp():
    """Measured: zero timestamp fields in the entire chat_history corpus (the monotonic
    stamps of the card's ordering citation live on events/updates). The store stamps arrival
    time; the turn's ORDER is the prompt_index ordinal."""
    assert pa.record_when_grok([], {"uuids": ["index:1"]}) is None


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


def test_grok_spawn_under_provider_records_a_pending_binding_and_changes_NO_argv(settings, spawns):
    """grok HAS a mint flag (`-s/--session-id` starts a NEW conversation — verified on
    0.2.103's --help) and the gated card STILL prescribes the discovery track: the spawn
    argv is byte-for-byte today's plain `grok`, and the pane's record is a PENDING provider
    binding the coordinator's discovery branch resolves after spawn."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r = actions.spawn_agent_pane("grok")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("grok"), "no flag appended — the gate chose discovery"
    assert "--session-id" not in argv and "-s" not in argv
    rec = psr.lookup(r["pane_id"])
    assert rec is not None, "grok is governed by the setting now"
    assert rec["cli"] == "grok"
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "provider"
    assert rec["session_uuid"] == "" and rec["transcript_path"] == "", "bound AFTER spawn"
    assert rec["binding"] == "pending"
    assert psr.provider_panes()[r["pane_id"]], "screen-demoted from spawn, like claude"


def test_grok_spawn_under_screen_stays_byte_for_byte_today(settings, spawns):
    r = actions.spawn_agent_pane("grok")
    assert r["ok"] is True
    argv, _, _ = spawns[0]
    assert argv == config.agent_argv("grok")
    assert psr.lookup(r["pane_id"]) is None


def test_a_grok_identity_flag_spawn_is_out_of_scope_and_says_so(settings, spawns, monkeypatch):
    """`grok -r <id>` / `--continue` / `-s <uuid>` / `--fork-session` own the session
    identity — claude's identity-flag rule on grok's flag vocabulary: no provider record
    worth reading, permanent visible screen."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    base = config.agent_argv("grok")
    monkeypatch.setattr(config, "agent_argv",
                        lambda agent: [*base, "--resume", "019ff50c"] if agent == "grok" else base)
    r = actions.spawn_agent_pane("grok")
    rec = psr.lookup(r["pane_id"])
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "screen"
    assert "spawn_argv_carries_identity_flag" in rec["fallback_reason"]
    assert "--resume" in rec["fallback_reason"]
    assert not psr.provider_panes()


def test_a_grok_session_id_spawn_is_out_of_scope_too(settings, spawns, monkeypatch):
    """The mint flag itself is an identity token: an operator override carrying
    `-s/--session-id` pinned the session id — the pane is out of scope, labelled, exactly
    like a resume."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    base = config.agent_argv("grok")
    monkeypatch.setattr(config, "agent_argv",
                        lambda agent: [*base, "--session-id=019ff50c-cea1-7c72-a984-00f164784f86"]
                        if agent == "grok" else base)
    r = actions.spawn_agent_pane("grok")
    rec = psr.lookup(r["pane_id"])
    assert rec["effective_source"] == "screen"
    assert "--session-id" in rec["fallback_reason"]
    assert not psr.provider_panes()


def test_grok_ATTACHED_short_identity_flags_are_out_of_scope(settings, spawns, monkeypatch):
    """THE REWORK-#1 SPAWN FINDING: grok's value-taking short flags parse ATTACHED —
    verified live on 0.2.103 (`grok -s<uuid> --help` and `grok -r<id> --help` exit 0; an
    unknown attached short exits 2; `-c` takes no value so `-cfoo` is invalid). An override
    written `-s<uuid>` or `-r<id>` owns the session identity exactly like the spaced
    spelling: out of scope, permanent visible screen, never a pending provider record."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    base = config.agent_argv("grok")
    for attached, token in (("-s00000000-0000-7000-8000-000000000000", "-s"),
                            ("-r01a001fb-0c84-7853-bcf6-ee014d072145", "-r")):
        monkeypatch.setattr(config, "agent_argv",
                            lambda agent, f=attached: [*base, f] if agent == "grok" else base)
        r = actions.spawn_agent_pane("grok")
        assert r["ok"] is True
        rec = psr.lookup(r["pane_id"])
        assert rec is not None, attached
        assert rec["requested_source"] == "provider"
        assert rec["effective_source"] == "screen", f"{attached} bypassed the identity gate"
        assert "spawn_argv_carries_identity_flag" in rec["fallback_reason"]
        assert token in rec["fallback_reason"].split(":")[1].split(",")
        assert not psr.provider_panes()
        psr.mark_fallback(r["pane_id"], "test cleanup")  # keep the next iteration isolated


def test_a_running_grok_pane_keeps_its_source_when_the_setting_flips(settings, spawns):
    r_screen = actions.spawn_agent_pane("grok")
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r_provider = actions.spawn_agent_pane("grok")
    settings.save({"chat_history": {"transcript_source": "screen"}})
    r_screen2 = actions.spawn_agent_pane("grok")
    assert psr.lookup(r_screen["pane_id"]) is None
    assert psr.lookup(r_screen2["pane_id"]) is None
    assert psr.lookup(r_provider["pane_id"])["effective_source"] == "provider"
