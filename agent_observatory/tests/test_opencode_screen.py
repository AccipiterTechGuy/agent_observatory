"""test_opencode_screen.py — ocs.parse() parser tests.

Phase C acceptance: ≥5 tests on the live fixture — 2 user + 2 assistant turns parsed
in order, prose text recovered, NO chrome (`Thought` / `Build · MiniMax` / `minimax.io`)
leaks into any turn, empty / garbage safe. Stdlib parser; no I/O.
"""
from __future__ import annotations

import ast
import importlib.util
import inspect
import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

from observatory import opencode_screen as ocs


_FIXTURE = os.path.join(
    os.path.dirname(__file__), "fixtures", "screens", "opencode_chat_session.txt"
)
_CENTERED_FIXTURE = os.path.join(
    os.path.dirname(__file__), "fixtures", "screens", "centered_opencode_reply.txt"
)
_CENTERED_IDLE_FIXTURE = os.path.join(
    os.path.dirname(__file__), "fixtures", "screens", "centered_opencode_hi_settled.txt"
)
_COMPOUND_SETTLED_FIXTURE = os.path.join(
    os.path.dirname(__file__), "fixtures", "screens", "centered_opencode_compound_settled_tail.txt"
)


# --- (1) live fixture: 2 user + 2 assistant turns, chrome-free ----------------

def test_fixture_returns_two_user_two_assistant_turns_in_order():
    """The captured opencode chat fixture yields exactly two user turns followed by two
    assistant turns (4 turns total), in submission order."""
    lines = Path(_FIXTURE).read_text(encoding="utf-8").splitlines()
    out = ocs.parse(lines, include_tools=False)
    roles = [ln for ln in out if ln.startswith("❯") or ln.startswith("●")]
    assert roles == [
        "❯ user",
        "● assistant",
        "❯ user",
        "● assistant",
    ], f"unexpected role-marker sequence: {roles}"


def test_current_centered_canvas_keeps_user_and_assistant_reply():
    """OpenCode 1.18 centers its chat canvas in a 300-column PTY.

    The deep leading pad is layout, not the wide-screen status sidebar: normalize from the
    structural composer rule before applying the existing gutter/assistant grammar.  This is the
    complete 300x300 frame captured from OpenCode 1.18.18 while its second reply streamed.
    """
    lines = Path(_CENTERED_FIXTURE).read_text(encoding="utf-8").splitlines()
    out = ocs.parse(lines, include_tools=False)
    assert [line for line in out if line.startswith(("❯", "●"))] == [
        "❯ user", "● assistant", "❯ user", "● assistant",
    ]
    assert out[:11] == [
        "❯ user", "hi", "",
        "● assistant", "Hi!", "",
        "❯ user", "tell me a long story about a lighthouse", "",
        "● assistant", "The Lighthouse Keeper's Daughter",
    ]
    story = "\n".join(out[10:])
    assert "Eira had not spoken to her father in fourteen years" in story
    assert "The lighthouse itself hadn't been a working lighthouse for thirty years" in story
    assert "Thought:" not in story and "esc interrupt" not in story


def test_live_torn_thought_repaint_is_chrome_and_repeat_store_is_byte_stable(
        tmp_path, monkeypatch):
    """The exact OpenCode 1.18.18 repaint tear must not become two extra replies.

    The base frames are the full live 300x300 captures.  The raw PTY recording between those
    snapshots caught the thought rows as ``+ ought: 316ms`` and ``+ ought: 280ms`` while their
    leading ``Th`` was being repainted; applying those two observed row states recreates the
    screen that poisoned the live store.  Run it through the production store, then sweep the
    unchanged frame ten more times: one sendbox turn + one direct-terminal turn remain 2u+2a and
    the markdown bytes do not move.
    """
    from chat_history import store
    from observatory import config

    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat_history")
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_HISTORY_ASSISTANT_SOURCES", ("opencode",))
    store._DEDUP_CACHE.clear()

    idle = Path(_CENTERED_IDLE_FIXTURE).read_text(encoding="utf-8").splitlines()
    streaming_text = Path(_CENTERED_FIXTURE).read_text(encoding="utf-8")
    torn = streaming_text.replace("+ Thought: 316ms", "+ ought: 316ms")
    torn = torn.replace("+ Thought: 280ms", "+ ought: 280ms").splitlines()
    assert torn != streaming_text.splitlines(), "the captured repaint states were not applied"

    pane = {
        "pane_id": "opencode-live-repaint",
        "addr": "opencode-live-repaint",
        "agent_kind": "opencode",
        "pid": 1818,
        "created_at": 1818.0,
    }
    assert store.append_user_message(
        pane, "hi", source="observatory_sendbox", input_seq=1,
    )["appended"]
    assert store.sync_messages(pane, ocs.parse(idle), source="opencode")["appended"] == 1
    assert store.append_user_message(
        pane, "tell me a long story about a lighthouse", source="direct_terminal", input_seq=2,
    )["appended"]
    assert store.sync_messages(pane, ocs.parse(torn), source="opencode")["appended"] == 1

    info = store.chat_for_pane(pane)
    path = Path(info["path"])
    before = path.read_bytes()
    for _ in range(10):
        result = store.sync_messages(pane, ocs.parse(torn), source="opencode")
        assert result["appended"] == 0
    assert path.read_bytes() == before

    turns = store.read_chat(info["chat_id"])["turns_detail"]
    assert [turn["role"] for turn in turns] == ["user", "assistant", "user", "assistant"]
    assert [turn["text"] for turn in turns[:3]] == [
        "hi", "Hi!", "tell me a long story about a lighthouse",
    ]
    assert turns[3]["text"].startswith(
        "The Lighthouse Keeper's Daughter\n\n"
        "Eira had not spoken to her father in fourteen years"
    )
    assert "The lighthouse itself hadn't been a working lighthouse for thirty years" \
        in turns[3]["text"]
    assert "+ ought:" not in before.decode("utf-8")
    store._DEDUP_CACHE.clear()


def test_fixture_recovers_user_prose_text():
    """User-text content is recovered verbatim (wrapped gutter lines joined with a space)."""
    lines = Path(_FIXTURE).read_text(encoding="utf-8").splitlines()
    out = ocs.parse(lines, include_tools=False)
    # User turn 1
    u1_idx = out.index("❯ user")
    u1 = out[u1_idx + 1]
    assert "In exactly two sentences, explain what a binary search" in u1
    assert "Just answer in chat." in u1
    # User turn 2
    u2_idx = out.index("❯ user", u1_idx + 1)
    u2 = out[u2_idx + 1]
    assert "when is binary search NOT applicable" in u2
    assert "in one sentence" in u2


def test_fixture_recovers_assistant_prose_text():
    """Both assistant replies are recovered verbatim and contain the algorithm explanation."""
    lines = Path(_FIXTURE).read_text(encoding="utf-8").splitlines()
    out = ocs.parse(lines, include_tools=False)
    a1_idx = out.index("● assistant")
    a1 = out[a1_idx + 1]
    assert "A binary search is an algorithm" in a1
    assert "O(log n)" in a1
    assert "each comparison eliminates half of the remaining elements" in a1
    # The 2nd assistant block sits after the 2nd user marker
    a2_idx = out.index("● assistant", a1_idx + 1)
    a2 = out[a2_idx + 1]
    assert "Binary search is not applicable" in a2
    assert "unsorted" in a2 or "linked list" in a2


def test_fixture_no_chrome_leaks_into_any_turn():
    """The chrome families (`Thought`, `Build · MiniMax`, `minimax.io`, the `╹▀▀▀…` rule,
    the `▣ Build · …` chip, the `ctrl+p commands` footer, the cost chip) must NEVER appear
    inside a turn — only chrome, not chat prose."""
    lines = Path(_FIXTURE).read_text(encoding="utf-8").splitlines()
    out = "\n".join(ocs.parse(lines, include_tools=False))
    # Build-chip and footer chrome
    assert "Thought:" not in out
    assert "Build · MiniMax" not in out
    assert "minimax.io" not in out
    assert "▣" not in out
    assert "ctrl+p commands" not in out
    assert "9.6K (2%)" not in out
    # The progress rule (any line of `▀` blocks)
    assert "▀▀▀" not in out


