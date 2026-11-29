"""The /talk allowlisted TOOL LOOP — the surviving surface after BAKER→TRAIN M3.

M3 (the EXCISION) collapsed the baker's toolset to ONE tool, ``inject_train_card`` (its
own dedicated tests live in test_holy_center_inject_train_card.py + the M2 switch test).
HOLY-READ then added two READ-ONLY tools, ``list_train_cards`` / ``get_train_card`` (own
dedicated tests in test_holy_center_train_read_tools.py). This file covers the tool-loop
MACHINERY that is independent of any one tool:
  * tools.py       — parse the fenced-JSON tool convention; dispatch/refuse; result
                     formatting (summary + the F2 not-reparsed hardening).
  * chat_tools.py  — complete_once (mocked httpx, no network) + run_tool_chat (the async
                     loop, driven by a SCRIPTED `complete`, so no model + no crew).

SAFETY: no test hits the network, spawns a subprocess, or launches a real crew.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from Local_AI_Chat.chat_tools import (
    CompletionResult,
    complete_once,
    run_tool_chat,
)
from Local_AI_Chat.tools import (
    ALLOWED_TOOLS,
    ROUND_LIMIT_MSG,
    ToolCall,
    asks_about_card,
    looks_like_bake_request,
    match_card_from_text,
    parse_tool_call,
    run_tool,
    summarize_result,
    tool_result_message,
)


# ===========================================================================
# parse_tool_call — the fenced-JSON convention
# ===========================================================================

def test_parse_tagged_tool_block():
    call = parse_tool_call(
        'sure!\n```tool\n{"tool": "inject_train_card", "args": {"title": "x"}}\n```')
    assert call is not None and not call.malformed
    assert call.name == "inject_train_card" and call.args == {"title": "x"}


def test_parse_accepts_name_and_arguments_aliases():
    call = parse_tool_call(
        '```tool\n{"name": "inject_train_card", "arguments": {"title": "x"}}\n```')
    assert call.name == "inject_train_card" and call.args == {"title": "x"}


def test_parse_untagged_json_naming_an_allowlisted_tool():
    # No fence tag, but the JSON explicitly names an allowlisted tool.
    call = parse_tool_call('```json\n{"tool": "inject_train_card", "args": {}}\n```')
    assert call is not None and call.name == "inject_train_card"


def test_parse_untagged_bare_name_of_removed_tool_is_not_a_call():
    # A bare `name` (no tool-key) is only a call when the name is allowlisted. A legacy
    # name removed in M3 is no longer allowlisted, so it is treated as prose.
    assert parse_tool_call('```json\n{"name": "launch_crew", "args": {}}\n```') is None


def test_parse_tool_keyed_removed_tool_parses_then_run_tool_refuses():
    # A tool-KEYED block always parses (defence-in-depth is in the dispatcher, not the
    # parser): parse yields the call, and run_tool refuses the unknown/removed name.
    call = parse_tool_call('```json\n{"tool": "launch_crew", "args": {}}\n```')
    assert call is not None and call.name == "launch_crew"
    out = run_tool(call)
    assert out["ok"] is False and "unknown tool" in out["error"]


def test_parse_plain_prose_is_not_a_tool_call():
    assert parse_tool_call("Hi there! How can I help you bake an idea today?") is None


def test_parse_non_json_fence_is_not_a_tool_call():
    # A ```yaml (or any non-JSON) fenced block must NEVER be read as a tool call.
    reply = "```yaml\ntitle: Add a dropdown\nrepo_path: ~/x\n```"
    assert parse_tool_call(reply) is None


def test_parse_malformed_tool_block_flags_retry():
    call = parse_tool_call('```tool\n{"tool": "inject_train_card", "args": {},\n```')  # broken JSON
    assert call is not None and call.malformed
    assert "JSON" in call.reason


def test_parse_missing_name_flags_malformed():
    call = parse_tool_call('```tool\n{"args": {}}\n```')
    assert call is not None and call.malformed


def test_parse_native_call_colon_form():
    # The EXACT leaked shape observed live (2026-07-11, read-tools card) against the
    # Lab's local model — no fenced block at all, just the model's own chat-template
    # tokens. Must resolve to a real, runnable call, not fall through as prose.
    call = parse_tool_call("<|tool_call>call:list_train_cards{}<tool_call|>")
    assert call is not None and not call.malformed
    assert call.name == "list_train_cards" and call.args == {}


def test_parse_native_call_colon_form_with_args():
    call = parse_tool_call('<|tool_call>call:get_train_card{"slug": "x"}<tool_call|>')
    assert call is not None and not call.malformed
    assert call.name == "get_train_card" and call.args == {"slug": "x"}


def test_parse_native_call_with_surrounding_prose():
    # A native call is often wrapped in ordinary chatter — still must be found.
    text = "Sure, let me check.\n<|tool_call>call:list_train_cards{}<tool_call|>\nDone."
    call = parse_tool_call(text)
    assert call is not None and call.name == "list_train_cards"


def test_parse_native_hermes_json_form():
    # A different dialect: a bare JSON object between paired ``<tool_call>`` markers
    # (no ``call:`` prefix) — must also resolve, not just the observed dialect.
    text = '<tool_call>\n{"name": "get_train_card", "arguments": {"slug": "x"}}\n</tool_call>'
    call = parse_tool_call(text)
    assert call is not None and not call.malformed
    assert call.name == "get_train_card" and call.args == {"slug": "x"}


# --------------------------------------------------- rework #4: doubly-wrapped call args
# Live testing found get_train_card's native calls very often doubly-wrap the real
# kwargs under a redundant "args"/"arguments" key INSIDE the call body — the tool then
# saw {"args": {"slug": "x"}} with no top-level "slug" and refused missing_slug even
# though the model named the right tool and gave the right value.
def test_parse_native_call_with_args_wrapper_key_is_unwrapped():
    call = parse_tool_call('<|tool_call>call:get_train_card{"args": {"slug": "x"}}<tool_call|>')
    assert call is not None and not call.malformed
    assert call.name == "get_train_card" and call.args == {"slug": "x"}


def test_parse_native_call_with_arguments_wrapper_key_is_unwrapped():
    call = parse_tool_call(
        '<|tool_call>call:get_train_card{"arguments":{"slug":"x"}}<tool_call|>')
    assert call is not None and not call.malformed
    assert call.name == "get_train_card" and call.args == {"slug": "x"}


def test_parse_native_call_tool_wrapper_AND_args_wrapper_both_unwrap():
    # Both bugs stacked: the generic "tool" wrapper word AND a doubly-wrapped args key.
    text = ('<|tool_call>call:tool\n{"tool": "get_train_card", "args": '
            '{"slug": "x"}}<tool_call|>')
    call = parse_tool_call(text)
    assert call is not None and not call.malformed
    assert call.name == "get_train_card" and call.args == {"slug": "x"}


def test_parse_native_call_multi_key_args_not_unwrapped():
    # A GENUINE multi-field call (inject_train_card) must never be touched — the
    # unwrap only fires for a single-key wrapper, never a real multi-field payload.
    text = ('<|tool_call>call:inject_train_card{"title": "x", "spec": "y", '
            '"repo_path": "~/z"}<tool_call|>')
    call = parse_tool_call(text)
    assert call is not None and not call.malformed
    assert call.args == {"title": "x", "spec": "y", "repo_path": "~/z"}


def test_parse_native_call_empty_args_not_unwrapped():
    call = parse_tool_call("<|tool_call>call:list_train_cards{}<tool_call|>")
    assert call is not None and not call.malformed
    assert call.args == {}


def test_parse_native_call_tool_wrapper_with_json_payload_resolves_real_name():
    # Rework #3: the EXACT string the supervisor reproduced live — the model's commonest
    # dialect for a real call is a GENERIC "tool" wrapper word after ``call:`` with the
    # actual tool named inside the JSON payload. The bare word "tool" is not itself a
    # tool (run_tool would refuse "unknown tool 'tool'") — the payload must win.
    text = '<|tool_call>call:tool\n{"tool": "list_train_cards", "args": {}}<tool_call|>'
    call = parse_tool_call(text)
    assert call is not None and not call.malformed
    assert call.name == "list_train_cards" and call.args == {}


def test_parse_native_call_tool_wrapper_inject_train_card_variant():
    # Same wrapper dialect, for inject_train_card (the supervisor noted this variant too).
    text = ('<|tool_call>call:tool\n{"tool": "inject_train_card", "args": '
            '{"title": "x", "spec": "y", "repo_path": "~/z"}}<tool_call|>')
    call = parse_tool_call(text)
    assert call is not None and not call.malformed
    assert call.name == "inject_train_card"
    assert call.args == {"title": "x", "spec": "y", "repo_path": "~/z"}


def test_parse_native_call_word_that_IS_a_real_tool_is_trusted_directly():
    # When the word after ``call:`` already names a real tool (the ORIGINAL observed
    # dialect, no wrapper), it must still be trusted directly — the payload-resolution
    # fallback only kicks in when the bare word is NOT a real tool.
    call = parse_tool_call('<|tool_call>call:list_train_cards{}<tool_call|>')
    assert call is not None and not call.malformed
    assert call.name == "list_train_cards"


def test_parse_control_token_regex_does_not_flag_ordinary_prose_with_comparisons():
    # Rework #3: the generalized F3b control-token detector must NOT match ordinary
    # prose that happens to contain '<' and '|>' from unrelated punctuation/code — e.g.
    # the companion summarizing a card spec that has a comparison in it. Must be treated
    # as a normal final answer (None => plain prose), not suppressed as malformed.
    assert parse_tool_call("The spec says: if count < 10 |> log it.") is None


def test_parse_native_unpaired_token_is_malformed_not_prose():
    # F3: a lone/incomplete native marker must NEVER fall through to "plain prose" (that
    # would stream raw special tokens straight to the user) — it must retry instead.
    call = parse_tool_call("Let me check that... <|tool_call>call:list_train_cards")
    assert call is not None and call.malformed


def test_parse_native_bad_json_args_is_malformed():
    call = parse_tool_call("<|tool_call>call:get_train_card{not json}<tool_call|>")
    assert call is not None and call.malformed


def test_parse_prose_mentioning_tool_call_without_brackets_is_unaffected():
    # A bare textual mention (no angle brackets) must not be mistaken for the token.
    assert parse_tool_call("I don't need to make a tool_call for that.") is None


# ------------------------------------------------------- F3b: OTHER leaked control tokens
# A second leak found in re-audit: not a tool call at all, but the model's own
# reasoning/"thinking" wrapper leaking into visible content, e.g. literally
# ``<|channel>thought ... <channel|>``. This must ALSO never reach the user as prose.
def test_parse_channel_token_leak_is_malformed_not_prose():
    call = parse_tool_call("<|channel>thought\n<channel|>")
    assert call is not None and call.malformed
    assert "control token" in call.reason


def test_parse_channel_token_leak_with_surrounding_prose_is_malformed():
    text = "Let me think about that.\n<|channel>thought\nhmm, what folder...\n<channel|>\nOkay!"
    call = parse_tool_call(text)
    assert call is not None and call.malformed


def test_parse_unrelated_bracket_pipe_dialect_is_also_caught():
    # The generalized detector is not tied to the word "channel" or "tool_call" — any
    # future dialect in the same broken asymmetric shape must be caught too.
    call = parse_tool_call("<|start_thinking|>whatever<end_thinking|>")
    assert call is not None and call.malformed


def test_parse_last_block_wins():
    reply = (
        '```tool\n{"tool": "inject_train_card", "args": {"title": "a"}}\n```\n'
        'then\n'
        '```tool\n{"tool": "inject_train_card", "args": {"title": "z"}}\n```'
    )
    call = parse_tool_call(reply)
    assert call.name == "inject_train_card" and call.args["title"] == "z"


# ===========================================================================
# match_card_from_text — F4 deterministic per-card detection (rework #5)
# ===========================================================================

_CARDS = [
    {"slug": "payment-sync-engine", "title": "Payment sync engine",
     "status": "shipped", "track": None},
    {"slug": "notification-digest-job", "title": "Notification digest job",
     "status": "blocked", "track": None},
    {"slug": "running-feature", "title": "Running feature",
     "status": "in_progress", "track": None},
]


def test_match_card_from_text_title_phrase():
    assert match_card_from_text("tell me about Payment sync engine", _CARDS) \
        == "payment-sync-engine"


def test_match_card_from_text_question_phrasing():
    assert match_card_from_text("why is Notification digest job stuck?", _CARDS) \
        == "notification-digest-job"


def test_match_card_from_text_slug_verbatim():
    assert match_card_from_text("tell me about notification-digest-job", _CARDS) \
        == "notification-digest-job"


def test_match_card_from_text_general_listing_question_no_match():
    # "what's on the train?" must never be mistaken for a per-card question — after
    # stopwords, it has no significant words left at all.
    assert match_card_from_text("what's on the train?", _CARDS) is None


def test_match_card_from_text_unrelated_question_no_match():
    assert match_card_from_text(
        "put a new idea on the train about exporting CSVs", _CARDS) is None


def test_match_card_from_text_short_generic_title_never_matches_alone():
    # A one-significant-word title is never enough on its own (avoids over-firing on
    # thin titles) — "Running" alone should not match "Running feature".
    assert match_card_from_text("is it running yet?", _CARDS) is None


def test_match_card_from_text_empty_cards_list():
    assert match_card_from_text("tell me about Payment sync engine", []) is None


# ===========================================================================
# asks_about_card / looks_like_bake_request — F4 bake-collision gate (rework #8)
# A title-word match is NOT on its own an intent to look a card up: a bake request
# whose wording collides with an existing card's title must still reach
# inject_train_card, or the companion's primary purpose is broken.
# ===========================================================================

@pytest.mark.parametrize("text", [
    # the supervisor's exact reproducers
    "make a card for dark mode for the log viewer",
    "I want a new card: a GPU fan curve tuner for the settings page",
    "make a card for dark mode for the log viewer, repo ~/sandbox_playground. "
    "make the card now",
    # a bake phrased as a question must STILL be a bake, not a lookup
    "can you make a card for dark mode for the log viewer?",
    # the other create phrasings
    "create a card to add a GPU fan curve tuner",
    "add a card for the payment sync engine",
    "put a dark mode toggle idea on the train",
])
def test_bake_requests_never_arm_a_card_lookup(text):
    assert looks_like_bake_request(text) is True
    assert asks_about_card(text, "Dark mode for the log viewer") is False


@pytest.mark.parametrize("text,title", [
    ("tell me about Payment sync engine", "Payment sync engine"),
    ("why is Notification digest job stuck?", "Notification digest job"),
    ("what is the status of the GPU fan curve tuner", "GPU fan curve tuner"),
    ("how did the payment sync engine go?", "Payment sync engine"),
    ("explain the notification digest job", "Notification digest job"),
    # a bare mention — little more than the card's own name — still counts as asking
    ("dark mode for the log viewer", "Dark mode for the log viewer"),
])
def test_real_questions_still_arm_the_card_lookup(text, title):
    assert looks_like_bake_request(text) is False
    assert asks_about_card(text, title) is True


# ===========================================================================
# run_tool — dispatch
# ===========================================================================

def test_allowed_tools_is_inject_plus_the_two_read_tools():
    assert ALLOWED_TOOLS == ("inject_train_card", "list_train_cards", "get_train_card")


def test_run_tool_unknown_name_refused():
    out = run_tool(ToolCall(name="rm_rf", args={}))
    assert out["ok"] is False and "unknown tool" in out["error"]


def test_run_tool_removed_legacy_tool_is_unknown():
    # The old plan-desk tools are gone; dispatch refuses them like any other unknown name.
    out = run_tool(ToolCall(name="launch_crew", args={"slug": "x"}))
    assert out["ok"] is False and "unknown tool" in out["error"]


def test_run_tool_inject_missing_title_refuses_with_nro(tmp_path):
    # No base_url/factory needed: the refusal happens before any HTTP (arg validation).
    out = run_tool(ToolCall(name="inject_train_card", args={"spec": "s", "repo_path": "~/x"}))
    assert out["ok"] is False and out["refused"] is True
    assert out["reason"] == "missing_title"


def test_run_tool_get_train_card_missing_slug_refuses_before_http():
    out = run_tool(ToolCall(name="get_train_card", args={}))
    assert out["ok"] is False and out["refused"] is True
    assert out["reason"] == "missing_slug"


def test_run_tool_list_train_cards_no_base_url_errors():
    out = run_tool(ToolCall(name="list_train_cards", args={}))
    assert out["ok"] is False and "not configured" in out["error"]


# ===========================================================================
# result formatting
# ===========================================================================

def test_summarize_inject_card():
    r = {"tool": "inject_train_card", "ok": True, "slug": "add-dropdown"}
    assert "add-dropdown" in summarize_result("inject_train_card", r)
    assert "DESIGNING" in summarize_result("inject_train_card", r)


def test_summarize_refusal():
    r = {"ok": False, "refused": True, "reason": "missing_title"}
    assert "refused" in summarize_result("inject_train_card", r)


def test_summarize_error():
    r = {"ok": False, "error": "the train board URL is not configured"}
    assert "error" in summarize_result("inject_train_card", r)


def test_summarize_list_train_cards():
    r = {"tool": "list_train_cards", "ok": True, "count": 3, "cards": []}
    assert "3" in summarize_result("list_train_cards", r)


def test_summarize_get_train_card():
    r = {"tool": "get_train_card", "ok": True, "slug": "add-dropdown"}
    assert "add-dropdown" in summarize_result("get_train_card", r)


def test_tool_result_message_not_reparsed_as_call():
    """F2: a model parroting the whole tool-result block must NOT re-parse as a call —
    the echoed object drops its top-level `tool` key, so parse_tool_call sees prose."""
    result = {"tool": "inject_train_card", "ok": True, "slug": "p",
              "title": "inject_train_card", "note": "card in DESIGNING"}
    msg = tool_result_message("inject_train_card", result)
    assert "TOOL RESULT" in msg and "plain" in msg
    assert parse_tool_call(msg) is None


# ===========================================================================
# chat_tools.run_tool_chat — the async loop (scripted `complete`, no model)
# ===========================================================================

def _drain(messages, replies, **kw):
    """Run run_tool_chat with a scripted `complete` returning `replies` in order."""
    seq = list(replies)

    async def complete(convo):
        text = seq.pop(0)
        return CompletionResult(text=text, usage={"prompt_tokens": 1, "completion_tokens": 1})

    async def go():
        return [f async for f in run_tool_chat(messages, complete=complete, **kw)]

    return asyncio.run(go())


def _types(frames):
    return [f["type"] for f in frames]


def test_loop_plain_answer_no_tools():
    frames = _drain([{"role": "user", "content": "hi"}], ["Hello! How can I help?"])
    assert _types(frames) == ["delta", "usage", "done"]
    assert frames[0]["content"] == "Hello! How can I help?"
    assert frames[1]["tool_calls"] == 0


def test_loop_malformed_then_retry():
    replies = [
        '```tool\n{"tool": "inject_train_card", "args": {},\n```',  # malformed
        "Sorry about that — here you go.",
    ]
    frames = _drain([{"role": "user", "content": "make a card"}], replies)
    assert _types(frames) == ["tool_call", "delta", "usage", "done"]
    assert frames[0]["malformed"] is True
    assert frames[1]["content"] == "Sorry about that — here you go."


def test_loop_round_limit_bails_with_message():
    # `complete` always asks for a (malformed) tool -> the loop must give up gracefully.
    always = '```tool\n{"tool": "inject_train_card", "args": {},\n```'

    async def complete(convo):
        return CompletionResult(text=always, usage={})

    async def go():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "loop"}], complete=complete, max_rounds=3)]

    frames = asyncio.run(go())
    assert frames[-1]["type"] == "done"
    deltas = [f for f in frames if f["type"] == "delta"]
    assert deltas and deltas[-1]["content"] == ROUND_LIMIT_MSG


def test_loop_model_error_becomes_error_frame():
    async def complete(convo):
        raise RuntimeError("boom")

    async def go():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "x"}], complete=complete)]

    frames = asyncio.run(go())
    assert frames[0]["type"] == "error" and "boom" in frames[0]["message"]
    assert frames[-1]["type"] == "done"


# ===========================================================================
# complete_once — mocked httpx (no network)
# ===========================================================================

class _FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = "err"

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, payload, status=200, **_):
        self._payload = payload
        self._status = status
        self.posted = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None):
        self.posted = (url, json)
        return _FakeResp(self._payload, self._status)


def test_complete_once_parses_content_and_usage():
    payload = {
        "choices": [{"message": {"content": "hi", "reasoning_content": "hmm"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3},
    }
    captured = {}

    def factory(**kw):
        c = _FakeClient(payload)
        captured["c"] = c
        return c

    res = asyncio.run(complete_once(
        "http://x:8090", [{"role": "user", "content": "hi"}],
        temperature=0.7, top_p=0.9, max_tokens=64, client_factory=factory))
    assert res.text == "hi" and res.thinking == "hmm"
    assert res.usage == {"prompt_tokens": 5, "completion_tokens": 3}
    url, body = captured["c"].posted
    assert url.endswith("/v1/chat/completions") and body["stream"] is False


def test_complete_once_raises_on_upstream_error():
    def factory(**kw):
        return _FakeClient({}, status=500)

    with pytest.raises(ValueError, match="upstream 500"):
        asyncio.run(complete_once(
            "http://x:8090", [{"role": "user", "content": "hi"}],
            temperature=0.7, top_p=0.9, max_tokens=64, client_factory=factory))


# ===========================================================================
# assembled system prompt (persona) — the chat side that survived M3
# ===========================================================================

def test_talk_prompt_is_the_inject_train_card_persona():
    from Local_AI_Chat import holy_api
    text = holy_api.load_talk_prompt()
    # BAKER→TRAIN: the persona COMMANDS inject_train_card (with its ```tool call shape)
    # and points at the /train board on success.
    assert "inject_train_card" in text
    assert "```tool" in text
    assert "DESIGNING" in text and "/train" in text
    # HOLY-READ: the two read-only board-lookup tools are advertised too.
    assert "list_train_cards" in text and "get_train_card" in text
    # Rework #4: a per-card question must never be answered from the list row alone —
    # the mandatory get_train_card follow-up rule is taught explicitly.
    assert "NOT enough" in text or "not enough" in text
    assert "before you answer" in text
    # M3 (the EXCISION): no YAML launch spec and no dead-tool teaching survives.
    assert "```yaml" not in holy_api.load_baker_prompt()
    for gone in ("list_plans", "launch_crew", "read_result", "suggest_crew"):
        assert gone not in text, f"legacy tool {gone!r} must not be taught anymore"


def test_examples_folder_is_gone():
    # M3 removed the stamp-flow worked examples; the folder no longer exists, so the
    # assembled prompt is just the persona (no "Worked tool examples" header).
    ex = Path(__file__).resolve().parent.parent / "Local_AI_Chat" / "examples"
    assert not ex.exists()
    from Local_AI_Chat import holy_api
    assert "Worked tool examples" not in holy_api.load_talk_prompt()
