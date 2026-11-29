"""Kimi's wire.jsonl as the source of ownership — step 4, and the one that retires the merge.

FIXTURES, NOT THE REAL FILES, for the same reason as the claude parser: they live under ``~/.kimi``,
outside the repo. The records below are the shapes those files actually contain; the figures are
recorded in ``OBSERVED`` with the moment they were taken.
"""
import pytest

from chat_history import chain
from chat_history import vendor_kimi as vk
from chat_history.vendor_turns import census, conversation


def wire(event, payload=None, **extra):
    return dict(extra, message={"type": event, "payload": payload if payload is not None else {}})


PROMPT = wire("TurnBegin", {"user_input": [{"type": "text", "text": "run the corpus protocol"}]})
REPLY = wire("ContentPart", {"type": "text", "text": "Reproducing the finding first."})
THINK = wire("ContentPart", {"type": "think", "think": "the tie path never consults it"})
SHELL = wire("ToolCall", {"type": "function", "id": "tool_1",
                          "function": {"name": "Shell",
                                       "arguments": '{"command": "pytest -q", "timeout": 120}'}})
WRITE = wire("ToolCall", {"type": "function", "id": "tool_2",
                          "function": {"name": "StrReplaceFile",
                                       "arguments": '{"path": "chat_history/chain.py",'
                                                    ' "edit": "- old\\n+ new"}'}})
RESULT = wire("ToolResult", {"tool_call_id": "tool_1",
                             "return_value": {"is_error": False, "output": "181 passed"}})
FAILED = wire("ToolResult", {"tool_call_id": "tool_1",
                             "return_value": {"is_error": True, "output": "command not found"}})


def test_the_whole_reply_arrives_in_ONE_record_which_is_what_retires_the_merge():
    """THE POINT OF STEP 4, in the card's own words: this "retires kimi's truncation rather than
    merging around it".

    Kimi is the CLI whose screen capture could not be reassembled — 62 screens sharing a
    3046/6345/2475-char prefix, and seven passes across eight splice families produced no candidate
    that beat crude concatenation. wire.jsonl is the protocol stream, so a reply is one ContentPart
    holding its whole text whether or not a terminal ever drew it. Measured: 19 real replies exceed
    3,046 chars and the longest is 20,967, all in single records."""
    long_reply = wire("ContentPart", {"type": "text", "text": "x" * 20_000})
    [turn] = vk.turns([long_reply])
    assert turn.owner == chain.ASSISTANT and len(turn.text) == 20_000


def test_ownership_needs_no_PAIR_here_because_the_event_type_IS_the_event():
    """The structural difference from claude, and it is worth naming. Claude's record `type` is a
    transport role — a tool_result rides in a record typed "user" — so ownership there must be
    keyed on (record type, block type). Kimi's `message.type` is the event itself."""
    got = {vk.turns([r])[0].owner for r in (PROMPT, REPLY, SHELL, RESULT)}
    assert got == {chain.USER, chain.ASSISTANT, chain.TOOL}
    assert vk.turns([RESULT])[0].owner == chain.TOOL, "not USER, the way claude's would be typed"


def test_ContentPart_is_the_ONE_event_whose_payload_type_decides():
    """Four fifths of what this event carries is thinking — 1023 think against 279 text across 26
    files — so collapsing ContentPart to a single owner would merge the visible reply with content
    that never reached a screen."""
    assert set(vk._OWNER_BY_CONTENT) == {"text", "think"}
    assert "ContentPart" not in vk._OWNER_BY_EVENT, "putting it there is how the two get merged"
    reply, think = vk.turns([REPLY])[0], vk.turns([THINK])[0]
    assert reply.owner == think.owner == chain.ASSISTANT
    assert not reply.hidden and think.hidden
    assert conversation([reply, think]) == [reply]


def test_a_WRITE_TOOL_is_the_whole_code_axis_because_kimi_has_no_file_history_record():
    """Claude writes a dedicated file-history record per file touched. Kimi writes none: a file
    change appears ONLY as a ToolCall to StrReplaceFile or WriteFile, carrying the edit itself. So
    the code axis is derived from the tool NAME, and getting that list wrong empties it silently —
    the defect this module family has already shipped once, 170 code turns of which 170 were
    empty."""
    [turn] = vk.turns([WRITE])
    assert turn.owner == chain.CODE
    assert turn.paths == ("chat_history/chain.py",)
    assert "edit" in turn.text, "the change itself, not just the fact that one happened"
    assert vk.turns([SHELL])[0].owner == chain.TOOL, "a non-writing tool is not code"


