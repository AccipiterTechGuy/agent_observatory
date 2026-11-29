"""Ownership taken from claude's JSONL instead of guessed from pixels — step 3.

FIXTURES, NOT THE REAL FILE. The vendor JSONL lives under ``~/.claude``, outside the repo, and it
is LIVE — this run's own file grew by 15 records between two reads inside one pass. A test that
depended on it would be measuring the weather. The records below are the shapes that file actually
contains, hand-written so they can be asserted on; the figures quoted are recorded in
``CENSUS_OBSERVED`` with the file and moment they were taken.
"""
import pytest

from chat_history import chain
from chat_history import vendor_claude as vc


def rec(rtype, blocks=None, *, body=None):
    """One JSONL record. ``blocks`` is the typed-block form, ``body`` the bare-string form."""
    if body is not None:
        return {"type": rtype, "message": {"content": body}}
    if blocks is None:
        return {"type": rtype}
    return {"type": rtype, "message": {"content": blocks}}


TOOL_RESULT = rec("user", [{"type": "tool_result", "content": "total 44\ndrwxrwxr-x 4 user"}])
REAL_PROMPT = rec("user", body="now fix the binder")
WRAPPER = rec("user", body="<local-command-caveat>Caveat: the messages below were generated")
ASSISTANT_TEXT = rec("assistant", [{"type": "text", "text": "Reproducing the finding first."}])
THINKING = rec("assistant", [{"type": "thinking", "thinking": "the tie path never consults it"}])
TOOL_USE = rec("assistant", [{"type": "tool_use", "name": "Edit", "input": {
    "file_path": "agent_observatory/chain.py",
    "old_string": "_TALLY_HEAD", "new_string": "_TALLY_HEAD_BRANCHES"}}])
SNAPSHOT = {"type": "file-history-snapshot", "snapshot": {"trackedFileBackups": {
    "suite_control/ports.py": {"backupFileName": "b80b@v1", "version": 1},
    "agent_observatory/chain.py": {"backupFileName": "d9c1@v2", "version": 2}}}}
DELTA = {"type": "file-history-delta", "trackingPath": "suite_control/ports.py",
         "backup": {"backupFileName": "b80b@v1", "version": 1}}
TOOL_RESULT_WITH_PATCH = dict(
    rec("user", [{"type": "tool_result", "content": "The file has been updated."}]),
    toolUseResult={"filePath": "/srv/example/.../suite_control/ports.py",
                   "structuredPatch": [{"oldStart": 11, "lines": ["+import re"]}]})


def test_a_tool_result_is_NOT_the_user_even_though_its_record_says_user():
    """THE TRAP, and the first thing a consumer hits. A `tool_result` travels in a record typed
    "user" because that is its DIRECTION on the wire — the model is being told something. It is not
    the user speaking.

    On this run's own session file 2790 of 2930 "user" records are tool results, against 120
    genuine prompts: trusting `type` is a 23x over-count, and every one of them lands in the
    conversation stream — the exact defect class this card grades as CLEAN."""
    [turn] = vc.turns([TOOL_RESULT])
    assert turn.owner == chain.TOOL
    assert turn.owner != chain.USER


def test_ownership_is_keyed_on_the_PAIR_so_neither_half_decides_alone():
    """The general form of the trap. `type` alone puts tool results in the user stream; block type
    alone cannot tell an assistant's `text` from a user's. Both halves are load-bearing, so this
    grades both directions rather than the one instance the measurement found."""
    same_record_type = {vc.turns([r])[0].owner for r in (TOOL_RESULT, REAL_PROMPT)}
    assert same_record_type == {chain.TOOL, chain.USER}, "record type alone would merge these"
    same_block_type = {vc.turns([r])[0].owner for r in (REAL_PROMPT, ASSISTANT_TEXT)}
    assert same_block_type == {chain.USER, chain.ASSISTANT}, "block type alone would merge these"


