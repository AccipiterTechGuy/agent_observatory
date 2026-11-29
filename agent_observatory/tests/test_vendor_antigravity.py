"""The antigravity vendor parser — `chat_history/vendor_antigravity`, over SYNTHETIC records.

FIXTURES, NOT REAL FILES. Row shapes follow the measured 1.1.12/1.1.13 transcript_full census
(the module's docstring carries the counts) but every byte of CONTENT is invented here — the
operator's transcripts stay out of Git history entirely, by standing rule.

THE TWO THINGS THIS FILE EXISTS TO PIN. (1) The ownership table: a PLANNER_RESPONSE's `content`
is Conversation-owned and nothing else is — not its `tool_calls` payload, not RUN_COMMAND, not
CHECKPOINT (the compaction wrapper), not the system-injection rows. (2) The envelope strip is
QUOTING-SAFE both directions: a typed prompt containing literal `<USER_REQUEST>` text as prose
keeps those bytes, and only the envelope's own tags are ever stripped.
"""
from __future__ import annotations

import pytest

from chat_history import vendor_antigravity as va
from chat_history import vendor_turns
from chat_history.chain import ASSISTANT, CODE, TOOL, UNKNOWN, USER


def user_input(text, *, step=0, envelope=True):
    content = (f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n"
               f"<ADDITIONAL_METADATA>\nThe current local time is: t.\n</ADDITIONAL_METADATA>"
               ) if envelope else text
    return {"step_index": step, "source": "USER_EXPLICIT", "type": "USER_INPUT",
            "status": "DONE", "created_at": "2026-08-15T12:00:00Z", "content": content}


def planner(step, *, content=None, tool_calls=None):
    rec = {"step_index": step, "source": "MODEL", "type": "PLANNER_RESPONSE",
           "status": "DONE", "created_at": "2026-08-15T12:00:01Z"}
    if content is not None:
        rec["content"] = content
    if tool_calls is not None:
        rec["tool_calls"] = tool_calls
    return rec


def row(rtype, step, **kw):
    return {"step_index": step, "source": "MODEL", "type": rtype, "status": "DONE",
            "created_at": "2026-08-15T12:00:02Z", **kw}


# ---------------------------------------------------------------------- the ownership table

def test_user_input_is_the_operator_with_the_envelope_stripped():
    [turn] = va.turns([user_input("tell me a story")])
    assert turn.owner == USER and turn.kind == "USER_INPUT"
    assert turn.text == "tell me a story", "the envelope is not conversation"


def test_planner_response_content_is_conversation_owned():
    [turn] = va.turns([planner(5, content="The visible reply.")])
    assert (turn.owner, turn.kind, turn.text) == (ASSISTANT, "PLANNER_RESPONSE",
                                                  "The visible reply.")


def test_planner_response_tool_calls_are_never_conversation():
    turns = va.turns([planner(5, tool_calls=[{"name": "run_command",
                                              "args": {"CommandLine": "ls -la"}}])])
    assert len(turns) == 1
    assert turns[0].owner == TOOL and turns[0].kind == "run_command"
    assert "CommandLine: ls -la" in turns[0].text, "the call IS the arguments (claude's rule)"
    assert vendor_turns.conversation(turns) == []


def test_a_row_carrying_BOTH_content_and_tool_calls_yields_both_owners():
    """484 of the corpus's PLANNER_RESPONSE rows carry both: the reply text is conversation,
    the calls are tool traffic — one row, two owned turns, content first."""
    turns = va.turns([planner(5, content="Let me check that.",
                              tool_calls=[{"name": "view_file", "args": {"Path": "/x"}}])])
    assert [(t.owner, t.kind) for t in turns] == [(ASSISTANT, "PLANNER_RESPONSE"),
                                                  (TOOL, "view_file")]
    assert [t.text for t in vendor_turns.conversation(turns)] == ["Let me check that."]


def test_a_planner_response_with_neither_payload_yields_nothing():
    """83 measured: an empty step. No turn at all — and crucially no EMPTY conversation row."""
    assert va.turns([planner(5)]) == []


@pytest.mark.parametrize("rtype", ["RUN_COMMAND", "VIEW_FILE", "GENERIC", "GREP_SEARCH",
                                   "LIST_DIRECTORY", "SEARCH_WEB", "READ_URL_CONTENT",
                                   "INVOKE_SUBAGENT", "ASK_QUESTION"])
def test_tool_rows_are_tool_owned_and_never_conversation(rtype):
    [turn] = va.turns([row(rtype, 9, content="SECRET-TOOL-BODY")])
    assert turn.owner == TOOL and turn.kind == rtype and turn.text == "SECRET-TOOL-BODY"
    assert vendor_turns.conversation([turn]) == []


@pytest.mark.parametrize("rtype", ["CODE_ACTION", "GENERATE_IMAGE"])
def test_code_rows_are_code_owned_and_carry_their_file_paths(rtype):
    [turn] = va.turns([row(rtype, 9, content="Created file file:///tmp/x/y.py with content.")])
    assert turn.owner == CODE and turn.kind == rtype
    assert turn.paths == ("/tmp/x/y.py",), "the code axis's stated paths"
    assert vendor_turns.conversation([turn]) == []


def test_run_command_keeps_its_output_and_exit_code_as_tool_text():
    [turn] = va.turns([row("RUN_COMMAND", 3, exit_code=0, content="stdout here")])
    assert turn.owner == TOOL and turn.text == "stdout here"


def test_error_message_keeps_the_error_text_not_an_absence():
    [turn] = va.turns([row("ERROR_MESSAGE", 3, error="invalid tool call: no such file")])
    assert turn.owner == TOOL and turn.kind == "ERROR_MESSAGE"
    assert turn.text == "invalid tool call: no such file"


