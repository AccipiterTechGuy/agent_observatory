"""codex's rollout records -> owned turns. The vendor step this thread named and never started.

WHY THIS FILE CAN EXIST AT ALL — the same reason as its four siblings: `vendor_codex` refuses to
touch a disk, so every shape below is a record measured on this box and replayed here. The counts
in the assertions come from a sweep of ALL 481 rollout files (351,441 records, 1.3 GB), never from
a sample: "a parser written from six sample files had no tool axis at all" is this card's own
recorded defect and the sweep is what retires it.
"""
from __future__ import annotations

import json

import pytest

from chat_history import vendor_binding as vb, vendor_codex as vx, vendor_ingest as vi
from chat_history.chain import ASSISTANT, CODE, TOOL, UNKNOWN, USER
from chat_history.vendor_turns import census, conversation
from test_vendor_ingest import SUPPORTED_CLIS


def wire(ptype, **payload):
    return {"type": "response_item", "payload": dict(payload, type=ptype)}


def user_message(*texts):
    return wire("message", role="user",
                content=[{"type": "input_text", "text": t} for t in texts])


# ---- the defining hazard: ONE conversation, TWO streams -----------------------------------------

def test_the_event_stream_is_a_MIRROR_and_reading_both_doubles_every_turn():
    """codex writes the same conversation twice — `response_item` (the API wire items) and
    `event_msg` (the TUI's events). 18,808 assistant `output_text` parts against 18,620
    `event_msg/agent_message`; 5,880 wire user messages against 4,779 event ones. A parser reading
    both reports every turn twice and every census doubles."""
    records = [user_message("do the thing"),
               {"type": "event_msg", "payload": {"type": "user_message",
                                                 "message": "do the thing"}},
               wire("message", role="assistant",
                    content=[{"type": "output_text", "text": "done"}]),
               {"type": "event_msg", "payload": {"type": "agent_message", "message": "done"}}]
    turns = vx.turns(records)
    assert [t.owner for t in turns] == [USER, ASSISTANT], "the event stream was counted too"
    assert len(conversation(turns)) == 2


def test_what_the_mirror_SKIPPED_is_counted_so_the_claim_can_be_checked():
    """Skipping a whole stream on the grounds that it duplicates another is only safe while that
    stays true. `unread` reports the skipped payload types by name, so an event type that stops
    having a wire twin shows up as a rising count instead of as nothing at all."""
    got = vx.unread([{"type": "event_msg", "payload": {"type": "token_count"}},
                     {"type": "event_msg", "payload": {"type": "error", "message": "boom"}},
                     {"type": "event_msg", "payload": {"type": "error", "message": "boom"}}])
    assert got["mirrored_event_msg"] == {"token_count": 1, "error": 2}


def test_the_binder_reads_the_WIRE_stream_because_the_EVENT_one_goes_blind_on_the_NEWEST_sessions():
    """§0's rule, arriving in production. `event_msg/user_message` is the cleaner-looking key — it
    carries none of the 889 synthetic openers the wire stream does — and codex 0.147.0, the newest
    version on this box, does not emit it at all: 6 of 6 files at that version have none, and the
    newest conveyor-driven codex session (the auditor pane of run 2026-08-12_0003) has 11 wire user
    messages and 0 event ones.

    An extractor on the event stream would have reported "no prompts" for exactly the live sessions
    a binder is asked about, and reported it silently. `response_item/message` is in 481 of 481
    rollouts across all 33 cli_versions in the corpus."""
    only_event = [{"type": "event_msg",
                   "payload": {"type": "user_message", "message": "you have joined"}}]
    assert list(vi._codex_prompts(only_event)) == [], "the event stream is not the key"
    assert list(vi._codex_prompts([user_message("you have joined")])) == ["you have joined"]


def test_ONE_MESSAGE_is_ONE_PROMPT_because_codex_splits_a_submit_across_parts():
    """583 user messages carry more than one `input_text` part, up to 27, and the commonest split
    puts `<image>` and `</image>` in parts of their own. Per part that is two "prompts" the
    operator never sent, inserted into a sequence the binder matches POSITIONALLY against the
    ledger — 6,962 parts against 5,880 real submits, so the prefix drifts out of step at the first
    multi-part message."""
    records = [user_message("<image>", "</image>", "[Image #1] check this")]
    assert len(list(vi._codex_prompts(records))) == 1
    assert vb.usable_prompts(list(vi._codex_prompts(records)), "codex") == ["[Image #1] check this"]