def test_fixture_collapsed_into_one_prose_line_per_turn():
    """Wrapped gutter / indented lines inside a single turn are joined with a space (the
    shared marker format consumed by `sync_assistant_messages` is one prose line per turn)."""
    lines = Path(_FIXTURE).read_text(encoding="utf-8").splitlines()
    out = ocs.parse(lines, include_tools=False)
    # 4 turns × (marker + 1 prose line + 1 blank) = 12 lines
    assert len(out) == 12, f"expected 12 marker-formatted lines, got {len(out)}: {out}"
    # And there are NO blank prose gaps — only the trailing blank after each turn.
    blanks = [i for i, ln in enumerate(out) if ln == ""]
    assert blanks == [2, 5, 8, 11], f"unexpected blank line positions: {blanks}"


# --- (2) chrome classifications (table-driven) --------------------------------

_CHROME_LINES = [
    "     + Thought: 210ms",
    "     + ought: 316ms",
    "     + ought: 280ms",
    "     ▣  Build · MiniMax-M3 · 1.4s",
    "  ┃  Build · MiniMax-M3 MiniMax (minimax.io) · thinking",
    "                                                       9.6K (2%) · $0.00  ctrl+p commands",
    "╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀",
]


@pytest.mark.parametrize("chrome", _CHROME_LINES)
def test_chrome_line_alone_yields_no_turns(chrome):
    """Every chrome variant (thinking, build-chip, footer, cost chip, rule) parsed in
    isolation must produce ZERO turns — it must never be promoted to prose."""
    assert ocs.parse([chrome], include_tools=False) == []
    assert ocs.parse([chrome, chrome, chrome], include_tools=False) == []


def test_torn_thought_rule_does_not_eat_ordinary_prose():
    """The duration shape, not the word ``ought`` by itself, identifies repaint chrome."""
    assert ocs.parse(["     + ought: this should remain prose"]) == [
        "● assistant", "+ ought: this should remain prose", "",
    ]


def test_live_compound_completion_duration_does_not_become_assistant_prose():
    """Verbatim settled tail from auditor pane 53bdfaa84ab4, OpenCode 1.18.18 at 300x300."""
    lines = Path(_COMPOUND_SETTLED_FIXTURE).read_text(encoding="utf-8").splitlines()
    assert lines[-1].strip() == "· 2m 32s", "fixture must retain the genuine compound duration"
    assert ocs.parse(lines, include_tools=False) == ["● assistant", "fin.", ""]


# --- (3) defensive: empty / garbage / mixed -----------------------------------

def test_empty_input_is_empty():
    assert ocs.parse([], include_tools=False) == []
    assert ocs.parse(["", "", ""], include_tools=False) == []


def test_garbage_only_yields_no_turns():
    """Random terminal junk — separators, banners, non-gutter non-indented noise —
    must never be promoted to chat prose."""
    garbage = [
        "---",
        "================",
        "random banner line",
        "shell-prompt$ ",
        "not a real opencode screen",
    ]
    assert ocs.parse(garbage, include_tools=False) == []


def test_minimal_two_turn_conversation():
    """Hand-built minimal screen: one user gutter block + one indented assistant block
    round-trips into the shared marker format."""
    screen = [
        "  ┃",
        "  ┃  hello there",
        "  ┃",
        "",
        "     hi from opencode",
        "",
    ]
    out = ocs.parse(screen, include_tools=False)
    assert out == [
        "❯ user",
        "hello there",
        "",
        "● assistant",
        "hi from opencode",
        "",
    ]


def test_user_message_without_trailing_boundary_is_still_parsed():
    """An open user gutter block at EOF (no closing `  ┃` boundary) must still flush on
    end-of-input — the live capture often ends mid-turn while the user is typing."""
    screen = ["  ┃  ", "  ┃  half-typed message"]
    out = ocs.parse(screen, include_tools=False)
    assert out == ["❯ user", "half-typed message", ""]


def test_parser_does_not_touch_filesystem(monkeypatch):
    """Independence: the parser is pure — no open() / sqlite / file I/O."""
    import builtins
    real_open = builtins.open
    calls = []

    def _spy_open(*a, **kw):
        calls.append((a, kw))
        return real_open(*a, **kw)

    monkeypatch.setattr(builtins, "open", _spy_open)
    Path(_FIXTURE).read_text(encoding="utf-8")    # warm — the fixture file itself
    before = len(calls)
    ocs.parse(Path(_FIXTURE).read_text(encoding="utf-8").splitlines(), include_tools=False)
    after = len(calls)
    assert before == after, f"parser opened files: {calls[before:]}"


def test_include_tools_param_is_accepted_and_ignored():
    """Parity with claude/codex parsers: the signature accepts include_tools but the
    opencode chat grammar is prose-only, so the flag is a no-op (not raised, not
    mixed into output)."""
    lines = Path(_FIXTURE).read_text(encoding="utf-8").splitlines()
    a = ocs.parse(lines, include_tools=False)
    b = ocs.parse(lines, include_tools=True)
    assert a == b, "include_tools should be a no-op for the opencode chat grammar"


def test_startup_banner_and_placeholder_are_not_captured():
    # Regression (live e2e): a sweep that captures opencode's BOOT screen must not log the ASCII-art
    # logo (a line of only ▄▀ block glyphs) or the "Ask anything…" empty-input placeholder as
    # assistant prose. Only the real exchange survives.
    from observatory import opencode_screen as S
    screen = "\n".join([
        "             ▄ ▀▀▀▀ ▀▀▀▀ ▀▀▀▀ ▀▀▀▄ ▀▀▀▀ ▀▀▀▀ ▀▀▀▀",
        "  ┃",
        "  ┃  hi",
        "  ┃",
        "     + Thought: 177ms",
        "     Hi there!",
        "     ▣  Build · MiniMax-M3 · 3.0s",
        "  ┃",
        '  ┃  Ask anything... "What is the tech stack of this project?"',
        "  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀",
    ])
    out = S.parse(screen.splitlines())
    assert "❯ user" in out and "hi" in out
    assert "● assistant" in out and "Hi there!" in out
    assert not any("▀" in l for l in out), "banner/rule leaked into chat"
    assert not any("Ask anything" in l for l in out), "placeholder leaked into chat"


def test_code_preview_tools_and_bash_are_not_chat_prose():
    """opencode renders tool calls + file writes INLINE in the same gutter/indented zone as prose:
    a Bash `$ cmd` + its output, a `← Write`/`# Wrote` header, and the written file echoed back as
    NUMBERED code lines. None of that may land in the Conversation (it is stored in tool_calls /
    code_history instead) — only genuine user/assistant prose survives. Mirrors the real on-screen
    layout (gutter padded with bare `┃`, output split from the `$ cmd` by a bare gutter line)."""
    screen = [
        "  ┃  please rewrite snake.py",
        "  ┃",
        "     → Read snake.py",
        "     + Thought: 277ms",
        "     I'll recreate it now.",
        "     ▣  Build · MiniMax-M3 · 5.4s",
        "  ┃",
        "  ┃  $ ls /tmp/snake.py 2>&1",
        "  ┃",
        "  ┃  ls: cannot access '/tmp/snake.py': No such file or directory",
        "  ┃",
        "     ~ Preparing write...",
        "     ← Write snake.py",
        "  ┃   1 #!/usr/bin/env python3",
        "  ┃   2 import curses",
        "  ┃   3 import random",
        "  ┃   4 def main(stdscr):",
        "  ┃",
        "     Done.",
        "",
    ]
    out = ocs.parse(screen, include_tools=False)
    blob = "\n".join(out)
    # The genuine prose survives, in order.
    roles = [ln for ln in out if ln.startswith("❯") or ln.startswith("●")]
    assert roles == ["❯ user", "● assistant", "● assistant"]
    assert "please rewrite snake.py" in blob
    assert "I'll recreate it now." in blob
    assert "Done." in blob
    # NONE of the tool / code / bash / chrome content leaks into chat.
    for forbidden in (
        "import curses", "import random", "def main", "#!/usr/bin/env",
        "→ Read", "← Write", "Preparing write", "$ ls", "cannot access",
        "Thought", "Build · MiniMax", "1 #!", "2 import",
    ):
        assert forbidden not in blob, f"leaked into chat: {forbidden!r}"


def test_status_bullet_and_gutter_artifacts_are_not_prose():
    """opencode's `● Tip Use /rename …` hint bullet and the `┃ ┃` doubled-gutter box artifact are
    chrome, not conversation — they must never be stored as assistant turns (they leaked into the
    live Conversation before)."""
    screen = [
        "  ┃  hello",
        "  ┃",
        "     ● Tip Use /rename to rename the current session",
        "     ┃ ┃",
        "     Hi there! How can I help you today?",
        "",
    ]
    out = ocs.parse(screen, include_tools=False)
    blob = "\n".join(out)
    assert [ln for ln in out if ln.startswith("❯") or ln.startswith("●")] == ["❯ user", "● assistant"]
    assert "Hi there! How can I help" in blob and "hello" in blob
    assert "Tip" not in blob and "rename" not in blob
    assert "┃" not in blob


