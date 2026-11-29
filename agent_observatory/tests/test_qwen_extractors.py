"""qwen-code screen extractors — tool calls + code changes (task #19). Sample lines are verbatim
from a live qwen pane (story->snake_qwen.py + a hi_qwen.txt write/edit)."""
from __future__ import annotations

from observatory import qwen_tool_call_history as qt
from observatory import qwen_code_history as qc
from observatory import history_extractors


def test_tool_calls_glyph_grammar():
    lines = [
        "   ⊶  WriteFile Writing to snake_qwen.py",
        "   ✓  WriteFile Writing to snake_qwen.py",
        "   ✓  Edit hi_qwen.txt",
        '   ✓  Shell python3 -m py_compile snake_qwen.py && echo OK [in /home/user/agent_observatory_v1/sandbox]',
        "  ✦ Created snake_qwen.py. It parses and compiles cleanly.",   # reply, not a tool
        "  ∴ Thought for 0s (alt+t to expand)",                          # reasoning, not a tool
        "    the machines humanity had left behind.",                   # prose
    ]
    got = qt.extract_tool_calls(lines)
    tools = [(t["tool"], t["target"]) for t in got]
    assert ("WriteFile", "snake_qwen.py") in tools          # "Writing to " prefix normalised off
    assert tools.count(("WriteFile", "snake_qwen.py")) == 2  # ⊶ + ✓ frames both seen (writer dedups)
    assert ("Edit", "hi_qwen.txt") in tools
    assert ("Shell", 'python3 -m py_compile snake_qwen.py && echo OK') in tools  # [in dir] stripped
    assert len(got) == 4                                     # the 3 prose/reasoning lines ignored


def test_code_changes_write_edit_and_diff():
    lines = [
        "   ✓  WriteFile Writing to demo_qwen.py",
        "     1 import os",
        '     2 print("hi")',
        "  ✦ wrote it",                                       # ends the inline preview
        "   ✓  Edit hi_qwen.txt",
        "   ✓  Shell cat hi_qwen.txt [in /home/user/x]",      # not a code change
    ]
    got = qc.extract_code_changes(lines)
    assert [(c["tool"], c["file_path"]) for c in got] == [("Write", "demo_qwen.py"), ("Edit", "hi_qwen.txt")]
    assert "import os" in got[0]["diff"] and 'print("hi")' in got[0]["diff"]
    assert got[1]["diff"] == ""                              # collapsed edit -> path captured, diff empty


def test_no_false_positives_on_prose_and_shell_output():
    lines = ["pineapple", "banana", "  1 hi_qwen.txt", "✦ Done.", "Run it with python3 snake_qwen.py"]
    assert qc.extract_code_changes(lines) == []
    assert qt.extract_tool_calls(lines) == []


def test_shell_dir_suffix_stripped_even_when_truncated():
    full = qt.extract_tool_calls(["   ✓  Shell ls -la [in /home/user/sandbox]"])
    assert full[0]["target"] == "ls -la"
    trunc = qt.extract_tool_calls(["   ✓  Shell ls -la [in /home/sa"])   # scrollback-wrapped, no ']'
    assert trunc[0]["target"] == "ls -la"


def test_registered_in_dispatch():
    fns = history_extractors.extractors_for("qwen")
    assert fns is not None and fns[0] is qt.extract_tool_calls and fns[1] is qc.extract_code_changes


def test_state_machine_is_screen_tool_blind_for_qwen():
    # qwen HAS storage extractors (fed from scrollback) but its tool lines are repainted off the live
    # screen, so the visual-state machine must stay footer-promoted (not tool-gated) or it strands on
    # 'thinking'. _has_extractor (= "has SCREEN tool evidence") must be False for qwen, True for
    # claude and kimi: their tool rows are valid evidence WHEN on screen — claude's scroll-off
    # (measured 2026-08-11 under the direct spawn) is a sweep-cadence problem for the EXTRACTORS
    # (fixed by the scrollback-strip extraction path), not an evidence problem for the gate, and
    # kimi's tool rows persist on the live screen (6/6 extracted in the same render).
    from observatory import holo_terminal
    assert history_extractors.extractors_for("qwen") is not None       # storage knows qwen
    assert holo_terminal.PaneState._has_extractor("qwen") is False      # state machine footer-promotes
    assert holo_terminal.PaneState._has_extractor("claude") is True
    assert holo_terminal.PaneState._has_extractor("kimi") is True


