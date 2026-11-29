"""Phase B (wavefront): tool-call + code-change extraction from the terminal screen render.

Anchored to a real captured fixture (``tests/fixtures/screens/wavefront_session.txt``) from a live
Wavefront (Holo Army local soldier, gemma-4-12B-it) session building a worm.py game (Write + Read +
Edit + Bash). Independent of the soldier's private storage — proves we recover what Wavefront
DISPLAYED on screen.
"""
from __future__ import annotations
import os

from observatory import wavefront_tool_call_history as T
from observatory import wavefront_code_history as C

_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "screens", "wavefront_session.txt")


def _lines():
    return open(_FIXTURE, encoding="utf-8").read().splitlines()


def test_tool_calls_extracted_in_order():
    calls = T.extract_tool_calls(_lines())
    # The fixture has Write, Read, Edit, Bash, finish — finish is NOT a tool.
    assert [(c["tool"], c["target"], c["status"]) for c in calls] == [
        ("Write", "worm.py", "ok"),
        ("Read", "worm.py", "ok"),
        ("Edit", "worm.py", "ok"),
        ("Bash", "python3 -m py_compile worm.py", "ok"),
    ]
    # Trailing ✓ is stripped from every target
    for c in calls:
        assert "✓" not in c["target"]
        assert "✗" not in c["target"]


def test_finish_is_not_a_tool():
    # The fixture has "▸ finish Created worm.py, increased the starting speed from 0.1 to 0.05,
    # and verified it   ✓" AND "✓ done  Created worm.py, ..." — NEITHER is a tool call.
    calls = T.extract_tool_calls(_lines())
    # No "finish" raw name, no "Finish" canonical, and no "done" leaked anywhere.
    assert not any("finish" in c["target"].lower() for c in calls)
    assert not any(c["tool"].lower() == "finish" for c in calls)
    assert not any("done" in c["target"].lower() for c in calls)
    # And the message body must not appear as a target.
    assert not any("Created worm.py" in c["target"] for c in calls)
    assert not any("increased the starting speed" in c["target"] for c in calls)
    # Exactly 4 tools — no double-counting.
    assert len(calls) == 4


def test_chrome_is_not_a_tool():
    # The fixture contains the ᛝ banner, the gemma-… banner, the Ready line, the ◆ prompt line,
    # and (hypothetically) ▸ auto. None of these are tool calls.
    calls = T.extract_tool_calls(_lines())
    assert not any("HOLO ARMY" in c["target"] for c in calls)
    assert not any("tools: native" in c["target"] for c in calls)
    assert not any("Ready" in c["target"] for c in calls)
    assert not any("worm game in worm.py" in c["target"] for c in calls)
    # No "auto" canonical tool either.
    assert not any(c["tool"].lower() == "auto" for c in calls)


def test_code_changes_only_mutating_tools():
    changes = C.extract_code_changes(_lines())
    assert [(c["tool"], c["file_path"]) for c in changes] == [
        ("Write", "worm.py"),
        ("Edit", "worm.py"),
    ]
    # Read, Bash, finish, ✓ done are NOT code changes.
    assert not any(c["tool"] == "Bash" for c in changes)
    assert not any(c["tool"] == "Read" for c in changes)
    assert not any(c["tool"].lower() == "finish" for c in changes)
    # No 'done' or finish message leaks in as a code change.
    assert not any("done" in c["diff"].lower() for c in changes)
    assert not any("verified it" in c["diff"].lower() for c in changes)


def test_write_has_empty_diff_and_edit_carries_the_preview():
    # Wavefront never echoes the body of a write_file on screen, so the Write's diff is "".
    changes = C.extract_code_changes(_lines())
    write = changes[0]
    edit = changes[1]
    assert write["tool"] == "Write"
    assert write["file_path"] == "worm.py"
    assert write["diff"] == ""
    assert edit["tool"] == "Edit"
    assert edit["file_path"] == "worm.py"
    # The Edit's diff carries the +/- lines from the rendered preview.
    assert "--- a/worm.py" in edit["diff"]
    assert "+++ b/worm.py" in edit["diff"]
    assert "@@ -13,7 +13,7 @@" in edit["diff"]
    assert "-    delay = 0.1" in edit["diff"]
    assert "+    delay = 0.05" in edit["diff"]


def test_empty_and_garbage_safe():
    assert T.extract_tool_calls([]) == [] and C.extract_code_changes([]) == []
    junk = [
        "ᛝ◢◣ᛝ HOLO ARMY",                                  # banner → chrome
        "gemma-4-12B-it-Q4_K_M.gguf  ·  tools: native  ·  workspace: /tmp/ws  ·  family=gemma  ·",  # banner
        "http://127.0.0.1:8090/v1",                         # banner
        "Ready — type what you want built and press Enter · /help for commands",  # banner
        "◆ gemma-4-12B-it-Q4_K_M.gguf › Create a worm game", # prompt → chrome
        "▸ auto",                                           # auto-approve → chrome (NOT a tool)
        "▸ finish all done  ✓",                             # turn-end → chrome (NOT a tool)
        "✓ done  all done.",                                # turn-end summary → chrome
        "random prose",                                     # plain text → chrome
    ]
    assert T.extract_tool_calls(junk) == []
    assert C.extract_code_changes(junk) == []