def test_braille_spinner_status_is_not_prose():
    """opencode's braille working spinner (`⠋ Thinking`, `⠙ List files…`) is a live status indicator,
    never conversation — it must not be stored as an assistant turn."""
    screen = [
        "  ┃  go",
        "  ┃",
        "     ⠋ Thinking",
        "     ⠙ List files in working directory",
        "     All done.",
        "",
    ]
    out = ocs.parse(screen, include_tools=False)
    blob = "\n".join(out)
    assert "Thinking" not in blob
    assert "List files" not in blob
    assert "All done." in blob and "go" in blob


def test_read_status_filter_drops_braille_spinner():
    """The chat_history read-time status filter hides a braille spinner already stored in a .md."""
    from chat_history import store as ch
    assert ch._STATUS_LINE_RE.match("⠋ Thinking")
    assert ch._STATUS_LINE_RE.match("⠙ Writing the file")
    assert not ch._STATUS_LINE_RE.match("Thinking about the design")  # real prose survives


def test_lone_and_indented_box_bars_are_dropped():
    """A lone `┃` (the empty box's right edge) at any indentation must not become prose — two of them
    otherwise squashed into a `┃ ┃` assistant turn (seen live). Bars-only lines are turn separators."""
    screen = [
        "  ┃  ask something",
        "     ┃",          # lone indented bar (right edge)
        "  ┃ ┃",            # two bars, gutter indent
        "        ┃     ┃",  # two bars, deeper indent
        "     the real reply",
        "",
    ]
    out = ocs.parse(screen, include_tools=False)
    blob = "\n".join(out)
    assert "┃" not in blob
    assert "ask something" in blob and "the real reply" in blob
    assert [ln for ln in out if ln.startswith(("❯", "●"))] == ["❯ user", "● assistant"]


def test_assistant_reply_starting_with_a_number_is_not_dropped_as_code():
    """Audit regression: a leading line number marks ECHOED CODE only in the gutter; an assistant
    reply (indent zone) can start with a number ('42 files matched') and must survive."""
    out = "\n".join(ocs.parse(["  ┃  how many?", "  ┃", "     42 files matched your query.", ""],
                              include_tools=False))
    assert "42 files matched your query." in out
    # echoed code in the gutter (after a Write header) is still dropped
    code = "\n".join(ocs.parse(["  ┃  go", "  ┃", "     ← Write s.py", "  ┃   1 import curses", "     Done.", ""],
                               include_tools=False))
    assert "import curses" not in code and "Done." in code


def test_multiparagraph_reply_stays_one_assistant_turn():
    """Regression (live): a blank screen row between paragraphs of ONE assistant reply must be a
    paragraph break WITHIN the turn, not a turn boundary — opencode separates paragraphs with a
    blank line, and flushing on it split a single reply into one bubble per paragraph (seen live on
    the Conversation page). The whole reply must land in a SINGLE `● assistant` block, with the
    paragraph breaks preserved so `_extract_assistant_blocks` rejoins it into one message."""
    screen = [
        "  ┃  tell a story",
        "  ┃",
        "     There was once a lighthouse on a cliff who",
        "     could no longer remember why he glowed.",
        "",
        "     Then a small fishing boat slipped out of the",
        "     black, its sail torn.",
        "",
        "     And so he shines still.",
        "",
    ]
    out = ocs.parse(screen, include_tools=False)
    # Exactly ONE assistant turn (plus the user turn) — not three.
    assert [ln for ln in out if ln.startswith(("❯", "●"))] == ["❯ user", "● assistant"]
    a_idx = out.index("● assistant")
    body = "\n".join(out[a_idx + 1:]).strip()
    # All three paragraphs are in the one block, wrapped lines space-joined, paragraph breaks kept.
    assert body == (
        "There was once a lighthouse on a cliff who could no longer remember why he glowed.\n"
        "\n"
        "Then a small fishing boat slipped out of the black, its sail torn.\n"
        "\n"
        "And so he shines still."
    )
    # And downstream extraction collapses it to a SINGLE stored message (one bubble).
    from chat_history.store import _extract_assistant_blocks
    assert len(_extract_assistant_blocks(out)) == 1


def test_wide_screen_right_status_sidebar_is_stripped():
    """Regression (300-col live capture): opencode's wide-screen layout paints a right-hand status
    sidebar (session title / Context / N tokens / X% used / $Y spent / LSP) far to the right of the
    conversation column. It must NOT merge into the turns — neither a sidebar-only row nor a row that
    shares the line with real content. Replies and ordinary nested prose survive."""
    pad = " " * 79  # the conversation column is the left ~78 cols; the sidebar sits past it
    cap = [
        "  ┃" + pad + "Three-word greeting request",
        "  ┃  say hello in exactly 3 words",
        "  ┃" + pad + "Context",
        " " * 82 + "9,464 tokens",
        "     + Thought: 6ms" + " " * 60 + "1% used",
        " " * 82 + "$0.00 spent",
        "     Hello there friend",
        " " * 82 + "LSP",
        "     " + "▣  Build · MiniMax-M3 · 2.2s" + " " * 40 + "LSPs are disabled",
    ]
    blob = "\n".join(ocs.parse(cap, include_tools=False))
    assert "Hello there friend" in blob
    for leak in ("Three-word greeting request", "Context", "tokens", "% used", "spent", "LSP"):
        assert leak not in blob, f"sidebar leaked: {leak!r}"
    # ordinary nested prose (single spaces, left-aligned) is untouched
    g = "\n".join(ocs.parse(["     A reply with a normal sentence here."]))
    assert "A reply with a normal sentence here." in g


# --- (8) live-discovered: repaint-mangled CODE row must not become prose ------

_REPAINT_FIXTURE = os.path.join(
    os.path.dirname(__file__), "fixtures", "screens", "opencode_repaint_code_fragment.txt"
)


def test_repaint_mangled_code_row_does_not_leak_into_chat():
    """A code row pyte captured MID-REPAINT (gutter + line number lost) is not assistant prose.

    Cut from the live 3-stream validation run (capture 127 of 134): opencode was echoing the
    written snake.py in the ``┃`` gutter and row 46 rendered as a bare ``= snake[0]`` sitting at
    the code column with no gutter — which matched the ≥4-space ASSISTANT-prose rule and put a
    slice of the game into the Conversation as a reply.
    """
    lines = Path(_REPAINT_FIXTURE).read_text(encoding="utf-8").splitlines()
    blob = "\n".join(ocs.parse(lines, include_tools=False))
    assert "= snake[0]" not in blob
    assert "snake" not in blob or "Created snake.py" in blob


def test_repaint_fix_does_not_eat_real_prose():
    """Anti-overreach: the SAME fixture's genuine narration and story prose still survive.

    The rule keys on a gutterless line being GLUED to a numbered gutter code row, so prose —
    which opencode always closes with a blank row before the next block — is untouched.
    """
    lines = Path(_REPAINT_FIXTURE).read_text(encoding="utf-8").splitlines()
    blob = "\n".join(ocs.parse(lines, include_tools=False))
    assert "Created snake.py" in blob
    assert "The lighthouse had been abandoned for forty-seven years" in blob
    assert "never met her great-uncle Emil" in blob


def test_prose_line_before_a_NON_code_gutter_row_survives():
    """The rule requires the next gutter row to be NUMBERED CODE, not merely to have a gutter.

    A reply whose last line is immediately followed by the empty composer box (a bare ``┃``) or by
    a new user turn must stay in chat — otherwise the fix would eat the final line of every reply
    rendered against the bottom of the screen.
    """
    for follower in ("  ┃", "  ┃  and now the next question"):
        blob = "\n".join(ocs.parse(["     The final line of the reply.", follower]))
        assert "The final line of the reply." in blob, f"eaten before {follower!r}"


# --- (9) auditor rework: tool/status artifacts must never become chat turns --

def test_no_output_marker_is_never_a_chat_turn():
    """`(no output)` is a string opencode WRITES, never one a user types.

    It sits in the `┃` gutter exactly like a user message, so when its `$ <cmd>` header scrolled
    off the top of the viewport it became a chat turn of its own (found by the auditor's live
    run, 13:15). Verified here in the scrolled-off form, which is the one that leaked.
    """
    assert ocs.parse(["  ┃", "  ┃  (no output)", "  ┃", ""]) == []


