"""qwen's session JSONL -> owned turns (vendor step 5).

Written from the WHOLE corpus, not a sample. A six-file sample showed only `text` and
`text`+`thought` parts and would have produced a parser with no tool axis at all; the full sweep of
143 files found `functionCall` (268), `functionResponse` (267) and a `tool_result` record type
(267). Sampling too few files is the trap this card has already paid for four times.
"""
from __future__ import annotations

from chat_history import vendor_qwen
from chat_history.chain import ASSISTANT, CODE, TOOL, USER


def _rec(rtype, role, parts):
    return {"type": rtype, "message": {"role": role, "parts": parts}}


def test_a_tool_result_rides_in_a_USER_ROLED_message_and_is_not_the_operator():
    """THE TRAP THIS FORMAT SETS. The corpus holds 487 `user` roles against 220 user records,
    because every tool_result is delivered inside a user-roled message. Ownership is keyed on the
    (record type, part shape) PAIR; keying on the role would attribute 267 tool outputs to the
    person. claude's parser learned the same lesson on its own format."""
    records = [
        _rec("user", "user", [{"text": "what does the config say?"}]),
        _rec("tool_result", "user", [{"text": "PORT = 8131"}]),
    ]
    assert [t.owner for t in vendor_qwen.turns(records)] == [USER, TOOL]


def test_thinking_is_kept_and_marked_rather_than_dropped():
    """`thought` is qwen's own word and survives as the kind. A consumer excludes it BY KIND, which
    it can only do because the kind survived."""
    records = [_rec("assistant", "model", [{"text": "weighing it up", "thought": True},
                                           {"text": "the answer is 4"}])]
    turns = vendor_qwen.turns(records)
    assert [t.kind for t in turns] == ["thought", "text"]
    assert [t.owner for t in turns] == [ASSISTANT, ASSISTANT]
    assert turns[0].hidden is True and turns[1].hidden is False


def test_a_write_tool_is_the_CODE_axis_and_takes_its_path_from_the_ARGUMENTS():
    """qwen records no separate file-history record, so a write is only ever visible as the tool
    that performed it. The path comes from the call's arguments, never parsed out of prose —
    parsing prose for paths is the inference the screen path makes and gets wrong."""
    records = [_rec("assistant", "model", [
        {"functionCall": {"name": "write_file", "args": {"file_path": "/tmp/snake.py"}}}])]
    [turn] = vendor_qwen.turns(records)
    assert turn.owner == CODE and turn.paths == ("/tmp/snake.py",)


def test_a_NON_write_tool_is_the_tool_axis_not_the_code_axis():
    records = [_rec("assistant", "model", [{"functionCall": {"name": "read_file", "args": {}}}])]
    [turn] = vendor_qwen.turns(records)
    assert turn.owner == TOOL and turn.paths == ()


def test_a_functionResponse_is_tool_output_whatever_carries_it():
    records = [_rec("tool_result", "user",
                    [{"functionResponse": {"name": "write_file", "response": {"ok": True}}}])]
    [turn] = vendor_qwen.turns(records)
    assert turn.owner == TOOL and turn.kind == "functionResponse"


def test_system_records_are_not_conversation():
    """1,876 of them — the commonest record in the corpus, and not one is something a person said
    or a model replied."""
    assert vendor_qwen.turns([{"type": "system", "message": {}}]) == []


def test_the_envelope_is_PARTS_and_the_assistant_role_is_MODEL():
    """Two things a parser copied from claude's gets wrong: the payload is `message.parts`, not
    `message.content`, and the assistant's role string is `model`. A claude-shaped record yields
    nothing here rather than yielding a wrong turn."""
    claude_shaped = {"type": "assistant",
                     "message": {"role": "assistant", "content": [{"type": "text", "text": "x"}]}}
    assert vendor_qwen.turns([claude_shaped]) == []
    [turn] = vendor_qwen.turns([_rec("assistant", "model", [{"text": "x"}])])
    assert turn.owner == ASSISTANT and turn.text == "x"


