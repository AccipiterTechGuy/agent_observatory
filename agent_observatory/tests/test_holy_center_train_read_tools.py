# TRAIN-MODULE: HOLY-READ — list_train_cards / get_train_card (Local_AI_Chat/tools.py)
"""HOLY-READ — the local LLM's READ-ONLY board tools for the /talk companion.

Gives the /talk companion two allowlisted, read-only tools so it can answer questions
about ANY card on the Crew Train (any status), not just cards it just baked:

  * ``list_train_cards`` — every card, any status, a compact {slug, title, status,
    track} row per card.
  * ``get_train_card`` — one card's full detail (title, status, spec, loadout, track,
    repo_path) plus its LATEST RUN result (status/verdict), so a shipped or blocked
    card can be explained.

SAFETY (mirrors test_holy_center_inject_train_card.py): a real app instance behind a
throwaway ``OBSERVATORY_TRAIN_DIR``/``OBSERVATORY_TRAIN_RUNS_DIR`` and a tmp ``HOME``,
reached over a never-entered ``TestClient`` (so the ASGI lifespan — poller + loop_engine
— never starts).
"""
from __future__ import annotations

import asyncio
import json

import pytest
from starlette.testclient import TestClient

from Local_AI_Chat.chat_tools import CompletionResult, run_tool_chat
from Local_AI_Chat.tools import ToolCall, run_tool

# Same shape as test_holy_center_inject_train_card.py's _CFG — a fresh card's loadout
# must not clamp to "auto" (train tmp-store loadout rule).
_CFG = {
    "agents": {
        "claude": {"setup_template": ["/model {model}", "/effort {effort}"],
                   "models": ["fable", "opus", "sonnet", "haiku"],
                   "efforts": ["low", "medium", "high", "xhigh", "max"]},
        "codex": {"setup_template": ["/model {model}", "/effort {effort}"],
                  "models": ["gpt-5.5"],
                  "efforts": ["minimal", "low", "medium", "high", "xhigh"]},
    },
    "role_defaults": {
        "SU": {"agent": "claude", "model": "opus", "effort": "high"},
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    },
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A throwaway train dir + train-runs dir + tmp HOME, and a client_factory bound to
    the real app (constructed, never entered — no lifespan)."""
    home = tmp_path / "home"
    train_dir = home / "train"
    runs_dir = tmp_path / "train_runs"
    home.mkdir(parents=True, exist_ok=True)
    train_dir.mkdir(parents=True, exist_ok=True)
    runs_dir.mkdir(parents=True, exist_ok=True)
    (train_dir / "agent_config.json").write_text(json.dumps(_CFG), encoding="utf-8")
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(train_dir))
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(runs_dir))
    monkeypatch.setenv("HOME", str(home))

    import app as appmod

    def factory():
        return TestClient(appmod.app)

    return {"home": home, "train_dir": train_dir, "runs_dir": runs_dir,
            "factory": factory, "app": appmod}


def _create_card(env, *, title, spec="do the thing", repo_path="ideas/x"):
    """Mint a card straight over the train's own HTTP API (matches inject_train_card's
    own module-separation discipline) and return its slug."""
    c = env["factory"]()
    try:
        r = c.post("/api/train/card", json={"title": title, "spec": spec})
        assert r.status_code == 200, r.text
        slug = r.json()["card"]["slug"]
        r2 = c.post(f"/api/train/card/{slug}/update", json={"repo_path": repo_path})
        assert r2.status_code == 200, r2.text
        return slug
    finally:
        c.close()


def _move(env, slug, status):
    c = env["factory"]()
    try:
        r = c.post(f"/api/train/card/{slug}/move", json={"status": status})
        assert r.status_code == 200, r.text
    finally:
        c.close()


def _seed_run(env, run_id, *, card_slug, status, verdict_line):
    """Write a minimal train_runs/<run_id>/ (run.json + log.md) with one gate-role
    verdict line, so get_train_card's ``latest_run`` has something real to surface."""
    from conveyor_engine import runs as train_runs

    train_runs.prepare_run(run_id, card_slug=card_slug, workspace=str(env["home"]),
                            roles={}, status=status)
    train_runs.append_log(run_id, "Supervisor", "supervisor", verdict_line)