def test_every_declared_pair_is_REACHABLE_and_lands_on_its_declared_owner():
    """Nine pairs are not nine behaviours until each has been produced. Built from the module's own
    table, so a pair added without a fixture fails here rather than shipping ungraded."""
    made = {
        ("user", None): REAL_PROMPT,
        ("user", "text"): rec("user", [{"type": "text", "text": "hello"}]),
        ("user", "tool_result"): TOOL_RESULT,
        ("user", "image"): rec("user", [{"type": "image", "source": {}}]),
        ("assistant", "text"): ASSISTANT_TEXT,
        ("assistant", "thinking"): THINKING,
        ("assistant", "tool_use"): TOOL_USE,
        ("file-history-snapshot", None): SNAPSHOT,
        ("file-history-delta", None): rec("file-history-delta"),
    }
    assert set(made) == set(vc._OWNER_BY_PAIR), "a declared pair with no fixture, or the reverse"
    for pair, record in made.items():
        [turn] = vc.turns([record])
        assert turn.owner == vc._OWNER_BY_PAIR[pair], f"{pair} -> {turn.owner}"


def test_an_UNENUMERATED_record_shape_survives_as_unknown_rather_than_vanishing():
    """A vendor format change looks exactly like this, and a parser that swallows it reports a
    clean transcript with holes in it. The standing fail-safe: a leak is visible in the transcript
    and recoverable, a deletion is neither.

    Worth stating plainly — this branch fires ZERO times on the real file today, so it is dead code
    against current data and alive against the next release."""
    [turn] = vc.turns([rec("holo-transfer", [{"type": "quantum", "text": "x"}])])
    assert turn.owner == chain.UNKNOWN
    assert turn.kind == "unenumerated:holo-transfer/quantum"
    assert turn.text == "x", "the payload is kept, not just the fact that something was dropped"


def test_the_records_that_carry_no_conversation_are_dropped_BY_NAME():
    """Eight record types are 3,746 of 11,803 in one session and none of them is conversation.
    Dropping them is a decision, so it is a named tuple and not a default."""
    assert vc.turns([rec(t) for t in vc._NO_CONVERSATION]) == []
    assert "system" in vc._NO_CONVERSATION and "mode" in vc._NO_CONVERSATION


def test_the_conversation_stream_contains_ZERO_tool_or_code_rows():
    """The card's CLEAN criterion, which the screen path has spent this whole card approaching row
    by row and which is structural here: a tool row cannot enter conversation because its owner is
    decided by claude's own record, not by whether a regex thought the line looked like prose."""
    stream = [REAL_PROMPT, ASSISTANT_TEXT, TOOL_USE, TOOL_RESULT, SNAPSHOT, THINKING, WRAPPER]
    conv = vc.conversation(stream)
    assert [t.owner for t in conv] == [chain.USER, chain.ASSISTANT]
    assert not [t for t in conv if t.owner in (chain.TOOL, chain.CODE)]


def test_hidden_turns_are_MARKED_and_excluded_but_never_deleted():
    """`thinking` is assistant output that never reaches the screen; a wrapper is text this system
    injected into the user slot. Both are excluded from a rendered transcript BY KIND — which a
    consumer can only do because the kind survived the parse."""
    for record, owner, kind in ((THINKING, chain.ASSISTANT, "thinking"),
                                (WRAPPER, chain.USER, "wrapper")):
        [turn] = vc.turns([record])
        assert (turn.owner, turn.kind, turn.hidden) == (owner, kind, True)
        assert turn.text, "kept in full"
        assert vc.conversation([record]) == []


def test_a_wrapper_is_not_mistaken_for_a_prompt_that_merely_starts_with_a_bracket():
    """The filter is the binding module's, shared on purpose so the two cannot drift. It matches a
    known tag, not any angle bracket — a user really can open a message with one."""
    [turn] = vc.turns([rec("user", body="<div> is not a wrapper, it is what I am asking about")])
    assert turn.kind != "wrapper" and not turn.hidden