def test_the_code_axis_is_NOT_hollow_which_is_the_check_that_was_missing_last_time():
    counts = census(vk.turns([PROMPT, REPLY, SHELL, WRITE, RESULT]))
    assert counts[chain.CODE]["turns"] == 1
    assert counts[chain.CODE]["empty"] == 0 and counts[chain.CODE]["chars"] > 0
    assert counts[chain.CODE]["paths"] == 1


def test_the_owner_asymmetry_with_claude_is_DELIBERATE_and_costs_comparability():
    """A write is `code` here and `tool` in vendor_claude, because claude carries the change in a
    record type of its own and kimi does not. Stated as a test so nobody compares raw TOOL totals
    across the two vendors and reads the difference as a defect. What IS comparable is `paths`."""
    assert "StrReplaceFile" in vk._WRITE_TOOLS and "WriteFile" in vk._WRITE_TOOLS
    assert vk.turns([WRITE])[0].paths, "paths is the surface that IS comparable"


def test_arguments_are_a_JSON_STRING_and_a_broken_one_does_not_delete_the_call():
    """Kimi stores tool arguments as a string, not an object. A file being appended to by another
    process yields half-written lines as the normal case, and an unparsable call must stay visible
    rather than vanish."""
    broken = wire("ToolCall", {"function": {"name": "Shell", "arguments": '{"command": "pyt'}})
    [turn] = vk.turns([broken])
    assert turn.owner == chain.TOOL and "Shell" in turn.text
    assert turn.paths == ()


def test_a_FAILED_tool_result_is_marked_rather_than_read_as_empty():
    """An error that reads as an empty result is indistinguishable from a tool that returned
    nothing, and this module family's standing rule is that a deletion is unrecoverable."""
    assert vk.turns([RESULT])[0].kind == "ToolResult"
    assert vk.turns([FAILED])[0].kind == "ToolResult:error"
    assert vk.turns([FAILED])[0].text == "command not found"


@pytest.mark.parametrize("event", vk._NO_CONVERSATION)
def test_every_no_conversation_event_is_dropped_BY_NAME(event):
    """Eight event types, 1,736 of 4,681 records in one session, none of them conversation."""
    assert vk.turns([wire(event)]) == []
    assert vk.turns([{"type": event}]) == []


def test_an_UNENUMERATED_event_survives_as_unknown_rather_than_vanishing():
    """A protocol version bump looks exactly like this — wire.jsonl declares protocol_version 1.1
    in its own first record — and a parser that swallows it reports a clean transcript with holes."""
    [turn] = vk.turns([wire("QuantumEntangle", {"payload": 1})])
    assert turn.owner == chain.UNKNOWN and turn.kind == "unenumerated:QuantumEntangle"
    [part] = vk.turns([wire("ContentPart", {"type": "hologram"})])
    assert part.kind == "unenumerated:ContentPart/hologram"


def test_the_conversation_stream_contains_ZERO_tool_or_code_rows():
    conv = conversation(vk.turns([PROMPT, REPLY, THINK, SHELL, WRITE, RESULT]))
    assert [t.owner for t in conv] == [chain.USER, chain.ASSISTANT]


@pytest.mark.parametrize("shape", [
    {}, {"message": None}, {"message": {}}, {"message": {"type": "ToolCall"}},
    {"message": {"type": "TurnBegin", "payload": {"user_input": [None, 7]}}},
])
def test_a_malformed_record_does_not_raise(shape):
    vk.turns([shape])


