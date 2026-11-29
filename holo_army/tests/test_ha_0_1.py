"""HA-T-0.1 — model client + caps probe, against the REAL :8090 model (no model mock).

Per the house rule (INTEGRATION_PLAN.md §0.1.3): real model, real HTTP. The ONLY allowed stub is
part (c), which forces the known llama.cpp #20198 quirk (arguments as a dict) that a live server
won't reliably reproduce on demand.
"""
import types

import pytest

from holo_army.wavefront.model import caps as caps_mod
from holo_army.wavefront.model import client as mc

BASE = "http://127.0.0.1:8090/v1"

FINISH_TOOL = [{
    "type": "function",
    "function": {
        "name": "finish",
        "description": "Signal the task is complete.",
        "parameters": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        },
    },
}]


def _server_up() -> bool:
    c = caps_mod.probe(BASE)
    return c.model is not None


def test_ha_t_0_1_a_caps_probe_native_on_real_model():
    if not _server_up():
        pytest.skip("llama-server not up on :8090")
    c = caps_mod.probe(BASE)
    assert c.family and c.family != "unknown", f"family not detected: {c}"
    assert c.native_tools is True, f"expected native tools for {c.model} ({c.family}); got {c}"


def test_ha_t_0_1_b_real_tool_call_parsed():
    if not _server_up():
        pytest.skip("llama-server not up on :8090")
    c = mc.Client(base_url=BASE)
    msgs = [
        {"role": "system", "content": "You are a tool-using agent. When asked, you MUST call the provided tool."},
        {"role": "user", "content": "The task is already complete. Call the finish tool now with a one-word summary."},
    ]
    try:
        reply = c.complete(msgs, tools=FINISH_TOOL, tool_choice="required")
    except Exception:
        # server may not support tool_choice="required"; fall back to plain auto (still real)
        reply = c.complete(msgs, tools=FINISH_TOOL)
    assert reply.tool_calls, f"no tool_call returned; text={reply.text!r}"
    names = [tc.name for tc in reply.tool_calls]
    assert "finish" in names, f"expected a finish call, got {names}"
    fin = next(tc for tc in reply.tool_calls if tc.name == "finish")
    assert fin.parse_error is None
    assert isinstance(fin.arguments, dict)


def test_ha_t_0_1_c_arguments_object_or_string_quirk():
    # Force the #20198 quirk: arguments delivered as a DICT, not a JSON string.
    def _completion(arguments):
        fn = types.SimpleNamespace(name="finish", arguments=arguments)
        tc = types.SimpleNamespace(id="call_1", function=fn)
        msg = types.SimpleNamespace(content=None, tool_calls=[tc])
        choice = types.SimpleNamespace(message=msg, finish_reason="tool_calls")
        return types.SimpleNamespace(choices=[choice])

    # dict form must NOT raise and must pass through unchanged
    reply = mc.parse_reply(_completion({"summary": "ok"}))
    assert reply.tool_calls[0].arguments == {"summary": "ok"}
    assert reply.tool_calls[0].parse_error is None

    # string form parses to the same dict
    reply2 = mc.parse_reply(_completion('{"summary": "ok"}'))
    assert reply2.tool_calls[0].arguments == {"summary": "ok"}
    assert reply2.tool_calls[0].parse_error is None

    # malformed string is captured as parse_error, not raised
    reply3 = mc.parse_reply(_completion("{not json"))
    assert reply3.tool_calls[0].arguments == {}
    assert reply3.tool_calls[0].parse_error is not None
