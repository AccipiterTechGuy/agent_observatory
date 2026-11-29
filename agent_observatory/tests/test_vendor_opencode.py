"""vendor_opencode — the SQLite store's records -> owned turns, over SYNTHETIC records.

FIXTURES, NOT REAL FILES. Record shapes follow the reader's per-message shape
(`vendor_ingest.read_opencode_session` over the measured 1.18.16 schema: thin `message`/`part`
rows, the typed record in `data`) and every count cited is the 2026-08-15 live-store census
(383 sessions / 7,216 messages / 29,821 parts — `vendor_opencode`'s docstring). Every byte of
CONTENT here is invented — operator transcripts stay out of Git history entirely, by standing
rule.

THE TYPED-OWNERSHIP PINS ARE THE CARD: text parts → Conversation-owned, the tool/hidden kinds →
never. And opencode's version of the family's trap is the PART-LEVEL one: one assistant message
interleaves reasoning (4,401 measured), visible text (3,201) and tool calls (8,187), so a
message-level rule would leak reasoning as prose or eat the reply it rides with.
"""
from __future__ import annotations

from chat_history import vendor_opencode as vo
from chat_history import vendor_turns
from chat_history.chain import ASSISTANT, CODE, TOOL, UNKNOWN, USER


def part(pid, ptype, **data):
    return {"id": pid, "time_created": 1_786_000_000_000, "time_updated": 1_786_000_000_000,
            "data": {"type": ptype, **data}}


def msg(mid, role, parts, *, parent=None, completed=True):
    data = {"role": role, "agent": "build",
            "model": {"providerID": "minimax", "modelID": "MiniMax-M3"},
            "time": {"created": 1_786_000_000_000}}
    if role == "assistant":
        data.update({"mode": "build", "modelID": "MiniMax-M3", "providerID": "minimax",
                     "parentID": parent, "path": {"cwd": "/tmp/x", "root": "/tmp/x"},
                     "tokens": {"input": 1, "output": 1, "reasoning": 0, "cache": 0, "total": 2},
                     "cost": 0})
        if completed:
            data["time"]["completed"] = 1_786_000_000_001
            data["finish"] = "stop"
    return {"id": mid, "session_id": "ses_test", "time_created": 1_786_000_000_000,
            "time_updated": 1_786_000_000_000, "data": data, "parts": parts}


def test_text_parts_are_conversation_owned_and_nothing_else_is():
    """THE CARD'S TYPED OWNERSHIP, PINNED: user/assistant text → USER/ASSISTANT; reasoning →
    ASSISTANT but HIDDEN (opencode's reasoning is PLAINTEXT — nothing here is encrypted — and
    hidden anyway, by kind); tool/step/patch → never conversation; patch → CODE with the typed
    `files`; the writing tools (`edit`/`write`) → CODE with `filePath`."""
    assert "reasoning" in vendor_turns.HIDDEN_KINDS, "the hidden set must know opencode's word"
    turns = vo.turns([
        msg("msg_u1", "user", [part("p1", "text", text="tell me a story")]),
        msg("msg_a1", "assistant", [
            part("p2", "reasoning", text="SECRET-REASONING", time={"start": 1, "end": 2}),
            part("p3", "step-start", snapshot="abc"),
            part("p4", "text", text="Once upon a tide…", time={"start": 1, "end": 2}),
            part("p5", "tool", tool="read", callID="c1",
                 state={"status": "completed", "input": {"filePath": "/tmp/x/notes.txt"},
                        "output": "SECRET-TOOL-OUTPUT", "time": {}}),
            part("p6", "tool", tool="edit", callID="c2",
                 state={"status": "completed",
                        "input": {"filePath": "/tmp/x/story.py", "oldString": "a",
                                  "newString": "b"}, "output": "ok", "time": {}}),
            part("p7", "step-finish", reason="tool-calls", cost=0.0, tokens={}),
            part("p8", "patch", files=["/tmp/x/story.py"], hash="deadbeef"),
        ], parent="msg_u1"),
    ])
    kinds = {(t.owner, t.kind) for t in turns}
    assert (USER, "user") in kinds and (ASSISTANT, "assistant") in kinds
    assert (ASSISTANT, "reasoning") in kinds
    assert (TOOL, "read") in kinds and (CODE, "edit") in kinds and (CODE, "patch") in kinds
    edit = next(t for t in turns if t.kind == "edit")
    assert edit.paths == ("/tmp/x/story.py",), "the code axis names the file, typed"
    patch = next(t for t in turns if t.kind == "patch")
    assert patch.paths == ("/tmp/x/story.py",)
    assert all(not t.hidden for t in turns if t.kind in ("user", "assistant"))
    assert next(t for t in turns if t.kind == "reasoning").hidden
    convo = vendor_turns.conversation(turns)
    assert [t.text for t in convo] == ["tell me a story", "Once upon a tide…"]
    assert "step-start" not in {t.kind for t in turns} \
        and "step-finish" not in {t.kind for t in turns}, "scaffolding is counted, not turned"
    unread = vo.unread([msg("msg_a1", "assistant", [
        part("p3", "step-start"), part("p7", "step-finish", reason="stop")], parent="msg_u1")])
    assert unread["scaffold_parts"] == {"step-start": 1, "step-finish": 1}