def test_a_tool_result_carrying_BLOCKS_rather_than_a_string_still_reads():
    """Claude nests a tool_result's payload as blocks when it is long. The owner never depended on
    reading it, but a turn whose text silently emptied would look like a clean parse."""
    nested = rec("user", [{"type": "tool_result",
                           "content": [{"type": "text", "text": "line one"},
                                       {"type": "text", "text": "line two"}]}])
    [turn] = vc.turns([nested])
    assert turn.owner == chain.TOOL and turn.text == "line one\nline two"


def test_the_census_uses_the_chain_s_own_five_owners():
    """The point of the whole exercise is that this stream is comparable with the screen path's.
    Different vocabularies would make the CONTROL diff meaningless."""
    counts = vc.census([REAL_PROMPT, ASSISTANT_TEXT, TOOL_USE, SNAPSHOT])
    assert sorted(counts) == sorted(chain.OWNERS)
    assert [counts[o]["turns"] for o in (chain.USER, chain.ASSISTANT, chain.TOOL,
                                         chain.CODE, chain.UNKNOWN)] == [1, 1, 1, 1, 0]


def test_the_census_REPORTS_CONTENT_so_a_classified_but_empty_axis_cannot_read_as_coverage():
    """The instrument defect behind the empty code axis. Counting turns alone said "code: 167" for
    an axis whose 167 entries were every one of them an empty string: a record had been CLASSIFIED
    and nothing had been EXTRACTED, and no number in the census could tell those apart.

    So this is not "the census got a nicer shape" — it is the check that would have caught the bug
    the audit found by hand."""
    hollow = {"type": "file-history-snapshot", "snapshot": {"trackedFileBackups": {}}}
    counts = vc.census([hollow])
    assert counts[chain.CODE]["turns"] == 1, "classified"
    assert counts[chain.CODE]["chars"] == 0 and counts[chain.CODE]["empty"] == 1, "and hollow"
    real = vc.census([SNAPSHOT])
    assert real[chain.CODE]["empty"] == 0 and real[chain.CODE]["paths"] == 2


def test_a_file_history_record_yields_the_PATHS_it_names():
    """A file-history record has NO `message` key at all — the record IS the payload — so a parser
    reading only record[message][content] produced 170 code turns of which 170 were empty while 51
    distinct paths sat unread beside them. A snapshot's trackedFileBackups is keyed by REPO-RELATIVE
    PATH, which is exactly what the screen path's tally rule spends five passes guessing at."""
    [turn] = vc.turns([SNAPSHOT])
    assert turn.owner == chain.CODE
    assert turn.paths == ("agent_observatory/chain.py", "suite_control/ports.py")
    assert turn.text, "and it is renderable, not just structured"
    [delta] = vc.turns([DELTA])
    assert delta.paths == ("suite_control/ports.py",)


def test_a_tool_call_carries_its_ARGUMENTS_not_just_the_tool_name():
    """2,812 tool_use turns held 11,450 chars between them — a mean of 4.1, the length of "Bash" —
    while 3,914,060 chars of `input` went unread. The call IS the arguments: an Edit's
    old_string/new_string is the code change, a Bash's command is what ran."""
    [turn] = vc.turns([TOOL_USE])
    assert "Edit" in turn.text
    assert "chain.py" in turn.text and "old_string" in turn.text
    assert turn.paths == ("agent_observatory/chain.py",)
    assert len(turn.text) > 40, f"still name-only at {len(turn.text)} chars"


