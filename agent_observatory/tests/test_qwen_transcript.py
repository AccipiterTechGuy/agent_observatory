"""Qwen terminal parser: clean turns, no native Qwen history dependency."""
from __future__ import annotations

from pathlib import Path

import pytest

from observatory import qwen_transcript as q
from observatory import transcript


_COMPLETE = """\
  QWEN
  >_ Qwen Code (v0.18.3)
  Standard API Key | [ModelStudio Standard] qwen3.6-plus
  ~
  Tips: Add a QWEN.md file to give Qwen Code persistent project context.
  You are running Qwen Code in your home directory.
  ● Successfully configured Standard API Key.
  > hi
  Thought for 0s
  ✦ Hi! How can I help you today?
  > Type your message or @path/to/file
  ? for shortcuts                                      2.3% context used
  YOLO mode (shift + tab to cycle)
""".splitlines()

_WHOLE_CANVAS_REPAINTS = (
    Path(__file__).parent / "fixtures" / "qwen" / "whole_canvas_repaints.txt"
)


def test_completed_screen_is_clean_conversation():
    assert q.parse(_COMPLETE, include_tools=False) == [
        "❯ user", "hi", "",
        "● assistant", "Hi! How can I help you today?", "",
    ]


def test_whole_canvas_repaints_reduce_to_exactly_two_turn_pairs():
    """A stripped ring is screen history: compatible full-canvas paints are one snapshot."""
    out = q.parse(_WHOLE_CANVAS_REPAINTS.read_text(encoding="utf-8").splitlines())
    assert out == [
        "❯ user", "synthetic hello", "",
        "● assistant", "Synthetic hello reply.", "",
        "❯ user", "tell a synthetic lighthouse story", "",
        "● assistant", "The synthetic lighthouse stood above a painted harbor.",
        "Its measured beam crossed the water once, then returned exactly on schedule.", "",
    ]


def test_qwen_chrome_and_thoughts_are_removed():
    text = "\n".join(q.parse(_COMPLETE, include_tools=True))
    for noise in ("Qwen Code", "Standard API Key", "Tips:", "Thought for",
                  "Type your message", "context used", "Successfully configured"):
        assert noise not in text


def test_workspace_footer_is_removed_from_reply():
    out = q.parse([
        "> hi",
        "◆ Hello.",
        "➜ workspace · git:(train/x) · MiniMax-M3 high",
        "YOLO mode (shift + tab to cycle)",
    ], include_tools=False)
    assert out == ["❯ user", "hi", "", "● assistant", "Hello.", ""]


def test_streaming_reply_is_offered_while_it_is_still_growing():
    """REVERSED by validation nro 5 / AU rework #3 (was: a streaming reply must not be emitted
    until the idle footer returns). Waiting for completion meant a long reply reached the store
    only at the END — and by then ptyd's 2 MB ring had rolled past its `◆` marker, so the turn was
    never stored at all (three live panes, ~20 k-char stories). qwen's store is the
    replace-on-grow + overlap-merge lane now (the claude/nro-1 and codex/nro-4 flip), so the
    parser hands over the turn as it grows and the store keeps ONE section."""
    working = [
        "> write a long answer",
        "Thought for 2s",
        "✦ This is only the first streamed fragment",
        "still generating...",
    ]
    assert q.parse(working, include_tools=False) == [
        "❯ user", "write a long answer", "",
        "● assistant", "This is only the first streamed fragment", "still generating...", "",
    ]


