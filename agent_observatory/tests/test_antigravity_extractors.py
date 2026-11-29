"""Antigravity tool_call + code_history extractor tests (live grammar: ● ToolName(args))."""
from __future__ import annotations

from observatory import antigravity_tool_call_history as ct
from observatory import antigravity_code_history as cc


_SCREEN = [
    "> create a small simple snake game in snake.py using curses, then stop",
    "● ListDir(/home/user/agent_observatory_v1/sandbox) (ctrl+o to expand)",
    "▸ Thought for 2s, 993 tokens",
    "  Locating Game Implementation",
    "● Create(/home/user/agent_observatory_v1/sandbox/snake.py)",
    "● Bash(python3 -m py_compile snake.py) (ctrl+o to expand)",
    "  I have created a simple terminal-based snake game using curses.",
]


def test_tool_calls_strip_the_collapse_suffix():
    got = [(t["tool"], t["target"]) for t in ct.extract_tool_calls(_SCREEN)]
    assert ("ListDir", "/home/user/agent_observatory_v1/sandbox") in got
    assert ("Create", "/home/user/agent_observatory_v1/sandbox/snake.py") in got
    assert ("Bash", "python3 -m py_compile snake.py") in got
    # the "(ctrl+o to expand)" collapse hint must NOT leak into any target
    assert not any("ctrl+o" in t["target"] for t in ct.extract_tool_calls(_SCREEN))


def test_create_is_a_write_code_change_collapsed_diff():
    changes = cc.extract_code_changes(_SCREEN)
    assert len(changes) == 1
    assert changes[0]["tool"] == "Write"
    assert changes[0]["file_path"] == "/home/user/agent_observatory_v1/sandbox/snake.py"
    assert changes[0]["diff"] == ""   # antigravity collapses the body (honest limit)


def test_empty_and_prose_only_yield_nothing():
    assert ct.extract_tool_calls([]) == [] and cc.extract_code_changes([]) == []
    prose = ["> hi", "  Hello, how can I help you today?"]
    assert ct.extract_tool_calls(prose) == [] and cc.extract_code_changes(prose) == []


# ---- ○ running / ● settled grammar (live 2026-07-23) -----------------------------

def test_circle_glyph_sets_the_status():
    """The glyph IS the done signal: hollow ○ rows are running (status ""), filled ● rows are
    settled (synthetic status "done" — it is what fires the store's cross-sweep settle-replace)."""
    got = ct.extract_tool_calls([
        "○ ListDir(/home/user/agent_observatory_v1/sandbox) (ctrl+o to expand)",
        "● Create(/home/user/agent_observatory_v1/sandbox/test_file.txt)",
    ])
    assert got[0] == {"tool": "ListDir", "target": "/home/user/agent_observatory_v1/sandbox",
                      "status": ""}
    assert got[1] == {"tool": "Create",
                      "target": "/home/user/agent_observatory_v1/sandbox/test_file.txt",
                      "status": "done"}


def test_running_row_folds_into_its_settled_render():
    """○ + ● of the same call in ONE capture are one invocation — the ● merges into the running
    entry (keeps its chronological position, gains the done signal), not a second row."""
    got = ct.extract_tool_calls([
        "○ Read(/home/user/agent_observatory_v1/sandbox/test_file.txt) (ctrl+o to expand)",
        "● Read(/home/user/agent_observatory_v1/sandbox/test_file.txt)",
    ])
    assert got == [{"tool": "Read",
                    "target": "/home/user/agent_observatory_v1/sandbox/test_file.txt",
                    "status": "done"}]


def test_empty_running_parens_fold_on_tool_alone():
    """The running render can hide the args entirely (○ ListPermissions()) while the settled row
    carries the RESULT in the parens — the fold matches on the tool name when the running target
    is empty, and adopts the settled target."""
    got = ct.extract_tool_calls([
        "○ ListPermissions()",
        "● ListPermissions(You have read and write access to the following workspace(s):)",
    ])
    assert got == [{"tool": "ListPermissions",
                    "target": "You have read and write access to the following workspace(s):",
                    "status": "done"}]


def test_agent_double_parens_target_is_the_description():
    got = ct.extract_tool_calls([
        "● Agent(research: Test Subagent)(This is a test. Reply with 'Subagent test successful'.)",
    ])
    assert got == [{"tool": "Agent", "target": "research: Test Subagent", "status": "done"}]


def test_requested_permission_row():
    got = ct.extract_tool_calls([
        "● Requested Permission: read file(/home/user/agent_observatory_v1/sandbox/.env)",
    ])
    assert got == [{"tool": "Permission",
                    "target": "read file(/home/user/agent_observatory_v1/sandbox/.env)",
                    "status": "done"}]


def test_glued_status_bar_is_peeled_off_the_tool_row():
    """The status bar repaints OVER tool rows and the strip joins the redraws — after the peel the
    row still parses (and the ● is then at the start, so the status is right too)."""
    got = ct.extract_tool_calls([
        "esc to cancelGemini 3.1 Pro · high● WebSearch(fastest animal)",
    ])
    assert got == [{"tool": "WebSearch", "target": "fastest animal", "status": "done"}]


def test_exact_repeat_drops_but_distinct_calls_stay():
    got = ct.extract_tool_calls([
        "● Bash(echo one)",
        "● Bash(echo one)",   # repaint residue
        "● Bash(echo two)",
    ])
    assert [t["target"] for t in got] == ["echo one", "echo two"]
