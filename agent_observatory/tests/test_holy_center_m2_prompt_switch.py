# TRAIN-MODULE: BAKER→TRAIN M2 — the SWITCH. See Local_AI_Chat/BAKER_TO_TRAIN_MIGRATION.md §M2
"""BAKER→TRAIN M2 — the persona/UX SWITCH onto the ``inject_train_card`` door.

M1 shipped the tool; M2 flips the local LLM onto it: the system prompt commands the
tool and stops teaching the old YAML launch spec, and /talk stops advertising the
"this reply looks like a launch spec" stamp bread. The old stamp ROUTES still exist
(they leave in M3) — they are just no longer advertised.

This suite proves the SWITCH:
  * prompt snapshot — the persona teaches ``inject_train_card`` (the three nros) AND
    the YAML launch-spec instruction is gone (no ```yaml block, no "output ... as YAML");
  * the persona still LOADS through the verbatim markers (persona.load_persona);
  * a scripted chat round — cook → fenced ``inject_train_card`` tool call → success
    reply — driven by a SCRIPTED model over M1's ``run_tool_chat`` harness, landing a
    real DESIGNING card on the board (throwaway train dir + tmp HOME, app never entered).
"""
from __future__ import annotations

import asyncio
import json
import re

import pytest
from starlette.testclient import TestClient

from Local_AI_Chat import persona
from Local_AI_Chat.chat_tools import CompletionResult, run_tool_chat

PROMPT = persona.PROMPT_PATH.read_text(encoding="utf-8")
BODY = persona.load_persona()   # exactly what the model receives (verbatim block)

# Same agent_config the M1 CLI/tool tests seed, so a fresh card's loadout does not
# clamp to "auto" (train tmp-store loadout rule).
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


# --------------------------------------------------------------- prompt snapshot
def test_prompt_teaches_inject_train_card_tool():
    """The tool section exists: the persona names ``inject_train_card`` and its three
    required nros (title/spec/repo_path), and shows the ```tool call shape."""
    assert "inject_train_card" in BODY
    for field in ("title", "spec", "repo_path"):
        assert field in BODY, f"the prompt must name the {field!r} nro"
    # the model is taught the fenced ```tool JSON call shape (not prose)
    assert "```tool" in BODY
    # a concrete tool call example the model can pattern-match on
    assert '"tool": "inject_train_card"' in BODY


def test_prompt_yaml_launch_spec_instruction_is_gone():
    """The YAML launch-spec instruction is retired: no ```yaml block, and the old
    'output ... the launch spec, as YAML' command is gone from the verbatim body."""
    assert "```yaml" not in BODY, "no YAML launch-spec block may remain in the persona"
    assert not re.search(r"as\s+YAML", BODY, re.IGNORECASE), \
        "the 'as YAML' bake instruction must be gone"
    # the persona actively forbids printing a spec now
    assert "Never print a launch spec" in BODY
    # and it points the model at the /train board on success
    assert "/train" in BODY and "DESIGNING" in BODY


def test_persona_still_loads_through_verbatim_markers():
    """The rewrite kept the START/END verbatim markers, so the loader still extracts
    a non-empty body (a broken marker would raise PersonaError / return nothing)."""
    assert BODY.strip()
    assert persona.START_MARKER in PROMPT and persona.END_MARKER in PROMPT
    # the loaded body is the text BETWEEN the markers (not the human header comment)
    assert "This file is the DEDICATED system prompt" not in BODY


# ------------------------------------------------- scripted chat round → tool call
@pytest.fixture
def env(tmp_path, monkeypatch):
    """A throwaway train dir + tmp HOME, and a client_factory bound to the real app
    (built, never ENTERED — so its lifespan/poller/loop_engine never starts). Mirrors
    the M1 inject_train_card suite's isolation."""
    train_dir = tmp_path / "home" / "train"
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    train_dir.mkdir(parents=True, exist_ok=True)
    (train_dir / "agent_config.json").write_text(json.dumps(_CFG), encoding="utf-8")
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(train_dir))
    monkeypatch.setenv("HOME", str(home))

    import app as appmod

    def factory():
        return TestClient(appmod.app)   # constructed, not entered → no lifespan

    return {"home": home, "factory": factory}


def _state_cards(factory):
    c = factory()
    try:
        return (c.get("/api/train/state").json() or {}).get("cards", [])
    finally:
        c.close()


def test_scripted_cook_ends_in_inject_train_card(env):
    """A plan-cook conversation ends in ONE inject_train_card tool call → the card
    lands in DESIGNING and the model's final answer points at /train. The SWITCH's
    happy path, end-to-end over the M1 harness with a scripted (no-LLM) model."""
    tool_block = (
        "Great — putting the export button on the train now.\n"
        "```tool\n"
        + json.dumps({
            "tool": "inject_train_card",
            "args": {
                "title": "Add an export button",
                "spec": "Add an Export button to the toolbar.\nAcceptance: clicking it "
                        "downloads a CSV.",
                "repo_path": "ideas/export-button",
            },
        })
        + "\n```\n"
    )
    replies = iter([
        tool_block,
        "Done — 'Add an export button' is on the Crew Train as a card in DESIGNING. "
        "Open /train to fit its crew and send it whenever you're ready.",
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

    # exactly one tool call, and it is inject_train_card (NOT a stamp/save-plan)
    assert [c["name"] for c in calls] == ["inject_train_card"]
    assert results and results[0]["ok"] is True
    slug = results[0]["result"]["slug"]
    assert "DESIGNING" in results[0]["result"]["note"]
    # the streamed final answer points the human at the board
    assert any("/train" in (d.get("content") or "") for d in deltas)

    # the card really landed in DESIGNING (brand-new folder was created too)
    assert (env["home"] / "ideas" / "export-button").is_dir()
    cards = _state_cards(env["factory"])
    assert any(c["slug"] == slug and c["status"] == "designing" for c in cards)
