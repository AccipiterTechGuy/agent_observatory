"""grok's parser — vendor step 6, the last of the eight.

Every fixture here is a SHAPE measured across all 120 files of `~/.grok/sessions`, never a sample
and never invented: 11,045 records, and the counts quoted in the assertions are what the shipped
parser produces over that corpus. No file is read by these tests — the shapes are inlined, so this
runs anywhere and reads none of the operator's conversations.
"""
from __future__ import annotations

import pytest

from chat_history import vendor_grok as vg
from chat_history.chain import ASSISTANT, CODE, TOOL, UNKNOWN, USER
from chat_history.vendor_turns import HIDDEN_KINDS, conversation


def _user(text, synthetic=None):
    rec = {"type": "user", "content": [{"type": "text", "text": text}]}
    if synthetic:
        rec["synthetic_reason"] = synthetic
    return rec


def test_a_SYNTHETIC_user_record_is_never_attributed_to_the_operator():
    """THE FABRICATION HAZARD OF THIS FORMAT, and it is 39% of the user-typed records.

    341 of 873 `user` records carry a `synthetic_reason` — 312 `system_reminder`, 20
    `task_completed`, 9 `project_instructions` — and they carry the `user` TYPE because that is
    the transport the API wants. A parser keyed on the type alone writes turns nobody typed,
    which is the non-waivable FABRICATION category.

    They are kept, not dropped: owned UNKNOWN with grok's own word as the kind, so the material is
    visible in the census as something this module refused to attribute. Dropping would be the
    worse failure by this family's fail-safe.
    """
    got = vg.turns([_user("hello"), _user("<system-reminder>tidy up", "system_reminder")])
    assert [t.owner for t in got] == [USER, UNKNOWN]
    assert got[1].kind == "system_reminder", "grok's own word must survive as the kind"
    assert got[1].text, "the synthetic turn was DROPPED — an absence has to stay visible"


@pytest.mark.parametrize("reason", ["system_reminder", "task_completed", "project_instructions"])
def test_every_synthetic_reason_measured_on_this_corpus_is_refused(reason):
    """All three, not the one that happened to be commonest. Naming only `system_reminder` is how
    the other 29 would have been attributed."""
    got = vg.turns([_user("x", reason)])
    assert got[0].owner is UNKNOWN, f"{reason} was attributed to the operator"


def test_reasoning_is_HIDDEN_and_renders_its_plaintext_summary():
    """The encrypted quarter is all of the reasoning and nothing but it.

    2,565 of 2,729 reasoning records keep a plaintext `summary`; the bodies are encrypted. The
    summary is what a transcript can show, and it must be excluded BY KIND — which a consumer can
    only do because the kind survived. qwen's `thought` was missed once and 331 thinking parts
    nearly rendered as assistant prose.
    """
    assert "reasoning" in HIDDEN_KINDS, "grok's hidden word is not registered"
    got = vg.turns([{"type": "reasoning", "summary": [{"type": "text", "text": "weighing it"}],
                     "encrypted_content": "blob"}])
    assert len(got) == 1 and got[0].kind == "reasoning" and got[0].hidden
    assert got[0].text == "weighing it"
    assert conversation(got) == [], "a reasoning turn reached the rendered conversation"


def test_the_tco_dialect_has_NO_summary_and_becomes_a_visible_marker():
    """164 records, the `tco_` dialect — no plaintext at all, so nothing can be rendered.

    It is emitted anyway. An absence that is RECORDED is recoverable; one that is silent is not,
    and this is the provider-side search results the plaintext skeleton cannot reach.
    """
    got = vg.turns([{"type": "reasoning", "encrypted_content": "tco_abc_call-def-1_blob"}])
    assert len(got) == 1, "an unreadable reasoning record was dropped"
    assert got[0].owner is UNKNOWN and got[0].kind == "encrypted"


def test_tool_calls_are_FLAT_which_a_parser_copied_from_qwen_would_miss():
    """grok ships `{id, name, arguments}` where qwen nests under `functionCall`.

    A parser copied from the nearest sibling reads ZERO tool calls here and reports a clean parse
    — the silent-empty shape this family has now been bitten by twice. `arguments` is a JSON
    STRING, not an object, which is the second half of the same trap.
    """
    rec = {"type": "assistant", "content": "done",
           "tool_calls": [{"id": "c1", "name": "read_file",
                           "arguments": '{"target_file": "/tmp/a.py"}'}]}
    got = vg.turns([rec])
    assert [t.owner for t in got] == [ASSISTANT, TOOL]
    assert got[1].kind == "read_file"
    assert got[1].paths == ("/tmp/a.py",)


@pytest.mark.parametrize("name,key,owner", [
    ("write", "file_path", CODE),
    ("search_replace", "file_path", CODE),
    ("read_file", "target_file", TOOL),
    ("grep", "path", TOOL),
])
def test_the_code_axis_is_the_WRITE_tools_and_the_paths_come_off_their_arguments(name, key, owner):
    """`search_replace` (893) and `write` (257) are the whole code axis — grok records no separate
    file-history record in the transcript, so a write is only ever visible as the tool that did it.

    All three measured path keys are covered, because a key this list does not name yields a
    pathless turn and the code axis silently loses its file.
    """
    rec = {"type": "assistant", "content": "",
           "tool_calls": [{"id": "c", "name": name, "arguments": '{"%s": "/x/y.py"}' % key}]}
    got = vg.turns([rec])
    assert len(got) == 1 and got[0].owner is owner
    assert got[0].paths == ("/x/y.py",), f"{name}'s {key} did not reach paths"


def test_unparseable_arguments_cost_the_CALL_and_not_the_SESSION():
    """One malformed call must not take the whole transcript with it. The call is still owned and
    still counted; it simply carries no path."""
    rec = {"type": "assistant", "content": "",
           "tool_calls": [{"id": "c", "name": "write", "arguments": "{not json"}]}
    got = vg.turns([rec])
    assert len(got) == 1 and got[0].owner is CODE and got[0].paths == ()


def test_a_url_attachment_part_is_not_joined_into_what_the_operator_TYPED():
    """37 `{type, url}` parts were measured. Joining them in puts a URL inside the operator's turn,
    which is a fabricated character in a durable one."""
    rec = {"type": "user", "content": [{"type": "text", "text": "look"},
                                       {"type": "url", "url": "http://example/x"}]}
    got = vg.turns([rec])
    assert len(got) == 1 and got[0].text == "look"
    assert "example" not in got[0].text


def test_an_UNTAUGHT_record_type_is_reported_rather_than_swallowed():
    """A format change has to be visible. `unread` is the structural floor, and the turn itself is
    still emitted as UNKNOWN rather than dropped."""
    got = vg.turns([{"type": "brand_new_thing", "content": "?"}])
    assert len(got) == 1 and got[0].owner is UNKNOWN and got[0].kind == "brand_new_thing"
    assert vg.unread([{"type": "brand_new_thing"}])["unknown_record_types"] == {
        "brand_new_thing": 1}
    assert vg.unread([{"type": "user", "content": []}])["unknown_record_types"] == {}, (
        "a taught type was reported as unread")


def test_system_records_carry_no_conversation():
    """120 of them, one per session — grok's own preamble, and none of it is anything a person
    said or a model replied."""
    assert vg.turns([{"type": "system", "content": "you are grok"}]) == []