def test_split_completion_chip_tail_is_never_prose():
    """opencode appends the elapsed time to its chip only when the turn ends, so `· 14.2s`
    frequently lands on its OWN row (55 duration-less chips across the validation captures).
    That orphan carries no `▣` and no `Build`, so every chip pattern slid past it and it was
    logged as prose — appended to the final story reply, and once as an entry by itself."""
    assert ocs.parse(["     · 14.2s"]) == []
    assert ocs.parse(["     ▣  Build · MiniMax-M3", "     · 931ms"]) == []
    # anti-overreach: a real sentence that merely begins with the separator glyph survives
    assert "and then she left the island" in "\n".join(
        ocs.parse(["     · and then she left the island, for good, that winter."]))


def test_a_user_prompt_under_a_bare_gutter_row_still_survives():
    """Guards a rule I measured and REJECTED: dropping a gutter run that touches the top edge.

    It looked clean (0 bad first-rows over 321 captures) but the prompt sits at OFFSET 1, under a
    bare `┃` — measuring the whole run showed it would have eaten 188 real user prompts. Pinned
    so nobody re-derives that rule from the same tempting first measurement.
    """
    out = "\n".join(ocs.parse(["  ┃", "  ┃  make a small snake game in snake.py", "  ┃", ""]))
    assert "make a small snake game in snake.py" in out


# --- (10) supervisor rework: NAMESPACED reasoning-markup tag ------------------

_THINK_FIXTURE = os.path.join(
    os.path.dirname(__file__), "fixtures", "screens", "opencode_namespaced_think_tag.txt")


@pytest.mark.parametrize("tag", [
    "</think>",        # the bare form the old literal rule covered
    "</mm:think>",     # MiniMax-M3's NAMESPACED form — the one that leaked, live run 13:44
    "<mm:think>",
    "</MM:THINK>",
    "<reasoning>",
    "</thought>",
])
def test_lone_reasoning_tag_is_never_a_chat_turn(tag):
    """Model reasoning markup on a row of its own is not a reply.

    The old rule was the bare literal `^</?think>$` — precisely the one form the live model does
    not always emit. 26 namespaced hits shipped alongside 56 bare ones in the SAME capture, and
    the namespaced ones became an assistant entry. The NAMESPACE is what varies, so the namespace
    is what is matched structurally; the local name stays anchored.
    """
    assert ocs.parse(["  ┃", f"     {tag}", "  ┃"]) == []


def test_namespaced_think_fixture_leaves_only_real_prose():
    """The supervisor's live capture: the tag goes, the narration stays."""
    lines = Path(_THINK_FIXTURE).read_text(encoding="utf-8").splitlines()
    blob = "\n".join(ocs.parse(lines))
    assert "mm:think" not in blob and "</think>" not in blob
    assert "Created snake.py" in blob


def test_prose_that_merely_mentions_thinking_survives():
    """Anti-overreach 1: a reply ABOUT thinking is a reply."""
    for line in ("     I think the second approach is the cleaner one here, on balance.",
                 "     Thinking about it more, the wrap is what breaks the parser.",
                 "     The reasoning behind that choice was mostly about latency."):
        assert line.strip() in "\n".join(ocs.parse([line]))


def test_a_tag_INLINE_in_a_sentence_does_not_eat_the_sentence():
    """Anti-overreach 2: the rule is WHOLE-LINE anchored.

    A tag quoted inside real prose is part of that prose — the model explaining its own markup
    must not cost us the sentence that explains it.
    """
    line = "     The model emits </mm:think> when it has finished reasoning about the problem."
    assert "when it has finished reasoning" in "\n".join(ocs.parse([line]))


def test_a_lone_non_reasoning_tag_is_still_prose_in_the_parser():
    """The PARSER stays anchored on reasoning names, so a reply that is a lone `<div>` survives.

    (The HARNESS leak table is deliberately broader — there a lone tag of any name should fail
    the gate loudly rather than pass silently. The two disagree on purpose.)
    """
    assert "<div>" in "\n".join(ocs.parse(["     <div>"]))


# ── opencode's TODO PANEL is drawn in the ┃ USER gutter ──────────────────────

def test_todo_panel_is_not_archived_as_a_user_turn():
    """opencode draws its todo panel INSIDE the `┃` gutter — the same gutter a typed message lives
    in — so every row was stored as words the operator typed. 26 such rows across 114 live opencode
    chats, the largest leak class for this CLI. Pinned against a REAL capture (pane 7e26816dc8da,
    2026-07-20), not typed lines: the gutter prefix and spacing are what make this reproduce."""
    from pathlib import Path
    from observatory import opencode_screen as oc
    fixture = Path(__file__).parent / "fixtures" / "screens" / "opencode_todo_panel_leak.txt"
    chat = "\n".join(oc.parse(fixture.read_text(encoding="utf-8").splitlines(), include_tools=False))
    assert "# Todos" not in chat
    assert "Create small Python game" not in chat
    assert "Delete the game file" not in chat
    assert "Done — created guess_game.py" in chat          # the REAL reply must survive


def test_the_todo_fixture_still_contains_the_panel_it_guards():
    """A guard whose input lost the defect passes for the wrong reason."""
    from pathlib import Path
    raw = (Path(__file__).parent / "fixtures" / "screens" /
           "opencode_todo_panel_leak.txt").read_text(encoding="utf-8")
    assert "# Todos" in raw and "[✓]" in raw and "┃" in raw


def test_todo_rule_does_not_eat_prose_a_person_would_type():
    """Anchored on the panel's exact shapes: the literal `# Todos` header and a bare `[mark] text`
    status row. A hand-written checklist uses `- [ ]` / `* [ ]`, and a real heading is not `# Todos`."""
    from observatory.opencode_screen import _is_todo_panel as T
    assert T("# Todos") and T("[✓] Create small Python game in sandbox") and T("[•] Delete the file")
    for keep in ("# my notes for today", "# Todos for the sprint are below", "- [ ] buy milk",
                 "* [x] done that", "[1] reference style", "[note] see below",
                 "I made a # Todos list", "[✓]"):
        assert not T(keep), f"prose eaten by the todo rule: {keep!r}"


# --- VALIDATION nro 6 (opencode), run 2026-07-26_0001 — live pane a2ce882a708c ---------------

def test_search_glyph_rows_never_become_a_turn():
    """`✱ Glob "*.py" in . (100 matches)` / `✱ Grep …` are TOOL rows opencode paints in the
    assistant indent zone. Live, the pair was archived as an assistant turn of its own —
    `✱ Glob "*.py" in . (100 matches) ✱ Grep "def main" in . (67 matches)`. They belong to the
    tool-call store; chat must not see them."""
    out = ocs.parse([
        '     ✱ Glob "*.py" in . (100 matches)',
        '     ✱ Grep "def main" in . (67 matches)',
        "     → Read cmd_test.txt",
    ])
    assert out == []


def test_search_glyph_row_does_not_eat_the_reply_around_it():
    out = ocs.parse([
        "     All sandbox-safe. Tested: bash, glob, grep, read, write, edit.",
        '     ✱ Glob "*.py" in . (100 matches)',
    ])
    assert out == ["● assistant", "All sandbox-safe. Tested: bash, glob, grep, read, write, edit.", ""]


def test_torn_completion_chip_is_chrome():
    """The chip used to be anchored on `▣ Build`, so a repaint that dropped a character inside
    the word walked past every chip rule: the live capture holds `▣  Buil · MiniMax-M3 · 7.9s`,
    and a torn `▣ …s.` fragment was archived glued onto the reply above it (`Yes.\n\n▣ s.`)."""
    assert ocs.parse(["     ▣  Buil · MiniMax-M3 · 7.9s"]) == []
    assert ocs.parse(["     ▣ s."]) == []
    assert ocs.parse(["     Yes.", "     ▣ s."]) == ["● assistant", "Yes.", ""]


def test_a_reply_that_merely_mentions_a_glyph_word_is_untouched():
    """The rules are glyph-anchored, so ordinary prose about globbing or building is prose."""
    out = ocs.parse([
        "     I used Glob to find them, then Build ran clean.",
    ])
    assert out == ["● assistant", "I used Glob to find them, then Build ran clean.", ""]