def _list(env):
    return run_tool(ToolCall(name="list_train_cards", args={}),
                     train_client_factory=env["factory"])


def _get(env, slug):
    return run_tool(ToolCall(name="get_train_card", args={"slug": slug}),
                     train_client_factory=env["factory"])


# --------------------------------------------------------------------- list_train_cards
def test_list_train_cards_empty_board(env):
    res = _list(env)
    assert res["ok"] is True
    assert res["count"] == 0 and res["cards"] == []
    assert "empty" in res["message"].lower()


def test_list_train_cards_result_nudges_toward_get_train_card_for_detail(env):
    # Rework #4: live testing found the model reliably called list_train_cards but then
    # answered a per-card "tell me about" question from the LIST ROW alone (no spec, no
    # run result) instead of following up with get_train_card. The result now carries a
    # "note" reminding the model this list is not enough for a per-card question — it
    # rides along right where the model decides what to do next.
    _create_card(env, title="Some card")
    res = _list(env)
    assert res["ok"] is True
    assert "get_train_card" in res.get("note", "")
    assert "no spec" in res["note"] or "no run result" in res["note"]


def test_list_train_cards_any_status(env):
    d = _create_card(env, title="Designing idea")
    s1 = _create_card(env, title="Shipped idea")
    _move(env, s1, "blocked")   # blocked/shipped are human-movable, unlike in_progress
    _move(env, s1, "shipped")

    res = _list(env)
    assert res["ok"] is True and res["count"] == 2
    by_slug = {c["slug"]: c for c in res["cards"]}
    assert by_slug[d]["status"] == "designing"
    assert by_slug[s1]["status"] == "shipped"
    # compact rows: no spec text leaked into the list
    assert "spec" not in by_slug[d]


# ----------------------------------------------------------------------- get_train_card
def test_get_train_card_full_detail(env):
    slug = _create_card(env, title="Add export button",
                         spec="Add an Export button.\nAcceptance: a CSV downloads.",
                         repo_path="ideas/export")
    res = _get(env, slug)
    assert res["ok"] is True
    assert res["slug"] == slug
    assert res["title"] == "Add export button"
    assert res["status"] == "designing"
    assert "Export button" in res["spec"]
    assert res["repo_path"] == "~/ideas/export"
    assert isinstance(res["loadout"], dict) and "SU" in res["loadout"]
    assert res["latest_run"] is None   # never run yet


def test_get_train_card_not_found(env):
    res = _get(env, "no-such-card")
    assert res["ok"] is False and res["refused"] is True
    assert res["reason"] == "not_found"


def test_get_train_card_missing_slug_refuses(env):
    res = run_tool(ToolCall(name="get_train_card", args={}), train_client_factory=env["factory"])
    assert res["ok"] is False and res["refused"] is True
    assert res["reason"] == "missing_slug"


def test_get_train_card_shipped_with_latest_run(env):
    slug = _create_card(env, title="Shipped feature")
    _move(env, slug, "blocked")
    _move(env, slug, "shipped")
    _seed_run(env, "2026-07-11_0099", card_slug=slug, status="shipped",
              verdict_line="DECISION: PASS — looks solid, shipping.")

    res = _get(env, slug)
    assert res["ok"] is True and res["status"] == "shipped"
    assert res["latest_run"] is not None
    assert res["latest_run"]["run_id"] == "2026-07-11_0099"
    assert res["latest_run"]["terminal_state"] == "shipped"
    assert "PASS" in res["latest_run"]["verdict"]