# The 2026-10-27 wavefront restyle: tool lines carry a duration after the status glyph, and diff
# rows sit behind a "┊" gutter with the line number each lands on. Both stores must still read them
# (holo_army/tests/test_wavefront_look.py feeds them the renderer's real output too).
_RESTYLED_SCREEN = [
    "◆ m › rename foo",
    "▸ read_file app.py  ✓  0.0s",
    "▸ edit_file app.py  ✓  0.1s",
    "┊ --- a/app.py",
    "┊ +++ b/app.py",
    "┊ @@ -1,2 +1,2 @@",
    "┊    1 -def foo():",
    "┊    1 +def bar():",
    "┊    2      return 1",
    "▸ bash ls -la  ✗  0.3s",
    "✓ done  Renamed.",
]


def test_restyled_tool_lines_keep_their_status_and_a_clean_target():
    from observatory.wavefront_tool_call_history import extract_tool_calls
    assert extract_tool_calls(_RESTYLED_SCREEN) == [
        {"tool": "Read", "target": "app.py", "status": "ok"},
        {"tool": "Edit", "target": "app.py", "status": "ok"},
        {"tool": "Bash", "target": "ls -la", "status": "error"},
    ]


def test_restyled_diff_rows_still_make_the_edit_diff():
    from observatory.wavefront_code_history import extract_code_changes
    [change] = extract_code_changes(_RESTYLED_SCREEN)
    assert change["tool"] == "Edit" and change["file_path"] == "app.py"
    assert change["diff"].splitlines() == ["--- a/app.py", "+++ b/app.py", "@@ -1,2 +1,2 @@",
                                           "-def foo():", "+def bar():", "     return 1"]


# Layout #2 (2026-10-30, holo_army/wavefront/tui/render.py): everything after the ◆ prompt is
# indented two columns, tool verbs are padded to a column, and the reply follows a diff directly —
# exactly the lines the renderer now prints (holo_army/tests/test_wavefront_look.py round-trips them).
_LAYOUT2 = [
    "◆ qwen3.8 › add chapter two",
    "  ▸ ls  ✓  0.0s",
    "  ▸ ls         sessions  ✓  0.0s",
    "  ▸ read_file  story.md  ✓  0.0s",
    "  ▸ edit_file  story.md  ✓  0.1s",
    "  ┊ --- a/story.md",
    "  ┊ +++ b/story.md",
    "  ┊ @@ -12,3 +12,3 @@",
    "  ┊   12  The beam swept across the silent sectors.",
    "  ┊   13 ",
    "  ┊   14 -No signal had ever returned.",
    "  ┊   14 +Ready — a carrier wave blinked back.",
    "  ┊   15  ◆ a context row that merely starts with a marker",
    "",
    "  I'll check the result next — this indented prose is the reply, not a context row.",
    "  ▸ write_file notes.md  ✗  0.0s",
    "  ▸ bash       ls -la  ✓  0.2s",
    "  ✓ done",
    "  Summary of updates",
    "    • Added Chapter II",
    "  ⊛ done · 6 steps · 4.8s",
]


def test_layout2_indented_and_aligned_tool_lines():
    assert T.extract_tool_calls(_LAYOUT2) == [
        {"tool": "Ls", "target": "", "status": "ok"},          # zero-arg: no "✓  0.0s" left behind
        {"tool": "Ls", "target": "sessions", "status": "ok"},
        {"tool": "Read", "target": "story.md", "status": "ok"},
        {"tool": "Edit", "target": "story.md", "status": "ok"},
        {"tool": "Write", "target": "notes.md", "status": "error"},
        {"tool": "Bash", "target": "ls -la", "status": "ok"},
    ]
    assert T.extract_tool_calls(["  ▸ ls  ✗"]) == [{"tool": "Ls", "target": "", "status": "error"}]


def test_layout2_diff_ends_at_the_indented_prose_after_it():
    changes = C.extract_code_changes(_LAYOUT2)
    assert [(c["tool"], c["file_path"]) for c in changes] == [("Edit", "story.md"),
                                                              ("Write", "notes.md")]
    assert changes[0]["diff"].splitlines() == [
        "--- a/story.md", "+++ b/story.md", "@@ -12,3 +12,3 @@",
        " The beam swept across the silent sectors.",
        "",                                       # a blank source line: no stray line number
        "-No signal had ever returned.",
        "+Ready — a carrier wave blinked back.",
        " ◆ a context row that merely starts with a marker",
    ]
    assert "indented prose" not in changes[0]["diff"]


def test_layout2_done_and_footer_end_an_unguttered_diff_too():
    rows = ["  ▸ edit_file  a.py  ✓  0.1s", "--- a/a.py", "+++ b/a.py", "@@ -1 +1 @@",
            "-x", "+y", "  ✓ done", "  Renamed it.", "  ⊛ done · 1 step · 0.4s"]
    assert C.extract_code_changes(rows)[0]["diff"].splitlines() == [
        "--- a/a.py", "+++ b/a.py", "@@ -1 +1 @@", "-x", "+y"]
    rows[6] = "  ⊛ done · 1 step · 0.4s"
    assert C.extract_code_changes(rows)[0]["diff"].splitlines()[-1] == "+y"