#: MEASURED, NOT ASSERTED — the files are outside the repo and live.
OBSERVED = {
    "moment": "2026-08-07T23:4x+03:00, all 26 wire.jsonl files on this box",
    "records_one_session": 4681,
    "code_axis": {"turns": 110, "pathless_before": 27, "pathless_after": 3,
                  "distinct_write_paths_before": 44, "distinct_write_paths_after": 56,
                  "all_absolute": 56, "existing_on_disk": 16,
                  "WRONG_PATHS": {"was": 1, "now": 0,
                                  "the_one": "/home/s_size_multipliers: [1.5, 2.0, 3.0]…, a "
                                             "well-formed JSON join of a truncated path onto "
                                             "another call's YAML tail"}},
    "path_sources": {
        "by_argument_reassembly": 57, "by_toolresult_display": 55, "agreeing": 53,
        "reassembly_only": 4, "result_only": 2,
        "why_both": "neither is complete: the result is authoritative but absent for interrupted "
                    "calls, and reassembly reaches 4 the results never mention",
        "precedence": "the result WINS — it is keyed by tool_call_id, which is attribution, "
                      "where reassembly is inference",
    },
    "streamed_arguments": {
        "calls_opened_incomplete": 162,
        "reassembled": 149,
        "fragments_left_loose_before": 159, "chars_before": 60_962,
        "fragments_left_loose_after": 10, "chars_after": 5_336,
        "by_stream_order_instead": 122,
        "guessing_among_ambiguous_would_add": 1,
        "and_would_have_filed": 'a `{"query` fragment as a `{"path`, a web search as a file change',
    },
    "unenumerated": {"one_session": 0, "all_26_files": 53,
                     "were": {"TurnEnd": 48, "StepRetry": 4, "Notification": 1},
                     "now": 0,
                     "lesson": "the extractor was verified against a sample and the FILE SET "
                               "was not — the third time this card has made that mistake"},
    "shell_ceiling": {"calls": 777, "mutating_without_a_path": 91,
                      "note": "~150 before excluding 2>&1 fd redirects, >= comparisons and "
                              ">/dev/null discards; quotable only after printing what survived"},
    "wrapper_marking": {"wire_prompts": 136, "matching_our_boilerplate": 0,
                        "why_it_is_there_anyway": "context*.jsonl carries 3, and vendor_kimi does "
                                                  "not read that format"},
    "THE_MERGE_RETIRED": {
        "visible_replies_all_files": 415,
        "longer_than_2475_chars": 23,
        "longer_than_3046_chars": 19,
        "longer_than_6345_chars": 8,
        "longest_single_reply": 20967,
        "why_those_bars": "3046/6345/2475 are the shared-prefix figures recorded for kimi's blind "
                          "screen capture; every reply above them needed a merge that never worked",
    },
    "NEVER_ON_A_SCREEN": {
        "think_turns": 1023, "think_chars": 238_068,
        "note": "content no screen-scraper recovers at ANY merge quality, because it was never drawn",
    },
}


def test_the_observed_figures_are_internally_consistent():
    """Every hand-entered number on this card has been wrong within two passes."""
    obs = OBSERVED
    c = obs["code_axis"]
    assert c["pathless_after"] < c["pathless_before"], "the defect an earlier pass fixed"
    assert c["distinct_write_paths_after"] > c["distinct_write_paths_before"]
    assert c["WRONG_PATHS"]["now"] == 0 and c["WRONG_PATHS"]["was"] == 1
    assert c["all_absolute"] == c["distinct_write_paths_after"], (
        "a relative path here would be a reassembly artefact the result did not confirm")
    src = obs["path_sources"]
    assert src["agreeing"] + src["reassembly_only"] == src["by_argument_reassembly"]
    assert src["agreeing"] + src["result_only"] == src["by_toolresult_display"]
    s_ = obs["streamed_arguments"]
    assert s_["reassembled"] < s_["calls_opened_incomplete"], "not all of them, and it says so"
    assert s_["reassembled"] > s_["by_stream_order_instead"], "better than the positional rule"
    assert s_["fragments_left_loose_after"] < s_["fragments_left_loose_before"]
    assert obs["unenumerated"]["one_session"] == 0 and obs["unenumerated"]["all_26_files"] == 53, (
        "the claim that was true of one session and false of the set")
    assert obs["unenumerated"]["now"] == 0
    m = obs["THE_MERGE_RETIRED"]
    assert m["longer_than_2475_chars"] >= m["longer_than_3046_chars"] >= m["longer_than_6345_chars"]
    assert m["longest_single_reply"] > 6345, "the bar the screen path could not clear"
    assert obs["code_axis"]["pathless_after"] < obs["code_axis"]["turns"]


# ---- streamed tool arguments -------------------------------------------------------------------
# Kimi emits a long tool call as a truncated ToolCall plus ToolCallPart fragments. The fragments
# carry no tool_call_id, which is the whole difficulty.
STREAMED = wire("ToolCall", {"type": "function", "id": "tool_9",
                             "function": {"name": "WriteFile",
                                          "arguments": '{"path": "/srv/example/ports'}})
FRAGMENT = wire("ToolCallPart", {"arguments_part": '.py", "content": "PORT = 8131"}'})
OTHER_OPEN = wire("ToolCall", {"type": "function", "id": "tool_8",
                               "function": {"name": "SearchWeb", "arguments": '{"query'}})
# The real collision, taken from the corpus: this fragment completes `{"query` and `{"path` into
# two equally valid objects, so "it parses" alone cannot say which call it belongs to.
OPEN_PATH = wire("ToolCall", {"type": "function", "id": "tool_7",
                              "function": {"name": "WriteFile", "arguments": '{"path'}})