def test_the_synthetic_compaction_text_is_never_the_operators():
    """opencode's one machine text in the user role: `synthetic: true` (2 of 841 user text
    parts measured — the compaction re-injection, one with `metadata.compaction_continue`).
    TYPED, kept, kinded, owned UNKNOWN — grok's `synthetic_reason` rule on opencode's flag."""
    turns = vo.turns([msg("msg_u1", "user", [
        part("p1", "text", text="Previous context compacted. SECRET-COMPACTION",
             synthetic=True, metadata={"compaction_continue": True}),
        part("p2", "compaction", auto=True, tail_start_id="msg_x"),
    ])])
    assert {(t.owner, t.kind) for t in turns} == {(UNKNOWN, "synthetic"), (UNKNOWN, "compaction")}
    assert not vendor_turns.conversation(turns)


def test_a_file_part_is_an_attachment_beside_the_prompt_not_a_turn_of_theirs():
    """5 measured: {filename, mime, source:{path,text,type}, url} rides BESIDE the typed text —
    codex's `input_image` rule: the operator typed the prompt, not the attachment."""
    turns = vo.turns([msg("msg_u1", "user", [
        part("p1", "file", filename="notes.txt", mime="text/plain",
             source={"type": "file", "path": "/tmp/x/notes.txt", "text": "SECRET-FILE-BODY"},
             url="file:///tmp/x/notes.txt"),
        part("p2", "text", text="explain this file"),
    ])])
    file_turn = next(t for t in turns if t.kind == "file")
    assert file_turn.owner == TOOL and file_turn.paths == ("/tmp/x/notes.txt",)
    assert "SECRET-FILE-BODY" not in file_turn.text
    assert [t.text for t in vendor_turns.conversation(turns)] == ["explain this file"]


def test_an_unknown_part_type_or_role_is_VISIBLE_never_dropped():
    """The fail-safe covers the new shape: opencode self-updates, and a part type or message
    role this build has not met becomes a row an operator can see, not a hole."""
    turns = vo.turns([
        msg("msg_a1", "assistant", [part("p1", "quantum-leap", payload={})], parent="msg_u1"),
        msg("msg_z1", "moderator", [part("p2", "text", text="hi")]),
    ])
    assert (UNKNOWN, "part:quantum-leap") in {(t.owner, t.kind) for t in turns}
    assert (UNKNOWN, "message:moderator") in {(t.owner, t.kind) for t in turns}
    unread = vo.unread([
        msg("msg_a1", "assistant", [part("p1", "quantum-leap")], parent="msg_u1"),
        msg("msg_z1", "moderator", []),
    ])
    assert unread["unknown_part_types"] == {"quantum-leap": 1}
    assert unread["unknown_message_roles"] == {"moderator": 1}


def test_the_records_door_refuses_a_bare_str_and_a_dict_and_reads_an_iterator():
    """`records()`'s contract, pinned at THIS parser too — qwen's silent-empty-iterator defect
    and the character-set confusion both shipped once already in this family."""
    recs = [msg("msg_u1", "user", [part("p1", "text", text="hi")])]
    assert len(vo.turns(recs)) == 1
    assert len(vo.turns(iter(recs))) == 1, "a streaming caller must not read as an empty parse"
    assert vo.turns("msg_u1") == [], "a bare str would iterate as characters"
    assert vo.turns(recs[0]) == [], "a single dict would iterate as KEYS"


def test_model_of_reports_the_newest_carrier():
    """assistant carries modelID/providerID flat (6,373/6,373), user under `model` (843/843);
    the last carrier in stream order answers, so a switched model reports what it finished on."""
    recs = [
        msg("msg_u1", "user", [part("p1", "text", text="hi")]),
        msg("msg_a1", "assistant", [part("p2", "text", text="hello")], parent="msg_u1"),
    ]
    assert vo.model_of(recs) == "minimax/MiniMax-M3"
    recs[1]["data"]["modelID"] = "MiniMax-M4"
    assert vo.model_of(recs) == "minimax/MiniMax-M4", "the newest value wins"
    assert vo.model_of([msg("msg_u1", "user", [part("p1", "text", text="hi")])]) == \
        "minimax/MiniMax-M3", "a session with no reply yet still answers"
    assert vo.model_of([]) is None


def test_the_census_reports_content_not_just_classification():
    """`empty`/`pathless` are the sensitive instruments: a code turn without a path is hollow
    for every purpose the axis serves (the 13 measured `write` failures carry no filePath —
    their state.error does)."""
    turns = vo.turns([
        msg("msg_u1", "user", [part("p1", "text", text="hi")]),
        msg("msg_a1", "assistant", [
            part("p2", "tool", tool="write", callID="c1",
                 state={"status": "error", "input": {}, "error": "denied"}),   # no filePath
            part("p3", "reasoning", text=""),
        ], parent="msg_u1"),
    ])
    counts = vendor_turns.census(turns)
    assert counts[USER]["turns"] == 1
    assert counts[CODE]["turns"] == 1 and counts[CODE]["pathless"] == 1
    assert counts[ASSISTANT]["turns"] == 1 and counts[ASSISTANT]["empty"] == 1