def test_get_train_card_blocked_with_latest_run(env):
    slug = _create_card(env, title="Blocked feature")
    _move(env, slug, "blocked")
    _seed_run(env, "2026-07-11_0098", card_slug=slug, status="blocked",
              verdict_line="DECISION: FAIL — repo path did not exist, need a real folder.")

    res = _get(env, slug)
    assert res["ok"] is True and res["status"] == "blocked"
    assert res["latest_run"]["terminal_state"] == "blocked"
    assert "FAIL" in res["latest_run"]["verdict"]


def test_get_train_card_in_progress(env):
    # IN PROGRESS is engine-owned (T4-STOP lock) — moved directly via the store, not HTTP,
    # exactly like the real conveyor engine would.
    import train_store as tstore
    slug = _create_card(env, title="Running feature")
    tstore.update_card(slug, sealed=False)
    tstore.move_card(slug, status="in_progress", by="engine")

    res = _get(env, slug)
    assert res["ok"] is True and res["status"] == "in_progress"


def test_get_train_card_spec_is_truncated_for_context(env):
    from Local_AI_Chat.tools import _MAX_SPEC_ECHO_CHARS
    big_spec = "x" * (_MAX_SPEC_ECHO_CHARS + 500)
    slug = _create_card(env, title="Huge spec", spec=big_spec)
    res = _get(env, slug)
    assert res["ok"] is True
    assert res["spec_truncated"] is True
    assert len(res["spec"]) <= _MAX_SPEC_ECHO_CHARS + len(" …(truncated)")


# ------------------------------------------------------------------------- misconfigured
def test_list_train_cards_no_base_url_no_factory_errors():
    res = run_tool(ToolCall(name="list_train_cards", args={}))
    assert res["ok"] is False
    assert "not configured" in res["error"]


# --------------------------------------------------------- F3: native tool-call seam
# Live testing against the Lab's local model found it frequently answers a tool-shaped
# request in its OWN native chat-template syntax (e.g. literally
# ``<|tool_call>call:list_train_cards{}<tool_call|>``) instead of the fenced ```tool
# convention system_prompt.md teaches. Every OTHER test in this file drives run_tool()
# directly, which never exercises parse_tool_call — these two drive the FULL
# run_tool_chat loop with a SCRIPTED completion carrying that exact native shape, so a
# regression in the model-output-to-parser seam is caught even though the unit layer
# stays green.
def test_native_tool_call_form_actually_runs_the_tool(env):
    _create_card(env, title="Ship the export button")

    replies = iter([
        "Sure, let me check the board.\n<|tool_call>call:list_train_cards{}<tool_call|>",
        "You've got 1 card on the train: 'Ship the export button', in DESIGNING.",
    ])

    async def _complete(_convo):
        return CompletionResult(text=next(replies))

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "what's on the train?"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())

    calls = [f for f in frames if f.get("type") == "tool_call"]
    results = [f for f in frames if f.get("type") == "tool_result"]
    deltas = [f for f in frames if f.get("type") == "delta"]
    # The tool really ran (not a malformed/leaked frame) and found the real card.
    assert calls and calls[0].get("malformed") is not True
    assert calls[0]["name"] == "list_train_cards"
    assert results and results[0]["ok"] is True
    assert results[0]["result"]["count"] == 1
    # The raw special-token text was NEVER streamed to the user as an answer.
    assert not any("<|tool_call>" in (d.get("content") or "") for d in deltas)
    assert any("export button" in (d.get("content") or "") for d in deltas)


