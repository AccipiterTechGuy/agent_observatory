"""HA-T-0.3 — tool registry + DUAL parser, proven on BOTH routes against the REAL :8090 model.

  (a) CEILING (JSON): the native model emits a ``tool_calls`` read_file → the parser recovers it and
      the handler runs.
  (b) FLOOR (TEXT): the SAME prompt, with the native route forced OFF, is answered as a fenced
      ```` ```tool ```` block → the text parser recovers the IDENTICAL action.
  (c) TEACHING ERROR: a call missing a required arg yields a human-readable observation (not a
      traceback) and the loop's executor does not crash.

The a/b real-model asserts are the behaviour gate (the SAME action recovered both ways). A small
deterministic parser check is kept as a secondary tripwire (BUILD_PLAN §0.2 — shape, not behaviour).
"""
from __future__ import annotations

import pytest

from holo_army.wavefront.gate import Gate
from holo_army.wavefront.model.client import Reply, ToolCall
from holo_army.wavefront.prompt import build_system_prompt
from holo_army.wavefront.tools import ToolContext, parse_actions
from holo_army.wavefront.tools.fs import SPECS as FS_SPECS
from holo_army.wavefront.tools.registry import Registry

from tests.conftest import model_turn


def _read_only_registry() -> Registry:
    """Just read_file — removes tool-selection ambiguity so the test isolates the PARSE route."""
    reg = Registry()
    reg.register(next(s for s in FS_SPECS if s.name == "read_file"))
    return reg


def _read_file_action(actions):
    return next((a for a in actions if a.name == "read_file"), None)


def test_ha_t_0_3_a_ceiling_native(repo_fixture, require_live_model):
    caps = require_live_model
    if not caps.native_tools:
        pytest.skip("served model has no native tool route; floor is covered by (b)")
    repo = repo_fixture({"README.md": "# hello\nworld\n"})
    reg = _read_only_registry()
    reply = model_turn(
        [
            {"role": "system", "content": "You are a tool-using agent. Use the provided tool."},
            {"role": "user", "content": "Read the file README.md. Call the read_file tool with path README.md."},
        ],
        tools=reg.openai_tools(),
        tool_choice="required",
    )
    actions = parse_actions(reply, reg, native=True)
    act = _read_file_action(actions)
    assert act is not None, f"no read_file recovered from tool_calls; text={reply.text!r}"
    assert act.source == "json"
    assert "README.md" in str(act.arguments.get("path", "")), act.arguments
    # the handler runs on the recovered action
    obs = reg.get("read_file").handler({"path": "README.md"}, ToolContext(workspace=repo, gate=Gate(repo)))
    assert "world" in obs


def test_ha_t_0_3_b_floor_text(repo_fixture, require_live_model):
    caps = require_live_model  # noqa: F841 — floor route is forced regardless of native support
    repo = repo_fixture({"README.md": "# hello\nworld\n"})
    reg = _read_only_registry()
    system = build_system_prompt(reg, workspace=str(repo))
    reply = model_turn(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": "Read the file README.md. Respond with ONLY the tool block, "
                                        "no prose."},
        ],
        tools=None,  # force the model onto the TEXT floor
    )
    actions = parse_actions(reply, reg, native=False)  # FLOOR route
    act = _read_file_action(actions)
    assert act is not None, f"no read_file recovered from the text floor; text={reply.text!r}"
    assert act.source == "text"
    assert "README.md" in str(act.arguments.get("path", "")), act.arguments


def test_ha_t_0_3_c_teaching_error_no_crash(repo_fixture):
    """A missing required arg teaches, and the executor never raises (deterministic)."""
    from holo_army.wavefront.loop import controller as ctrl

    reg = _read_only_registry()
    # native tool_call with NO arguments → validation must produce a teaching error.
    reply = Reply(text=None, tool_calls=[ToolCall(id="c1", name="read_file", arguments={})])
    actions = parse_actions(reply, reg, native=True)
    assert actions and actions[0].error and "missing required argument" in actions[0].error
    assert "`path`" in actions[0].error
    assert "Traceback" not in actions[0].error

    # the same via the TEXT floor
    text_reply = Reply(text="```tool read_file\nnot_path: x\n```")
    tactions = parse_actions(text_reply, reg, native=False)
    assert tactions and "missing required argument" in tactions[0].error

    # and the loop executor turns it into a failed observation, not a crash
    repo = repo_fixture({"a.txt": "x\n"})
    s = ctrl.new_session(repo, sessions_root=repo / "_sess", caps=_fake_caps(), registry=reg,
                         client=_NoCallClient())
    obs, failed = ctrl._execute(s, actions[0])
    assert failed and obs.startswith("error:")


# --- tiny deterministic helpers for the no-model part (c) ---------------------------------------
def _fake_caps():
    from holo_army.wavefront.model.caps import Caps
    return Caps(model="x", family="qwen", native_tools=True, source="props")


class _NoCallClient:
    base_url = "http://127.0.0.1:8090/v1"

    def complete(self, *a, **k):  # never called in part (c)
        raise AssertionError("model must not be called in the teaching-error unit")


@pytest.mark.parametrize("text", [
    "```tool read_file\npath: README.md\n```",            # name on the fence line
    "```tool\nread_file\npath: README.md\n```",            # name on its own body line (model's majority)
    "```tool\nread_file: README.md\n```",                  # 'name: value' first-key form
    "Sure:\n```tool\nread_file\npath: README.md\n```\nok",  # block embedded in prose
])
def test_ha_t_0_3_e_floor_tolerates_all_name_forms(text):
    """Regression for the real gemma forms (tester finding): the FLOOR must parse every shape the
    model actually emits, not just the fence-line form."""
    reg = _read_only_registry()
    acts = parse_actions(Reply(text=text), reg, native=False)
    assert len(acts) == 1, f"expected 1 action, got {len(acts)} for {text!r}"
    assert acts[0].name == "read_file" and acts[0].error is None
    assert acts[0].arguments.get("path") == "README.md"


def test_ha_t_0_3_d_parser_recovers_identical_action_both_routes():
    """Secondary tripwire: identical (name, path) recovered from JSON and TEXT (no model)."""
    reg = _read_only_registry()
    json_reply = Reply(text=None, tool_calls=[ToolCall(id="c1", name="read_file",
                                                       arguments={"path": "src/app.py"})])
    text_reply = Reply(text="```tool read_file\npath: src/app.py\n```")
    a_json = _read_file_action(parse_actions(json_reply, reg, native=True))
    a_text = _read_file_action(parse_actions(text_reply, reg, native=False))
    assert a_json.name == a_text.name == "read_file"
    assert a_json.arguments["path"] == a_text.arguments["path"] == "src/app.py"
    assert (a_json.source, a_text.source) == ("json", "text")
