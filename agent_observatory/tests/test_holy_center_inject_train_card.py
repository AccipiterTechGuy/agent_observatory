# TRAIN-MODULE: inject_train_card — see Local_AI_Chat/BAKER_TO_TRAIN_MIGRATION.md
"""BAKER→TRAIN M1 — the local LLM's ``inject_train_card`` tool (the new door onto /train).

The baker's cooked plan now lands as a ✏ DESIGNING card on /train instead of a stamped
YAML plan. This suite proves the tool end-to-end against a REAL app instance over a
throwaway ``OBSERVATORY_TRAIN_DIR`` (the same isolation ``test_trainctl`` /
``test_train_store`` use), with ``HOME`` repointed at a tmp dir so tilde-canonicalisation
and the ``mkdir -p`` land inside the sandbox — never the operator's real home.

  * happy path — all three nros → card in DESIGNING with title/spec/repo, repo tilde-
    canonical (~/…), the (missing) folder created, and the reply surfaces slug + /train.
  * each missing/empty nro → a teaching REFUSAL that names the nro, and NO card created.
  * oversized spec → the store's byte-cap refusal is surfaced (no card).
  * a non-git EXISTING folder is accepted.
  * a full scripted tool-loop turn (``run_tool_chat``) — cook → tool call → success reply.

SAFETY: the app is NEVER entered as a context manager (its lifespan — poller + loop_engine
— never starts); the tool talks to it over an in-process ASGI-backed ``TestClient``.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from starlette.testclient import TestClient

from Local_AI_Chat.chat_tools import CompletionResult, run_tool_chat
from Local_AI_Chat.tools import ToolCall, run_tool

# The T1.5 agent_config shape (models + efforts + role_defaults) — same as the CLI test,
# so a fresh card's loadout does not clamp to "auto" (train tmp-store loadout rule).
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
    """A throwaway train dir + a tmp HOME, and a client_factory bound to the real app.

    HOME is repointed at ``tmp_path`` so ``~/…`` canonicalisation and the tool's
    ``mkdir -p`` stay inside the sandbox. The app is built but never entered, so its
    lifespan (poller + loop_engine) never fires — the tool reaches it over an in-process
    ``TestClient`` (a sync httpx client that bridges to the ASGI app).
    """
    train_dir = tmp_path / "home" / "train"
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    train_dir.mkdir(parents=True, exist_ok=True)
    (train_dir / "agent_config.json").write_text(json.dumps(_CFG), encoding="utf-8")
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(train_dir))
    monkeypatch.setenv("HOME", str(home))

    import app as appmod

    def factory():
        # Constructed, NOT entered as a context manager → no lifespan (per-request portal).
        return TestClient(appmod.app)

    return {"home": home, "train_dir": train_dir, "factory": factory, "app": appmod}


def _state_cards(factory):
    """The board's cards, read over the same app (never-entered TestClient)."""
    c = factory()
    try:
        r = c.get("/api/train/state")
        return (r.json() or {}).get("cards", [])
    finally:
        c.close()


def _inject(env, **args):
    return run_tool(
        ToolCall(name="inject_train_card", args=args),
        train_client_factory=env["factory"],
    )


# --------------------------------------------------------------------- happy path
def test_injects_card_all_three_nros(env):
    res = _inject(
        env,
        title="Add a colour dropdown",
        spec="Make the pane header show a colour dropdown.\nAcceptance: it opens locally.",
        # bare relative == home-relative; the folder does NOT exist yet -> mkdir -p.
        repo_path="ideas/colour-dropdown",
    )
    assert res["ok"] is True, res
    slug = res["slug"]
    assert res["url"] == "/train"
    assert res["repo_path"] == "~/ideas/colour-dropdown"       # tilde-canonical
    assert "DESIGNING" in res["note"]
    # the chat reply surfaces slug + the /train link
    assert slug in res["message"] and "/train" in res["message"]

    # the folder was created inside the sandbox home (brand-new-idea rule)
    assert (env["home"] / "ideas" / "colour-dropdown").is_dir()

    # the card really landed in the store, in DESIGNING, with all three nros
    cards = _state_cards(env["factory"])
    got = [c for c in cards if c["slug"] == slug]
    assert len(got) == 1
    card = got[0]
    assert card["status"] == "designing"
    assert card["title"] == "Add a colour dropdown"
    assert "colour dropdown" in card["spec"]
    assert card["repo_path"] == "~/ideas/colour-dropdown"
    assert card["sealed"] is False


def test_absolute_under_home_is_tilde_contracted(env):
    # An absolute path UNDER (tmp) home must come back as ~/… (username never stored).
    abs_path = str(env["home"] / "proj" / "widget")
    res = _inject(env, title="Widget", spec="build the widget", repo_path=abs_path)
    assert res["ok"] is True, res
    assert res["repo_path"] == "~/proj/widget"
    assert (env["home"] / "proj" / "widget").is_dir()


def test_existing_non_git_folder_accepted(env):
    # A pre-existing, NON-git folder is welcome (departure git-inits later).
    folder = env["home"] / "existing-plain"
    folder.mkdir()
    assert not (folder / ".git").exists()
    res = _inject(env, title="Plain", spec="work here", repo_path="existing-plain")
    assert res["ok"] is True, res
    assert res["repo_path"] == "~/existing-plain"