def test_native_call_tool_wrapper_dialect_actually_runs_the_tool(env):
    # Rework #3: the model's COMMONEST live dialect wraps the real call behind a
    # generic "tool" word, with the actual tool named inside the JSON payload —
    # ``call:tool\n{"tool": "list_train_cards", "args": {}}``. Before the fix, the
    # bare word "tool" was trusted as the tool name and run_tool refused "unknown tool
    # 'tool'", so the user got "I'm having trouble looking at the board" 100% of the
    # time on this (very common) dialect. Must now actually run.
    _create_card(env, title="Ship the export button")

    replies = iter([
        'Let me look.\n<|tool_call>call:tool\n{"tool": "list_train_cards", "args": {}}<tool_call|>',
        "You've got 1 card on the train: 'Ship the export button', in DESIGNING.",
    ])

    async def _complete(_convo):
        return CompletionResult(text=next(replies))

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "what's on the train?"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())

    calls = [f for f in frames if f.get("type") == "tool_call"]
    results = [f for f in frames if f.get("type") == "tool_result"]
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert calls and calls[0].get("malformed") is not True
    assert calls[0]["name"] == "list_train_cards"   # NOT the literal wrapper word "tool"
    assert results and results[0]["ok"] is True
    assert results[0]["result"]["count"] == 1
    assert any("export button" in (d.get("content") or "") for d in deltas)


def test_native_tool_call_leak_never_reaches_the_user_as_prose(env):
    # An UNPAIRED/broken native marker (the worst case: model cuts off mid-token) must
    # retry, not stream raw tokens as the "final answer".
    replies = iter([
        "Let me check that... <|tool_call>call:list_train_cards",
        "Sorry, let me try again — you've got no cards on the train yet.",
    ])

    async def _complete(_convo):
        return CompletionResult(text=next(replies))

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "what's on the train?"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    calls = [f for f in frames if f.get("type") == "tool_call"]
    deltas = [f for f in frames if f.get("type") == "delta"]
    malformed = [c for c in calls if c.get("malformed")]
    assert malformed   # the leaked reply was caught, not streamed as an answer
    assert not any("<|tool_call>" in (d.get("content") or "") for d in deltas)


def test_channel_token_leak_never_reaches_the_user_as_prose(env):
    # F3b (re-audit finding): a DIFFERENT leaked control token — not a tool call at all,
    # the model's own "thinking" wrapper bleeding into visible content, observed live as
    # literally ``<|channel>thought ... <channel|>``. Must retry, never stream raw.
    replies = iter([
        "<|channel>thought\nhmm, what folder should this live in...\n<channel|>",
        "Got it — the export button idea is on the train now.",
    ])

    async def _complete(_convo):
        return CompletionResult(text=next(replies))

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "what's on the train?"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    calls = [f for f in frames if f.get("type") == "tool_call"]
    deltas = [f for f in frames if f.get("type") == "delta"]
    malformed = [c for c in calls if c.get("malformed")]
    assert malformed   # the leaked reply was caught, not streamed as an answer
    # the raw control token was NEVER streamed to the user as an answer
    assert not any("<|channel" in (d.get("content") or "") for d in deltas)
    assert not any("channel|>" in (d.get("content") or "") for d in deltas)
    # the loop recovered and produced a clean final answer on retry
    assert any("export button" in (d.get("content") or "") for d in deltas)


def test_native_call_doubly_wrapped_args_actually_runs_get_train_card(env):
    # Rework #4: get_train_card's live native calls very often doubly-wrap the real
    # kwargs under a redundant "args" key inside the call body —
    # ``call:get_train_card{"args": {"slug": "<slug>"}}`` instead of the direct
    # ``call:get_train_card{"slug": "<slug>"}``. Before the fix, the tool saw
    # {"args": {"slug": ...}} with no top-level "slug" and refused missing_slug even
    # though the model named the right tool and gave the right value.
    slug = _create_card(env, title="Blocked feature", spec="ran into a wall")
    _move(env, slug, "blocked")

    replies = iter([
        f'Let me look.\n<|tool_call>call:get_train_card{{"args": {{"slug": "{slug}"}}}}<tool_call|>',
        "That card is currently blocked.",
    ])

    async def _complete(_convo):
        return CompletionResult(text=next(replies))

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": f"tell me about {slug}"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())

    calls = [f for f in frames if f.get("type") == "tool_call"]
    results = [f for f in frames if f.get("type") == "tool_result"]
    assert calls and calls[0].get("malformed") is not True
    assert calls[0]["name"] == "get_train_card"
    assert calls[0]["args"] == {"slug": slug}   # unwrapped, not {"args": {"slug": slug}}
    assert results and results[0]["ok"] is True   # NOT refused missing_slug
    assert results[0]["result"]["slug"] == slug
    assert results[0]["result"]["status"] == "blocked"