def test_a_tool_RESULT_reads_its_sibling_toolUseResult_not_only_the_rendered_block():
    """`toolUseResult` sits BESIDE `message` on the record, not inside it, which is why the first
    version never saw it: 2,821 records carry one, and 270 hold a filePath and a structuredPatch —
    the actual diff, 696,243 chars of patch lines. Reading only the rendered block kept claude's
    summary of what happened and dropped the structured record of it."""
    [turn] = vc.turns([TOOL_RESULT_WITH_PATCH])
    assert turn.owner == chain.TOOL
    assert turn.paths == ("/srv/example/.../suite_control/ports.py",)


def test_unread_reports_its_own_FLOOR_because_the_first_ratio_divided_by_the_wrong_thing():
    """The first version divided by len(json.dumps(record)), which counts JSON syntax, uuids,
    timestamps and cryptographic signatures. Roughly half this file is structurally unkeepable, so
    "76% unread" was not 76% of anything recoverable — a budget quoted against the wrong
    denominator."""
    got = vc.unread([TOOL_USE, SNAPSHOT, THINKING])
    assert got["recoverable_chars"] == got["content_chars"] - got["structural_chars"]
    assert got["structural_chars"] > 0, "a floor of zero would mean the enumeration found nothing"
    assert got["unread_recoverable"] == max(got["recoverable_chars"] - got["kept_chars"], 0)


def test_CENSUS_not_unread_is_the_instrument_that_notices_a_hollow_axis():
    """The audit's sharper point. Emptying the code axis moves the unread ratio by under two points
    on the real file but moves census empty from 5 to 249 — so a budget is the wrong instrument for
    "is this axis populated", and this pins which one answers that question."""
    full = [SNAPSHOT, DELTA]
    hollow = [{"type": "file-history-snapshot", "snapshot": {"trackedFileBackups": {}}},
              {"type": "file-history-delta"}]
    assert vc.census(full)[chain.CODE]["empty"] == 0
    assert vc.census(hollow)[chain.CODE]["empty"] == 2, "census sees it immediately"
    assert vc.census(hollow)[chain.CODE]["turns"] == 2, "and still counts them as classified"


#: MEASURED, NOT ASSERTED — the real file is live and outside the repo, so these are a record of
#: what the parser reported once, with the unit and the moment stated. They are here to be
#: compared against by hand, and to make the claim in the module docstring checkable by someone
#: with the file in front of them.
CENSUS_OBSERVED = {
    "file": "~/.claude/projects/-srv-example-agent-observatory-clone--train-worktrees-"
            "2026-08-04-0001/ca416784-085f-4f00-984e-5e7961528e9e.jsonl",
    "moment": "2026-08-07T22:0x+03:00, this run's own coder session, still being written",
    "records_parsed": 11966,
    "note": "11,803 records two passes earlier — the file GROWS mid-pass, which is why no test "
            "reads it and why every figure here carries its moment",
    "by_owner_turns": {"user": 149, "assistant": 2208, "tool": 5650, "code": 170, "unknown": 1},
    "by_owner_chars": {"user": 154_828, "assistant": 374_620, "tool": 6_282_896,
                       "code": 229_089, "unknown": 0},
    "empty_turns": {"assistant": 1102, "tool": 2, "code": 4, "unknown": 1},
    "assistant_empties_are_not_a_bug": "thinking blocks claude stores as thinking:'' plus a "
                                       "signature; confirmed independently by the audit",
    "code_empties_are_not_a_bug": "4 snapshots whose trackedFileBackups map is genuinely {}",
    "paths_surfaced": {"tool": 677, "code": 5022, "distinct": 109},
    "unenumerated_shapes": 0,
    "tool_or_code_rows_in_conversation": 0,
    "BEFORE_THIS_PASS": {
        "code_chars": 0, "code_turns": 170, "code_empty": 170, "distinct_paths": 0,
        "tool_use_mean_chars": 4.1,
        "what_that_means": "the axis was CLASSIFIED and hollow; a turn count read as coverage",
    },
    "payload_read": {
        "content_chars": 20_440_506,
        "structural_chars": 6_581_152,
        "recoverable_chars": 13_859_354,
        "kept_chars": 7_143_167,
        "unread_recoverable": 6_716_187,
        "kept_over_recoverable": "52%",
        "WHAT_THE_FIRST_VERSION_SAID": "89% -> 76% unread, against len(json.dumps(record)). That "
                                       "denominator counts JSON syntax, uuids and signatures — "
                                       "about half the file is structurally unkeepable, so the "
                                       "ratio was not a ratio of anything recoverable.",
        "WHY_CENSUS_IS_THE_INSTRUMENT": "emptying the code axis moves this budget under 2 points "
                                        "and moves census[code][empty] from 5 to 249",
    },
}