def test_busy_placeholder_is_not_completion_and_repaints_collapse():
    strip = [
        "> tell me a story",
        "◆ A partial beginning",
        "◆ A partial beginning with another streamed repaint",
        "*   Type your message or @path/to/file",
        "Enter to steer · Ctrl+Q to queue",
        "> tell me a story",
        "◆ A partial beginning that is longer",
        "⠸ Distracting you with this phrase (8s · esc to cancel)",
        "*   Type your message or @path/to/file",
        "Enter to steer · Ctrl+Q to queue",
    ]
    # The growth lane (rework #3): the turn is offered while it streams, collapsed to ONE block —
    # the LONGEST render of the three repaints — and the store replaces on grow.
    assert q.parse(strip, include_tools=False) == [
        "❯ user", "tell me a story", "",
        "● assistant", "A partial beginning with another streamed repaint", "",
    ]

    strip += [
        "> tell me a story",
        "◆ A complete beginning that reaches the ending.",
        "*   Type your message or @path/to/file",
        "YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(strip, include_tools=False)
    # This fixture's last render DIVERGES from the partials at the second word — a shape a real
    # stream never produces (a stream only ever extends). The parser must not force-replace on a
    # same-position candidate that shares no text with the stored one (the card's own 3b rule), so
    # it offers both and the store's gates decide. What it MUST still do is collapse the three
    # partial repaints into one block: 2 assistant blocks here, never 4.
    assert out.count("● assistant") == 2, out
    assert "A complete beginning that reaches the ending." in out
    assert out.count("A partial beginning with another streamed repaint") == 1


def test_tool_panel_and_file_body_do_not_continue_assistant_prose():
    strip = [
        "> make snake.py",
        "◆ I'll create the game now.",
        "✓  WriteFile Writing to snake.py",
        '"""Tiny terminal Snake game using curses.',
        "from collections import deque",
        "◆ Created snake.py and verified that it compiles.",
        "YOLO mode (shift + tab to cycle)",
    ]
    text = "\n".join(q.parse(strip, include_tools=False))
    assert "Created snake.py" in text
    assert "from collections" not in text
    assert "Tiny terminal Snake" not in text


def test_completed_reply_survives_when_strip_rolled_out_user_marker():
    out = q.parse([
        "◆ The complete story remains after the prompt rolled out.",
        "*   Type your message or @path/to/file",
        "YOLO mode (shift + tab to cycle)",
    ], include_tools=False)
    assert out == [
        "● assistant", "The complete story remains after the prompt rolled out.", "",
    ]
    # …and a still-streaming orphan is offered too (rework #3): its user marker AND its
    # completion are both out of reach, and the store's merge is what assembles the turn.
    assert q.parse([
        "◆ This orphan is still streaming",
        "Enter to steer · Ctrl+Q to queue",
    ], include_tools=False) == ["● assistant", "This orphan is still streaming", ""]


def test_older_reply_is_complete_when_a_later_user_turn_exists():
    working_second_turn = [
        "> hi",
        "✦ Hello.",
        "> Reply with QWEN_E2E_123",
        "Thought for 1s",
        "✦ QWEN_E2E_123",
    ]
    out = q.parse(working_second_turn, include_tools=False)
    assert out == [
        "❯ user", "hi", "",
        "● assistant", "Hello.", "",
        "❯ user", "Reply with QWEN_E2E_123", "",
        "● assistant", "QWEN_E2E_123", "",      # offered while growing (rework #3)
    ]
    assert out.count("Reply with QWEN_E2E_123") == 1


def test_empty_startup_has_no_false_turns():
    assert q.parse([
        "QWEN",
        ">_ Qwen Code (v0.18.3)",
        "Tips: Type / for commands",
        "> Type your message or @path/to/file",
    ], include_tools=False) == []


def test_module_is_pure_terminal_parser():
    src = __import__("inspect").getsource(q)
    assert "open(" not in src
    assert "read_text(" not in src and "read_bytes(" not in src


def test_qwen_mainthread_process_is_detected_from_cmdline(monkeypatch):
    monkeypatch.setattr(transcript, "_descendants", lambda pid: [])
    monkeypatch.setattr(transcript, "_proc_comm", lambda pid: "MainThread")
    monkeypatch.setattr(
        transcript, "_proc_cmdline",
        lambda pid: str(Path.home() / ".nvm" / "versions" / "node" / "v24" / "bin" / "node") + " "
                    + str(Path.home() / ".nvm" / "versions" / "node" / "v24" / "lib" / "node_modules"
                          / "@qwen-code" / "qwen-code" / "cli.js") + " --yolo")
    assert transcript._agent_process(1234) == (1234, "qwen")


def test_session_log_routes_qwen_past_generic_yolo_startup_match(monkeypatch):
    import asyncio
    import importlib
    import pytest

    httpx = pytest.importorskip("httpx")
    appmod = importlib.import_module("app")
    screen = "\n".join(_COMPLETE)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ASSISTANT_ENABLED", False)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda addr: 1234)
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"pane_id": "Q1", "addr": "Q1", "command": "qwen"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (pid, "qwen"))

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/api/session_log/Q1?tools=0")

    response = asyncio.run(_go())
    assert response.status_code == 200
    assert response.json()["source"] == "qwen"
    assert response.json()["lines"] == [
        "❯ user", "hi", "", "● assistant", "Hi! How can I help you today?", "",
    ]


def test_ask_user_question_dialog_never_reaches_chat():
    """A tool call BLOCKED on the user wears a `?` glyph, and its menu must not become chat.

    Verbatim from the live run 5 code probe (pane 28acbbe2b585, 2026-07-20). `_TOOL_RE` only knew
    the running/done glyphs (⊶ ✓), so `?  AskUserQuestion ...` was not recognised as a tool panel,
    never flushed the narration buffer, and the whole dialog — its title, its question and its
    option rows — continued the assistant turn straight into chat_history.
    """
    lines = [
        "  ◆ Plan",
        "",
        "     - Structure: Keep game-state logic separated from rendering.",
        "",
        "    I’ll implement snake.py, add focused logic tests, and run the project’s checks.",
        "   ?  AskUserQuestion Ask user 1 question ←",
        "",
        "   Game style",
        "",
        "   Should I proceed with the Tkinter desktop version, or use Pygame instead?",
        "",
        "   ❯ 1. Tkinter desktop (Recommended)",
        "     2. Pygame",
        "     3. Type something...",
        "",
        "  ◆ Implemented a small Tkinter Snake game.",
        "",
        "  YOLO mode (shift + tab to cycle)",
    ]
    blob = "\n".join(q.parse(lines))
    assert "Implemented a small Tkinter Snake game." in blob      # the COMPLETED reply survives
    for chrome in ("AskUserQuestion", "Game style", "Pygame instead?",
                   "Tkinter desktop (Recommended)", "Type something..."):
        assert chrome not in blob, f"dialog chrome leaked into chat: {chrome!r}"


