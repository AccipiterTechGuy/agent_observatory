"""vendor_hermes — the SQLite store's records -> owned turns, over SYNTHETIC records.

FIXTURES, NOT REAL FILES. Record shapes follow the reader's per-row shape
(`vendor_ingest.read_hermes_session` over the measured v0.16.0 schema: flat typed columns, the
JSON columns already parsed) and every count cited is the 2026-08-15 live-store census
(114 sessions / 12,870 messages — `vendor_hermes`' docstring). Every byte of CONTENT here is
invented — operator transcripts stay out of Git history entirely, by standing rule.

THE TYPED-OWNERSHIP PINS ARE THE CARD: `role='assistant'` AND `content` → Conversation-owned;
`role='tool'`, any `tool_calls`/`tool_call_id` payload, all `reasoning*`/`codex_*` columns, and
`role='session_meta'` → never Conversation. And hermes' version of the family's trap is the
COLUMN-level one: one assistant row carries the reply, its reasoning AND its tool calls at once,
so a row-level rule would leak reasoning as prose or eat the reply it rides with.
"""
from __future__ import annotations

from chat_history import vendor_hermes as vh
from chat_history import vendor_turns
from chat_history.chain import ASSISTANT, TOOL, UNKNOWN, USER


def msg(mid, role, content=None, *, active=1, observed=0, finish="stop", tool_calls=None,
        tool_call_id=None, tool_name=None, reasoning=None, reasoning_content=None,
        reasoning_details=None, codex_reasoning_items=None, codex_message_items=None):
    return {"id": mid, "session_id": "20260815_101500_ab12cd", "role": role,
            "content": content, "tool_call_id": tool_call_id, "tool_calls": tool_calls,
            "tool_name": tool_name, "timestamp": 1_786_500_000.0 + mid,
            "finish_reason": finish, "reasoning": reasoning,
            "reasoning_content": reasoning_content, "reasoning_details": reasoning_details,
            "codex_reasoning_items": codex_reasoning_items,
            "codex_message_items": codex_message_items,
            "observed": observed, "active": active}


def test_typed_ownership_by_column_is_the_card():
    """THE CARD'S TYPED OWNERSHIP, PINNED: user/assistant content → USER/ASSISTANT; the
    reasoning columns → ASSISTANT but HIDDEN (PLAINTEXT here — nothing in this store is
    encrypted — and hidden anyway, by kind); tool_calls payloads and tool rows → TOOL, by the
    tool's own name; session_meta → UNKNOWN."""
    assert "reasoning" in vendor_turns.HIDDEN_KINDS, "the hidden set must know hermes' word"
    turns = vh.turns([
        msg(1, "user", "tell me a story"),
        msg(2, "assistant", "Once upon a tide…", finish="tool_calls",
            reasoning="SECRET-REASONING", reasoning_content="SECRET-REASONING",
            reasoning_details=[{"signature": "abc", "thinking": "SECRET-REASONING"}],
            tool_calls=[{"id": "c1", "type": "function",
                         "function": {"name": "terminal", "arguments": "{\"command\": \"ls\"}"}}]),
        msg(3, "tool", "SECRET-TOOL-OUTPUT", tool_call_id="c1", tool_name="terminal",
            finish=None),
        msg(4, "assistant", "The end."),
        msg(5, "session_meta"),
    ])
    kinds = {(t.owner, t.kind) for t in turns}
    assert (USER, "user") in kinds and (ASSISTANT, "assistant") in kinds
    assert (ASSISTANT, "reasoning") in kinds
    assert (TOOL, "terminal") in kinds, "the tool's own name kinds the turn"
    assert (UNKNOWN, "session_meta") in kinds
    assert all(not t.hidden for t in turns if t.kind in ("user", "assistant"))
    assert next(t for t in turns if t.kind == "reasoning").hidden
    convo = vendor_turns.conversation(turns)
    assert [t.text for t in convo] == ["tell me a story", "Once upon a tide…", "The end."]
    assert all("SECRET" not in t.text for t in convo)


def test_the_reasoning_columns_never_render_whichever_one_is_populated():
    """237 rows carry `reasoning`/`reasoning_content` (the same text), 231 the structured
    `reasoning_details`; the codex_* replay payloads are 0 live but declared. Every combination
    lands in the ONE hidden kind — qwen's `thought` defect has no hermes door."""
    for kw in ({"reasoning": "SECRET-A"},
               {"reasoning_content": "SECRET-B"},
               {"reasoning_details": [{"thinking": "SECRET-C"}]},
               {"codex_reasoning_items": [{"type": "reasoning"}]},
               {"codex_message_items": [{"type": "message"}]}):
        turns = vh.turns([msg(1, "assistant", "the reply", **kw)])
        reasoning = [t for t in turns if t.kind == "reasoning"]
        assert len(reasoning) == 1 and reasoning[0].hidden, kw
        convo = vendor_turns.conversation(turns)
        assert [t.text for t in convo] == ["the reply"]
        assert all("SECRET" not in t.text for t in convo)


