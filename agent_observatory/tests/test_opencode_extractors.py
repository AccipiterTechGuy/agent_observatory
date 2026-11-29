"""Phase B (opencode): tool-call + code-change extraction from the terminal screen render.

Anchored to a real captured fixture (``tests/fixtures/screens/opencode_session.txt``) from a live
opencode (MiniMax-M3) session. Independent of opencode's SQLite — proves we recover what
opencode DISPLAYED on screen.
"""
from __future__ import annotations
import os

from observatory import opencode_tool_call_history as T
from observatory import opencode_code_history as C

_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "screens", "opencode_session.txt")


def _lines():
    return open(_FIXTURE, encoding="utf-8").read().splitlines()


def test_tool_calls_extracted_in_order():
    calls = T.extract_tool_calls(_lines())
    tools = [c["tool"] for c in calls]
    assert tools == ["Write", "Edit", "Bash"]
    by = {c["tool"]: c for c in calls}
    assert by["Write"]["target"] == "hello.py"
    assert by["Edit"]["target"] == "hello.py"
    assert by["Bash"]["target"] == 'python3 -m py_compile hello.py && echo "OK"'
    assert by["Bash"]["status"] == "OK"
    # Write / Edit have no explicit result line on screen
    assert by["Write"]["status"] == ""
    assert by["Edit"]["status"] == ""


def test_title_line_is_not_a_tool():
    # "# Compile hello.py to verify" is a descriptive TITLE, not a tool call —
    # the Bash tool comes from the "$ python3 -m py_compile …" line that follows it.
    calls = T.extract_tool_calls(_lines())
    assert not any("Compile" in c["target"] for c in calls)
    assert not any(c["tool"] == "Compile" for c in calls)
    # And there should be exactly one Bash tool, not two
    assert sum(1 for c in calls if c["tool"] == "Bash") == 1


def test_code_changes_only_mutating_tools():
    changes = C.extract_code_changes(_lines())
    assert [(c["tool"], c["file_path"]) for c in changes] == [
        ("Write", "hello.py"),
        ("Edit", "hello.py"),
    ]
    # Bash is NOT a code change
    assert all(
        c["tool"] in ("Write", "Edit", "MultiEdit", "Create", "Update", "NotebookEdit")
        for c in changes
    )
    assert not any(c["tool"] == "Bash" for c in changes)


def test_code_change_carries_the_preview_diff():
    changes = C.extract_code_changes(_lines())
    write = changes[0]
    assert "def greet(name)" in write["diff"]
    assert 'print(f"Hello, {name}")' in write["diff"]
    edit = changes[1]
    # The Edit diff carries the +/- lines from the rendered preview
    assert 'print(f"Hello, {name}")' in edit["diff"]
    assert "print(len(name))" in edit["diff"]
    # It must contain the diff markers, not just the context
    assert " - " in edit["diff"] and " + " in edit["diff"]


def test_empty_and_garbage_safe():
    assert T.extract_tool_calls([]) == [] and C.extract_code_changes([]) == []
    junk = [
        "random prose",                                # no gutter, chrome
        "● not a tool just prose",                     # no gutter, chrome
        "  ⎿  orphan result",                          # no gutter, chrome
        "❯ user typed",                                # no gutter, chrome
        "  ┃  # NotAVerb so this is a title",          # gutter but unknown verb
        "  ┃  plain prose inside a block",             # gutter but not a header
    ]
    assert T.extract_tool_calls(junk) == [] and C.extract_code_changes(junk) == []


# --- VALIDATION nro 6 (opencode), run 2026-07-26_0001 — live pane a2ce882a708c ---------------
#
# Every fixture below is a row the live pane actually painted, transcribed from the run's raw
# recorder log (pane_logs/open/a2ce882a708c.log) and its 122x43 screen captures.

def test_arrow_write_header_is_a_write_call():
    """opencode renders a NEW file's write as `← Write <file>`, not `# Wrote <file>`. The
    Edit-only arrow rule missed it, so the worm game's Write reached NEITHER store."""
    lines = [
        "  ┃  ← Write itsy_worm.py",
        "  ┃",
        "  ┃   1 import curses",
        "  ┃   2 import random",
    ]
    calls = T.extract_tool_calls(lines)
    assert [(c["tool"], c["target"]) for c in calls] == [("Write", "itsy_worm.py")]
    changes = C.extract_code_changes(lines)
    assert [(c["tool"], c["file_path"]) for c in changes] == [("Write", "itsy_worm.py")]
    assert "import curses" in changes[0]["diff"]


def test_arrow_read_header_is_a_read_call_and_not_a_code_change():
    lines = ["  ┃  → Read cmd_test.txt"]
    assert [(c["tool"], c["target"]) for c in T.extract_tool_calls(lines)] == \
        [("Read", "cmd_test.txt")]
    assert C.extract_code_changes(lines) == []          # Read mutates nothing


