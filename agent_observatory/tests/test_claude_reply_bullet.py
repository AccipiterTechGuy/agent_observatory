"""Current Claude Code (2.1.3xx) draws its reply / tool bullet as "⏺" (U+23FA), not "●" (2026-11-24).

Seen on Linux and macOS alike. Every Claude screen rule keyed on "●", so no "⏺" reply, code change
or tool call was recognised: the "⏺ reply" rows folded into the user turn above them, every stored Claude chat
held the user turns only, and ``latest_reply`` answered role "none" — HologramChat never spoke a
Claude reply. The three Claude screen parsers now normalise the glyph at their door; a "⏺" screen
must parse exactly like the same screen drawn with "●".
"""
from __future__ import annotations

import os

from chat_history import store
from observatory import claude_code_history as C
from observatory import claude_tool_call_history as T
from observatory import claude_transcript as CT

_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "screens", "claude_session.txt")


def _dot():
    return open(_FIXTURE, encoding="utf-8").read().splitlines()


def _bullet(lines):
    return [line.replace("●", "⏺", 1) if line.lstrip().startswith("●") else line for line in lines]


# The live screen that exposed it (claude 2.1.326): two spoken turns, two replies.
_LIVE_SCREEN = """\
 ▐▛███▜▌   Claude Code v2.1.326
❯ Do you hear me?
⏺ No, I can't hear you. I only get typed text, and your messages are arriving as text.
  What would you like to do?
✻ Worked for 2s · done 5:11 PM
❯ It's a bit lagging.
⏺ Sorry about the lag. I can't see what's causing it from here.
  Which one is it?
✻ Brewed for 2s · done 5:11 PM
──────────────────────────────────────────
❯
──────────────────────────────────────────
""".splitlines()


def test_the_fixture_really_has_bullets_to_swap():
    assert sum(line.lstrip().startswith("●") for line in _dot()) >= 4
    assert any("⏺" in line for line in _bullet(_dot()))


def test_a_bullet_screen_parses_exactly_like_the_dot_one():
    dot = _dot()
    for include_tools in (False, True):
        assert CT.parse(_bullet(dot), include_tools=include_tools) == CT.parse(dot, include_tools=include_tools)
    assert T.extract_tool_calls(_bullet(dot)) == T.extract_tool_calls(dot)
    assert C.extract_code_changes(_bullet(dot)) == C.extract_code_changes(dot)
    assert [c["tool"] for c in T.extract_tool_calls(_bullet(dot))] == ["Write", "Bash", "Read", "Edit"]


def test_bullet_replies_become_assistant_turns_in_the_stored_chat_stream():
    blocks = store._extract_blocks(CT.parse(_LIVE_SCREEN, include_tools=False))
    assert [role for role, _ in blocks] == ["user", "assistant", "user", "assistant"]
    assert blocks[1][1].startswith("No, I can't hear you.")
    assert blocks[3][1].startswith("Sorry about the lag.")
    assert not any("⏺" in text for _, text in blocks)


def test_only_a_leading_bullet_is_rewritten():
    assert CT.normalize_bullets(["⏺ hi", "  ⏺ indented", "text ⏺ inside", "● already"]) == \
        ["● hi", "  ● indented", "text ⏺ inside", "● already"]
    assert CT.normalize_bullets(None) == []