def test_blank_code_line_does_not_truncate_the_inline_preview():
    """A blank line INSIDE the written file must not end the preview capture.

    Verbatim geometry from the live run 4 code probe (pane 432bb3209378, 2026-07-20): qwen renders
    a blank source line as the gutter number and nothing else ("       4 "), and extract's rstrip()
    removes the single space _DIFF_RE requires. The capture loop then broke at the file's FIRST
    blank line — snake.py's preview was 85 rows on screen and only 3 reached code_history, which
    the harness's "code_history = 187 chars, mentions snake.py = True" check happily passed.
    """
    lines = [
        "   ✓  WriteFile Writing to snake.py",
        "       1 import curses",
        "       2 import random",
        "       3 from collections import deque",
        "       4 ",                                  # blank source line -> bare gutter number
        "       5 ",
        "       6 def main(stdscr):",
        "       7     curses.curs_set(0)",
        "  ⠙ Spinning up the hamster wheel... (15s · esc to cancel)",
    ]
    got = qc.extract_code_changes(lines)
    assert len(got) == 1 and got[0]["file_path"] == "snake.py"
    diff = got[0]["diff"].splitlines()
    assert len(diff) == 7, f"preview truncated at the blank line: {diff}"
    assert "def main(stdscr):" in got[0]["diff"]          # survived PAST the blank rows
    assert "curses.curs_set(0)" in got[0]["diff"]


def test_a_bare_number_cannot_START_a_preview_run():
    """The blank-line tolerance is continuation-only: a row that is nothing but digits is
    indistinguishable from prose, so it must never open a capture run and start eating text."""
    lines = [
        "   ✓  Edit notes.txt",
        "  42",                                       # NOT a preview row — no run in progress
        "  the shipment arrived late",
        "  1987",
    ]
    got = qc.extract_code_changes(lines)
    assert len(got) == 1
    assert got[0]["diff"] == "", f"a bare number started a run and ate prose: {got[0]['diff']!r}"


# --- VALIDATION nro 5 (qwen), run 2026-07-25_0006 -------------------------------------------
#
# Verbatim frames from live pane 9905c8d73f39 (this card's protocol) and from the operator's
# 2026-07-24 evidence file pane_logs/tool_calls/chat_20260724_204454_2683e81b.jsonl. qwen paints
# a call TWICE — running ``⊶`` then settled ``✓`` — and the two frames are NOT byte-identical:
# the verb changes tense, the running frame carries a trailing ``…``, and the trailing metadata
# differs. Pre-fix every one of these landed as TWO rows for ONE call (18 rows for 12 calls).


def test_running_frame_has_empty_status_and_settled_frame_is_marked_done():
    """The glyph IS the running/settled signal (antigravity's ○/● precedent): the store's
    settle-replace can only collapse a pair when the settled frame carries a status."""
    running = qt.extract_tool_calls(["   ⊶  Shell ls -la"])[0]
    settled = qt.extract_tool_calls(["   ✓  Shell ls -la"])[0]
    assert running["status"] == ""
    assert settled["status"] == "done"
    assert (running["tool"], running["target"]) == (settled["tool"], settled["target"])


def test_tense_changing_verbs_normalise_to_the_settled_form():
    """`⊶ Reading x…` / `✓ Read x`, `⊶ Listing /tmp…` / `✓ Listed /tmp`,
    `⊶ Searching 2 patterns…` / `✓ Searched 2 patterns` — one call each."""
    pairs = [
        ("   ⊶  Reading small_worm.py…", "   ✓  Read small_worm.py", "Read", "small_worm.py"),
        ("   ⊶  Reading 2 files…", "   ✓  Read 2 files", "Read", "2 files"),
        ("   ⊶  Listing /tmp…", "   ✓  Listed /tmp", "Listed", "/tmp"),
        ("   ⊶  Searching 2 patterns…", "   ✓  Searched 2 patterns", "Searched", "2 patterns"),
    ]
    for run_line, done_line, tool, target in pairs:
        run, done = qt.extract_tool_calls([run_line])[0], qt.extract_tool_calls([done_line])[0]
        assert (run["tool"], run["target"]) == (tool, target), run
        assert (done["tool"], done["target"]) == (tool, target), done
        assert run["status"] == "" and done["status"] == "done"


def test_compound_summary_target_tense_is_normalised_too():
    """Live rows 11+12: qwen's compound summary conjugates INSIDE the target as well —
    `2 patterns, reading mini_worm.py (first 5 lines), listing .…` settles to
    `2 patterns, read mini_worm.py (first 5 lines), listed .`. Only the leading word of each
    comma-separated clause is mapped, so quoted patterns and file names are untouched."""
    run = qt.extract_tool_calls(
        ["   ⊶  Searching 2 patterns, reading mini_worm.py (first 5 lines), listing .…"])[0]
    done = qt.extract_tool_calls(
        ["   ✓  Searched 2 patterns, read mini_worm.py (first 5 lines), listed ."])[0]
    assert run["target"] == done["target"] == "2 patterns, read mini_worm.py (first 5 lines), listed ."
    assert run["tool"] == done["tool"] == "Searched"