def test_checkpoint_is_the_compaction_wrapper_kept_visible_never_conversation():
    """kimi's `_WRAPPER` precedent: the truncation summary is not the operator and not the
    reply — kept, marked, rendered nowhere."""
    [turn] = va.turns([row("CHECKPOINT", 4, source="SYSTEM",
                           content="{{ CHECKPOINT 0 }}\nThe earlier parts…truncated")])
    assert turn.owner == UNKNOWN and turn.kind == "CHECKPOINT"
    assert "truncated" in turn.text, "kept visible — a deletion is unrecoverable"
    assert vendor_turns.conversation([turn]) == []


@pytest.mark.parametrize("rtype", ["CONVERSATION_HISTORY", "EPHEMERAL_MESSAGE", "SYSTEM_MESSAGE"])
def test_marker_and_system_injection_rows_are_dropped_and_counted(rtype):
    records = [row(rtype, 1, source="SYSTEM", content="an injection, never the user")]
    assert va.turns(records) == []
    assert va.unread(records)["dropped_rows"] == {rtype: 1}


def test_an_unenumerated_row_type_stays_visible_as_unknown():
    [turn] = va.turns([row("VOICE_TRANSCRIPTION", 7, content="new shape")])
    assert turn.owner == UNKNOWN and turn.kind == "unenumerated:VOICE_TRANSCRIPTION"
    assert turn.text == "new shape", "a format change becomes a row, never a shortfall"
    assert va.unread([row("VOICE_TRANSCRIPTION", 7)])["unknown_row_types"] == {
        "VOICE_TRANSCRIPTION": 1}


# --------------------------------------------------------------------- the envelope strip

def test_the_strip_recovers_the_typed_prompt_verbatim():
    assert va.user_request_text(
        "<USER_REQUEST>\nhi\n</USER_REQUEST>\n"
        "<ADDITIONAL_METADATA>\nThe current local time is: t.\n</ADDITIONAL_METADATA>") == "hi"


def test_the_strip_survives_a_third_envelope_block():
    """1.1.13 appends `<USER_SETTINGS_CHANGE>` after the metadata block — measured live."""
    assert va.user_request_text(
        "<USER_REQUEST>\nhi\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nx\n</ADDITIONAL_METADATA>"
        "\n<USER_SETTINGS_CHANGE>\ny\n</USER_SETTINGS_CHANGE>") == "hi"


def test_the_strip_keeps_prose_USER_REQUEST_text_both_directions():
    """THE QUOTING PIN (the card's acceptance): a prompt TALKING ABOUT the tags keeps them —
    only the envelope's own close tag, the one abutting the metadata block, is stripped."""
    assert va.user_request_text(
        "<USER_REQUEST>\nwhat does <USER_REQUEST> mean?\n</USER_REQUEST>\n"
        "<ADDITIONAL_METADATA>\nx\n</ADDITIONAL_METADATA>") == "what does <USER_REQUEST> mean?"
    assert va.user_request_text(
        "<USER_REQUEST>\nUse <USER_REQUEST> and </USER_REQUEST> as prose\n</USER_REQUEST>\n"
        "<ADDITIONAL_METADATA>\nx\n</ADDITIONAL_METADATA>"
    ) == "Use <USER_REQUEST> and </USER_REQUEST> as prose"


def test_the_strip_is_fail_closed_off_the_measured_shape():
    """No metadata block (never measured) → the content comes back UNTOUCHED: alignment then
    holds rather than match a mis-stripped prompt."""
    bare = "<USER_REQUEST>\nhi\n</USER_REQUEST>"
    assert va.user_request_text(bare) == bare
    assert va.user_request_text("typed with no envelope") == "typed with no envelope"
    assert va.user_request_text(None) == ""


def test_a_typed_trailing_newline_survives_but_the_envelopes_does_not():
    assert va.user_request_text(
        "<USER_REQUEST>\nline one\n\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nx"
        "\n</ADDITIONAL_METADATA>") == "line one\n"


# --------------------------------------------------------------------- the stream surface

def test_a_realistic_stream_renders_only_the_two_conversational_owners():
    """The screen-path defect, closed by type: tool/code/checkpoint rows ride the stream and
    NONE of them reaches the conversation view."""
    records = [
        user_input("hi", step=0),
        row("CONVERSATION_HISTORY", 1, source="SYSTEM"),
        planner(2, tool_calls=[{"name": "list_dir", "args": {"DirectoryPath": "/x"}}]),
        row("LIST_DIRECTORY", 3, content='{"name":"a.py"}'),
        row("CHECKPOINT", 4, source="SYSTEM", content="{{ CHECKPOINT 0 }}\nsummary"),
        planner(5, content="Hello! How can I help?"),
    ]
    convo = vendor_turns.conversation(va.turns(records))
    assert [(t.owner, t.text) for t in convo] == [(USER, "hi"),
                                                  (ASSISTANT, "Hello! How can I help?")]
    census = vendor_turns.census(va.turns(records))
    assert census[TOOL]["turns"] == 2 and census[UNKNOWN]["turns"] == 1


def test_the_records_door_streams_and_refuses_a_bare_mapping():
    records = [user_input("hi", step=0), planner(1, content="hello")]
    assert len(va.turns(iter(records))) == 2, "an iterator is a legitimate records door"
    assert va.turns(records[0]) == [], "one record handed over as itself is not a stream"
    assert va.turns("not records") == []


def test_model_is_never_recordable_from_this_store():
    assert va.model_of([user_input("hi"), planner(1, content="x")]) is None
