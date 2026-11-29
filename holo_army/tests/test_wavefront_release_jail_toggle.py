"""Release-jail card: two more Settings controls for the wavefront soldier's exec gate.

  * ``release_from_jail`` — an explicit, warned operator choice. Delivered as the fixed-key
    ``WAVEFRONT_RELEASE_JAIL`` env var ("1"/""); resolves into ``auto_approve_exec`` alongside the
    soldier's own ``--yes`` flag (either source releases).
  * ``exec_allowlist`` — commands the soldier's own ``bash`` tool may run WITHOUT approval while
    still jailed. Delivered as ``WAVEFRONT_EXEC_ALLOWLIST`` (a JSON array of strings). Matching is
    conservative and fail-closed: a chained/operator-containing command NEVER matches a prefix entry,
    only an exact full line does; the Gate consults it BEFORE the approval fallback.

These are pure/unit-level tests: the matcher (``exec_allowlist_matches``), the env resolvers
(``release_from_jail_from_env`` / ``exec_allowlist_from_env``), and the ``Gate``'s exec branch. No
live daemon needed.
"""
from __future__ import annotations

import pytest

from holo_army.wavefront.gate import Gate
from holo_army.wavefront.gate.policy import (
    exec_allowlist_from_env,
    exec_allowlist_matches,
    release_from_jail_from_env,
)


# --------------------------------------------------------------------- exec_allowlist_matches (pure)

def test_empty_allowlist_never_matches():
    assert exec_allowlist_matches("pip install pygame", []) is False


def test_prefix_match_on_leading_words():
    assert exec_allowlist_matches("pip install pygame", ["pip install"]) is True
    assert exec_allowlist_matches("pip install", ["pip install"]) is True  # exact is a prefix match too


def test_prefix_match_respects_word_boundary_not_uninstall():
    """`pip install` must not match `pip uninstall` or a run-on token like `pip installer`."""
    assert exec_allowlist_matches("pip uninstall pygame", ["pip install"]) is False
    assert exec_allowlist_matches("pip installer pygame", ["pip install"]) is False


def test_unlisted_command_does_not_match():
    assert exec_allowlist_matches("rm -rf /tmp/x", ["python3", "pytest"]) is False


@pytest.mark.parametrize("chained", [
    "python3 x.py && rm -rf ~",
    "python3 x.py & rm -rf ~",
    "python3 x.py; rm -rf ~",
    "python3 x.py | rm -rf ~",
    "python3 x.py || rm -rf ~",
    "python3 `rm -rf ~`",
    "python3 $(rm -rf ~)",
    "python3 x.py > /etc/passwd",
    "python3 x.py < /etc/passwd",
    "python3 x.py \r rm -rf ~",
])
def test_chained_or_operator_command_never_matches_a_prefix_entry(chained):
    """The card's headline safety rule: shell control operators defeat prefix matching entirely,
    even though the command STARTS with an allowlisted prefix. `&` (bare background/chain, distinct
    from `&&`) is the exact gap supervisor rework #1 caught: `python3 x.py & rm -rf ~` backgrounds
    the first command and runs the second regardless — same smuggle, one ampersand."""
    assert exec_allowlist_matches(chained, ["python3"]) is False


def test_bash_tool_still_refuses_bare_ampersand_chain(tmp_path):
    """End-to-end proof at the bash-tool level (not just the pure matcher): a listed `python3` must
    not let `python3 x.py & rm -rf ~` run ungated."""
    from holo_army.wavefront.tools.context import ToolContext
    from holo_army.wavefront.tools.shell import bash

    ctx = ToolContext(workspace=tmp_path, gate=Gate(tmp_path, exec_allowlist=["python3"]))
    out = bash({"cmd": "python3 --version & echo chained"}, ctx)
    assert out.startswith("error:")
    assert "refused" in out


def test_exact_full_line_entry_may_contain_operators():
    """An operator who typed the WHOLE chained command as an allowlist entry gets it verbatim —
    only prefix matching is defeated by control operators, not exact-line matching."""
    chained = "python3 x.py && rm -rf ~"
    assert exec_allowlist_matches(chained, [chained]) is True


def test_multiple_entries_first_non_matching_does_not_block_a_later_match():
    assert exec_allowlist_matches("pytest -q", ["python3", "pytest"]) is True


# --------------------------------------------------------------------- env resolvers (pure)

def test_release_from_jail_from_env_only_literal_one_releases():
    assert release_from_jail_from_env({"WAVEFRONT_RELEASE_JAIL": "1"}) is True
    assert release_from_jail_from_env({"WAVEFRONT_RELEASE_JAIL": ""}) is False
    assert release_from_jail_from_env({}) is False
    assert release_from_jail_from_env({"WAVEFRONT_RELEASE_JAIL": "true"}) is False


def test_exec_allowlist_from_env_parses_json_array():
    assert exec_allowlist_from_env(
        {"WAVEFRONT_EXEC_ALLOWLIST": '["python3","pytest","pip install"]'}
    ) == ["python3", "pytest", "pip install"]