def test_target_verb_map_never_rewrites_quoted_or_inner_words():
    """Anti-over-reach: a glob pattern or a filename that merely CONTAINS a mapped word keeps
    its exact text — only a clause's leading bare verb is canonicalised."""
    got = qt.extract_tool_calls([
        "   ✓  Searched '_tool_test_scratch.txt' in .",
        "   ✓  Searched 'reading' in .",
        "   ✓  Shell rm reading.txt && echo listing",
        "   ✓  Read reading_list.md",
    ])
    assert [c["target"] for c in got] == [
        "'_tool_test_scratch.txt' in .", "'reading' in .",
        "rm reading.txt && echo listing", "reading_list.md",
    ]


def test_all_trailing_qwen_metadata_is_stripped_not_just_one_dir_hint():
    """The operator's 2026-07-24 Shell doubles: the RUNNING frame carries
    `[in <dir>] [timeout: 120000ms]` (so the old `$`-anchored `[in …]` rule stripped NOTHING)
    and the SETTLED frame `[in <dir>]        (0s · timeout 2m)`."""
    run = qt.extract_tool_calls([
        "   ⊶  Shell rm -- a.txt && test ! -e a.txt [in /home/user/agent_observatory_v1/sandbox] [timeout: 120000ms]"])[0]
    done = qt.extract_tool_calls([
        "   ✓  Shell rm -- a.txt && test ! -e a.txt [in /home/user/agent_observatory_v1/sandbox]          (0s · timeout 2m)"])[0]
    assert run["target"] == done["target"] == "rm -- a.txt && test ! -e a.txt"
    assert run["status"] == "" and done["status"] == "done"


def test_shell_rm_is_recorded_as_a_shell_row():
    """§4b: qwen has NO delete tool — it deletes through Shell `rm`, and that row is the
    delete record (operator-verified 2026-07-24; re-proven live this run)."""
    got = qt.extract_tool_calls([
        '   ✓  Shell rm /home/user/agent_observatory_v1/sandbox/_tool_test_scratch.txt && echo "removed" (Delete scratch file inside sandbox)'])
    assert got[0]["tool"] == "Shell"
    assert got[0]["target"].startswith("rm /home/user/agent_observatory_v1/sandbox/_tool_test_scratch.txt")


def test_live_pane_frames_reduce_to_one_call_per_invocation():
    """The whole live sweep (pane 9905c8d73f39): 18 stored rows pre-fix for 12 distinct calls.
    After normalisation every running frame is the settled frame's twin apart from status."""
    lines = [
        "   ⊶  Searching 2 patterns…", "   ✓  Searched 2 patterns",
        "   ⊶  Reading small_worm_game.py…", "   ✓  Read small_worm_game.py",
        "   ⊶  Reading 2 files…", "   ⊶  Reading 2 files…", "   ✓  Read 2 files",
        "   ⊶  Reading small_worm.py…", "   ✓  Read small_worm.py",
        "   ⊶  WriteFile Writing to mini_worm.py", "   ✓  WriteFile Writing to mini_worm.py",
        '   ⊶  Shell python3 -m py_compile mini_worm.py && echo "OK" (Compile-check)',
        '   ✓  Shell python3 -m py_compile mini_worm.py && echo "OK" (Compile-check)',
        "   ⊶  Searching 2 patterns, reading mini_worm.py (first 5 lines), listing .…",
        "   ✓  Searched 2 patterns, read mini_worm.py (first 5 lines), listed .",
        "   ⊶  WriteFile Writing to _tool_test_scratch.txt", "   ✓  WriteFile Writing to _tool_test_scratch.txt",
        "   ⊶  Edit _tool_test_scratch.txt", "   ✓  Edit _tool_test_scratch.txt",
        "   ⊶  Shell cat _tool_test_scratch.txt (Verify edit via shell)",
        "   ✓  Shell cat _tool_test_scratch.txt (Verify edit via shell)",
        '   ⊶  Shell rm _tool_test_scratch.txt && echo "removed" (Delete scratch)',
        '   ✓  Shell rm _tool_test_scratch.txt && echo "removed" (Delete scratch)',
        "   ⊶  Searching '_tool_test_scratch.txt' in .…",
        "   ✓  Searched '_tool_test_scratch.txt' in .",
    ]
    got = qt.extract_tool_calls(lines)
    calls = {(c["tool"], c["target"]) for c in got}
    assert len(calls) == 12, sorted(calls)
    # every distinct call appears in BOTH frames and they agree on tool+target
    for tool, target in calls:
        statuses = {c["status"] for c in got if (c["tool"], c["target"]) == (tool, target)}
        assert statuses == {"", "done"}, (tool, target, statuses)