def test_the_observed_census_is_INTERNALLY_consistent():
    """The numbers above are hand-copied from a run, and every hand-entered number on this card has
    been wrong within two passes. This checks the arithmetic that relates them, which is the part a
    typo breaks."""
    obs = CENSUS_OBSERVED
    assert obs["by_owner_chars"]["code"] > 0, "the defect this pass fixed, stated as a number"
    assert obs["BEFORE_THIS_PASS"]["code_chars"] == 0
    assert obs["BEFORE_THIS_PASS"]["code_empty"] == obs["BEFORE_THIS_PASS"]["code_turns"], (
        "every code turn was empty, which is what made a turn count a misleading instrument")
    assert obs["empty_turns"]["code"] < obs["by_owner_turns"]["code"]
    pr = obs["payload_read"]
    assert pr["content_chars"] - pr["structural_chars"] == pr["recoverable_chars"]
    assert pr["recoverable_chars"] - pr["kept_chars"] == pr["unread_recoverable"]
    assert pr["structural_chars"] > 0, "an unnamed floor is just a smaller impression"
    assert obs["tool_or_code_rows_in_conversation"] == 0


@pytest.mark.parametrize("shape", [
    {"type": "assistant"},
    {"type": "assistant", "message": None},
    {"type": "assistant", "message": {}},
    {"type": "assistant", "message": {"content": []}},
    {"type": "assistant", "message": {"content": [None, 7]}},
])
def test_a_malformed_record_does_not_raise(shape):
    """This parser will be pointed at a file being appended to by another process. A half-written
    line is the normal case, not the exceptional one."""
    vc.turns([shape])


def test_claude_code_2_1_sidecar_records_are_known_and_dropped():
    """Claude Code 2.1.302 (2026-10-18) added ten sidecar record types. Each one unknown to the
    parser counted toward the coordinator's ``unknown_record_types`` gate, every short session
    tripped it (12/65) and the pane was pinned to the screen lane — the operator saw mangled code
    rows in Conversation again. Naming them here keeps the next release from repeating it."""
    new = ("custom-title", "agent-name", "api-request", "api-request-blob", "api-request-shape",
           "cost-state", "frame-link", "pr-link", "artifact-comment-monitor",
           "artifact-autoreact-ledger")
    for rtype in new:
        assert rtype in vc._NO_CONVERSATION, rtype
    # The request blob is the trap: it has a ``message`` body shaped exactly like a user turn,
    # but it is the payload Claude SENT — a system-reminder-wrapped duplicate, never a new prompt.
    blob = {"type": "api-request-blob", "sessionId": "s", "hash": "h",
            "message": {"role": "user", "content": [
                {"type": "text", "text": "<system-reminder>Codebase instructions…</system-reminder>"},
                {"type": "text", "text": "now fix the binder"}]}}
    seen = [(t.owner, t.kind, t.text) for t in vc.turns([blob, REAL_PROMPT, ASSISTANT_TEXT])]
    assert seen == [(t.owner, t.kind, t.text) for t in vc.turns([REAL_PROMPT, ASSISTANT_TEXT])]
    # And the coordinator's gate is built from the same tuple, so the real shape no longer trips it.
    from chat_history import provider_coordinator as pc
    assert set(new) <= pc._KNOWN_TYPES