def test_question_mark_prose_is_not_mistaken_for_a_tool_row():
    """The `?` tool glyph is load-bearing only together with the CamelCase tool name; a reply that
    merely opens a line with a question mark must still be ordinary prose."""
    lines = [
        "  ◆ Here is what I found.",
        "",
        "    ? maybe we should check the logs first",
        "    ? Are you sure about that decision",
        "",
        "  YOLO mode (shift + tab to cycle)",
    ]
    blob = "\n".join(q.parse(lines))
    assert "maybe we should check the logs first" in blob
    assert "Are you sure about that decision" in blob


def test_dialog_option_is_not_archived_as_a_user_turn():
    """The menu's highlighted option wears `❯` — the SAME glyph as a submitted user turn.

    Live 2026-07-20 run 5 archived `1. Tkinter desktop (Recommended)` into chat_history as a USER
    message. Nobody typed it: it is the dialog's own option row. Fabricating a user turn is worse
    than dropping chrome, because the record then misattributes words to the person.
    """
    lines = [
        "❯ make a small snake game in snake.py",
        "  ◆ Plan",
        "   ?  AskUserQuestion Ask user 1 question ←",
        "   ❯ 1. Tkinter desktop (Recommended)",
        "     2. Pygame",
        "  ◆ Implemented a small Tkinter Snake game.",
        "  YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(lines)
    users = [out[i + 1] for i, ln in enumerate(out) if ln == "❯ user" and i + 1 < len(out)]
    assert users == ["make a small snake game in snake.py"], users
    assert "Tkinter desktop (Recommended)" not in "\n".join(out)


def test_a_real_numbered_user_message_still_survives():
    """The suppression needs BOTH signals — inside a dialog AND the option shape. A user who really
    types a numbered line, outside any dialog, must still get a turn."""
    lines = [
        "❯ 1. refactor the parser first",
        "  ◆ Sure, starting with the parser.",
        "  YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(lines)
    assert "1. refactor the parser first" in "\n".join(out)


# --- VALIDATION nro 5 (qwen), run 2026-07-25_0006 — live pane 9905c8d73f39 ------------------
#
# Both pins below are LIVE failures of the card's protocol, reproduced verbatim from that pane's
# strip. They are qwen-lane parser defects: nothing outside observatory/qwen_transcript.py moves.


def test_same_text_user_turns_each_keep_their_own_reply():
    """The card's step-2 pin: `hi` sent TWICE is two GENUINE turns, so the strip holds two
    (user, reply) pairs whose user text is identical.

    Live failure (pane 9905c8d73f39, 23:47/23:49): the repaint-collapse keyed its ``best`` dict on
    the USER TEXT, so the second submission overwrote the first key and its reply
    ("you working on?") never reached chat_history — the .md held 2 user sections and ONE
    assistant section. Same text is not the same turn; only a repaint is."""
    strip = [
        "> hi",
        "◆ you today?",
        "YOLO mode (shift + tab to cycle)",
        "> hi",
        "◆ you working on?",
        "YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(strip, include_tools=False)
    assert out == [
        "❯ user", "hi", "",
        "● assistant", "you today?", "",
        "❯ user", "hi", "",
        "● assistant", "you working on?", "",
    ], out


def test_repaint_of_the_same_turn_still_collapses():
    """Anti-over-reach for the pin above: a growing REPAINT of one turn (same user text, the
    reply a prefix of the next frame) is still ONE turn keeping the longest frame."""
    strip = [
        "> tell me a story",
        "◆ Once upon a",
        "YOLO mode (shift + tab to cycle)",
        "> tell me a story",
        "◆ Once upon a time there was an ending.",
        "YOLO mode (shift + tab to cycle)",
    ]
    assert q.parse(strip, include_tools=False) == [
        "❯ user", "tell me a story", "",
        "● assistant", "Once upon a time there was an ending.", "",
    ]


def test_ansi_remnant_row_cannot_defeat_the_reply_dewrap():
    """The card's step-3 pin: ONE story section, byte-stable across sweeps.

    Live failure (pane 9905c8d73f39, 23:52:49 + 23:52:58): ptyd's strip render left the BODY of a
    colour escape on qwen's separator row (``58;74m────…``), so ``_wrap_barrier`` no longer saw a
    border — the row counted as the widest PROSE line and inflated ``prose_w`` above the reply's
    wrap column, which silently switched the shared de-wrap off. The same story was therefore
    stored twice: once rejoined, once still wrapped (identical char count, different newlines).
    The remnant must be invisible to the wrap decision."""
    wrapped_head = "    It all started on Dhara-7 with a bad game of"
    wrapped_tail = "Bones and a debt I could not pay."
    remnant_border = "58;74m" + "─" * 300
    strip = [
        "> tell a long story",
        "  ◆ Here's a tale:",
        wrapped_head,
        wrapped_tail,
        remnant_border,
        "  YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(strip, include_tools=False)
    body = "\n".join(out[out.index("● assistant") + 1:]).strip()
    assert body == "Here's a tale:\nIt all started on Dhara-7 with a bad game of Bones and a debt I could not pay.", body
    assert "58;74m" not in "\n".join(out)


# --- rework #1 (AU pass 1, run 2026-07-25_0006) ----------------------------------------------


def test_numbered_code_gutter_never_reaches_chat():
    """AU FINDING 1, verbatim from live pane f4fdee4c733e (strip rows 9586/9600, stored at
    chat_20260726_002225_425e3b1d.md:221): a fenced code block INSIDE a reply renders as
    qwen's numbered-gutter rows, and the whole row landed in the conversation —
    ``1 python3 /home/user/agent_observatory_v1/sandbox/tiny_worm_turtle.py``. The goal forbids
    numbered code gutters in chat (and the code body belongs out of the conversation file), so the
    prose either side must survive and the gutter rows must not."""
    strip = [
        "> make a small python worm game",
        "  ◆ Created /home/user/agent_observatory_v1/sandbox/tiny_worm_turtle.py — a 24×18 grid.",
        "",
        "     1 python3 /home/user/agent_observatory_v1/sandbox/tiny_worm_turtle.py",
        "",
        "    Heads up: I couldn't visually verify it from here.",
        "  YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(strip, include_tools=False)
    text = "\n".join(out)
    assert "python3 /home/user/agent_observatory_v1/sandbox/tiny_worm_turtle.py" not in text
    assert "Created /home/user/agent_observatory_v1/sandbox/tiny_worm_turtle.py" in text
    assert "Heads up: I couldn't visually verify it from here." in text


def test_multi_line_gutter_block_is_dropped_whole():
    """A real code block: consecutive gutter numbers (blank source lines render as the bare
    number). Every row goes, the prose around it stays."""
    strip = [
        "> show me the loop",
        "  ◆ Here it is:",
        "     1 def main():",
        "     2     while True:",
        "     3",
        "     4         step()",
        "    That is the whole loop.",
        "  YOLO mode (shift + tab to cycle)",
    ]
    text = "\n".join(q.parse(strip, include_tools=False))
    assert "def main():" not in text and "step()" not in text
    assert "Here it is:" in text and "That is the whole loop." in text


def test_gutter_rule_cannot_eat_prose_that_starts_with_a_number():
    """Anti-over-reach (the qwen_code_history discipline: a rule that starts a run on a bare
    number eventually eats something that is not code). A run must START at 1 and then INCREASE,
    so a year, a count, or a numbered list item stays prose."""
    strip = [
        "> tell me about it",
        "  ◆ Two facts:",
        "    1987 was the year the mill closed.",
        "    3 of the 5 looms were sold.",
        "    12 people stayed.",
        "  YOLO mode (shift + tab to cycle)",
    ]
    text = "\n".join(q.parse(strip, include_tools=False))
    for line in ("1987 was the year the mill closed.", "3 of the 5 looms were sold.",
                 "12 people stayed."):
        assert line in text, line


def test_failed_tool_frame_is_chrome_not_prose():
    """The ``x`` frame's ARGS JSON and its reason text are a TOOL PANEL — they must never continue
    the assistant's narration (live: the rejected WriteFile carried a 4 kB JSON blob)."""
    strip = [
        "> make a worm game",
        "  ◆ Writing it now.",
        '   x  WriteFile {"file_path":"/home/user/x/tiny_worm.py","content":"#!/usr/bin/env ',
        "      python3\\n\\nimport turtle",
        "      File /home/user/x/tiny_worm.py has not been read in this session. Use the read_file",
        "      tool first before overwriting it.",
        "  YOLO mode (shift + tab to cycle)",
    ]
    text = "\n".join(q.parse(strip, include_tools=False))
    assert "file_path" not in text and "import turtle" not in text
    assert "has not been read in this session" not in text
    # …and the panel must not swallow a reply that follows it either
    strip2 = strip[:-1] + ["  ◆ Let me read it first.", "  YOLO mode (shift + tab to cycle)"]
    text2 = "\n".join(q.parse(strip2, include_tools=False))
    assert "Let me read it first." in text2
    assert "file_path" not in text2 and "has not been read in this session" not in text2


def test_session_feedback_survey_never_reaches_chat():
    """Live pane 1572858559db, 01:28:23 (rework #1 re-run): qwen pops a SESSION FEEDBACK widget

        ● How is Qwen doing this session? (optional)

        1: Good 2: Bad 3: Fine 0: Dismiss

    whose `●` is qwen's NOTICE glyph, not its reply glyph (◆/✦/✧) — so both rows fell through as
    continuation prose, glued themselves onto the short reply that was open, and the store took the
    result as that turn GROWING: a second section holding `Yeah, it really was.` + the survey.
    Chrome must never enter chat, and the reply must stay exactly one section."""
    strip = [
        "> was that story fun to write? one short line only",
        "  ◆ Yeah, it really was.",
        "",
        "● How is Qwen doing this session? (optional)",
        "",
        "1: Good 2: Bad 3: Fine 0: Dismiss",
        "",
        "  YOLO mode (shift + tab to cycle) · 1 task done",
    ]
    out = q.parse(strip, include_tools=False)
    assert out == [
        "❯ user", "was that story fun to write? one short line only", "",
        "● assistant", "Yeah, it really was.", "",
    ], out


def test_update_notice_is_chrome_too():
    """The same `●` notice column carries qwen's update banner."""
    text = "\n".join(q.parse([
        "> hi",
        "  ◆ Hello.",
        "  ● Qwen Code update available! 0.20.0 → 0.21.0",
        "    The update will be installed after you exit this session.",
        "  YOLO mode (shift + tab to cycle)",
    ], include_tools=False))
    assert "update available" not in text and "installed after you exit" not in text
    assert "Hello." in text


def test_survey_rules_cannot_eat_ordinary_prose():
    """Anti-over-reach: prose that merely asks how something is doing, or lists a ratio with a
    colon, stays in the conversation."""
    text = "\n".join(q.parse([
        "> status?",
        "  ◆ How is the deploy doing this morning? Fine, I think.",
        "    Score: 3 of 4 checks passed.",
        "    1: the parser, 2: the store — both green.",
        "  YOLO mode (shift + tab to cycle)",
    ], include_tools=False))
    for line in ("How is the deploy doing this morning? Fine, I think.",
                 "Score: 3 of 4 checks passed.",
                 "1: the parser, 2: the store — both green."):
        assert line in text, line


# --- rework #2 (AU pass 2, run 2026-07-25_0006): streaming TAIL repaints -----------------------
_STORY_FIXTURE = Path(__file__).parent / "fixtures" / "qwen" / "story_tail_repaints.txt"


def test_streaming_tail_repaints_do_not_pile_up_inside_one_turn():
    """AU pass-2 blocker, VERBATIM capture from live pane a3dcfbb74fd8 (ring rows 2368-2420 +
    2600-2790, saved as the fixture): while a long reply streams, qwen repaints only the VISIBLE
    TAIL — those frames carry NO `◆` marker, so every repaint's rows were appended to the turn that
    was still open. One 23,812-char section ended up holding its ending 14 times
    (`She would say: I came to Hollow Creek…` ×14, `And if whoever was listening…` ×11) — growth
    duplication INSIDE a single section, which counting sections could never catch.

    A frame is a re-render, not new text: each frame is merged onto the body by OVERLAP, so a frame
    that shows what the body already ends with adds nothing."""
    rows = _STORY_FIXTURE.read_text(encoding="utf-8").splitlines()
    out = q.parse(rows, include_tools=False)
    assert out.count("● assistant") == 1, out.count("● assistant")
    body = "\n".join(out[out.index("● assistant") + 1:]).strip()
    assert body.count("She would say: I came to Hollow Creek") == 1, body.count(
        "She would say: I came to Hollow Creek")
    assert body.count("And if whoever was listening was very still") == 1
    assert body.count("Not to be hidden. Just to be kept.") == 1
    assert body.startswith("The Last Archivist of Hollow Creek")   # head kept
    assert body.rstrip().endswith("Not to be hidden. Just to be kept.")   # …and the real ending


def _frame(*prose):
    """qwen's per-repaint frame: prose rows, then the composer/status block that ends the frame."""
    return list(prose) + [
        "  ⠴ Just a moment, I'm tuning the algorithms... (25s · esc to cancel)",
        "──────────────────────────────────────────",
        "*   Type your message or @path/to/file",
        "──────────────────────────────────────────",
        "  ➜ sandbox · MiniMax-M3 high · 1.0m Context 2.2% used",
        "  Enter to steer · Ctrl+Q to queue · 1 task done",
    ]


def test_a_growing_tail_is_assembled_once_not_appended_per_frame():
    """The same shape in miniature: three frames re-show the tail, the third adds a line."""
    strip = ["> tell a long story", "  ◆ The Beginning", ""]
    strip += _frame("    Line one.", "", "    Line two.")
    strip += _frame("    Line one.", "", "    Line two.")
    strip += _frame("    Line one.", "", "    Line two.", "", "    Line three.")
    strip += ["    Line one.", "", "    Line two.", "", "    Line three.",
              "  YOLO mode (shift + tab to cycle)"]
    out = q.parse(strip, include_tools=False)
    body = "\n".join(out[out.index("● assistant") + 1:]).strip()
    assert body == "The Beginning\n\nLine one.\n\nLine two.\n\nLine three.", repr(body)


def test_a_line_the_model_really_repeats_inside_one_frame_survives():
    """Anti-over-reach: the merge only judges FRAME boundaries. A refrain the model genuinely
    wrote twice inside one render is its text, and stays."""
    strip = ["> write a chorus", "  ◆ Song"]
    strip += _frame("    Row, row, row your boat", "    Row, row, row your boat")
    strip += ["    Row, row, row your boat", "    Row, row, row your boat",
              "  YOLO mode (shift + tab to cycle)"]
    body = "\n".join(q.parse(strip, include_tools=False))
    assert body.count("Row, row, row your boat") == 2, body


def test_orphan_reply_that_re_renders_an_emitted_turn_is_not_emitted_twice():
    """The second half of the AU blocker: an orphan (a reply whose user marker rolled out of the
    window) was only EXACT-deduped against what was already emitted, so a re-render that differs
    by wrapping or by a torn tail came out as an extra assistant block. A body that is contained
    in — or contains — one already emitted is the same turn."""
    strip = [
        "◆ The whole story, rendered once, with an ending.",
        "  YOLO mode (shift + tab to cycle)",
        "> tell a long story",
        "◆ The whole story, rendered once, with an ending.",
        "  YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(strip, include_tools=False)
    assert out.count("● assistant") == 1, out
    strip[0] = "◆ The whole story, rendered once,"        # a TORN earlier render of the same turn
    assert q.parse(strip, include_tools=False).count("● assistant") == 1


def test_a_genuinely_different_orphan_still_survives():
    """Anti-over-reach for the rule above: the orphan lane exists so a completed reply is not lost
    when its user marker has rolled out — different text must still be emitted."""
    strip = [
        "◆ An earlier answer about lighthouses.",
        "  YOLO mode (shift + tab to cycle)",
        "> tell a long story",
        "◆ A later answer about archives.",
        "  YOLO mode (shift + tab to cycle)",
    ]
    text = "\n".join(q.parse(strip, include_tools=False))
    assert "An earlier answer about lighthouses." in text
    assert "A later answer about archives." in text


def test_rolled_out_recovery_emits_the_tail_when_no_marker_survives():
    """AU rework #3, the other half: after ~2 MB of streamed repaints, ptyd's ring holds the
    reply's tail and NO role marker at all — the parser had nothing to attribute the prose to, so
    the rest of the turn was lost (three live panes). When the window holds no marker anywhere,
    the prose it holds can only be the open reply; it is emitted so the store's overlap-merge can
    chain it onto the body it already has."""
    body = ("…and the archive kept its ledgers in the dark, " * 12).strip()
    strip = [
        "──────────────────────────────────────────",
        "  ➜ sandbox · MiniMax-M3 high · 1.0m Context 2.2% used",
        "  Enter to steer · Ctrl+Q to queue",
        f"    {body}",
        "    Not to be hidden. Just to be kept.",
        "*   Type your message or @path/to/file",
        "  YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(strip, include_tools=False)
    assert out.count("● assistant") == 1, out
    assert "Not to be hidden. Just to be kept." in "\n".join(out)
    assert out.count("❯ user") == 0


def test_rolled_out_recovery_stays_silent_on_a_scrap():
    """Guarded twice: no marker ANYWHERE (a normal window always has one) and a body at least as
    long as the verbatim chain the store's merge needs — a scrap of prose proves nothing."""
    assert q.parse([
        "  ➜ sandbox · MiniMax-M3 high",
        "    a short line of something",
        "  YOLO mode (shift + tab to cycle)",
    ], include_tools=False) == []


def test_rolled_out_recovery_never_fires_while_a_marker_is_visible():
    """Anti-over-reach: with a marker in the window the normal lanes own the parse — unmarked
    preamble stays ignored exactly as before."""
    out = q.parse([
        "    stray text with no marker at all, long enough to pass any floor " * 5,
        "> hi",
        "◆ Hello.",
        "  YOLO mode (shift + tab to cycle)",
    ], include_tools=False)
    assert out == ["❯ user", "hi", "", "● assistant", "Hello.", ""]


def test_rolled_out_recovery_never_archives_the_startup_banner():
    """Live regression (fresh pane 497f85c3ee97, 02:56:01): a brand-new pane's screen ALSO has no
    role marker, and its ASCII-art logo / boxed header mix block glyphs with text, so neither the
    logo nor the border rule claimed them — 567 chars of banner landed as an assistant turn the
    moment the recovery lane opened. The recovery must ignore any row carrying box/block glyphs."""
    banner = [
        "   ▄▄▄▄▄▄  ▄▄     ▄▄ ▄▄▄▄▄▄▄ ▄▄▄    ▄▄   ┌──────────────────────────────┐",
        "  ██╔═══██╗██║    ██║██╔════╝████╗  ██║  │ >_ Qwen Code (v0.20.0)       │",
        "  ██║   ██║██║ █╗ ██║█████╗  ██╔██╗ ██║  │ MiniMax API Key | MiniMax-M3 │",
        "   ╚══▀▀═╝  ╚══╝╚══╝ ╚══════╝╚═╝  ╚═══╝  └──────────────────────────────┘",
        "  Tips: Try /insight to generate personalized insights from your chat history.",
        "*   Type your message or @path/to/file",
        "  YOLO mode (shift + tab to cycle)",
    ]
    assert q.parse(banner, include_tools=False) == []


# --- rework #4 (AU pass 4): one user invocation = ONE assistant section --------------------


def test_prose_around_a_tool_panel_is_ONE_reply():
    """AU pass-4 blocker, live shape from pane 71d70b3a4e10 (chat sections 03:23:09 + 03:23:18):
    qwen narrates, runs its tools, then summarises — one answer to ONE user turn. Since the
    streaming flip persists the narration too, the tool panel between the two prose blocks split
    them into TWO adjacent assistant sections (6 user vs 7 assistant), and the card's core
    requires user -> reply -> user -> reply. The blocks are chained into one reply; the tool rows
    themselves stay out of chat (they are the tool store's job)."""
    strip = [
        "> safely test all your tool calls in the sandbox",
        "  ◆ Going to exercise the main tools inside the sandbox only, then delete the artifacts.",
        "   ⊶  WriteFile Writing to test_artifact_a.txt",
        "   ✓  WriteFile Writing to test_artifact_a.txt",
        "       1 hello",
        '   ✓  Shell rm -- test_artifact_a.txt && test ! -e test_artifact_a.txt [in /home/x]',
        "  ◆ All sandbox-internal. Summary: every call ran and the artifacts are gone.",
        "  YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(strip, include_tools=False)
    assert out.count("● assistant") == 1, out
    assert out.count("❯ user") == 1
    body = "\n".join(out[out.index("● assistant") + 1:]).strip()
    assert body == ("Going to exercise the main tools inside the sandbox only, then delete the "
                    "artifacts.\n\nAll sandbox-internal. Summary: every call ran and the "
                    "artifacts are gone."), repr(body)
    text = "\n".join(out)
    assert "WriteFile" not in text and "rm --" not in text and "hello" not in text


def test_the_chain_still_collapses_each_blocks_repaints():
    """Chaining must not resurrect the repaint duplication: each block contributes its LONGEST
    render once, in order."""
    strip = [
        "> do the thing",
        "  ◆ First I will look",
        "  ◆ First I will look around the sandbox",
        "   ✓  Shell ls",
        "  ◆ Done — everything",
        "  ◆ Done — everything checks out.",
        "  YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(strip, include_tools=False)
    body = "\n".join(out)
    assert out.count("● assistant") == 1, out
    assert body.count("First I will look around the sandbox") == 1
    assert body.count("Done — everything checks out.") == 1
    assert "First I will look\n" not in body        # the torn frame, not a second block


def test_two_genuine_turns_are_never_chained_together():
    """Anti-over-reach: the chain lives INSIDE one user invocation. Two user turns keep two
    replies, even when a tool panel sits between them."""
    strip = [
        "> first question",
        "  ◆ First answer.",
        "   ✓  Shell ls",
        "> second question",
        "  ◆ Second answer.",
        "  YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(strip, include_tools=False)
    assert out == [
        "❯ user", "first question", "",
        "● assistant", "First answer.", "",
        "❯ user", "second question", "",
        "● assistant", "Second answer.", "",
    ], out


def test_a_leaked_reasoning_tag_is_not_prose():
    """Live pane 71d70b3a4e10 (ring rows 11041+): MiniMax-M3 streams `</think>` as the first
    visible token of a reply, so qwen paints `◆ </think>` as its own frame. It used to lose to the
    longest-frame rule; with a turn's blocks chained it would ride into the reply."""
    out = q.parse([
        "> make a small python worm game",
        "  ◆ </think>",
        "   ✓  WriteFile Writing to wee_worm.py",
        "  ◆ Done. File: wee_worm.py",
        "  YOLO mode (shift + tab to cycle)",
    ], include_tools=False)
    assert out == ["❯ user", "make a small python worm game", "",
                   "● assistant", "Done. File: wee_worm.py", ""], out
    assert "think" not in "\n".join(out)


def test_prose_that_merely_mentions_thinking_survives():
    """Anti-over-reach: only a row that is NOTHING but the tag is chrome."""
    text = "\n".join(q.parse([
        "> what do you think?",
        "  ◆ I think </think> tags are an artifact of the model, not of qwen.",
        "  YOLO mode (shift + tab to cycle)",
    ], include_tools=False))
    assert "I think </think> tags are an artifact of the model, not of qwen." in text


def test_a_torn_render_with_a_stray_markdown_marker_joins_its_own_chain():
    """Live pane 6dd04f4764bc, 03:52:13: the worm reply's first render was cut mid-path AND
    carried a stray backtick (``Created `/home/…/sandbox``), so the completed render was not a
    prefix of it and the chain kept BOTH — a duplicated head inside one reply. Markdown markers
    stream literally and re-render away; they are not part of the text."""
    strip = [
        "> make a small python worm game",
        "  ◆ Created `/home/user/agent_observatory_v1/sandbox",
        "  ◆ Created /home/user/agent_observatory_v1/sandbox/tiny_worm_game.py (compiles clean).",
        "  YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(strip, include_tools=False)
    body = "\n".join(out[out.index("● assistant") + 1:]).strip()
    assert body == ("Created /home/user/agent_observatory_v1/sandbox/tiny_worm_game.py "
                    "(compiles clean)."), repr(body)


def test_the_trajectory_slice_notice_is_not_a_user_turn():
    """Live pane 6dd04f4764bc (ring rows around the 03:55 sweep): qwen paints its own
    history-truncation notice in the `>` USER column. Read as a user turn it SPLIT the answer
    around it into two pairs, so one invocation's prose blocks landed as two adjacent assistant
    sections — the exact shape AU pass 4 blocked on. It is chrome; the reply stays whole."""
    strip = [
        "> safely test all your tool calls in the sandbox",
        "  ◆ Running the test sequence — round 1: four read-only calls.",
        "   ✓  Shell ls",
        "    > The source trajectory was sliced at the final user turn and did not include a tool",
        "      result for this prior tool call",
        "  ◆ Continuing — round 2: all four rounds ran sandbox-only.",
        "  YOLO mode (shift + tab to cycle)",
    ]
    out = q.parse(strip, include_tools=False)
    assert out.count("❯ user") == 1, out
    assert out.count("● assistant") == 1, out
    body = "\n".join(out[out.index("● assistant") + 1:]).strip()
    assert body == ("Running the test sequence — round 1: four read-only calls.\n\n"
                    "Continuing — round 2: all four rounds ran sandbox-only."), repr(body)
    assert "trajectory" not in "\n".join(out)


def test_a_person_may_still_write_about_trajectories():
    """Anti-over-reach: only qwen's own notice sentence is chrome."""
    out = q.parse([
        "> The source trajectory of the probe was fine, wasn't it?",
        "  ◆ It was.",
        "  YOLO mode (shift + tab to cycle)",
    ], include_tools=False)
    assert out[:2] == ["❯ user", "The source trajectory of the probe was fine, wasn't it?"]


def test_a_backward_repaint_window_adds_nothing():
    """Live pane 9fd228e3446a: during a 25 k-char story qwen repainted windows that sit INSIDE
    what the body already held (the ring slides both ways). Those frames overlap nothing at the
    body's TAIL, so they were appended whole — 15 repeated lines across the story. Rows already
    in the body are not new text."""
    strip = ["> tell a long story", "  ◆ Chapter one begins here."]
    strip += _frame("    She was small.", "", "    He said nothing.", "", "    The lamp was lit.")
    strip += _frame("    She was small.", "", "    He said nothing.")      # backward window
    strip += _frame("    The lamp was lit.", "", "    The end came softly.")
    strip += ["    The end came softly.", "  YOLO mode (shift + tab to cycle)"]
    out = q.parse(strip, include_tools=False)
    body = "\n".join(out[out.index("● assistant") + 1:])
    for line in ("She was small.", "He said nothing.", "The lamp was lit.", "The end came softly."):
        assert body.count(line) == 1, (line, body)


_DIVERGENT_FIXTURE = Path(__file__).parent / "fixtures" / "qwen" / "story_divergent_repaint.txt"


@pytest.mark.xfail(strict=True, reason=(
    "STRUCTURAL, run 2026-07-25_0006 rework #5: a DIVERGENT mid-stream repaint. The body holds "
    "`She was small…` torn at 'expected,' and the frame carries the finished paragraph plus a "
    "line the body never saw, so the frame overlaps nothing at the body's tail and appending it "
    "duplicates the pair. Three qwen-lane rules were measured against this exact ring and every "
    "one traded the duplicate for something worse — append-past-a-2-row-match: 449 kB; row-wise "
    "novelty: 74 kB (every short dialogue line re-appended); single-row completion: 473 kB. The "
    "safe rule leaves these two rows twice. The real fix is an ORDERED INCREMENTAL feed instead "
    "of re-parsing a sliding 2 MB ring every sweep — shared runtime/loops.py, which this card "
    "bars — the same residual codex_store's docstring parks for the kimi-class feed."))
def test_divergent_midstream_repaint_is_not_duplicated():
    """The auditor's verbatim repro (live pane 9fd228e3446a, ring rows 6248-6700): the story must
    parse to ONE block carrying each paragraph once. Marked xfail STRICT so the day the feed is
    fixed this turns green loudly instead of rotting."""
    import collections
    out = q.parse(_DIVERGENT_FIXTURE.read_text(encoding="utf-8").splitlines(), include_tools=False)
    assert out.count("● assistant") == 1, out.count("● assistant")
    body = "\n".join(out[out.index("● assistant") + 1:])
    lines = [l for l in body.splitlines() if len(l.strip()) > 25]
    repeats = {l: c for l, c in collections.Counter(lines).items() if c > 1}
    assert not repeats, sorted(repeats.values())
