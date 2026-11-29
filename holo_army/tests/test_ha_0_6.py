"""HA-T-0.6 — system prompt + few-shot, ablation on the REAL :8090 model.

The build_system_prompt template (role / environment / OUTPUT FORMAT / rules / few-shot EXAMPLE /
trailing REMINDER) is what drives a *weak* local model into the grammar. This test proves that, on
the real served model, the prompt WITH the worked example yields a **format-valid first action** — one
the dual parser accepts with `error is None`, i.e. zero reflections needed for *format*.

Per BUILD_PLAN HA-T-0.6 the no-few-shot run is allowed to be worse; the load-bearing assertion is that
the WITH-example run produces a parseable, format-valid first action. (The full edit e2e is HA-T-0.5;
here we isolate the first-action grammar, which is exactly what the prompt is responsible for.)

Also asserted (deterministic, no model): the prompt actually CONTAINS its slots and the few-shot toggle
removes the worked example; the trailing reminder is present and route-aware; no banned branding string.
"""
from __future__ import annotations

import copy

from holo_army.wavefront.model.client import Client
from holo_army.wavefront.prompt import (build_system_prompt, examples_block, turn_reminder,
                                        with_turn_reminder)
from holo_army.wavefront.tools import build_core_registry
from holo_army.wavefront.tools.parse import parse_actions

# The same edit-shaped task HA-T-0.5 uses, but we only inspect the FIRST action's format validity.
_TASK = (
    "Rename the function `foo` to `bar` in app.py. First read the file with read_file so you can copy "
    "the exact text, then make the change with edit_file. Begin now by reading app.py."
)


def _first_action(caps, system_text):
    """One real model turn with the given system prompt; return the parsed first Action (or None)."""
    reg = build_core_registry()
    client = Client()
    # the loop re-pins the reminder every turn — the same helper, so the test mirrors a real turn
    messages = with_turn_reminder([
        {"role": "system", "content": system_text},
        {"role": "user", "content": _TASK},
    ])
    tools = reg.openai_tools() if caps.native_tools else None
    reply = client.complete(messages, tools=tools, temperature=0.0, max_tokens=512)
    actions = parse_actions(reply, reg, native=caps.native_tools)
    return actions[0] if actions else None, reply


# --------------------------------------------------------------------------- deterministic shape (no model)
def test_ha_t_0_6_prompt_has_all_slots_and_toggle():
    reg = build_core_registry()
    full = build_system_prompt(reg, workspace="/tmp/ws", native=True, examples=True)

    # ROLE + ENVIRONMENT(OS/shell/cwd) + OUTPUT FORMAT + edit grammar + RULES + EXAMPLE + REMINDER.
    assert "coding agent" in full
    assert "ENVIRONMENT" in full and "shell: bash" in full and "/tmp/ws" in full
    assert "OUTPUT FORMAT" in full and "```tool" in full
    assert "search" in full and "replace" in full           # SEARCH/REPLACE grammar stated
    assert "RULES" in full and "finish" in full
    assert "EXAMPLE" in full                                  # the few-shot worked example
    assert turn_reminder() in full                           # trailing per-turn reminder

    # Few-shot toggle removes ONLY the worked example, leaving the rest intact.
    no_ex = build_system_prompt(reg, workspace="/tmp/ws", native=True, examples=False)
    assert "EXAMPLE" not in no_ex
    assert "OUTPUT FORMAT" in no_ex and turn_reminder() in no_ex
    assert len(no_ex) < len(full)

    # Provenance: no banned branding anywhere in the prompt surface.
    surface = (full + no_ex + examples_block(True) + examples_block(False) + turn_reminder()).lower()
    assert "claude" not in surface and "aider" not in surface and "anthropic" not in surface


def test_ha_t_0_6_example_is_route_aware():
    """The worked call is shown as a native call on the CEILING and a ```tool block on the FLOOR."""
    floor = examples_block(False)
    assert "```tool" in floor and "read_file" in floor
    ceiling = examples_block(True)
    assert "read_file" in ceiling
    # both demonstrate the edit grammar
    assert "search:" in floor and "search:" in ceiling


# --------------------------------------------------------------------------- real-model ablation (:8090)
def test_ha_t_0_6_few_shot_yields_format_valid_first_action(require_live_model):
    caps = require_live_model
    reg = build_core_registry()
    with_ex = build_system_prompt(reg, workspace=".", native=caps.native_tools, examples=True)

    action, reply = _first_action(caps, with_ex)

    # The model, given the few-shot prompt, emits a well-formed tool call on the FIRST try: the dual
    # parser recovers it AND it validates against the schema (error is None) — zero format reflections.
    assert action is not None, f"no parseable action from the model; raw reply: {reply.text!r}"
    assert action.error is None, f"first action was not format-valid: {action.error!r}"
    assert action.name in reg.names(), f"named a non-existent tool: {action.name!r}"
    # The example steers it to inspect the file first (read_file) before editing — but any well-formed
    # core tool call counts as format-valid; the grammar is what the prompt is responsible for.


def test_ha_t_0_6_no_few_shot_run_is_real_and_does_not_crash(require_live_model):
    """The no-example arm of the ablation: it is ALLOWED to be worse, but the harness must still run a
    real turn without crashing and return whatever the model produced (the with-example arm above is the
    load-bearing assert)."""
    caps = require_live_model
    reg = build_core_registry()
    no_ex = build_system_prompt(reg, workspace=".", native=caps.native_tools, examples=False)
    action, reply = _first_action(caps, no_ex)
    # No assertion on quality — just that the real path executed and produced a Reply.
    assert reply is not None
    _ = action  # may be None or imperfect without the few-shot; that's the point of the ablation