COLLIDING = wire("ToolCallPart", {"arguments_part": '": "clawd/HEARTBEAT.md"}'})


def test_a_STREAMED_tool_call_is_reassembled_and_recovers_its_path():
    """The misdiagnosis this fixes: the first version read a truncated ToolCall as "a partially
    written line ... a file another process is appending to" — a read-while-writing race. It is
    not. Kimi STREAMS arguments and the continuation is a few records later in the SAME file.

    27 of 110 write calls carried no path because of it, while their fragments sat in the stream as
    159 free-floating turns holding 60,962 chars: the same information twice, in the wrong shape."""
    [turn] = vk.turns([STREAMED, FRAGMENT])
    assert turn.owner == chain.CODE
    assert turn.paths == ("/srv/example/ports.py",)
    assert "PORT = 8131" in turn.text
    assert not [t for t in vk.turns([STREAMED, FRAGMENT]) if t.kind == "ToolCallPart"], (
        "the fragment is folded into the call, not left beside it")


def test_the_join_is_SELF_VALIDATING_rather_than_positional():
    """A fragment joins an open call when the concatenation parses as complete JSON — the data
    confirming the join, not a guess about ordering. Correlating by stream order instead recovers
    122 of 162 and mis-attaches, because more than one call is open at once in 183 of 1,133 cases."""
    turns = vk.turns([OTHER_OPEN, STREAMED, FRAGMENT])
    write = [t for t in turns if t.owner == chain.CODE]
    assert len(write) == 1 and write[0].paths == ("/srv/example/ports.py",), (
        "the fragment completed the WriteFile, not the older SearchWeb that was opened first")


def test_an_AMBIGUOUS_fragment_is_refused_and_stays_visible():
    """The case that decides the rule. A fragment `": "..."}` completes `{"query` and `{"path`
    equally well — both parse — so attaching it to the first would file a web search as a file
    change. Refusing costs exactly one distinct path out of 58 across the corpus; a wrong path in
    the code axis costs more than that.

    And the fragment is not deleted: it stays a `tool` turn, because a leak is visible and
    recoverable while a deletion is neither."""
    import json as _json
    assert _json.loads('{"query' + COLLIDING["message"]["payload"]["arguments_part"])
    assert _json.loads('{"path' + COLLIDING["message"]["payload"]["arguments_part"]), (
        "the fixture is only a test of ambiguity if BOTH candidates really parse")
    turns = vk.turns([OTHER_OPEN, OPEN_PATH, COLLIDING])
    assert [t for t in turns if t.kind == "ToolCallPart"], "kept, not swallowed"
    assert not [t for t in turns if t.owner == chain.CODE and t.paths], (
        "and no path was invented for either candidate")


def test_a_ToolResult_closes_its_call_so_a_later_fragment_cannot_attach_to_it():
    done = wire("ToolResult", {"tool_call_id": "tool_9",
                               "return_value": {"is_error": False, "output": "written"}})
    turns = vk.turns([STREAMED, done, FRAGMENT])
    assert [t for t in turns if t.kind == "ToolCallPart"], "the closed call is no longer a candidate"


def test_the_census_counts_PATHLESS_because_empty_was_not_enough():
    """`empty` counts TEXT. Kimi's code turns all had text and 27 of 110 had no path, so the axis
    read fully populated while a quarter of it named no file — the same illusion as claude's hollow
    axis, moved one column across."""
    counts = census(vk.turns([STREAMED]))   # unresolved: has text, has no path
    assert counts[chain.CODE]["empty"] == 0, "text is present, so `empty` sees nothing wrong"
    assert counts[chain.CODE]["pathless"] == 1, "and this is the number that does"
    assert census(vk.turns([STREAMED, FRAGMENT]))[chain.CODE]["pathless"] == 0


def test_the_events_that_only_a_MULTI_FILE_sweep_revealed_are_enumerated():
    """"Zero unenumerated shapes" was measured on ONE session. Across all 26 wire files there were
    53: TurnEnd 48, StepRetry 4, Notification 1. TurnEnd is a core protocol event — the close of
    every TurnBegin — and it was in no table and no docstring.

    Nothing was lost, because the fail-safe kept them as `unknown`. It was a coverage-and-claim
    defect, and it is the same shape as the file-set mistakes this card keeps making: the extractor
    gets verified against a sample and the FILE SET does not."""
    for event in ("TurnEnd", "StepRetry", "Notification"):
        assert event in vk._NO_CONVERSATION, event
        assert vk.turns([wire(event)]) == []