def test_command_output_that_loses_its_gutter_stays_out_of_chat():
    """Live nro 6, step 5: opencode painted the `$ ls -la` listing in the `┃` gutter for six rows
    and then stopped painting the gutter — so the tail of the listing sat in the assistant-indent
    zone and was archived as TWO chat turns of directory entries. A tool block ends at its
    boundary (blank row / bare `┃`), not at the row where a repaint dropped the gutter."""
    out = ocs.parse([
        "  ┃  $ ls -la /home/user/agent_observatory_v1/sandbox",
        "  ┃",
        "  ┃  total 256",
        "  ┃  drwxrwxr-x 22 user user  4096 Jul 26 06:26 .",
        "     drwxrwxr-x  2 user user  4096 Jul 24 22:39 .claude",
        "     -rw-rw-r--  1 user user    23 Jul 25 17:59 cmd_test.txt",
        "     …",
        "     Click to expand",
        "",
        "     All good — tested bash, glob, read, write, edit and grep.",
    ])
    assert out == ["● assistant", "All good — tested bash, glob, read, write, edit and grep.", ""]


def test_working_status_gerunds_are_chrome():
    """`~ Finding files...` / `~ Searching content...` — the three-verb list missed both, and
    `~ Finding files...` was archived as an assistant turn of its own."""
    assert ocs.parse(["     ~ Finding files...", "     ~ Searching content...",
                      "     ~ Writing command..."]) == []


def test_collapse_footer_is_chrome_on_its_own():
    assert ocs.parse(["     Click to expand"]) == []
    assert ocs.parse(["     …"]) == []


def test_prose_after_a_tool_block_still_lands():
    """The drop ends at the boundary: a reply that follows a command block is a turn."""
    out = ocs.parse([
        "  ┃  $ ls",
        "  ┃",
        "  ┃  worm.py",
        "",
        "     There is one file: worm.py.",
    ])
    assert out == ["● assistant", "There is one file: worm.py.", ""]


def test_wrapped_code_row_at_the_top_of_a_capture_is_not_a_user_turn():
    """A sweep's screen can begin in the MIDDLE of a write block: the first row is the wrapped
    tail of a code line (no line number of its own, no header above it in this capture). Live
    nro 6 archived `border_radius=4)` as a USER turn — words the operator never typed. The row
    BELOW it is a numbered code line, which is what identifies it."""
    out = ocs.parse([
        "  ┃       border_radius=4)",
        "  ┃    93         fx, fy = food",
        "  ┃    94         pygame.draw.rect(",
        "  ┃",
        "     Made lil_worm.py — arrow keys to move.",
    ])
    assert out == ["● assistant", "Made lil_worm.py — arrow keys to move.", ""]


# --- Phase 3B: the composer is not conversation ------------------------------------------------
#
# Found LIVE by the eight-CLI matrix (docs/reference/live_matrix_3b.md), reproduced on both runs:
# opencode's chat carried a user turn with NO input_seq whose text was the modified-Enter probe —
# typed, then ESC CR, so never submitted and correctly absent from ptyd's ledger. It reached the
# durable transcript through the SWEEP door. The API door's equivalent has been closed and tested
# since item 3 (`test_a_send_with_no_committed_event_records_nothing`); this door had nothing.

#: The exact frame the matrix captured, trimmed to the two boxes that matter. The SUBMITTED turn's
#: box is closed by a BLANK row and its reply follows; the COMPOSER's box is followed by opencode's
#: progress rule. Measured across all 12 real opencode frames on disk: exactly those two shapes.
_RULE_ROW = "  ╹" + "▀" * 60          # two leading spaces, as opencode really paints it
_SUBMITTED_BOX = ["  ┃", "  ┃  reply with only the token PC7781XX", "  ┃", ""]
_REPLY_AFTER = ["     + Thought: 8ms", "", "     PC7781XX", "",
                "     ▣  Build · MiniMax-M3 · 934ms", ""]

#: opencode is MULTI-PROVIDER and its footer row is `Build · <model> <provider> (<domain>)`. The
#: first fix keyed on `Build · MiniMax` / `minimax.io` and the first pin used the MiniMax frame, so
#: swapping the provider brought the defect back with every test still green. Every composer case
#: below runs against all four.
_FOOTERS = [
    "Build · MiniMax-M3 MiniMax Token Plan (minimax.io)",
    "Build · Claude-Opus-5 Anthropic Max (anthropic.com)",
    "Build · gpt-5 OpenAI (openai.com)",
    "Plan · qwen3-max Alibaba (aliyun.com)",
]


def _composer_box(footer, *, text="reply with only the token QQ4417ZZ"):
    rows = ["  ┃"] + ([f"  ┃  {text}", "  ┃"] if text else ["  ┃"])
    return rows + [f"  ┃  {footer}", _RULE_ROW]


@pytest.mark.parametrize("footer", _FOOTERS)
def test_UNSUBMITTED_composer_text_is_never_a_chat_turn(footer):
    """The defect, at the unit the live run indicted, across every provider opencode can be
    configured with. Before the fix both boxes parsed to the identical `❯ user` turn, because
    opencode draws the composer in the same `┃` gutter as a submitted message."""
    assert ocs.parse(_composer_box(footer)) == [], (
        "text the operator typed and never sent must not become a turn attributed to them")


@pytest.mark.parametrize("footer", _FOOTERS)
def test_and_the_SUBMITTED_turn_beside_it_still_survives(footer):
    """The anti-overreach half, and the reason the rule is not 'the last gutter block on screen'.
    That rule would eat a real turn whenever the composer is empty."""
    blob = "\n".join(ocs.parse(_SUBMITTED_BOX + _REPLY_AFTER + _composer_box(footer)))
    assert "PC7781XX" in blob, "the submitted turn is conversation and must stay"
    assert "QQ4417ZZ" not in blob, "the composer is not"


@pytest.mark.parametrize("footer", _FOOTERS)
def test_an_EMPTY_composer_costs_the_turn_above_it_nothing(footer):
    """The case that makes the discriminator safe rather than merely selective: with nothing typed,
    the composer's run is bars plus the footer, and the turn above it is a separate run."""
    blob = "\n".join(ocs.parse(_SUBMITTED_BOX + _REPLY_AFTER + _composer_box(footer, text="")))
    assert "PC7781XX" in blob


def test_the_discriminator_is_the_ROW_UNDER_the_run_not_the_footer_text():
    """Stated directly, because keying on the footer's TEXT is the defect this replaced.

    A composer whose footer names a provider nobody has configured here is still a composer — what
    identifies it is opencode's progress rule painted underneath. And the `.strip()` matters:
    `_CHROME_RULE_RE` is anchored `^[╹╿]` while the real row carries two leading spaces, so matching
    it raw is a silent no-op that reads exactly like a working rule."""
    unknown = ["  ┃", "  ┃  UNSENT", "  ┃", "  ┃  Build · some-model SomeVendor (example.test)",
               _RULE_ROW]
    assert ocs.parse(unknown) == [], "identified with no provider string anywhere in it"
    assert _RULE_ROW != _RULE_ROW.strip(), "the fixture really does carry the leading spaces"


def test_a_gutter_run_WITHOUT_the_footer_is_left_alone():
    """Guarding the general form, not the instance: an ordinary user block that merely happens to
    be last, with no rule row under it, must not be dropped."""
    blob = "\n".join(ocs.parse(["  ┃", "  ┃  the last thing I actually sent", "  ┃"]))
    assert "the last thing I actually sent" in blob


@pytest.mark.parametrize("footer", _FOOTERS)
def test_THE_SWEEP_DOOR_writes_no_seqless_turn_for_the_composer(footer, tmp_path, monkeypatch):
    """The end-to-end shape the live matrix measured — extractor OUTPUT through the real
    `sync_messages`, which is what actually wrote the fabricated turn.

    The parity check that caught this counted exactly this: user turns in the durable chat with
    `input_seq is None`. A turn that was really submitted carries ptyd's sequence number; one the
    sweep reconstructed from pixels cannot, because there is no ledger event behind it. So a
    seq-less user turn whose text is sitting in the composer IS the defect, stated as a number."""
    from chat_history import store
    from observatory import config

    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat_history")
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_HISTORY_ASSISTANT_SOURCES", ("opencode",))
    store._DEDUP_CACHE.clear()

    pane = {"pane_id": f"oc-{abs(hash(footer)) % 9999}", "addr": "oc1",
            "agent_kind": "opencode", "pid": 4242, "created_at": 100.0}
    chat = store.chat_for_pane(pane)["chat_id"]
    screen = _SUBMITTED_BOX + _REPLY_AFTER + _composer_box(footer)
    store.sync_messages(pane, ocs.parse(screen), source="opencode")

    turns = store.read_chat(chat)["turns_detail"]
    users = [t for t in turns if t.get("role") == "user"]
    seqless = [t for t in users if t.get("input_seq") is None]
    texts = " | ".join((t.get("text") or "") for t in users)
    assert "QQ4417ZZ" not in texts, (
        f"the composer's unsent text was written as an operator turn: {texts}")
    assert not any("QQ4417ZZ" in (t.get("text") or "") for t in seqless), seqless
    store._DEDUP_CACHE.clear()