# ---- the role is a transport, not an owner -----------------------------------------------------

def test_the_injections_codex_writes_into_the_USER_role_are_never_the_operator():
    """889 of 5,880 wire user prompts are codex's own text wearing the `user` role, and codex has
    no `synthetic_reason` field to say so — grok gave us one, so this is a MEASURED head table.
    Attributing them writes turns nobody typed, which is the non-waivable fabrication category."""
    heads = {
        "<environment_context>\n  <cwd>/srv</cwd>\n</environment_context>": "environment_context",
        "<turn_aborted>\n  <reason>interrupted</reason>\n</turn_aborted>": "turn_aborted",
        "# AGENTS.md instructions for /home/user\n\n<INSTRUCTIONS>x</INSTRUCTIONS>": "agents_md",
        "<codex_internal_context source=\"goal\">go</codex_internal_context>":
            "codex_internal_context",
        "<recommended_plugins>x</recommended_plugins>": "recommended_plugins",
        "<subagent_notification>x</subagent_notification>": "subagent_notification",
    }
    for text, kind in heads.items():
        turn = vx.turns([user_message(text)])[0]
        assert turn.owner == UNKNOWN, f"{kind} was attributed to the operator"
        assert turn.kind == kind, f"{kind} lost codex's own word for it"
        assert turn.text, "kept, not dropped — a recorded absence is recoverable"


def test_the_DEVELOPER_role_is_scaffolding_and_not_a_third_conversational_owner():
    """1,018 prompts: permissions blocks, collaboration_mode, multi_agent_mode, model_switch and
    personality_spec. `role` is a transport for three different owners in this format."""
    turn = vx.turns([wire("message", role="developer",
                          content=[{"type": "input_text", "text": "<permissions>x</permissions>"}])])[0]
    assert turn.owner == UNKNOWN and turn.kind == "message:developer"


def test_the_two_wrappers_that_are_REAL_prompts_are_not_in_that_table():
    """1,513 prompts — a quarter of the corpus — and dropping them deletes every one.

    `# Context from my IDE setup:` … `## My request for Codex:` <the request> is 1,331 of them:
    grok's `<user_query>` finding in a markdown heading. `<image></image>` is 182 more, a marker
    BESIDE the words rather than around them, which is why `strip` had to exist."""
    ide = ("# Context from my IDE setup:\n\n## Active file: a.py\n\n"
           "## My request for Codex:\nfix the parser please")
    assert vb.usable_prompts([ide], "codex") == ["fix the parser please"]
    assert vx.turns([user_message(ide)])[0].owner == USER, (
        "the transcript records what was SENT; the binder is where equality with the ledger lives")
    assert vb.usable_prompts(["<image>\n</image>\nand this"], "codex") == ["and this"]
    assert vb.usable_prompts(["<image>\n</image>"], "codex") == [], (
        "an attachment with no words is not a prompt")


def test_an_image_only_prompt_does_not_become_an_EMPTY_key():
    """`strip` leaves an empty string, and an empty key would match every candidate's prefix."""
    assert vb.usable_prompts(["<image name=[Image #1] path=\"/tmp/x.png\">\n</image>"],
                             "codex") == []


# ---- the axes ----------------------------------------------------------------------------------

def test_the_CODE_axis_names_the_files_because_the_patch_envelope_carries_them():
    """4,898 of 4,898 `apply_patch` inputs carry a `*** <verb> File: <path>` envelope: 4,756
    Update, 798 Add, 149 Delete. kimi's code axis had 27 of 110 turns naming no file at all, which
    is the `pathless` column in `census` — codex's is zero across the whole corpus."""
    patch = ("*** Begin Patch\n*** Update File: a/b.py\n@@\n-x\n+y\n"
             "*** Add File: c/d.md\n+hi\n*** End Patch")
    turn = vx.turns([wire("custom_tool_call", name="apply_patch", input=patch)])[0]
    assert turn.owner == CODE and turn.paths == ("a/b.py", "c/d.md")


def test_an_unknown_envelope_VERB_widens_the_paths_rather_than_dropping_the_file():
    """The rule qwen's and grok's parsers carry for argument keys, at the one place codex names a
    file. A verb this module has not met must not silently cost the path it introduces."""
    turn = vx.turns([wire("custom_tool_call", name="apply_patch",
                          input="*** Begin Patch\n*** Move to File: e/f.py\n")])[0]
    assert turn.paths == ("e/f.py",)