# --------------------------------------------------------- F4: deterministic enforcement
# Rework #5 -> #7, driven by three rounds of live measurement. Prompt-only nudging left
# get_train_card firing on ~1/6 per-card turns; a force-retry guard raised that but still
# lost 2/6 turns to round exhaustion (the model burned its whole budget on malformed
# native-dialect output and never got the detail at all). So retrieval for a matched card
# is now DETERMINISTIC: the loop resolves the slug itself (match_card_from_text against a
# read-only board pre-fetch) and CALLS get_train_card for it BEFORE round 1 — the model's
# very first completion already has the real detail in context, independent of its round
# budget. The retry guards below remain as backstops for what the pre-fetch can't cover:
# a promise-without-action non-answer, an empty answer, and (if the pre-fetch itself
# failed) the original force-the-model-to-look-it-up path.
def test_loop_prefetches_matched_card_detail_before_the_model_speaks(env):
    # The core of rework #7: the model is given ONE turn and answers straight away — it
    # never has to emit a tool call at all, because the loop already fetched the detail.
    slug = _create_card(env, title="Notification digest job", spec="sends daily digests")
    _move(env, slug, "blocked")
    _seed_run(env, "2026-07-11_6001", card_slug=slug, status="blocked",
              verdict_line="DECISION: FAIL — Stripe API key missing, add it and re-run.")

    seen_convos = []

    async def _complete(convo):
        seen_convos.append(convo)
        return CompletionResult(
            text="It's blocked because the crew couldn't find your Stripe API key.")

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "why is Notification digest job stuck?"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())

    calls = [f for f in frames if f.get("type") == "tool_call"]
    results = [f for f in frames if f.get("type") == "tool_result"]
    deltas = [f for f in frames if f.get("type") == "delta"]
    # the loop called get_train_card itself, for the matched slug, before round 1
    assert [c["name"] for c in calls] == ["get_train_card"]
    assert calls[0]["args"] == {"slug": slug} and calls[0]["round"] == 0
    assert results[0]["ok"] is True and results[0]["result"]["status"] == "blocked"
    # ...and the model's FIRST completion already had the real run verdict in its context
    first_convo = seen_convos[0]
    assert any("Stripe API key missing" in (m.get("content") or "") for m in first_convo)
    assert len(deltas) == 1 and "Stripe" in deltas[0]["content"]


def test_loop_prefetch_is_round_budget_independent(env):
    # The auditor's round-exhaustion regression: even with only ONE round available (the
    # degenerate case of a model that burns its whole budget on unparseable output), the
    # matched card's detail is still retrieved — retrieval no longer competes with the
    # model for rounds.
    slug = _create_card(env, title="Notification digest job", spec="sends daily digests")
    _move(env, slug, "blocked")
    _seed_run(env, "2026-07-11_6002", card_slug=slug, status="blocked",
              verdict_line="DECISION: FAIL — Stripe API key missing, add it and re-run.")

    async def _complete(_convo):
        # Nothing but unparseable native-dialect noise, every single round.
        return CompletionResult(text="<|tool_call>call:get_train_card{bad json")

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "why is Notification digest job stuck?"}],
            complete=_complete,
            train_client_factory=env["factory"],
            max_rounds=1,
        )]

    frames = asyncio.run(_drive())
    results = [f for f in frames if f.get("type") == "tool_result"]
    # the detail WAS retrieved despite the model never producing a usable call
    assert results and results[0]["name"] == "get_train_card"
    assert results[0]["ok"] is True
    assert results[0]["result"]["latest_run"]["verdict"].startswith("DECISION: FAIL")
    # and no raw token leaked into what the person sees
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert not any("<|tool_call" in (d.get("content") or "") for d in deltas)


