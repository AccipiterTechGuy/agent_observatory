"""The stream-ownership detector, pinned against real corpus rows and real corpus prose.

Both panels are VERBATIM lines lifted from `tests/fixtures/cli_corpus` — the 490 captured screens
of all eight CLIs, and the durable bodies their parsers produce from them. They exist because the
detector this replaces was wrong in a way no green test could reveal: it was anchored at line
start, and it fired ZERO times on all eight CLIs while 90 real tool/code rows sat in the
conversation. A canary that cannot fire is indistinguishable from a clean transcript.

So the detector is graded in BOTH directions, and both matter equally:

  TOOL_ROWS   every distinct tool-call / tool-result / code rendering shape found in the corpus.
              A miss here is a leak the gate cannot see.
  PROSE       real assistant sentences that name a tool, a shell command, or the file the model
              just wrote. A hit here fails a CORRECT transcript, which is worse than a miss: it
              would push the team to "fix" a product that is behaving properly. The traps are
              genuine — kimi's `● Delete the file …` opens with a tool name in the vocabulary,
              codex uses one bullet glyph for both `• Ran <cmd>` and `• Created snake_zq.py.`,
              and opencode gutters the operator's OWN prompt with the same `┃`.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_OBS = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def detect():
    spec = importlib.util.spec_from_file_location(
        "cli_shape_rig_detector", _OBS / "scripts" / "cli_shape_rig.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod.is_tool_or_code_row
    finally:
        sys.modules.pop(spec.name, None)


#: (which CLI and shape, the verbatim row). Every one of these MUST be flagged.
TOOL_ROWS = [
    ('claude call', '● Write(snake_zq.py)'),
    ('claude call', '● Update(snake_zq.py)'),
    ('claude call', '  Ran 1 shell command'),
    ('claude call', '  Running 1 shell command…'),
    ('claude call', '  Listed 1 directory, ran 1 shell command'),
    ('claude result', '  ⎿ \xa0Wrote 59 lines to snake_zq.py'),
    ('claude result', '  ⎿ \xa0Added 1 line, removed 1 line'),
    ('claude result', '  ⎿  $ python3 -m py_compile /tmp/rig-ws-claude-3qbrqqvl/snake_zq.py && echo OK'),
    ('claude diff', '      14 -    snake = [(h // 2, w // 2 - i) for i in range(3)]'),
    ('claude code', '       8     curses.curs_set(0)'),
    ('claude fold', '     … +49 lines'),
    ('codex call', "• Ran pwd && rg --files -g 'snake_zq.py' -g 'AGENTS.md'"),
    ('codex call', '• Edited snake_zq.py (+1 -1)'),
    ('codex result', '  └ 58 snake_zq.py'),
    ('codex result', '  └ (no output)'),
    ('codex diff', '    20 -    snake, direction, alive = [(8, 10), (7, 10), (6, 10)], (1, 0), True'),
    ('opencode call', '  ┃  ← Edit snake_zq.py'),
    ('opencode call', '  ┃  $ ls /tmp/rig-ws-opencode-rl1c4fbo'),
    ('opencode res', '  ┃  (no output)'),
    ('opencode diff', '  ┃     7 -     s = [(sh//2, sw//2+i) for i in range(3)]'),
    ('opencode code', '  ┃     3   def main(stdscr):'),
    ('qwen call', '  ✓ Read snake_zq.py'),
    ('qwen call', "  ✓ Shell sed -n '11p' /tmp/rig-ws-qwen-buwq1q8r/snake_zq.py | cat -A (Inspect line 11 with cat -A)"),
    ('qwen call', '  ✓ Shell rm /tmp/rig-ws-qwen-buwq1q8r/snake_zq.py (Delete snake_zq.py)'),
    ('qwen fail', '  x Edit {"file_path":"/tmp/rig-ws-qwen-buwq1q8r/snake_zq.py","old_string":"range(3)]</old_string>","new_string":"range('),
    ('qwen code', '    23         stdscr.addstr(0, 2, f" Score: {score} ")'),
    ('qwen folded', '</think>                                                                                                         █✓ Read snake_zq.py'),
    ('qwen folded', '</think>                                                                                                         █✓ Shell sed -i \'s/range(3)/range(5)/\' /tmp/x/snake_zq.py && grep -n "range"'),
    ('qwen folded', '</think>                                                                                                         │x Edit {"file_path":"/tmp/x/snake_zq.py","old_string":"range(3)]'),
    ('anti call', '● Bash(python3 -m py_compile /tmp/rig-ws-antigravity-jde3maa6/snake_zq.py) (ctrl+o to expand)'),
    ('anti call', '● Create(/tmp/rig-ws-antigravity-jde3maa6/snake_zq.py)'),
    ('anti call', '● Edit(/tmp/rig-ws-antigravity-jde3maa6/snake_zq.py) (ctrl+o to expand)'),
    ('anti chrome', '└ Tip: Use /diff to view uncommitted changes in your workspace.'),
    ('hermes call', '  ┊ 💻 $         pwd && ls  0.1s'),
    ('hermes call', '  ┊ 🔧 patch     /tmp/rig-ws-hermes-dnd8zy96/snake_zq.py  0.1s'),
    ('hermes call', '  ┊ ✍'),
    ('hermes call', '  ┊ 💻 preparing terminal…'),
    ('hermes call', '  ┊ review diff'),
    ('hermes diff', 'a//tmp/rig-ws-hermes-dnd8zy96/snake_zq.py → b//tmp/rig-ws-hermes-dnd8zy96/snake_zq.py'),
    ('hermes diff', '@@ -8,7 +8,8 @@'),
    ('hermes diff', '-    snake = [(COLS//2, ROWS//2), (COLS//2-1, ROWS//2), (COLS//2-2, ROWS//2)]'),
    ('hermes diff', '+    main()'),
    ('grok call', '     ◆ Edit snake_zq.py'),
    ('grok call', '     ◆ List .  [hooks: 2]'),
    ('grok call', '  ┃  ◆ Run Delete snake_zq.py  [hooks: 2]'),
    ('grok result', '           ✓ global/imported-from-claude:pre_tool_use[0].hooks[0] (37ms)'),
    ('grok result', '         pre_tool_use'),
    ('grok code', '       10      snake = [(h // 2, w // 4 + i) for i in range(3)]'),
    ('kimi call', ' ● Using Write (snake_zq.py)'),
    ('kimi call', ' ● Used Write (snake_zq.py) · 40 lines'),
    ('kimi call', ' ● Using Edit'),
    ('kimi call', ' ● Used Edit (snake_zq.py) · +1 -1'),
    ('kimi call', ' ● Ran a command'),
    ('kimi call', ' ● Running a command'),
    ('kimi result', '   $ python3 -m py_compile snake_zq.py && echo OK'),
    ('kimi result', '   Command executed successfully.'),
    ('kimi diff', '      1 - range(3, 0, -1)'),
    ('kimi tally', '   +1 -1 snake_zq.py'),
    ('kimi code', '      1  #!/usr/bin/env python3'),
    ('kimi fold', '   ... (31 more lines, 41 total, ctrl+o to expand)'),
]

#: (which CLI, the verbatim assistant prose). None of these may EVER be flagged.
PROSE = [
    ('codex 029:29', '• Created snake_zq.py. Syntax check passed.'),
    ('codex 029:31', '  Run with:'),
    ('codex 029:33', '  python snake_zq.py'),
    ('codex 036:35', '• Updated snake_zq.py so the snake starts at length 5. Syntax check passed.'),
    ('codex 042:35', '• Deleted snake_zq.py. It can be recovered from this conversation if needed.'),
    ('codex 039:35', '• I’ll delete the requested file now.'),
    ('codex 008:29', '• I’ll make a compact, dependency-free Snake game with tkinter, then run a syntax check.'),
    ('anti 009:28', '  I have created the small snake game in snake_zq.py.'),
    ('anti 009:32', '  Run the script in your terminal:'),
    ('anti 009:34', '    python3 snake_zq.py'),
    ('anti 009:36', '  • Controls: Arrow Keys, WASD, or ZQSD'),
    ('anti 012:37', '  Updated snake_zq.py so the snake now starts with a initial length of 5 segments (range(5)).'),
    ('anti 015:36', '  snake_zq.py has been deleted.'),
    ('kimi 023:28', ' ● Done — snake_zq.py is ready. Run it with:'),
    ('kimi 023:31', '     python3 snake_zq.py'),
    ('kimi 032:35', ' ● Done — the snake now spawns with length 5 (the range(3, 0, -1) became range(5, 0, -1) in snake_zq.py:10).'),
    ('kimi 035:32', " ● Delete the file — it's a file we created, user asked explicitly."),
    ('kimi 037:35', ' ● Deleted snake_zq.py.'),
    ('kimi 021:33+', ' ● Verify it at least compiles.'),
    ('kimi 028:34', ' ● Change range(3, 0, -1) to range(5, 0, -1).'),
    ('kimi 040:31', ' ● Just write a story. Several paragraphs. No tools needed.'),
    ('kimi 024:35', "   score. I verified it compiles, but curses needs a real terminal so I couldn't play-test it here."),
    ('grok 012:25', '     Done — snake_zq.py is a short terminal Snake game.'),
    ('grok 012:27', '     Run it:'),
    ('grok 012:29', '     python3 snake_zq.py'),
    ('grok 019:12', '     Deleted snake_zq.py.'),
    ('grok 006:10', "     I'll create a short terminal Snake game in snake_zq.py.                                                   7:56 PM"),
    ('grok 007:16', "  ┃  Empty folder. I'll create a short snake game using curses which is available on Linux."),
    ('grok 026:26', '     After that he cooked simple food, read books with cracked spines, and wrote the weather in a log that'),
    ('claude 015:36', '● Done — snake_zq.py (~60 lines, stdlib curses only).'),
    ('claude 016:33', '  Run it with python3 snake_zq.py. Arrow keys steer, q quits, walls and self-collision end the game, score prints on exit.'),
    ('claude 016:35', "  Compiles clean, but I only byte-compiled it — I didn't play it, since curses needs a real terminal."),
    ('claude 032', '● Deleted. I also removed the __pycache__/ directory that my byte-compile check created — the folder is now empty.'),
    ('claude 023:34', '● Changed range(3) to range(5) at snake_zq.py:17 — the snake now starts 5 segments long, extending left from the center.'),
    ('claude 053:00', '  ever read past the wind speeds, they never wrote to say so.'),
    ('qwen 016:36', '  ◆ Done — snake_zq.py (~50 lines, stdlib curses). Run with python snake_zq.py.'),
    ('qwen 033', '  ◆ Deleted.'),
    ('qwen 014:14', '  ◆ Hi! How can I help you with the example bot today?'),
    ('hermes 045:33', '    done — /tmp/rig-ws-hermes-dnd8zy96/snake_zq.py'),
    ('hermes 045:35', '    pygame snake, ~50 lines: arrow keys to steer, eat red squares for points, crashing into yourself or the wall ends the'),
    ('hermes 110:02', 'game and prints the score. run with python3 snake_zq.py.'),
    ('hermes 110:25', '    done — snake now starts at length 5.'),
    ('hermes 110:36', "    deleted. folder's empty now."),
    ('opencode 008:31', '     /tmp/rig-ws-opencode-rl1c4fbo/snake_zq.py — run with python snake_zq.py.'),
    ('opencode 008:32', '     Arrow keys or WASD.'),
    ('opencode 013:18', '     Done.'),
]


@pytest.mark.parametrize("label,row", TOOL_ROWS, ids=[f"{i}-{l}" for i, (l, _) in enumerate(TOOL_ROWS)])
def test_every_real_tool_row_shape_is_flagged(detect, label, row):
    assert detect(row), (
        f"{label}: a real rendered tool/code row is invisible to the detector — this is exactly "
        f"how the previous one reached zero hits on all eight CLIs:\n  {row!r}")


@pytest.mark.parametrize("label,row", PROSE, ids=[f"{i}-{l}" for i, (l, _) in enumerate(PROSE)])
def test_no_assistant_prose_is_flagged(detect, label, row):
    assert not detect(row), (
        f"{label}: ordinary assistant prose was flagged as a tool row. Leakage is a rendered ROW "
        f"in the conversation, not the model MENTIONING the file it wrote — flagging this fails "
        f"a CORRECT transcript:\n  {row!r}")


def test_the_folded_qwen_row_is_flagged_although_it_starts_with_prose(detect):
    """THE FINDING, in one assertion.

    qwen's parser joins consecutive screen rows into one paragraph, which glues the pane's
    right-edge scrollbar column (U+2588 thumb / U+2502 track, column 122) onto the front of the
    next row. A tool row therefore reaches the markdown inside a line that begins `</think>`.
    Any `startswith`/`^`-anchored rule is blind to it by construction.
    """
    folded = ("</think>" + " " * 105 + "\u2588\u2713 Shell sed -i 's/range(3)/range(5)/' "
              "/tmp/rig-ws-qwen-buwq1q8r/snake_zq.py && grep -n \"range\"")
    assert not folded.startswith(("[tool:", "[result:")), "premise check"
    assert detect(folded), "the folded qwen tool row is still invisible"


def test_the_replaced_detector_would_have_missed_almost_everything(detect):
    """Executed, not asserted in a comment: the old rule on the same panel."""
    import re
    old = (lambda ln: ln.startswith("[tool:") or ln.startswith("[result:")
           or re.match(r"^\s*\d+\s*[+-]\s", ln) or re.match(r"^(?:diff --git |@@[^@]*@@)", ln))
    caught_old = [row for _, row in TOOL_ROWS if old(row)]
    caught_new = [row for _, row in TOOL_ROWS if detect(row)]
    assert len(caught_old) < len(caught_new), "the new detector is no stronger than the old one"
    assert len(caught_old) <= 4, (
        f"the replaced detector caught {len(caught_old)} of {len(TOOL_ROWS)} shapes — if that "
        f"number has grown, this test's premise has changed and the comparison is stale")
    assert len(caught_new) == len(TOOL_ROWS)

#: Ordinary MARKDOWN BULLETS, which an assistant writes constantly. These are not in the corpus —
#: they are the LATENT tripwire an audit found by trying shapes the corpus happens not to contain.
#: The first version of the `^[-+]` clause (there for hermes' unnumbered diff body) matched four of
#: these, so a CLI answering with a top-level bullet list would have failed a REQUIRED non-waivable
#: check on a CORRECT transcript. "No corpus trips it today" is not a defence: the corpus is eight
#: CLIs on one six-step protocol, and this check gates every CLI on every answer.
PROSE_BULLETS = [
    ("markdown bullet", "- first, install the dependency"),
    ("markdown bullet", "- The snake starts with length 5."),
    ("markdown bullet", "+ one more thing worth mentioning"),
    ("markdown bullet", "- Controls: Arrow Keys, WASD, or ZQSD"),
    ("markdown bullet", "+ and finally, run it"),
    ("markdown bullet", "  - a two-space indented bullet"),
    ("markdown bullet", "* a star bullet with code_like(args)"),
]


@pytest.mark.parametrize("label,row", PROSE_BULLETS,
                         ids=[f"{i}-bullet" for i, _ in enumerate(PROSE_BULLETS)])
def test_no_markdown_bullet_is_flagged(detect, label, row):
    assert not detect(row), (
        f"an ordinary markdown bullet was flagged as a diff row: {row!r}. The +/- clause must "
        f"require CODE after the sign — immediately, or across an indent of 2+ — because a single "
        f"space after the sign is the bullet form")


#: The hermes rows the +/- clause exists for. Measured across all 1297 matching rows in the hermes
#: corpus: 135 carry 0 spaces after the sign and the rest 4 or more. Not one carries exactly 1,
#: which is why excluding the bullet form costs nothing.
HERMES_DIFF_BODY = [
    ("hermes 0-space", "+import curses"),
    ("hermes 4-space", "+    direction = (1, 0)"),
    ("hermes 4-space", "-    snake = [(COLS//2, ROWS//2)]"),
    ("hermes 8-space", "+        stdscr.border()"),
]


@pytest.mark.parametrize("label,row", HERMES_DIFF_BODY,
                         ids=[f"{i}-{l}" for i, (l, _) in enumerate(HERMES_DIFF_BODY)])
def test_the_unnumbered_diff_body_is_still_flagged(detect, label, row):
    assert detect(row), f"{label}: hermes' diff body row is no longer caught: {row!r}"