def test_an_empty_content_tool_calls_carrier_yields_no_assistant_text():
    """The measured mid-loop shape: 1,513 assistant rows carry `content=''` and EVERY one
    carries tool_calls (3,774+1,513=5,287 = all tool_calls rows). The row yields its tool turns
    and NO empty assistant text."""
    turns = vh.turns([msg(1, "assistant", "", finish="tool_calls",
                          tool_calls=[{"id": "c1", "function": {"name": "read_file",
                                                                "arguments": "{}"}}])])
    assert {(t.owner, t.kind) for t in turns} == {(TOOL, "read_file")}
    assert not vendor_turns.conversation(turns)


def test_an_observed_user_row_is_never_the_operator():
    """`observed=1` is gateway group chatter hermes itself withholds from replayable history
    (0 live in cli sessions — the flag is telegram/yuanbao traffic). Kept, kinded, owned
    UNKNOWN: never the operator, never dropped."""
    turns = vh.turns([msg(1, "user", "[Alice|111] SECRET-SIDE-CHATTER", observed=1)])
    assert {(t.owner, t.kind) for t in turns} == {(UNKNOWN, "observed")}
    assert not vendor_turns.conversation(turns)


def test_inactive_rows_are_skipped_and_counted__the_rewind_rule():
    """THE CARD'S REWIND RULE, PINNED AT THE PARSER: `/rewind` soft-deletes rows to `active=0`
    (hermes' own source — zero rewound rows live, so the semantics are labelled provenance in
    the module docstring), and a rewound message must not be served as live conversation.
    `turns()` skips them BY DESIGN; `unread()` keeps them VISIBLE by count."""
    rows = [msg(1, "user", "the real prompt"),
            msg(2, "assistant", "the live reply"),
            msg(3, "user", "the rewound prompt SECRET-REWOUND", active=0),
            msg(4, "assistant", "the rewound reply SECRET-REWOUND", active=0)]
    turns = vh.turns(rows)
    assert [t.text for t in vendor_turns.conversation(turns)] == \
        ["the real prompt", "the live reply"]
    assert all("SECRET-REWOUND" not in t.text for t in turns)
    unread = vh.unread(rows)
    assert unread["inactive_rows"] == {"user": 1, "assistant": 1}


def test_an_unknown_role_is_VISIBLE_never_dropped():
    """The fail-safe covers the new shape: hermes self-updates, and a role this build has not
    met becomes a row an operator can see, not a hole."""
    turns = vh.turns([msg(1, "moderator", "hi"), msg(2, "user", "hello")])
    assert (UNKNOWN, "message:moderator") in {(t.owner, t.kind) for t in turns}
    unread = vh.unread([msg(1, "moderator", "hi"), msg(2, "system", "x")])
    assert unread["unknown_message_roles"] == {"moderator": 1, "system": 1}


def test_the_records_door_refuses_a_bare_str_and_a_dict_and_reads_an_iterator():
    """`records()`'s contract, pinned at THIS parser too — qwen's silent-empty-iterator defect
    and the character-set confusion both shipped once already in this family."""
    recs = [msg(1, "user", "hi")]
    assert len(vh.turns(recs)) == 1
    assert len(vh.turns(iter(recs))) == 1, "a streaming caller must not read as an empty parse"
    assert vh.turns("1") == [], "a bare str would iterate as characters"
    assert vh.turns(recs[0]) == [], "a single dict would iterate as KEYS"


def test_model_of_is_always_None_the_model_lives_on_the_session_row():
    """No message row carries a model column (measured across the live schema): the matrix's
    axis is answered by the bind-time session-row read, not by this parser."""
    assert vh.model_of([msg(1, "user", "hi"), msg(2, "assistant", "hello")]) is None
    assert vh.model_of([]) is None


def test_the_census_reports_content_not_just_classification():
    turns = vh.turns([
        msg(1, "user", "hi"),
        msg(2, "assistant", "hello there", reasoning="SECRET-PLAN"),
        msg(3, "tool", "SECRET-OUTPUT", tool_call_id="c1", tool_name="terminal", finish=None),
    ])
    counts = vendor_turns.census(turns)
    assert counts[USER]["turns"] == 1 and counts[USER]["chars"] == 2
    assert counts[ASSISTANT]["turns"] == 2, "the reply AND its hidden reasoning"
    assert counts[TOOL]["turns"] == 1