def test_a_shell_command_that_MENTIONS_apply_patch_is_not_a_code_turn():
    """13 of 46,442 exec-family calls have `apply_patch` inside a command line. The envelope is not
    in the record, and inferring a path from a command string is the guess the code axis exists to
    avoid — the tally-row inference the screen path makes and this path must not."""
    turn = vx.turns([wire("function_call", name="exec_command",
                          arguments='{"cmd": "apply_patch < /tmp/p.diff", "workdir": "/srv"}')])[0]
    assert turn.owner == TOOL and turn.paths == ()


def test_the_ENCRYPTED_MAJORITY_of_reasoning_is_a_visible_marker_not_a_deletion():
    """24,849 of 42,322 reasoning records carry an empty summary, a null `content` and nothing but
    `encrypted_content` — 59%, where grok's equivalent dialect was 6%. A recorded absence is
    recoverable; a silent one is not."""
    turns = vx.turns([wire("reasoning", summary=[], content=None, encrypted_content="gAAAA..."),
                      wire("reasoning", summary=[{"type": "summary_text", "text": "thinking"}])])
    assert turns[0].owner == UNKNOWN and turns[0].kind == "encrypted"
    assert turns[1].owner == ASSISTANT and turns[1].kind == "reasoning" and turns[1].hidden, (
        "codex's reasoning must be excluded BY KIND — qwen's `thought` was missed once and 331 "
        "thinking parts nearly rendered as assistant prose")
    assert not conversation(turns), "neither is conversation"


def test_a_base64_IMAGE_part_never_joins_a_turn_s_TEXT():
    """283 tool-output parts and 452 user content parts are `input_image` with a data URI in
    `image_url`. Joining those in puts megabytes of base64 into the turn and into every char count
    taken over it — grok's `{type, url}` finding, one encoding worse."""
    blob = "data:image/png;base64," + "A" * 4000
    turns = vx.turns([wire("function_call_output",
                           output=[{"type": "output_text", "text": "ok"},
                                   {"type": "input_image", "image_url": blob}]),
                      user_message("look at this")])
    assert turns[0].text == "ok" and "base64" not in turns[0].text
    assert sum(c["chars"] for c in census(turns).values()) < 100


def test_a_tool_output_is_read_whether_codex_ships_a_STR_or_a_LIST():
    """57,028 outputs are a bare string and 5,853 are a list of parts. One reader, both shapes."""
    assert vx.turns([wire("function_call_output", output="plain")])[0].text == "plain"
    assert vx.turns([wire("custom_tool_call_output",
                          output=[{"type": "output_text", "text": "listed"}])])[0].text == "listed"


def test_a_record_type_nobody_taught_it_is_UNKNOWN_and_never_dropped():
    """`inter_agent_communication` (12), `response.done` (1) and whatever arrives next. That is how
    a format change becomes visible instead of becoming a quiet shortfall."""
    turns = vx.turns([{"type": "inter_agent_communication", "author": "a", "content": "x"},
                      wire("some_new_payload_type")])
    assert [t.owner for t in turns] == [UNKNOWN, UNKNOWN]
    assert [t.kind for t in turns] == ["inter_agent_communication", "some_new_payload_type"]
    got = vx.unread([{"type": "inter_agent_communication"}, wire("some_new_payload_type")])
    assert got["unknown_record_types"] == {"inter_agent_communication": 1,
                                           "response_item/some_new_payload_type": 1}


def test_a_COMPACTION_is_codex_re_injecting_its_own_summary_not_a_turn_anybody_took():
    """274 records across 112 files. kimi's `<system>Previous context has been compacted` finding,
    in codex's vocabulary."""
    turn = vx.turns([{"type": "compacted", "message": "here is the summary",
                      "replacement_history": []}])[0]
    assert turn.owner == UNKNOWN and turn.kind == "compacted" and turn.text


