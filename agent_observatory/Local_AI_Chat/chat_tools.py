"""The /talk local-chat TOOL LOOP — orchestration that weaves allowlisted tool
calls into a conversation with the Lab-served local model.

Post-BAKER→TRAIN (M3): the baker's whole toolset is ``inject_train_card`` — it bakes an
idea into a ✏ DESIGNING card on /train and stops. There is no launch/crew-send path from
/talk anymore (that went out with the stamp/plan legacy), so this loop never spawns a
subprocess or a crew.

Two pieces, both kept out of ``app.py`` (capability-folder rule):

  * :func:`complete_once` — ONE non-streaming turn against the Lab's OpenAI-compatible
    llama-server. Non-streaming on purpose: we must see the WHOLE reply before we can
    tell a tool call from a final answer, and a tool call must never be shown to the
    user as raw JSON. (httpx is injectable so tests never hit the network.)

  * :func:`run_tool_chat` — the async loop. Each round: complete -> parse -> if a tool
    call, run it (via :mod:`Local_AI_Chat.tools`), feed the result back, and
    loop; if plain prose, that's the final answer. It yields transport-agnostic FRAME
    DICTS (``delta``/``thinking``/``tool_call``/``tool_result``/``usage``/``done``/
    ``error``); the route encodes them to SSE and persists. The model side (``complete``)
    is injected, so the whole loop is unit-testable with scripted replies.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import AsyncIterator, Awaitable, Callable

import httpx

from Local_AI_Chat.tools import (
    MALFORMED_RETRY_MSG,
    ROUND_LIMIT_MSG,
    ToolCall,
    asks_about_card,
    looks_like_bake_request,
    looks_like_listing_question,
    match_card_from_text,
    parse_tool_call,
    run_tool,
    summarize_result,
    tool_result_message,
)

__all__ = [
    "CompletionResult",
    "complete_once",
    "run_tool_chat",
    "DEFAULT_MAX_ROUNDS",
]

#: Model turns per user message (tool rounds + the final answer). A small cap keeps a
#: confused small model from looping forever; the user gets ROUND_LIMIT_MSG if hit.
DEFAULT_MAX_ROUNDS = 5

#: F4 loop enforcement (rework #5, made round-budget-independent in rework #7): the
#: matched-card detail is normally fetched by the loop ITSELF before round 1 (see the
#: pre-round block in :func:`run_tool_chat`), so a well-behaved model never needs this
#: message at all. It only fires as the FALLBACK path — the deterministic pre-fetch
#: itself failed (a transport error, an unconfigured train door) — bouncing a would-be
#: final answer back until the model successfully looks the card up itself, instead of
#: letting an answer built from the list row alone (or bare filler) reach the user.
#: Prompt-only wording was measured insufficient (system_prompt.md's own mandatory rule
#: still left this at ~1/6 on live testing), so this is structural, not textual.
def _force_get_card_msg(slug: str) -> str:
    return (
        f"Stop — you have not actually looked up '{slug}' yet. list_train_cards only "
        "gave you a title and a status word, not the real detail. Call get_train_card "
        f'with {{"slug": "{slug}"}} right now, in this reply, before you say anything '
        "else to the person."
    )


#: F4: a "final answer" with no real content (the model gave up mid-tool-chain, or its
#: whole reply was consumed by a leaked/malformed token this loop already stripped) must
#: never be shown to the person as if it were a reply — retry instead.
EMPTY_ANSWER_RETRY_MSG = (
    "Your last reply had no actual content, so the person did not see an answer. "
    "Answer them now, in plain words — call a tool first if you still need to."
)

#: F4 (rework #7): a PROMISE-WITHOUT-ACTION — "Let me check that for you." with nothing
#: after it. Measured repeatedly on live turns, on BOTH question shapes: the model
#: narrates that it is ABOUT to look something up and then simply stops, so the person
#: gets a non-answer. It only fires once a tool result is already in the model's context
#: (the pre-fetched get_train_card, or a list_train_cards the model called itself), which
#: is exactly when a promise of a FUTURE lookup is definitionally a non-answer — there is
#: nothing left to look up. Deterministic (a fixed pattern, not model judgment) and
#: bounded: it fires at most ONCE per turn, and only on a SHORT reply, so the worst case
#: is one extra round; a real answer that happens to contain one of these phrases
#: alongside actual content is far longer than the cap and is never suppressed.
_LOOKUP_VERBS = r"(check|look|take a look|see|grab|pull|get|fetch|bring|find)"

_NON_ANSWER_RE = re.compile(
    r"\b("
    rf"let me {_LOOKUP_VERBS}"
    rf"|i'?ll {_LOOKUP_VERBS}"
    rf"|i (will|can) {_LOOKUP_VERBS}"
    r"|i'?m (checking|looking|taking a look|pulling|getting|fetching)"
    r"|looking (into|up) (this|that|it)"
    r"|(one|just a) (moment|second|sec)"
    r"|hold on"
    r"|hang on"
    r")\b",
    re.IGNORECASE,
)

#: A promise longer than this carries real content beside it — never treat it as filler.
_MAX_NON_ANSWER_CHARS = 200


def _looks_like_non_answer(text: str) -> bool:
    """True for a SHORT reply whose whole substance is a promise to go look something up."""
    s = (text or "").strip()
    return bool(s) and len(s) <= _MAX_NON_ANSWER_CHARS and bool(_NON_ANSWER_RE.search(s))


def _answer_now_msg(slug: str | None = None) -> str:
    what = f"The lookup for '{slug}' is" if slug else "The lookup you needed is"
    return (
        f"{what} already DONE — the result is in the TOOL RESULT above. Do not say you "
        "are about to check; there is nothing left to check. Answer the person now, in "
        "plain, kind words, using that result."
    )


@dataclass
class CompletionResult:
    """One assistant turn: the reply text, any reasoning trace, and token usage."""

    text: str = ""
    thinking: str = ""
    usage: dict = field(default_factory=dict)


async def complete_once(
    base_url: str,
    messages: list[dict],
    *,
    temperature: float,
    top_p: float,
    max_tokens: int,
    enable_thinking: bool = False,
    client_factory: Callable[..., httpx.AsyncClient] = httpx.AsyncClient,
    timeout: float = 600.0,
) -> CompletionResult:
    """One NON-streaming completion against ``<base_url>/v1/chat/completions``.

    Returns the full message content (so a tool call can be detected before anything
    reaches the user), the ``reasoning_content`` if the model emits one, and usage.
    Raises :class:`httpx.HTTPError` / :class:`ValueError` on a transport/upstream
    failure — the caller turns that into an ``error`` frame.
    """
    payload = {
        "model": "llm-lab",
        "messages": messages,
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens": max_tokens,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": enable_thinking},
    }
    to = httpx.Timeout(connect=5.0, read=timeout, write=10.0, pool=10.0)
    async with client_factory(timeout=to) as client:
        resp = await client.post(f"{base_url.rstrip('/')}/v1/chat/completions", json=payload)
        if resp.status_code != 200:
            body = resp.text
            raise ValueError(f"upstream {resp.status_code}: {body[:500]}")
        data = resp.json()

    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    usage = data.get("usage") or {}
    return CompletionResult(
        text=msg.get("content") or "",
        thinking=msg.get("reasoning_content") or msg.get("reasoning") or "",  # llama / vLLM
        usage={
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
        },
    )


async def run_tool_chat(
    messages: list[dict],
    *,
    complete: Callable[[list[dict]], Awaitable[CompletionResult]],
    train_base_url: str | None = None,
    train_client_factory=None,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
) -> AsyncIterator[dict]:
    """Drive the model with tools until it gives a final (tool-free) answer.

    ``complete`` is an injected coroutine ``(messages) -> CompletionResult`` (the app
    binds it to the Lab server; tests pass a scripted stub). Yields frame dicts; the
    terminal frames are always a ``usage`` then a ``done`` (or an ``error`` then
    ``done``).

    ``train_base_url``/``train_client_factory`` are the BAKER→TRAIN door for
    ``inject_train_card`` (the app binds the base URL to its own loopback; tests inject a
    factory). That tool talks HTTP to our OWN ``/api/train`` — so it runs OFF-THREAD
    (:func:`asyncio.to_thread`) to keep its loopback call from blocking the event loop that
    must serve it.
    """
    convo = [dict(m) for m in messages]
    n_tool_calls = 0
    prompt_tokens = 0
    completion_tokens = 0

    # F4 (rework #5, hardened rework #6): DETERMINISTIC per-card enforcement — see
    # match_card_from_text's docstring for why prompt wording alone was not enough.
    user_text = next((m.get("content") or "" for m in reversed(convo)
                       if m.get("role") == "user"), "")
    needs_detail = False
    detail_slug: str | None = None
    detail_attempted = False
    non_answer_bounced = False

    # Rework #6 gap #1: arming ``needs_detail`` used to happen ONLY after the model
    # itself chose to call list_train_cards — a model whose very FIRST reply was plain
    # filler ("Let me check that card for you.") with NO tool call at all skipped the
    # guard entirely. Pre-fetch the board ourselves — a cheap, read-only, idempotent
    # call identical to what list_train_cards itself does — and run the SAME match
    # BEFORE round 1, so even the model's first reply is gated. This is bookkeeping
    # only: never shown to the model, never yielded as a frame, and costs nothing when
    # the train door isn't configured (degrades to a no-op, same as any other turn that
    # never touches the board).
    try:
        precheck = await asyncio.to_thread(
            run_tool, ToolCall(name="list_train_cards", args={}),
            train_base_url=train_base_url, train_client_factory=train_client_factory,
        )
    except Exception:  # noqa: BLE001 — enforcement is best-effort, must never be fatal
        precheck = None
    if isinstance(precheck, dict) and precheck.get("ok"):
        board = precheck.get("cards") or []
        matched = match_card_from_text(user_text, board)
        if matched:
            # Rework #8: a title-word MATCH is not on its own an intent to look the card
            # up. "make a card for dark mode for the log viewer" overlaps an existing
            # card titled exactly that, but the person is proposing NEW work and must
            # reach inject_train_card — arming the lookup here hijacked the baker flow
            # (the /talk companion's primary purpose). Only arm when they are actually
            # ASKING about the card (asks_about_card excludes bake intent).
            title = next((c.get("title") or "" for c in board
                          if isinstance(c, dict) and c.get("slug") == matched), "")
            if asks_about_card(user_text, title):
                needs_detail = True
                detail_slug = matched

    # Rework #7: the precheck already knows the matched slug DETERMINISTICALLY — rather
    # than only forcing the model to reach for get_train_card within its bounded round
    # budget (malformed/native-dialect noise could still burn through every round before
    # it ever succeeded, ending in the generic ROUND_LIMIT_MSG despite the loop "knowing"
    # the right answer the whole time), fetch the detail OURSELVES, before round 1 even
    # starts. This makes retrieval for a matched card round-budget-independent: the
    # model's very first completion already has the real card detail in its context.
    # Synthesized as the SAME fenced-call shape the model is taught (tool_result_message
    # formats the result identically either way), so the conversation reads exactly as
    # if the model had made this call itself. On any failure this degrades to the
    # existing force-retry fallback below (``detail_attempted`` stays False), so the
    # model still gets a chance to fetch it itself.
    if needs_detail and detail_slug:
        try:
            detail_result = await asyncio.to_thread(
                run_tool, ToolCall(name="get_train_card", args={"slug": detail_slug}),
                train_base_url=train_base_url, train_client_factory=train_client_factory,
            )
        except Exception:  # noqa: BLE001 — best-effort; the model can still try itself
            detail_result = None
        if isinstance(detail_result, dict):
            yield {"type": "tool_call", "name": "get_train_card",
                   "args": {"slug": detail_slug}, "round": 0}
            yield {"type": "tool_result", "name": "get_train_card",
                   "ok": bool(detail_result.get("ok")),
                   "summary": summarize_result("get_train_card", detail_result),
                   "result": detail_result}
            synthetic_call = "```tool\n" + json.dumps(
                {"tool": "get_train_card", "args": {"slug": detail_slug}}) + "\n```"
            convo.append({"role": "assistant", "content": synthetic_call})
            convo.append({"role": "user",
                          "content": tool_result_message("get_train_card", detail_result)})
            n_tool_calls += 1
            detail_attempted = True   # a real, targeted attempt at the matched slug

    # Rework #7, second half of the acceptance: the SAME round-budget problem hit the
    # plain "what's on the train?" question — the model had to emit a parseable
    # list_train_cards call, and its native-dialect noise could burn every round before
    # one landed (measured 4-7 of 8 across runs, by three different people). We already
    # hold the board from the precheck above, so when the person is asking for the whole
    # board (and no specific card matched), hand them that list the same deterministic
    # way: no model tool call required, so retrieval cannot fail on retry variance.
    elif (isinstance(precheck, dict) and precheck.get("ok")
            and looks_like_listing_question(user_text)
            and not looks_like_bake_request(user_text)):
        yield {"type": "tool_call", "name": "list_train_cards", "args": {}, "round": 0}
        yield {"type": "tool_result", "name": "list_train_cards", "ok": True,
               "summary": summarize_result("list_train_cards", precheck),
               "result": precheck}
        synthetic_call = "```tool\n" + json.dumps(
            {"tool": "list_train_cards", "args": {}}) + "\n```"
        convo.append({"role": "assistant", "content": synthetic_call})
        convo.append({"role": "user",
                      "content": tool_result_message("list_train_cards", precheck)})
        n_tool_calls += 1

    def _usage() -> dict:
        return {
            "type": "usage",
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "tool_calls": n_tool_calls,
        }

    for round_i in range(1, max_rounds + 1):
        try:
            comp = await complete(convo)
        except Exception as exc:  # noqa: BLE001 — any model/transport failure
            yield {"type": "error", "message": f"local model error: {exc}"}
            yield {"type": "done"}
            return

        prompt_tokens += int(comp.usage.get("prompt_tokens") or 0)
        completion_tokens += int(comp.usage.get("completion_tokens") or 0)
        if comp.thinking:
            yield {"type": "thinking", "content": comp.thinking}

        call = parse_tool_call(comp.text)

        if call is None:
            # Plain prose — but F4 may refuse to treat it as the final answer yet.
            if needs_detail and not detail_attempted:
                # The person is (deterministically, per match_card_from_text) asking
                # about ONE card, and the model has never actually called
                # get_train_card for it — bounce back regardless of whether this
                # would-be answer is vague filler or a confident guess from the list
                # row; either way it isn't grounded in the card's real detail.
                convo.append({"role": "assistant", "content": comp.text})
                convo.append({"role": "user", "content": _force_get_card_msg(detail_slug)})
                continue
            if not (comp.text or "").strip():
                # An empty "final answer" is never shown to the person as a reply.
                convo.append({"role": "assistant", "content": comp.text})
                convo.append({"role": "user", "content": EMPTY_ANSWER_RETRY_MSG})
                continue
            if (n_tool_calls > 0 and not non_answer_bounced
                    and _looks_like_non_answer(comp.text)):
                # A bare promise to go look something up, when that lookup is ALREADY
                # done and its result is sitting in the model's own context — a
                # non-answer, whether the tool was the pre-fetched get_train_card or a
                # list_train_cards the model called itself (both were measured live).
                # Bounced ONCE (never a loop), then whatever comes back is accepted.
                non_answer_bounced = True
                convo.append({"role": "assistant", "content": comp.text})
                convo.append({"role": "user", "content": _answer_now_msg(detail_slug)})
                continue
            yield {"type": "delta", "content": comp.text}
            yield _usage()
            yield {"type": "done"}
            return

        if call.malformed:
            yield {"type": "tool_call", "malformed": True, "round": round_i,
                   "reason": call.reason}
            convo.append({"role": "assistant", "content": comp.text})
            convo.append({"role": "user", "content": MALFORMED_RETRY_MSG})
            continue

        # A real, well-formed tool call. Tools talk loopback HTTP to our OWN /api/train —
        # must NOT block the event loop that serves that same request, so run the (sync)
        # tool off-thread.
        yield {"type": "tool_call", "name": call.name, "args": call.args,
               "round": round_i}
        result = await asyncio.to_thread(
            run_tool, call,
            train_base_url=train_base_url,
            train_client_factory=train_client_factory,
        )

        yield {"type": "tool_result", "name": call.name,
               "ok": bool(result.get("ok")),
               "summary": summarize_result(call.name, result),
               "result": result}

        if call.name == "list_train_cards" and result.get("ok") and not needs_detail:
            matched = match_card_from_text(user_text, result.get("cards") or [])
            if matched:
                needs_detail = True
                detail_slug = matched
        if call.name == "get_train_card":
            # Rework #6 gap #2: a call for ANY slug used to satisfy the guard, so the
            # model could look up the WRONG card (or a nonexistent one) and still be
            # allowed to answer as if it had checked the one actually asked about.
            # When we matched a specific card, only a call FOR THAT SLUG releases the
            # guard (any outcome — a truthful not_found on the RIGHT slug is still a
            # real attempt); a mismatched slug leaves detail_attempted False, so the
            # next plain-prose try is bounced again with the correct slug repeated.
            got_slug = ((call.args or {}).get("slug") or "").strip()
            if needs_detail:
                if got_slug == detail_slug:
                    detail_attempted = True
            else:
                detail_attempted = True

        convo.append({"role": "assistant", "content": comp.text})
        convo.append({"role": "user", "content": tool_result_message(call.name, result)})
        n_tool_calls += 1

    # Ran out of rounds without a plain-prose answer.
    yield {"type": "delta", "content": ROUND_LIMIT_MSG}
    yield _usage()
    yield {"type": "done"}