# --- the same rule against the captures the matrix driver did NOT produce -----------------------
#
# The composer work was pinned entirely on synthetic boxes, while this file's own convention is to
# anchor on real captures ("Anchored to a real captured fixture … from a live session"). The
# fixtures under tests/fixtures/screens/ predate the matrix driver, so they are the only opencode
# evidence independent of the thing that found the bug — and they survive /tmp being cleaned.

_SCREENS = Path(__file__).parent / "fixtures" / "screens"
_OPENCODE_CAPTURES = sorted(_SCREENS.glob("opencode_*.txt"))


def test_the_opencode_capture_glob_is_not_vacuous():
    """An empty glob silently UN-RUNS the parametrized test below — the vacuous-green
    shape one layer down. The walked set must equal an independent recount of the
    fixture dir (os.walk — root-relative by construction), failing in BOTH directions."""
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    assert _SCREENS.is_dir(), f"fixture screens dir missing — the capture glob is vacuous: {_SCREENS}"
    assert_sweep_matches_recount(
        _OPENCODE_CAPTURES,
        {p for p in recount_tree_files([_SCREENS], suffixes=(".txt",), recursive=False)
         if p.name.startswith("opencode_")},
        what="the opencode fixture capture glob")


@pytest.mark.parametrize("capture", _OPENCODE_CAPTURES, ids=lambda p: p.name)
def test_the_composer_mask_costs_the_REAL_captures_nothing(capture):
    """Anti-overreach against independent evidence: the mask must not change one turn of any real
    opencode capture in the tree.

    It is a no-op on all five, and knowing WHY matters — their composers are EMPTY, so the
    bars-only and line-level chrome rules already dropped them. That is exactly why these fixtures
    cannot replace the synthetic boxes above: none of them contains unsent TEXT, so none can pin
    the fabricated turn. They pin the other direction, which the synthetic boxes cannot: that the
    rule does not eat anything real.

    WHAT THIS ONE CANNOT SEE, measured rather than assumed. Widening the rule to "any non-blank
    follower" masks 27 further rows of `opencode_todo_panel_leak.txt` and this test still passes,
    because those rows were already excluded from turns by the tool/chrome rules — masking them
    changes nothing `parse` can show. So it catches over-masking only where a real TURN would be
    lost, and no in-tree capture has that adjacency. The probe that does catch it is
    `test_the_THIRD_SHAPE_in_the_real_captures_is_left_alone`, which asserts on `_composer_rows`
    directly instead of on the parse output.

    THE ASSERTION CHANGED AND THE OLD ONE IS QUOTED RATHER THAN ERASED. It used to be
    `with_mask == without_mask` — the mask is a NO-OP on real captures — and the paragraph above
    still says why that held: the line-level chrome rules dropped the composer's footer whether the
    mask ran or not. That redundancy was not a safety margin, it was the SECOND EATER of a real
    submitted turn (`OPENCODE_CHROME_FILTERS_EAT_REAL_TURNS.md`): the same content-keyed rules that
    caught the footer also ate any turn quoting it, and they are now exempted inside a user gutter.
    So the mask is load-bearing rather than redundant, and mask-off legitimately leaks the footer
    row as a turn.

    AND THE FIRST REPLACEMENT WAS BLIND IN THE ONE DIRECTION THAT MATTERS — auditor finding,
    pass 180, quoted because the way it failed is the point. It decided whether a removed row was
    "chrome on its own terms" by calling `ocs._is_chrome(r)` at the DEFAULT `in_user_gutter=False`
    — the over-broad content-keyed predicate whose over-breadth IS the defect this commit closes.
    So every phrase just exempted inside the gutter was a phrase that guard accepted as a
    legitimate removal: make the mask eat `please check minimax.io for pricing` and it passed
    GREEN while a real submitted turn was deleted whole. A guard must not ask the predicate under
    repair for its opinion, and the old `with_mask == without_mask` was strictly stronger.

    WHAT IS ASSERTED NOW IS THE INVARIANT THAT WAS MEASURED AND THEN NOT PINNED. The shipped output
    of all five captures is byte-identical to the PRE-FIX parser — that is the fact the old
    assertion was really protecting, and `opencode_parse_golden.json` was generated from the
    parser at `f2034e7`, the commit before the fix. So the pin encodes "this fix changed no real
    capture" permanently, catches over-masking AND under-masking, and asks no predicate anything.
    The mask-only-removes check below keeps the differential's remaining value with no content rule
    in it at all."""
    lines = [l.rstrip() for l in
             capture.read_text(encoding="utf-8", errors="replace").splitlines()]
    with_mask = ocs.parse(lines)

    golden = json.loads((_SCREENS / "opencode_parse_golden.json").read_text(encoding="utf-8"))
    assert capture.name in golden, (
        f"{capture.name} has no golden — a capture cannot be added without recording what it parses "
        f"to, or this test silently stops covering it")
    assert with_mask == golden[capture.name], (
        f"{capture.name}: real-capture output moved away from the PRE-FIX parser's. Every earlier "
        f"claim that this change costs the real captures nothing is now false, and a turn may have "
        f"been eaten. Regenerate the golden ONLY with a measured reason to.")

    real = ocs._composer_rows
    try:
        ocs._composer_rows = lambda rows: [False] * len(rows)
        without_mask = ocs.parse(lines)
    finally:
        ocs._composer_rows = real
    # The mask may only ever REMOVE. Stated as a subsequence rather than a diff so there is no
    # index to get backwards — the first version read the `a` sequence at a `b` index, which turned
    # a failure into an IndexError and named the wrong row when it did fail (auditor, pass 180).
    it = iter(without_mask)
    assert all(row in it for row in with_mask), (
        f"{capture.name}: masked output is not a subsequence of unmasked — the mask ADDED or "
        f"REORDERED turns, which it can only do by moving a boundary.\n"
        f"  with_mask={with_mask!r}\n  without_mask={without_mask!r}")


def test_a_REAL_empty_composer_with_a_REAL_rule_row_is_identified():
    """The positive half on real evidence: `opencode_chat_session.txt` carries an actual composer
    box closed by an actual `╹▀▀▀…` row, captured from a live session before this driver existed.

    Asserted on `_composer_rows` rather than on `parse`, because parse cannot show it — the box is
    empty, so masking it costs nothing and the test above proves that. This is what says the
    identification works on a frame nobody synthesised."""
    lines = [l.rstrip() for l in
             (_SCREENS / "opencode_chat_session.txt").read_text(encoding="utf-8").splitlines()]
    mask = ocs._composer_rows(lines)
    masked = [lines[i] for i, m in enumerate(mask) if m]
    assert masked, "the real composer box was not identified at all"
    assert any("Build ·" in row for row in masked), masked
    assert not any("┃" in l and "Build ·" not in l and l.strip() not in ("┃",)
                   for l in masked), f"something other than the composer was masked: {masked}"


def test_the_THIRD_SHAPE_in_the_real_captures_is_left_alone():
    """The shape my "exactly two shapes, no third" sentence missed.

    `opencode_todo_panel_leak.txt` has gutter runs followed directly by `+ Thought: 844ms` — no
    blank row, no rule row. They are tool output and TODO panels drawn in the user gutter, and they
    must NOT be masked. The rule gets this right by construction (not RULE → not composer), but
    nothing asserted it and the claim that no such shape existed came from a narrower corpus."""
    lines = [l.rstrip() for l in
             (_SCREENS / "opencode_todo_panel_leak.txt").read_text(encoding="utf-8").splitlines()]
    followers = set()
    run_end = None
    for i, l in enumerate(lines):
        if l.startswith("  ┃") or ocs._BARS_ONLY_RE.match(l):
            run_end = i
        elif run_end is not None and i == run_end + 1:
            followers.add(l.strip()[:20])
            run_end = None
    assert any(f.startswith("+ Thought") for f in followers), (
        f"the fixture no longer carries the third shape: {sorted(followers)}")
    assert not any(ocs._composer_rows(lines)), "a tool/TODO gutter run was masked as a composer"


# --- a SUBMITTED turn that quotes opencode's own chrome (OPENCODE_CHROME_FILTERS_EAT_REAL_TURNS) ---