def test_the_scaffolding_records_carry_no_conversation():
    """`session_meta` (489), `turn_context` (23,747) and `world_state` (209). Skipped by name, so
    the fail-safe above stays reserved for types nobody has met."""
    assert vx.turns([{"type": "session_meta", "payload": {"cwd": "/srv"}},
                     {"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}},
                     {"type": "world_state", "payload": {"full": True}}]) == []


# ---- the model axis ----------------------------------------------------------------------------

def test_the_model_is_on_TURN_CONTEXT_and_nowhere_else():
    """The recorded instrument defect, pinned. Three probes reported "codex has no model" while
    reading `record["model"]` or `record["message"]["model"]`; the value is at `payload.model`,
    three levels down, on a record type a probe does not naturally reach for. 23,747 records carry
    it and every one of them is a `turn_context` — `session_meta`, which DOES carry `cwd`,
    `cli_version` and `originator`, does not carry the model."""
    assert vx.model_of([{"type": "session_meta",
                         "payload": {"cwd": "/srv", "model": "wrong-place"}},
                        {"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}}]) \
        == "gpt-5.6-sol"
    assert vx.model_of([{"type": "session_meta", "payload": {"cwd": "/srv"}}]) is None


def test_the_model_is_the_LAST_one_because_a_session_can_SWITCH():
    """34 sessions carry a `model_switch` developer block. A session that started on one model and
    finished on another must report what it finished on."""
    assert vx.model_of([{"type": "turn_context", "payload": {"model": "gpt-5.5"}},
                        {"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}}]) \
        == "gpt-5.6-sol"


# ---- the file set ------------------------------------------------------------------------------

def test_the_codex_pattern_excludes_the_file_that_would_MATCH_EVERYTHING():
    """`~/.codex/history.jsonl` is 2,635 records of `{session_id, ts, text}` — every prompt the
    operator has ever typed, across every session, in one file.

    qwen's excluded `usage/*.jsonl` is billing data, which could only ever bind to nothing. This
    one is PROMPT-SHAPED: swept in, it offers the binder a candidate whose prompt list is a
    superset of every session's. That is not a missed bind, it is a confident wrong one."""
    pattern = vi.FORMATS["codex"].pattern
    assert pattern == ".codex/sessions/*/*/*/rollout-*.jsonl"
    for excluded in (".codex/history.jsonl", ".codex/session_index.jsonl",
                     ".codex/.tmp/plugins/plugins/plugin-eval/fixtures/observed-usage/"
                     "responses.jsonl"):
        assert not _matches(pattern, excluded), excluded


def _matches(pattern, path):
    import fnmatch
    return fnmatch.fnmatch(path, pattern)


def test_codex_has_NO_project_map_and_says_so_rather_than_guessing_one():
    """codex partitions by DATE, so there is no directory to narrow to. `scoped` returning None is
    the same answer kimi gives, and it is a capability check rather than a CLI name — the bug that
    made the binder search 143 qwen candidates."""
    assert vi.FORMATS["codex"].scoped("/srv/example") is None
    assert vi.FORMATS["codex"].files(cwd="/srv/example") == []


def test_a_codex_pane_reaches_the_binder_instead_of_reporting_unsupported(monkeypatch):
    """The wiring, not the parser: `report_vendor_state` used to answer a codex pane with
    `unsupported_cli`, which is the row this step exists to retire."""
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: {"cli": cli, "files": 1})
    monkeypatch.setattr(vi, "bind_session",
                        lambda *a, **k: vb.Binding(vb.UNBINDABLE, reason="no candidate"))
    got = vi.report_vendor_state([{"pane_id": "p", "agent_kind": "codex", "sends": ["hi"]}])
    assert got["panes"][0]["status"] == vb.UNBINDABLE
    assert got["totals"]["unsupported_cli"] == 0


def test_the_MODEL_AXIS_count_is_derived_from_FORMATS_and_not_written_in_prose():
    """The number this vendor thread is measured by, asserted rather than described.

    It has been written down as "2 of 8", "3 of 8" and "4 of 8" at different times and was stale
    within a commit or two every time, because it was a sentence somebody had to remember. Derived
    here, over the eight CLIs the suite drives:

        recordable TODAY, reader landed AND the store carries one   claude codex qwen grok   4
        the store carries one, no reader                            hermes opencode          2
        the reader reads a store that carries none                  kimi                     1
        no model anywhere in its store                              antigravity              1

    Re-derive with `scripts/vendor_model_axis_survey.py`, which walks for a model-SHAPED key at any
    depth rather than reading a path somebody assumed — the instrument defect that had three
    separate probes reporting "codex has no model"."""
    recordable = sorted(cli for cli in vi.FORMATS if vi.FORMATS[cli].model)
    assert recordable == ["claude", "codex", "grok", "qwen"], (
        f"the model axis moved: {len(recordable)} of {len(SUPPORTED_CLIS)} — {recordable}. Update "
        "this assertion and `docs/reference/live_matrix_3b.md` in the same commit as the reader.")
    assert vi.FORMATS["kimi"].model is None, (
        "kimi's DECLARED store carries no model in any record of any of its 26 files; the current "
        "kimi-code CLI writes one to a store this pattern does not read")
    assert [c["cli"] for c in
            (vi.coverage(cli) for cli in ("kimi",)) if c["model_recordable"]] == []


def _survey_module():
    """`scripts/vendor_model_axis_survey.py`, imported by path — it is a script, not a package."""
    import importlib.util
    import pathlib
    path = pathlib.Path(vi.__file__).parent.parent / "scripts" / "vendor_model_axis_survey.py"
    spec = importlib.util.spec_from_file_location("vendor_model_axis_survey", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_SURVEY_and_the_PRODUCT_cannot_disagree_about_what_is_reportable():
    """THE DEFECT THIS TEST EXISTS FOR, found by the auditor and not by me.

    The survey printed ONE number — "recordable from the declared store", 6 of 8, counting hermes
    and opencode because their stores contain a model — while the product exposes a model callback
    for four CLIs and the matrix page said 4 of 8. Two true facts under one label, and the
    EXECUTABLE evidence contradicting the page it was written to support, which is worse than
    either fact being missing: a reader running the script to check the doc finds it refuted.

    They are two lines with two names now, and the reportable one is read out of `FORMATS` rather
    than recomputed — so a new reader lands in both places or in neither, and this test is the
    thing that says so."""
    survey = _survey_module()
    from_product = sorted(cli for cli, fmt in vi.FORMATS.items() if fmt.model)
    assert survey.reportable() == from_product, (
        "the survey's REPORTABLE line no longer agrees with FORMATS — one of them was changed "
        "alone, which is exactly the drift this pair was split to prevent")
    assert survey.reportable() == ["claude", "codex", "grok", "qwen"]


def test_the_survey_keeps_PRESENT_and_REPORTABLE_apart_and_present_is_the_superset():
    """The two categories, asserted as a relationship rather than as two remembered numbers. A
    store with a model and no reader is a CANDIDATE; every reportable CLI is also a present one,
    and the gap between the two lines IS the remaining work on this axis."""
    survey = _survey_module()
    results = {"claude": {"files_with_a_model": 1}, "codex": {"files_with_a_model": 1},
               "grok": {"files_with_a_model": 1}, "qwen": {"files_with_a_model": 1},
               "hermes": {"files_with_a_model": 1}, "opencode": {"files_with_a_model": 1},
               "kimi": {"files_with_a_model": 0}, "kimi-code": {"files_with_a_model": 1},
               "antigravity": {"files_with_a_model": 0}}
    present = survey.present_in_a_store(results)
    assert set(survey.reportable()) < set(present), "reportable must be a STRICT subset today"
    assert "kimi" in present, "a second store counts FOR its CLI — kimi-code is kimi's"
    assert "antigravity" not in present, "the one real never must not be swept in"
    assert "kimi-code" not in present, "a second store is evidence, not a ninth CLI"


def test_a_BOUND_pane_reports_the_MODEL_so_the_axis_is_not_inert(monkeypatch, tmp_path):
    """`vendor_qwen.model_of` existed for three passes and nothing outside its own test ever called
    it — "correct, measured, defended, and inert", which is the finding that created this module.
    A bound pane carries the model now, which is what the contract asked for."""
    session = tmp_path / "rollout-x.jsonl"
    session.write_text("\n".join([
        json.dumps({"type": "turn_context", "payload": {"model": "gpt-5.6-sol", "cwd": "/srv"}}),
        json.dumps(user_message("hi")),
    ]), encoding="utf-8")
    monkeypatch.setattr(vi, "coverage", lambda cli, **kw: {"cli": cli, "files": 1})
    monkeypatch.setattr(vi, "bind_session",
                        lambda *a, **k: vb.Binding(vb.BOUND, session=str(session)))
    got = vi.report_vendor_state([{"pane_id": "p", "agent_kind": "codex", "sends": ["hi"]}])
    row = got["panes"][0]
    assert row["status"] == vb.BOUND and row["model"] == "gpt-5.6-sol", row
    assert row["conversation_turns"] == 1


@pytest.mark.parametrize("cli", sorted(vi.FORMATS))
def test_every_format_has_a_boilerplate_table_or_the_binder_raises_on_it(cli):
    """`candidates` -> `bind` -> `usable_prompts(cli)` raises for a CLI with no measured table, so
    a `FORMATS` entry without a `BOILERPLATE` entry is a format that cannot be bound at all."""
    assert cli in vb.BOILERPLATE, f"{cli} has a reader and no measured boilerplate"