def test_search_glyph_rows_are_tool_calls():
    """`✱ Glob …` / `✱ Grep …` are complete calls on one row — three such calls were displayed
    live and NONE reached the store; the leaked pair landed in the CHAT file instead."""
    lines = [
        '     ✱ Glob "*.py" in . (100 matches)',
        '     ✱ Grep "def main" in . (67 matches)',
    ]
    assert [(c["tool"], c["target"], c["status"]) for c in T.extract_tool_calls(lines)] == [
        ("Glob", '"*.py" in .', "100 matches"),
        ("Grep", '"def main" in .', "67 matches"),
    ]
    assert C.extract_code_changes(lines) == []


def test_wrapped_bash_command_is_rejoined_and_its_status_is_the_output():
    """At 122 cols opencode word-wraps a long `$ <cmd>` onto the next row with no separator,
    while the OUTPUT is always separated by a bars-only row. Live, the wrap was stored as a
    truncated target (`rm … &&`) whose status was the rest of the command."""
    lines = [
        "  ┃  $ rm /home/user/agent_observatory_v1/sandbox/_tool_test_marker.txt &&",
        '  ┃  echo "OK: removed"',
        "  ┃",
        "  ┃  OK: removed",
    ]
    calls = T.extract_tool_calls(lines)
    assert len(calls) == 1
    assert calls[0]["tool"] == "Bash"
    assert calls[0]["target"] == (
        'rm /home/user/agent_observatory_v1/sandbox/_tool_test_marker.txt && echo "OK: removed"')
    assert calls[0]["status"] == "OK: removed"


def test_unwrapped_bash_command_keeps_its_single_line_target():
    """The common case is untouched: a command that fits on one row still takes the first
    content line after the separator as its status."""
    lines = ["  ┃  $ ls", "  ┃", "  ┃  itsy_worm.py"]
    calls = T.extract_tool_calls(lines)
    assert [(c["tool"], c["target"], c["status"]) for c in calls] == \
        [("Bash", "ls", "itsy_worm.py")]


def test_bash_status_is_stripped_of_screen_pad():
    """The §4c normalisation: a status whose only change between sweeps is trailing screen pad
    must not produce a second digest (and thus a second row) in the tool-call store."""
    lines = ["  ┃  $ rm demo.py", "  ┃", "  ┃  " + '"deleted"' + " " * 60]
    assert T.extract_tool_calls(lines)[0]["status"] == '"deleted"'


def test_delete_bullet_list_is_not_a_tool_call():
    """§4b: opencode explains its lack of a delete tool with a prose bullet list. Those bullets
    are not `$`-prefixed and must produce ZERO rows — only the real `$ rm …` does."""
    lines = [
        "     I have no dedicated delete tool. For deletions I use bash:",
        "     - rm <file>",
        "     - rm -rf <dir>",
        "     - trash <file>",
        "  ┃  $ rm sandbox/throwaway.txt",
        "  ┃",
        "  ┃  (no output)",
    ]
    calls = T.extract_tool_calls(lines)
    assert [(c["tool"], c["target"]) for c in calls] == [("Bash", "rm sandbox/throwaway.txt")]


def test_output_rows_are_never_glued_onto_the_command():
    """The wrap join is admitted only for a syntactically incomplete command. Live 06:26:18 the
    same `ls` rendered WITHOUT its bars-only separator and a permissive join stored
    `ls /home/…/sandbox   Context 11,567 tokens agy_engine_test …` as the command."""
    lines = [
        "  ┃  $ ls /home/user/agent_observatory_v1/sandbox                          Context",
        "  ┃  agy_engine_test                                                       11,567 tokens",
        "  ┃  agy_patch_test                                                        1% used",
    ]
    calls = T.extract_tool_calls(lines)
    assert len(calls) == 1
    assert calls[0]["target"] == "ls /home/user/agent_observatory_v1/sandbox"
    assert calls[0]["status"] == "agy_engine_test"


def test_right_sidebar_never_reaches_a_tool_row():
    """opencode paints its status sidebar (`Context` / `12,805 tokens` / `LSPs are disabled`) far
    to the right of the SAME row; the lane strips it in one place (the chat parser's rule)."""
    lines = ["  ┃  ← Write lil_worm.py                                             Greeting"]
    assert [(c["tool"], c["target"]) for c in T.extract_tool_calls(lines)] == \
        [("Write", "lil_worm.py")]
    assert [(c["tool"], c["file_path"]) for c in C.extract_code_changes(lines)] == \
        [("Write", "lil_worm.py")]


def test_indented_code_rows_keep_their_content_past_the_sidebar_rule():
    """Caught by comparing this run's stored `quick_worm.py` body against the file the pane
    really wrote: the sidebar rule cuts at the first >=8-space interior gap, and a code line's
    own indentation IS such a gap when measured from the line number — so rows 15-18 were stored
    as bare numbers. A numbered row is measured AFTER its number."""
    lines = [
        "  ┃  # Wrote demo.py",
        "  ┃",
        "  ┃    14     while True:",
        "  ┃    15         key = stdscr.getch()",
        "  ┃    16             if key == 27: break",
    ]
    diff = C.extract_code_changes(lines)[0]["diff"]
    assert diff.splitlines() == [
        "14     while True:",
        "15         key = stdscr.getch()",
        "16             if key == 27: break",
    ]