#: One sentence an operator could plausibly type for every content-keyed chrome rule. The mapping
#: is keyed on the RULE rather than listed loose, so the coverage guard below can compare it to
#: production's own set: a sixth pattern added without a sample fails there instead of silently
#: re-opening this defect on a phrase nobody thought to test.
_OPERATOR_QUOTING_CHROME = {
    "_CHROME_ASK_RE":     "should I Ask anything else before we start",
    "_CHROME_BUILD_RE":   "the Build · MiniMax banner confused me",
    "_CHROME_MINIMAX_RE": "please check minimax.io for pricing",
    "_CHROME_CTRLP_RE":   "how do I use ctrl+p commands here",
    "_CHROME_COST_RE":    "it printed 7.9K (1%) · in the log",
}


def test_the_content_keyed_chrome_set_is_COVERED_by_this_file():
    """DERIVE THE SCOPE, DO NOT NAME IT. The filed report listed two patterns — `minimax.io` and
    `Build · MiniMax` — and the defect was in five. Pinning production's own tuple means the next
    content-keyed rule cannot be added without either an exemption sample or a failing test."""
    named = {getattr(ocs, n) for n in _OPERATOR_QUOTING_CHROME}
    assert named == set(ocs._CONTENT_KEYED_CHROME), (
        "the content-keyed chrome set changed; add the new rule's operator sentence above")
    for name, sentence in _OPERATOR_QUOTING_CHROME.items():
        assert getattr(ocs, name).search(sentence), f"{name}'s sample no longer matches it"


@pytest.mark.parametrize("name", sorted(_OPERATOR_QUOTING_CHROME))
def test_a_SUBMITTED_turn_that_quotes_chrome_is_not_eaten(name):
    """THE DELETION DIRECTION, which this card ranks above fabrication: a dropped submission leaves
    no trace that anything was ever there, while a leaked one is visible and removable.

    The box here is blank-closed — a SUBMITTED turn by this module's own discriminator — and its
    text merely mentions a phrase opencode also paints in its footer. Before the fix each of these
    parsed to `[]`: the turn vanished whole, seq and all."""
    sentence = _OPERATOR_QUOTING_CHROME[name]
    got = ocs.parse(["  ┃", f"  ┃  {sentence}", "  ┃", ""])
    assert got and got[0] == "❯ user", f"{name} ate a submitted turn: {got!r}"
    assert sentence in got[1], f"{name} mangled the operator's words: {got!r}"


@pytest.mark.parametrize("footer", _FOOTERS)
def test_and_the_COMPOSER_is_still_dropped_when_its_text_quotes_chrome(footer):
    """The anti-overreach half. The exemption is positional, so it must not reach the composer's
    own box — which is identified by the rule row under it, not by the words inside it."""
    assert ocs.parse(_composer_box(footer, text="please check minimax.io for pricing")) == [], (
        "the exemption leaked into the composer, which is not conversation")


def test_the_provider_FALLBACK_still_fires_when_the_run_is_not_blank_closed():
    """TWO mechanisms dropped these turns and the filed report saw one, because a control that
    disables a single cause cannot distinguish "not the only cause" from "not a cause".

    `_composer_rows` also masked any run containing the provider footer, blank-closed or not. That
    condition is now restricted to runs that are NOT blank-closed — a submitted turn's run always
    is, by this function's own invariant — and this pins that the restriction did not delete the
    fallback, which exists for a composer whose rule row is off screen."""
    off_screen = ["  ┃", "  ┃  Build · MiniMax-M3 MiniMax Token Plan (minimax.io)"]
    assert all(ocs._composer_rows(off_screen)), "the off-screen-rule fallback stopped working"
    submitted = ["  ┃", "  ┃  please check minimax.io for pricing", "  ┃", ""]
    assert not any(ocs._composer_rows(submitted)), (
        "a blank-closed run is a SUBMITTED turn and the composer fallback must not claim it")


def test_the_golden_covers_EXACTLY_the_captures_that_exist():
    """Both drift directions, because a golden pins nothing it does not name.

    A capture added without a golden entry is silently uncovered; a golden entry left behind by a
    deleted capture pins nothing and reads as coverage. Set equality catches both, and it derives
    the expected keys from the same glob the parametrization uses rather than restating them."""
    golden = json.loads((_SCREENS / "opencode_parse_golden.json").read_text(encoding="utf-8"))
    assert set(golden) == {p.name for p in _OPENCODE_CAPTURES}, (
        "the golden and the captures on disk have drifted apart")


# --------------------------------------------------- 54cf367's "3 captures FAIL", re-derived as 2

def _gutter_runs(rows):
    """The contiguous gutter runs of a capture, formed exactly as `_composer_rows` forms them —
    same two regexes, same sidebar strip, same close-on-any-other-row."""
    runs, run = [], []
    for idx, raw in enumerate(rows):
        line = ocs._strip_right_sidebar(raw.rstrip())
        if ocs._USER_GUTTER_RE.match(line) or ocs._BARS_ONLY_RE.match(line):
            run.append(idx)
        elif run:
            runs.append(run)
            run = []
    if run:
        runs.append(run)
    return runs


def _parse_with_mask(rows, masked_indices, monkeypatch):
    monkeypatch.setattr(ocs, "_composer_rows",
                        lambda rs: [i in masked_indices for i in range(len(rs))])
    try:
        return ocs.parse(list(rows))
    finally:
        monkeypatch.undo()


def test_over_masking_every_gutter_run_moves_exactly_TWO_captures_off_the_golden(monkeypatch):
    """AMENDING A NUMBER IN THE PERMANENT RECORD. `54cf367`'s commit message reports its probe as
    "over-mask every gutter run -> 3 captures fail on the golden, naming it". The number is 2, and
    no reading of that sentence produces 3 — the auditor of that pass could not reproduce it under
    five readings (they measured 2, 2, 5, 5, 0) and neither can this. The guard itself is sound;
    only the count is wrong, and an unreproducible number in a commit message is exactly what this
    campaign exists to retire. So the probe is pinned here as a test instead of left as prose.

    THE MEASUREMENT. Mask every gutter run of every capture — the maximal over-mask that is still
    "every gutter run" — and compare each parse to the pre-fix golden. Two captures move:
    `opencode_chat_session.txt` and `opencode_session.txt`. The other three are invariant, for the
    reason `test_the_composer_mask_costs_the_REAL_captures_nothing` already states: masking rows
    the tool/chrome rules had already excluded from turns changes nothing `parse` can show.

    5 (the auditor's other answer) comes from masking EVERY ROW rather than every gutter run,
    which is a different probe: it deletes rows the gutter never contained."""
    moved = []
    for capture in _OPENCODE_CAPTURES:
        rows = [l.rstrip() for l in capture.read_text(encoding="utf-8", errors="replace").splitlines()]
        every = {i for run in _gutter_runs(rows) for i in run}
        assert every, f"{capture.name} has no gutter run at all — the probe would be vacuous here"
        golden = json.loads((_SCREENS / "opencode_parse_golden.json").read_text(encoding="utf-8"))
        if _parse_with_mask(rows, every, monkeypatch) != golden[capture.name]:
            moved.append(capture.name)
    assert moved == ["opencode_chat_session.txt", "opencode_session.txt"], (
        f"the over-mask probe moved {len(moved)} captures off the golden, not 2: {moved}")


def test_no_masking_of_gutter_runs_can_make_a_THIRD_capture_fail(monkeypatch):
    """THE REASON THE AMENDMENT IS A CORRECTION AND NOT A SECOND READING. Nine hand-readings all
    returning 0, 2 or 5 is a survey; it cannot say 3 is unreachable. This can: every subset of
    every capture's gutter runs is masked in turn — 8, 2, 2, 32 and 32 maskings, the complete
    space at run granularity, which is the granularity the claim is stated in — and three of the
    five captures leave the golden under NONE of them.

    So the count for any reading of "over-mask every gutter run" is bounded above by 2, and 3
    requires masking rows outside the gutter, which that sentence does not describe."""
    golden = json.loads((_SCREENS / "opencode_parse_golden.json").read_text(encoding="utf-8"))
    can_fail = []
    for capture in _OPENCODE_CAPTURES:
        rows = [l.rstrip() for l in capture.read_text(encoding="utf-8", errors="replace").splitlines()]
        runs = _gutter_runs(rows)
        assert len(runs) <= 8, (
            f"{capture.name} now has {len(runs)} gutter runs — 2**{len(runs)} maskings is no longer "
            "a cheap exhaustive space; re-state the bound rather than letting this run for minutes")
        for bits in range(1 << len(runs)):
            chosen = {i for r, run in enumerate(runs) if bits >> r & 1 for i in run}
            if _parse_with_mask(rows, chosen, monkeypatch) != golden[capture.name]:
                can_fail.append(capture.name)
                break
    assert can_fail == ["opencode_chat_session.txt", "opencode_session.txt"], (
        f"the captures that CAN fail under some gutter masking changed: {can_fail}")