def test_our_own_boilerplate_is_marked_in_kimi_too():
    """Latent rather than live: 0 of 136 wire prompts match today. It matters for `context*.jsonl`,
    which this module does not read and where three `<system>Previous context has been compacted`
    prompts do."""
    [turn] = vk.turns([wire("TurnBegin", {"user_input": [
        {"type": "text", "text": "<system-reminder>the task tools have not been used</system-reminder>"}]})])
    assert turn.owner == chain.USER and turn.kind == "wrapper" and turn.hidden


# ---- the tool RESULT is authoritative -----------------------------------------------------------
# A ToolResult is keyed by tool_call_id — the identifier a ToolCallPart does not carry — and its
# display[] states the path the tool actually touched.
TRUE_PATH = "/srv/example/master_strategies/01_dirty_hedge_btc_futures_short.yaml"
STREAMED_WRITE = wire("ToolCall", {"type": "function", "id": "tool_flJrHD",
                                   "function": {"name": "WriteFile",
                                                "arguments": '{"path": "/home/s'}})
STRAY = wire("ToolCallPart", {"arguments_part": '_size_multipliers: [1.5, 2.0]\\n"}'})
WRITE_RESULT = wire("ToolResult", {
    "tool_call_id": "tool_flJrHD",
    "return_value": {"is_error": False, "output": "",
                     "message": "File successfully overwritten. Current size: 1968 bytes.",
                     "display": [{"type": "diff", "path": TRUE_PATH,
                                  "old_text": "", "new_text": "id: DIRTY_HEDGE"}]}})


def test_the_RESULT_states_the_path_and_overrides_whatever_the_arguments_reassembled():
    """The fix for a confident wrong path, and it removes the guess rather than tuning it.

    Reassembly infers which fragment belongs to which call. A ToolResult is keyed by
    tool_call_id — the identifier ToolCallPart lacks — and reports what the tool DID. Found only
    after a wrong path reached the axis; the argument side is now the fallback, not the source."""
    turns = vk.turns([STREAMED_WRITE, STRAY, WRITE_RESULT])
    code = [t for t in turns if t.owner == chain.CODE]
    assert len(code) == 1 and code[0].paths == (TRUE_PATH,)


def test_the_exact_corpus_failure_no_longer_produces_a_path_that_cannot_exist():
    """The real one, in full: `{"path": "/home/s` absorbed another call's YAML tail into
    `/home/s_size_multipliers: [1.5, 2.0, 3.0]\\ndca_max_steps: 3…` — a well-formed JSON join and a
    file that cannot exist. Parseability proved the concatenation was valid and proved nothing
    about whose fragment it was.

    Two independent defences, because the result is not always present: the result overrides, and
    a path containing a newline is refused outright."""
    without_result = vk.turns([STREAMED_WRITE, STRAY])
    for turn in without_result:
        for path in turn.paths:
            assert "\n" not in path, f"a filename does not contain a newline: {path!r}"
    assert not vk._plausible_path("/home/s_size_multipliers: [1.5]\ndca_max_steps: 3\n")
    assert vk._plausible_path("/srv/example/chain.py")


def test_a_result_for_a_DIFFERENT_call_does_not_touch_this_one():
    other = wire("ToolResult", {"tool_call_id": "tool_somebody_else",
                                "return_value": {"display": [{"path": "/tmp/wrong.py"}]}})
    turns = vk.turns([WRITE, other])
    assert [t for t in turns if t.owner == chain.CODE][0].paths == ("chat_history/chain.py",)


def test_a_result_with_no_display_leaves_the_reassembled_path_alone():
    """The result only wins where it actually states something."""
    plain = wire("ToolResult", {"tool_call_id": "tool_2",
                                "return_value": {"is_error": False, "output": "ok"}})
    turns = vk.turns([WRITE, plain])
    assert [t for t in turns if t.owner == chain.CODE][0].paths == ("chat_history/chain.py",)


def test_turns_accepts_an_ITERATOR_the_way_vendor_claude_does():
    """The contract broke data-dependently: reassembly re-fetched the source record by index, which
    needs a sequence, so a caller streaming a 3 MB JSONL line by line worked on small sessions and
    raised on tool-heavy ones — in a module family whose shared seam exists to make the parsers
    interchangeable. The payload is carried in the open-call entry instead."""
    streamed = [STREAMED_WRITE, wire("ToolCallPart", {"arguments_part": 'ami/x.py"}'}), WRITE_RESULT]
    assert vk.turns(iter(streamed)) == vk.turns(list(streamed))
    assert len(vk.turns(iter(streamed))) == 2, (
        "the call and its result; the fragment was folded in, not left beside them")