# --------------------------------------------------------------- teaching refusals
def test_missing_title_refuses_naming_nro(env):
    res = _inject(env, spec="something", repo_path="ideas/x")
    assert res["ok"] is False and res.get("refused")
    assert "nro 1" in res["message"] and "title" in res["message"]
    assert _state_cards(env["factory"]) == []          # nothing created
    assert not (env["home"] / "ideas").exists()          # not even a mkdir


def test_empty_spec_refuses_naming_nro(env):
    res = _inject(env, title="A title", spec="   ", repo_path="ideas/x")
    assert res["ok"] is False and res.get("refused")
    assert "nro 2" in res["message"] and "spec" in res["message"]
    assert _state_cards(env["factory"]) == []


def test_missing_repo_path_refuses_naming_nro(env):
    res = _inject(env, title="A title", spec="the body")
    assert res["ok"] is False and res.get("refused")
    assert "nro 3" in res["message"] and "repo_path" in res["message"]
    assert _state_cards(env["factory"]) == []


def test_home_itself_refuses_naming_nro(env):
    # '~' alone is home, not a repo — a shape refusal that still names nro 3.
    res = _inject(env, title="T", spec="s", repo_path="~")
    assert res["ok"] is False and res.get("refused")
    assert res["reason"] == "bad_repo_path"
    assert "nro 3" in res["message"]
    assert _state_cards(env["factory"]) == []


# ------------------------------------------------------------- store-cap surfaced
def test_oversized_spec_surfaces_store_cap(env):
    big = "x" * (256 * 1024 + 10)     # over MAX_SPEC_BYTES (256 KiB)
    res = _inject(env, title="Huge", spec=big, repo_path="ideas/huge")
    assert res["ok"] is False and res.get("refused")
    assert res["reason"] == "create_refused"
    assert "too large" in res["message"] or "cap" in res["message"].lower()
    # the create was rejected — no card
    assert _state_cards(env["factory"]) == []


# ------------------------------------------------------- full scripted tool loop
def test_scripted_tool_loop_end_to_end(env):
    """cook → fenced tool call → success reply, driven by a SCRIPTED model (no LLM)."""
    tool_block = (
        "Sounds good — I'll put it on the train.\n"
        "```tool\n"
        + json.dumps({
            "tool": "inject_train_card",
            "args": {
                "title": "Ship the export button",
                "spec": "Add an Export button to the toolbar.\nAcceptance: a CSV downloads.",
                "repo_path": "ideas/export-button",
            },
        })
        + "\n```\n"
    )
    replies = iter([
        tool_block,
        "Done — I added 'Ship the export button' to the Crew Train (it's in DESIGNING). "
        "See it on /train and fit its loadout when you're ready.",
    ])

    async def _complete(_convo):
        return CompletionResult(text=next(replies))

    async def _drive():
        frames = []
        async for f in run_tool_chat(
            [{"role": "user", "content": "put the export button idea on the train"}],
            complete=_complete,
            train_client_factory=env["factory"],
        ):
            frames.append(f)
        return frames

    frames = asyncio.run(_drive())

    calls = [f for f in frames if f.get("type") == "tool_call"]
    results = [f for f in frames if f.get("type") == "tool_result"]
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert [c["name"] for c in calls] == ["inject_train_card"]
    assert results and results[0]["ok"] is True
    slug = results[0]["result"]["slug"]
    assert "DESIGNING" in results[0]["result"]["note"]
    # final tool-free answer streamed to the user
    assert any("/train" in (d.get("content") or "") for d in deltas)

    # and the card is really on the board
    cards = _state_cards(env["factory"])
    assert any(c["slug"] == slug and c["status"] == "designing" for c in cards)


# ------------------------------------------------- F3: native tool-call form (leak fix)
def test_scripted_tool_loop_native_form_end_to_end(env):
    """Same as test_scripted_tool_loop_end_to_end but the model answers in its OWN
    native chat-template syntax instead of the fenced convention (observed live against
    the Lab's local model — see Local_AI_Chat/tools.py's F3 section). Proves
    the fix is general: inject_train_card, not just the read tools, runs from this
    shape."""
    native_call = (
        "Sounds good — I'll put it on the train.\n"
        '<|tool_call>call:inject_train_card{"title": "Ship the export button", '
        '"spec": "Add an Export button to the toolbar.", "repo_path": "ideas/export-button"}'
        "<tool_call|>"
    )
    replies = iter([
        native_call,
        "Done — I added 'Ship the export button' to the Crew Train (it's in DESIGNING). "
        "See it on /train and fit its loadout when you're ready.",
    ])

    async def _complete(_convo):
        return CompletionResult(text=next(replies))

    async def _drive():
        frames = []
        async for f in run_tool_chat(
            [{"role": "user", "content": "put the export button idea on the train"}],
            complete=_complete,
            train_client_factory=env["factory"],
        ):
            frames.append(f)
        return frames

    frames = asyncio.run(_drive())

    calls = [f for f in frames if f.get("type") == "tool_call"]
    results = [f for f in frames if f.get("type") == "tool_result"]
    deltas = [f for f in frames if f.get("type") == "delta"]
    assert calls and calls[0].get("malformed") is not True
    assert [c["name"] for c in calls] == ["inject_train_card"]
    assert results and results[0]["ok"] is True
    slug = results[0]["result"]["slug"]
    # the raw special-token text was never streamed to the user
    assert not any("<|tool_call>" in (d.get("content") or "") for d in deltas)

    cards = _state_cards(env["factory"])
    assert any(c["slug"] == slug and c["status"] == "designing" for c in cards)