# --------------------------------------- the chrome-filter guard: provenance, circularity, a SIXTH

_REPO_ROOT = Path(__file__).resolve().parents[2]
#: The commit the golden was generated from — f5ed37a's PARENT, i.e. the parser as it stood before
#: the chrome-filter fix. Named here once so the two facts below are checked against the same hash.
_PRE_FIX_COMMIT = "f2034e7"


def _git(*args):
    return subprocess.run(["git", "-C", str(_REPO_ROOT), *args],
                          capture_output=True, text=True, timeout=60, encoding="utf-8")


_HAS_HISTORY = (shutil.which("git") is not None
                and _git("cat-file", "-e", f"{_PRE_FIX_COMMIT}^{{commit}}").returncode == 0)


@pytest.mark.skipif(not _HAS_HISTORY,
                    reason=f"needs git and the {_PRE_FIX_COMMIT} object (absent in an export)")
def test_the_golden_is_still_the_PRE_FIX_parsers_own_bytes():
    """THE GOLDEN'S PROVENANCE, WHICH WAS A CLAIM NOTHING RE-CHECKED.

    54cf367 pins the five real captures against `opencode_parse_golden.json` and says the file was
    generated from the parser at f2034e7 — the commit BEFORE f5ed37a's fix — so the pin encodes
    "this fix changed no real capture". That is a fact about how a file was MADE, and from inside
    the suite a golden regenerated later from the CURRENT parser looks exactly the same: the pin
    would then compare the fix against itself and pass forever, which is the circularity this whole
    area was repaired from once already.

    So the pre-fix parser is fetched out of git and RUN. It is self-contained at that commit
    (`import re`, `from typing import List`), it is loaded under its own module name so it cannot
    shadow the shipped one, and f2034e7 is asserted to be f5ed37a's parent rather than trusted to
    be — a golden generated from any other commit would not carry the meaning the pin claims."""
    assert _git("rev-parse", _PRE_FIX_COMMIT).stdout.strip() == \
        _git("rev-parse", "f5ed37a^").stdout.strip(), (
            f"{_PRE_FIX_COMMIT} is no longer the commit the fix was applied to; the golden's "
            "provenance claim means something else now")

    src = _git("show", f"{_PRE_FIX_COMMIT}:agent_observatory/observatory/opencode_screen.py")
    assert src.returncode == 0 and src.stdout, src.stderr
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "opencode_screen_prefix.py"
        path.write_text(src.stdout, encoding="utf-8")
        spec = importlib.util.spec_from_file_location("opencode_screen_prefix", path)
        prefix = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(prefix)

        golden = json.loads((_SCREENS / "opencode_parse_golden.json").read_text(encoding="utf-8"))
        assert set(golden) == {p.name for p in _OPENCODE_CAPTURES}
        for capture in _OPENCODE_CAPTURES:
            lines = [l.rstrip() for l in
                     capture.read_text(encoding="utf-8", errors="replace").splitlines()]
            assert prefix.parse(lines) == golden[capture.name], (
                f"{capture.name}: the golden is no longer what the PRE-FIX parser produces, so it "
                f"no longer pins 'the fix changed no real capture'")


def test_the_golden_guard_ASKS_NO_PREDICATE_UNDER_REPAIR():
    """THE CIRCULARITY THAT SHIPPED ONCE, PINNED SO IT CANNOT COME BACK.

    The first guard written for the eaten-turn fix decided whether a removed row was "chrome on
    its own terms" by calling `_is_chrome(r)` at the default `in_user_gutter=False` — the very
    over-broad predicate f5ed37a exists to narrow. It passed GREEN with a real submitted turn
    deleted whole, because every phrase the fix had just exempted inside the gutter was a phrase
    the guard accepted as a legitimate removal.

    A guard may not ask the code under repair for its opinion. So this checks the shipped guard's
    own source — not the 1,000-line file — for a REFERENCE to either predicate.

    AND IT IS AN AST WALK RATHER THAN A SUBSTRING, WHICH THE FIRST VERSION LEARNED THE HARD WAY.
    `_is_chrome` appears in that test's DOCSTRING, where it recounts the circular guard it
    replaced — so a substring check reported the repaired test as circular. This card has been
    paid for the mirror image of that twice (a field name surviving in a comment satisfying a
    source check), and prose is not code in either direction. Names and attributes are the only
    nodes examined, so no comment and no string can be one."""
    tree = ast.parse(textwrap.dedent(
        inspect.getsource(test_the_composer_mask_costs_the_REAL_captures_nothing)))
    referenced = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    referenced |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert referenced, "the AST walk found no references at all — the scan is vacuous"
    for predicate in ("_is_chrome", "_CONTENT_KEYED_CHROME"):
        assert predicate not in referenced, (
            f"the golden guard consults {predicate}, the predicate under repair — that is the "
            "circular shape 54cf367 was written to remove")
    assert "golden" in referenced, "the guard no longer consults the golden at all"


def test_a_SIXTH_content_keyed_pattern_INHERITS_the_gutter_exemption(monkeypatch):
    """WHY THE RULES WERE GROUPED INTO `_CONTENT_KEYED_CHROME` INSTEAD OF EXEMPTED ONE BY ONE.

    The filed report named two patterns; the defect was in five. If the exemption were a list of
    phrases at the call site, the sixth content-keyed rule anyone adds would arrive UNEXEMPTED and
    silently re-open the defect on a phrase nobody thought to test. Grouping makes the exemption
    derive from the KIND of rule, so inheritance is structural.

    Probed in BOTH directions with a synthetic sixth rule, through `parse` rather than through any
    predicate:

      * inside the gutter, a SUBMITTED turn quoting the new phrase survives whole — inherited,
        with no edit anywhere near the exemption;
      * outside the gutter the new rule still does its job: the chrome row that leaks into the
        assistant turn without it is gone with it. An exemption that swallowed the rule entirely
        would pass the first assertion and be useless;
      * and the composer's own box quoting the phrase is still dropped, because the exemption is
        positional and must not reach it.
    """
    sixth = re.compile(r"zzquux sync")
    assert not any(rx.search("the zzquux sync chip") for rx in ocs._CONTENT_KEYED_CHROME), (
        "the synthetic phrase collides with a real rule; pick another")

    reply = ["  ┃", "  ┃  hello there", "  ┃", "",
             "     hi from opencode", "     zzquux sync 42%", ""]
    assert "zzquux sync 42%" in ocs.parse(reply)[-2], (
        "premise: without the sixth rule the chrome row leaks into the assistant turn")

    monkeypatch.setattr(ocs, "_CONTENT_KEYED_CHROME", ocs._CONTENT_KEYED_CHROME + (sixth,))

    submitted = ocs.parse(["  ┃", "  ┃  the zzquux sync chip keeps flashing", "  ┃", ""])
    assert submitted[:2] == ["❯ user", "the zzquux sync chip keeps flashing"], (
        f"a sixth content-keyed rule ate a submitted turn: {submitted!r} — the exemption did not "
        "inherit, and this defect is open again")
    assert "zzquux sync" not in ocs.parse(reply)[-2], (
        "the sixth rule stopped filtering chrome outside the gutter — an exemption that disarms "
        "the rule everywhere would pass the assertion above and protect nothing")
    assert ocs.parse(_composer_box("Build · MiniMax-M3 MiniMax Token Plan (minimax.io)",
                                   text="the zzquux sync chip keeps flashing")) == [], (
        "the exemption leaked into the composer's own box")


def test_a_SIXTH_pattern_CANNOT_be_added_without_a_coverage_sample(monkeypatch):
    """The other half of the same property: inheritance must not be silent. `_OPERATOR_QUOTING_CHROME`
    is compared to production's own tuple by `test_the_content_keyed_chrome_set_is_COVERED_by_this_file`,
    so a sixth rule added without an operator sentence fails there. Asserted by running that
    comparison under the synthetic sixth rather than by describing it."""
    monkeypatch.setattr(ocs, "_CONTENT_KEYED_CHROME",
                        ocs._CONTENT_KEYED_CHROME + (re.compile(r"zzquux sync"),))
    named = {getattr(ocs, n) for n in _OPERATOR_QUOTING_CHROME}
    assert named != set(ocs._CONTENT_KEYED_CHROME), (
        "a sixth content-keyed rule did NOT trip the coverage guard — new rules can be added "
        "without a sample, which is how this defect was under-reported as two patterns")