def test_loop_bounces_promise_without_action_non_answer(env):
    # "Let me check that card for you." — the filler the supervisor and auditor both
    # measured. The lookup is ALREADY done by then, so a bare promise to go look is by
    # definition a non-answer; it is bounced once and never shown to the person.
    slug = _create_card(env, title="Notification digest job", spec="sends daily digests")
    _move(env, slug, "blocked")
    _seed_run(env, "2026-07-11_6003", card_slug=slug, status="blocked",
              verdict_line="DECISION: FAIL — Stripe API key missing, add it and re-run.")

    replies = iter([
        "Let me check that card for you.",
        "It's blocked because the crew couldn't find your Stripe API key.",
    ])

    async def _complete(_convo):
        return CompletionResult(text=next(replies))

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "why is Notification digest job stuck?"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert not any("Let me check" in (d.get("content") or "") for d in deltas)
    assert len(deltas) == 1 and "Stripe" in deltas[0]["content"]


def test_loop_prefetches_the_card_list_for_a_listing_question(env):
    # The other half of the acceptance, made round-budget-independent the same way: the
    # person asks for the whole board, so the loop hands the model the list itself — it
    # never has to emit a parseable list_train_cards call (the step that was burning
    # rounds on native-dialect noise and losing 1-4 of every 8 listing turns).
    _create_card(env, title="Some card")

    seen_convos = []

    async def _complete(convo):
        seen_convos.append(convo)
        return CompletionResult(text="There's 1 card on the train: 'Some card', in DESIGNING.")

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "what's on the train?"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    calls = [f for f in frames if f.get("type") == "tool_call"]
    results = [f for f in frames if f.get("type") == "tool_result"]
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert [c["name"] for c in calls] == ["list_train_cards"]
    assert calls[0]["round"] == 0 and results[0]["ok"] is True
    assert results[0]["result"]["count"] == 1
    # the model's FIRST completion already had the board in its context
    assert any("Some card" in (m.get("content") or "") for m in seen_convos[0])
    assert len(deltas) == 1 and "Some card" in deltas[0]["content"]


def test_loop_bounces_non_answer_after_a_list_call_too(env):
    # The same filler shape was measured on the GENERAL listing question: the board is
    # already in context, and the model still replies "Let me get that list for you right
    # now." The guard is not scoped to per-card turns — once ANY tool result is in
    # context, a promise of a future lookup is a non-answer.
    _create_card(env, title="Some card")
    replies = iter([
        "I'm sorry about that. Let me get that list for you right now.",
        "There's 1 card on the train: 'Some card', in DESIGNING.",
    ])

    async def _complete(_convo):
        return CompletionResult(text=next(replies))

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "what's on the train?"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert not any("Let me get that list" in (d.get("content") or "") for d in deltas)
    assert len(deltas) == 1 and "Some card" in deltas[0]["content"]


def test_loop_non_answer_guard_never_fires_before_any_tool_ran(env):
    # Negative control: with NO tool result in context yet, a short "let me check" reply
    # is not a proven non-answer (a plain chat turn must never be second-guessed) — the
    # guard only arms once a lookup has actually already happened.
    _create_card(env, title="Some card")

    async def _complete(_convo):
        return CompletionResult(text="Sure — let me check what you mean first.")

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "hi there"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert len(deltas) == 1
    assert deltas[0]["content"] == "Sure — let me check what you mean first."


def test_loop_non_answer_bounce_fires_at_most_once(env):
    # The filler guard must never become a loop: if the model keeps stalling, the second
    # stall is accepted rather than retried forever (bounded cost, always terminates).
    slug = _create_card(env, title="Notification digest job")
    _move(env, slug, "blocked")

    async def _complete(_convo):
        return CompletionResult(text="Let me check that for you.")

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "why is Notification digest job stuck?"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert len(deltas) == 1   # bounced once, then the retry's reply was accepted
    assert frames[-1]["type"] == "done"