def test_running_write_frame_does_not_store_a_bodyless_code_entry():
    """Live code-history failure (pane 9905c8d73f39, 23:59:32): the ⊶ frame renders WITHOUT the
    numbered preview and the ✓ frame WITH it, so code_history (which digests tool+path+diff) held
    the same write twice — one empty heading, one with the 113-line body. The settled frame is
    the record; the running frame is the same change without its content."""
    lines = [
        "   ⊶  WriteFile Writing to mini_worm.py",
        "  ⠸ Pondering the orb... (30s · ↓ 818 tokens · esc to cancel)",
        "   ✓  WriteFile Writing to mini_worm.py",
        "       1 #!/usr/bin/env python3",
        "       2 import curses",
        "  ◆ Done — mini_worm.py lives in the sandbox.",
    ]
    got = qc.extract_code_changes(lines)
    assert len(got) == 1, got
    assert got[0]["tool"] == "Write" and got[0]["file_path"] == "mini_worm.py"
    assert "import curses" in got[0]["diff"]


# --- rework #1 (AU pass 1, run 2026-07-25_0006): the FAILED frame ---------------------------
#
# Verbatim from live pane f4fdee4c733e, strip rows 972 + 980: qwen renders a REJECTED tool call
# with an ASCII ``x`` in the glyph column and the raw ARGS JSON instead of the display form, then
# prints the reason underneath. The extractor knew only ⊶/✓, so the call's running row stayed
# unsettled FOREVER (tool store row 3, status "") and the failure was never recorded.

_LIVE_FAIL_ROW = ('   x  WriteFile {"file_path":"/home/user/agent_observatory_v1/sandbox/tiny_worm.py",'
                  '"content":"#!/usr/bin/env ')


def test_failed_frame_is_a_settled_row_carrying_the_error_status():
    got = qt.extract_tool_calls(["   ⊶  WriteFile Writing to tiny_worm.py", _LIVE_FAIL_ROW])
    assert [(c["tool"], c["target"]) for c in got] == [("WriteFile", "tiny_worm.py"),
                                                       ("WriteFile", "tiny_worm.py")]
    assert [c["status"] for c in got] == ["", "error"]


def test_failed_frame_args_json_normalises_to_the_displayed_file():
    """The ARGS form carries the ABSOLUTE path while the running frame shows what qwen displayed
    (the workspace-relative name), so the file is reduced to its last segment — that is what makes
    the pair settle. The content blob never reaches the target."""
    got = qt.extract_tool_calls([_LIVE_FAIL_ROW])[0]
    assert got["target"] == "tiny_worm.py"
    assert "content" not in got["target"] and "{" not in got["target"]


def test_failed_frame_cannot_merge_a_DIFFERENT_call():
    """Anti-over-reach: the failed frame of another file must not settle onto this file's row."""
    got = qt.extract_tool_calls([
        '   x  WriteFile {"file_path":"/home/user/x/other_file.py","content":"..."}',
        '   x  Edit {"file_path":"/home/user/x/tiny_worm.py","old_string":"a"}',
    ])
    assert [(c["tool"], c["target"], c["status"]) for c in got] == [
        ("WriteFile", "other_file.py", "error"), ("Edit", "tiny_worm.py", "error")]


def test_ascii_glyph_rule_stays_narrow():
    """``x`` is ordinary prose too (the ``?``/_ASK_RE lesson), so the ASCII glyph is only a tool
    frame in qwen's exact column shape AND with a JSON args blob behind it."""
    assert qt.extract_tool_calls(["x = 5"]) == []
    assert qt.extract_tool_calls(["  x  Total of 5 files were changed"]) == []
    assert qt.extract_tool_calls(["  x marks the spot"]) == []
    assert qt.extract_tool_calls(['x  WriteFile {"file_path":"a.py"}']) == []   # no indent column


def test_failed_write_never_becomes_a_code_history_entry():
    """A rejected write changed no file — code_history must stay empty for it (only ✓/✔ record)."""
    assert qc.extract_code_changes(["   ⊶  WriteFile Writing to tiny_worm.py", _LIVE_FAIL_ROW]) == []