def test_sidebar_still_leaves_a_numbered_row_when_it_shares_one():
    """…and the sidebar is still removed from a numbered row that carries it: an empty code line
    padded out to the status column keeps only its number, and a code row keeps only its code."""
    lines = [
        "  ┃  # Wrote demo.py",
        "  ┃",
        "  ┃    93" + " " * 73 + "Greeting",
        "  ┃    95         pygame.draw.rect(" + " " * 47 + "Context",
    ]
    diff = C.extract_code_changes(lines)[0]["diff"]
    assert diff.splitlines() == ["93", "95         pygame.draw.rect("]


def test_a_sidebar_only_row_never_becomes_a_command_status():
    """Live at the 122x43 subscriber geometry (pane 31d78344aa61, 08:26): a row holding ONLY the
    right-hand sidebar was stored as the STATUS of `$ pwd && ls` — `LSPs are disabled`, a result
    the command never printed. The gutter used to be stripped WITH its trailing spacing, which is
    exactly the column information that identifies such a row."""
    lines = ["  ┃  $ pwd && ls", "  ┃", "  ┃" + " " * 72 + "LSPs are disabled"]
    calls = T.extract_tool_calls(lines)
    assert [(c["tool"], c["target"], c["status"]) for c in calls] == [("Bash", "pwd && ls", "")]


def test_real_output_sharing_its_row_with_the_sidebar_keeps_the_output():
    lines = ["  ┃  $ pwd && ls", "  ┃",
             "  ┃  /home/user/agent_observatory_v1/sandbox" + " " * 30 + "LSPs are disabled"]
    assert T.extract_tool_calls(lines)[0]["status"] == "/home/user/agent_observatory_v1/sandbox"


def test_command_wrapped_inside_a_quoted_argument_is_rejoined():
    """The same live pane wrapped `python -c "…compile('petite_worm.py',` / `doraise=True);
    print('ok')"` — a wrap inside a quoted argument, which the shell-operator rule alone missed,
    so the stored command was one that was never run and its status was the rest of itself."""
    lines = [
        "  ┃  $ python -c \"import py_compile; py_compile.compile('petite_worm.py',",
        "  ┃  doraise=True); print('ok')\"",
        "  ┃",
        "  ┃  ok",
    ]
    calls = T.extract_tool_calls(lines)
    assert len(calls) == 1
    assert calls[0]["target"] == (
        "python -c \"import py_compile; py_compile.compile('petite_worm.py', "
        "doraise=True); print('ok')\"")
    assert calls[0]["status"] == "ok"


def test_a_complete_command_still_never_swallows_its_output():
    """The anti-glue guard stays: balanced, non-continuing commands take the next row as status."""
    lines = ["  ┃  $ echo hi", "  ┃", "  ┃  hi", "  ┃  extra output line"]
    calls = T.extract_tool_calls(lines)
    assert [(c["target"], c["status"]) for c in calls] == [("echo hi", "hi")]


def test_complete_command_with_a_trailing_comma_never_absorbs_its_output():
    """AU rework #3: opencode sometimes omits the bars-only separator between a complete command
    and its first output row, so anything the incomplete-command detector convicts gets that row
    glued into the target. `echo foo,` is COMPLETE — a trailing comma is not a shell continuation.
    """
    calls = T.extract_tool_calls(["  ┃  $ echo foo,", "  ┃  foo,"])
    assert [(c["target"], c["status"]) for c in calls] == [("echo foo,", "foo,")]


def test_literal_parenthesis_inside_quotes_does_not_make_a_command_incomplete():
    """Same class: `echo "("` carries an unmatched parenthesis INSIDE a balanced quoted literal.
    Parentheses are counted only outside quotes."""
    calls = T.extract_tool_calls(['  ┃  $ echo "("', "  ┃  ("])
    assert [(c["target"], c["status"]) for c in calls] == [('echo "("', "(")]


def test_apostrophe_inside_double_quotes_does_not_make_a_command_incomplete():
    """Quote state is TRACKED, not counted: `echo "it's"` has an odd number of apostrophes and is
    complete, so its output must stay its status."""
    calls = T.extract_tool_calls(['  ┃  $ echo "it\'s"', "  ┃  it's"])
    assert [(c["target"], c["status"]) for c in calls] == [('echo "it\'s"', "it's")]


def test_an_unclosed_parenthesis_outside_quotes_still_joins():
    """The other direction stays live: a subshell cut mid-command is genuinely incomplete."""
    calls = T.extract_tool_calls(["  ┃  $ (cd /tmp", "  ┃  && ls)", "  ┃", "  ┃  ok"])
    assert [(c["target"], c["status"]) for c in calls] == [("(cd /tmp && ls)", "ok")]