def test_loop_long_answer_containing_a_check_phrase_is_not_suppressed(env):
    # Negative control for the filler guard: a REAL answer that happens to contain a
    # "let me check" phrase alongside substantive content is far over the length cap and
    # must reach the person untouched.
    slug = _create_card(env, title="Notification digest job")
    _move(env, slug, "blocked")
    real_answer = (
        "It's blocked because the crew couldn't find your Stripe API key — that needs to "
        "be added before they can try again. If you'd like, let me check whether anything "
        "else on the board is waiting on the same key, so we can fix them together in one "
        "go rather than one at a time."
    )

    async def _complete(_convo):
        return CompletionResult(text=real_answer)

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "why is Notification digest job stuck?"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert len(deltas) == 1 and deltas[0]["content"] == real_answer


def test_loop_forces_retry_on_empty_final_answer(env):
    _create_card(env, title="Some card")
    replies = iter([
        "",   # an empty "final answer" must never be shown to the person
        "Sure, here's the update.",
    ])

    async def _complete(_convo):
        return CompletionResult(text=next(replies))

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "hi"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert len(deltas) == 1
    assert deltas[0]["content"] == "Sure, here's the update."


def test_loop_never_prefetches_card_detail_for_a_listing_question(env):
    # A listing question names no card, so get_train_card is NEVER pre-fetched or forced
    # — only the board list is delivered. The per-card and listing paths are exclusive.
    _create_card(env, title="Some card")

    async def _complete(_convo):
        return CompletionResult(text="There's 1 card on the train: 'Some card', in DESIGNING.")

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "what's on the train?"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    calls = [f for f in frames if f.get("type") == "tool_call"]
    assert [c["name"] for c in calls] == ["list_train_cards"]   # no get_train_card
    assert not any(c["name"] == "get_train_card" for c in calls)


def test_loop_does_not_prefetch_anything_for_a_baker_request(env):
    # The baker flow must be untouched: "put this on the train" is neither a listing
    # question nor a per-card lookup, so NOTHING is pre-fetched and the model's own
    # inject_train_card path runs exactly as before.
    _create_card(env, title="Some card")

    async def _complete(_convo):
        return CompletionResult(text="Sure — which folder should it live in?")

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "put a dark mode toggle idea on the train"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    calls = [f for f in frames if f.get("type") == "tool_call"]
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert calls == []   # no board data injected into a baking turn
    assert len(deltas) == 1 and "folder" in deltas[0]["content"]


def test_bake_request_colliding_with_an_existing_title_still_reaches_inject(env):
    # Rework #8 (the supervisor's regression): a bake request whose wording OVERLAPS an
    # existing card's title must NOT be hijacked into a lookup. match_card_from_text
    # matches it on title words alone — but the person is proposing NEW work, and the
    # baker flow is the companion's primary purpose. The card must actually get created.
    existing = _create_card(env, title="Dark mode for the log viewer")

    replies = iter([
        '```tool\n{"tool": "inject_train_card", "args": {"title": "Dark mode for the log '
        'viewer", "spec": "Add a dark theme to the log viewer.", '
        '"repo_path": "ideas/dark-mode"}}\n```',
        "Done — it's on the Crew Train as a card in DESIGNING.",
    ])

    async def _complete(_convo):
        return CompletionResult(text=next(replies))

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "make a card for dark mode for the log viewer, "
                                          "repo ~/sandbox_playground. make the card now"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    calls = [f for f in frames if f.get("type") == "tool_call"]
    results = [f for f in frames if f.get("type") == "tool_result"]
    # the loop never force-fetched the look-alike card...
    assert not any(c["name"] == "get_train_card" for c in calls)
    # ...and the bake actually happened
    assert [c["name"] for c in calls] == ["inject_train_card"]
    assert results[0]["ok"] is True
    new_slug = results[0]["result"]["slug"]
    assert new_slug != existing            # a NEW card, not the existing look-alike
    cards = _list(env)["cards"]
    assert len(cards) == 2                 # both are on the board now