def test_exec_allowlist_from_env_absent_or_malformed_is_empty():
    assert exec_allowlist_from_env({}) == []
    assert exec_allowlist_from_env({"WAVEFRONT_EXEC_ALLOWLIST": "not json"}) == []
    assert exec_allowlist_from_env({"WAVEFRONT_EXEC_ALLOWLIST": '{"a": 1}'}) == []
    assert exec_allowlist_from_env({"WAVEFRONT_EXEC_ALLOWLIST": '[1, 2, "ok"]'}) == ["ok"]


# --------------------------------------------------------------------- Gate exec branch

def test_gate_exec_refused_by_default_no_release_no_allowlist(tmp_path):
    gate = Gate(tmp_path)
    dec = gate.authorize("exec", detail="echo hi")
    assert dec.allowed is False
    assert "refused" in dec.reason


def test_gate_exec_auto_approved_when_released(tmp_path):
    gate = Gate(tmp_path, auto_approve_exec=True)
    dec = gate.authorize("exec", detail="rm -rf /workspace/whatever")
    assert dec.allowed is True


def test_gate_exec_allowlisted_command_runs_ungated(tmp_path):
    gate = Gate(tmp_path, exec_allowlist=["python3", "pytest", "pip install"])
    assert gate.authorize("exec", detail="python3 script.py").allowed is True
    assert gate.authorize("exec", detail="pip install pygame").allowed is True
    # unlisted still refused
    dec = gate.authorize("exec", detail="curl http://evil")
    assert dec.allowed is False


def test_gate_exec_allowlist_consulted_before_approver_fallback(tmp_path):
    """An allowlisted command must run WITHOUT ever calling the approver."""
    calls = []

    def approver(detail):
        calls.append(detail)
        return True

    gate = Gate(tmp_path, approver=approver, exec_allowlist=["pytest"])
    dec = gate.authorize("exec", detail="pytest -q")
    assert dec.allowed is True
    assert calls == [], "approver was consulted even though the allowlist matched"


def test_gate_exec_chained_command_falls_back_to_approval_gate(tmp_path):
    """A chained command never matches a prefix allowlist entry — it must still hit the approver."""
    gate = Gate(tmp_path, exec_allowlist=["python3"])
    dec = gate.authorize("exec", detail="python3 x.py && rm -rf ~")
    assert dec.allowed is False
    assert "refused" in dec.reason


def test_gate_empty_allowlist_is_todays_behavior(tmp_path):
    """No allowlist configured: exec is refused exactly as before this card."""
    gate = Gate(tmp_path)
    assert gate.authorize("exec", detail="python3 anything.py").allowed is False


# --------------------------------------------------------------------- new_session wiring

def _stub_session(tmp_path, **kw):
    from holo_army.wavefront.loop.controller import new_session
    from holo_army.wavefront.model.caps import Caps
    from holo_army.wavefront.model.client import Reply

    class _StubClient:
        base_url = "http://127.0.0.1:8090/v1"

        def complete(self, messages, tools=None):
            return Reply(text="ok", tool_calls=[])

    caps = Caps(model="stub", family="qwen", native_tools=True, source="props")
    return new_session(tmp_path, sessions_root=tmp_path / "sessions", caps=caps,
                       client=_StubClient(), **kw)


def test_new_session_threads_exec_allowlist_into_the_gate(tmp_path):
    sess = _stub_session(tmp_path, exec_allowlist=["pytest"])
    assert sess.gate.exec_allowlist == ["pytest"]
    assert sess.gate.authorize("exec", detail="pytest -q").allowed is True
    assert sess.gate.authorize("exec", detail="rm -rf /").allowed is False


def test_new_session_default_exec_allowlist_is_empty(tmp_path):
    sess = _stub_session(tmp_path)
    assert sess.gate.exec_allowlist == []


def test_new_session_auto_approve_exec_still_wired(tmp_path):
    sess = _stub_session(tmp_path, auto_approve_exec=True)
    assert sess.gate.authorize("exec", detail="anything at all").allowed is True


# --------------------------------------------------------------------- bash tool end-to-end (via Gate)

def test_bash_tool_runs_allowlisted_command_without_a_prompt(tmp_path):
    from holo_army.wavefront.tools.context import ToolContext
    from holo_army.wavefront.tools.shell import bash

    ctx = ToolContext(workspace=tmp_path, gate=Gate(tmp_path, exec_allowlist=["echo"]))
    out = bash({"cmd": "echo hi-from-allowlist"}, ctx)
    assert "hi-from-allowlist" in out
    assert not out.startswith("error:")


def test_bash_tool_still_gates_unlisted_command(tmp_path):
    from holo_army.wavefront.tools.context import ToolContext
    from holo_army.wavefront.tools.shell import bash

    ctx = ToolContext(workspace=tmp_path, gate=Gate(tmp_path, exec_allowlist=["echo"]))
    out = bash({"cmd": "cat /etc/hostname"}, ctx)
    assert out.startswith("error:")
    assert "refused" in out