def test_wrong_typed_values_do_not_raise_out_of_the_parser():
    """One odd record must not take every other pane's row out of the operator report — the class
    `vendor_turns.mapping`/`sequence` exist for. A deletion is not recoverable; a leak is."""
    for bad in ({"type": "user", "message": []}, {"type": "user", "message": {"parts": "text"}},
                {"type": None, "message": None}, "not a record", None):
        assert vendor_qwen.turns([bad]) == []
    assert vendor_qwen.turns("not a list") == []


def test_unread_reports_a_shape_nobody_has_been_taught():
    """A format change must be visible rather than silent, and an unknown RECORD type is a
    different failure from an unknown PART shape — lumping them hides which one happened."""
    clean = [_rec("user", "user", [{"text": "hi"}])]
    assert vendor_qwen.unread(clean) == {"unknown_record_types": {}, "unknown_part_shapes": {}}
    novel = [{"type": "checkpoint", "message": {}}]
    assert vendor_qwen.unread(novel)["unknown_record_types"] == {"checkpoint": 1}


def test_the_model_is_recoverable_from_the_transcript():
    """Acceptance item 8a asks for the CLI's model, and the matrix cannot record it for six of
    eight. qwen writes it down, so this is authoritative rather than read off a screen banner."""
    assert vendor_qwen.model_of([{"type": "assistant", "model": "qwen3.6-plus",
                                  "message": {"role": "model", "parts": []}}]) == "qwen3.6-plus"
    assert vendor_qwen.model_of([{"type": "system"}]) is None


# --- the binder's narrowing is a CAPABILITY, not a CLI name --------------------------------------

def test_scoped_narrows_for_every_cli_that_HAS_a_project_map():
    """`scoped()` opened with `if self.cli != "claude": return None`. That was correct while claude
    was the only CLI with a project-directory map, and became wrong the moment qwen landed with
    CLAUDE'S EXACT layout — the binder searched 143 candidates where 33 of qwen's 38 directories
    hold exactly one session.

    It is not only speed: the binder REFUSES on ambiguity, so a wider pool means more AMBIGUOUS
    verdicts and fewer sessions reaching the vendor path at all.

    The guard read as safe because it IS right for kimi, which has no project directories. Naming
    the one CLI that had the capability and the one that did not happened to agree with reality
    until a third arrived."""
    from chat_history.vendor_ingest import FORMATS
    cwd = "/srv/example/example project/work"
    for cli in ("claude", "qwen"):
        scoped = FORMATS[cli].scoped(cwd)
        assert scoped and "{slug}" not in scoped, (cli, scoped)
        assert "-srv-example-example-project-work" in scoped, (cli, scoped)
    assert FORMATS["kimi"].scoped(cwd) is None, (
        "kimi has no project directories, so there is nothing to narrow to")


def test_a_format_without_a_project_pattern_declines_rather_than_guessing():
    """The capability is declared per format. A CLI that has not had its slug transform VERIFIED
    against its own recorded `cwd` values must not get a guessed one — an unvalidated narrowing
    points the binder at a directory that may not exist and silently returns zero candidates."""
    from chat_history.vendor_ingest import VendorFormat
    fmt = VendorFormat("newcli", ".newcli/*.jsonl", 0, lambda r: iter(()), lambda r: [])
    assert fmt.project_pattern is None
    assert fmt.scoped("/any/where") is None


def test_the_slug_transform_is_the_one_qwen_itself_uses():
    """Verified the same way claude's was — from the files' OWN `cwd` records rather than from an
    eyeballed example: exact for all 38 of qwen's distinct (cwd, dirname) pairs, and every one of
    those 38 cwds resolves to real files through the scoped pattern."""
    from chat_history.vendor_ingest import FORMATS, _PROJECT_DIR_CHARS
    cwd = "/home/user/agent_observatory_v1/sandbox"
    expected = _PROJECT_DIR_CHARS.sub("-", cwd)
    assert FORMATS["qwen"].scoped(cwd) == f".qwen/projects/{expected}/chats/*.jsonl"