def test_bare_title_mention_still_arms_the_lookup(env):
    # The bake-intent gate must not cost us retrieval: a person who types little more
    # than the card's own name is plainly referring to it, and still gets its detail.
    slug = _create_card(env, title="Notification digest job")
    _move(env, slug, "blocked")

    async def _complete(_convo):
        return CompletionResult(text="That one is currently blocked.")

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "notification digest job"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    calls = [f for f in frames if f.get("type") == "tool_call"]
    assert [c["name"] for c in calls] == ["get_train_card"]
    assert calls[0]["args"] == {"slug": slug}


def test_loop_no_prefetch_for_unmatched_card(env):
    # Nothing on the board resembles what the person named — no card is matched, so no
    # detail is pre-fetched and no retry is forced; the model may freely say "not found".
    _create_card(env, title="Some card")

    async def _complete(_convo):
        return CompletionResult(
            text="I couldn't find a card called Zephyr Console — double-check the name?")

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "tell me about Zephyr Console"}],
            complete=_complete,
            train_client_factory=env["factory"],
        )]

    frames = asyncio.run(_drive())
    calls = [f for f in frames if f.get("type") == "tool_call"]
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert calls == []   # nothing matched, so nothing was fetched or forced
    assert len(deltas) == 1 and "Zephyr" in deltas[0]["content"]


def test_loop_falls_back_to_forcing_the_model_when_prefetch_fails(env, monkeypatch):
    # BACKSTOP: if the deterministic pre-fetch itself fails (transport error), the loop
    # must still refuse to let a per-card turn finish without the detail — it falls back
    # to forcing the MODEL to look the card up, and a wrong-slug lookup does NOT satisfy
    # that (rework #6 gap #2: only a call for the matched slug releases the guard).
    import Local_AI_Chat.chat_tools as ct
    real_run_tool = ct.run_tool
    state = {"prefetch_blown": False}

    def _flaky_run_tool(call, **kw):
        if call.name == "get_train_card" and not state["prefetch_blown"]:
            state["prefetch_blown"] = True      # blow up the pre-fetch, once
            raise RuntimeError("simulated transport failure")
        return real_run_tool(call, **kw)

    monkeypatch.setattr(ct, "run_tool", _flaky_run_tool)

    slug = _create_card(env, title="Notification digest job", spec="sends daily digests")
    _move(env, slug, "blocked")
    _seed_run(env, "2026-07-11_6004", card_slug=slug, status="blocked",
              verdict_line="DECISION: FAIL — Stripe API key missing, add it and re-run.")

    replies = iter([
        # a confident answer from nothing — must be bounced, the detail was never fetched
        "It looks stuck, the crew probably hit a snag.",
        # a real call, but for the WRONG card — must NOT release the guard
        '```tool\n{"tool": "get_train_card", "args": {"slug": "does-not-exist"}}\n```',
        "I couldn't find more detail, but it looks stuck.",
        # finally the right slug
        f'```tool\n{{"tool": "get_train_card", "args": {{"slug": "{slug}"}}}}\n```',
        "It's blocked because the crew couldn't find your Stripe API key.",
    ])

    async def _complete(_convo):
        return CompletionResult(text=next(replies))

    async def _drive():
        return [f async for f in run_tool_chat(
            [{"role": "user", "content": "why is Notification digest job stuck?"}],
            complete=_complete,
            train_client_factory=env["factory"],
            max_rounds=6,
        )]

    frames = asyncio.run(_drive())
    calls = [f for f in frames if f.get("type") == "tool_call"]
    deltas = [f for f in frames if f.get("type") == "delta"]
    # neither ungrounded reply reached the person
    assert not any("hit a snag" in (d.get("content") or "") for d in deltas)
    assert not any("couldn't find more detail" in (d.get("content") or "") for d in deltas)
    # the wrong-slug call did not release the guard; the right one did
    assert [c["args"].get("slug") for c in calls] == ["does-not-exist", slug]
    assert len(deltas) == 1 and "Stripe" in deltas[0]["content"]
