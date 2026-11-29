"""kimi_transcript / kimi_*_history — Kimi Code CLI (launched --auto) screen parsers.

Built from real captures: the Conversation keeps the ✦ user prompt + the • assistant reply and
drops all chrome (welcome box, ── input ──, moon/braille spinners, status bar, \\x08), the tool
lines, and the ╭─/│ code diff (those go to the tool_calls / code_history stores).
"""
from __future__ import annotations

import pytest

from observatory import kimi_transcript as kt
from observatory import kimi_tool_call_history as ktool
from observatory import kimi_code_history as kcode


_SNAKE_CAP = [
    "╭──────────────────────────────────────────╮",
    "│  Welcome to Kimi Code CLI!                │",
    "│  Model: K2.7 Code                         │",
    "│  ✨ Update: The new Kimi Code is here.    │",
    "╰──────────────────────────────────────────╯",
    "✦ create a small snake game in snake.py using curses",
    "🌑",
    "🌒",
    "⠋ Composing... <1s · 8 tokens",
    "⠴ Using WriteFile",
    "• Used WriteFile (snake.py)",
    "  ╭─  +3 /home/user/sandbox/snake.py  ──────────────────",
    "  │  1 + import curses",
    "  │  2 + import random",
    "  │  3 + def main(stdscr): pass",
    "  ╰─────────────────────────────────────────────────────",
    "• Created snake.py. Run it with python3 snake.py.",
    "── input ──────────────────────────────────────────────",
]


def test_conversation_keeps_user_and_reply_drops_all_chrome_tool_code():
    out = kt.parse(_SNAKE_CAP, include_tools=False)
    blob = "\n".join(out)
    assert "❯ user" in out and "create a small snake game in snake.py using curses" in blob
    assert "● assistant" in out
    assert "Created snake.py. Run it with python3 snake.py." in blob
    for leak in ("Welcome to Kimi", "── input", "Composing", "Using WriteFile", "Used WriteFile",
                 "╭─", "import curses", "🌑", "⠋", "✦", "Update:"):
        assert leak not in blob, f"chrome/tool/code leaked into chat: {leak!r}"


def test_hi_reply_bullet_is_the_assistant_turn():
    out = "\n".join(kt.parse(["✦ hi", "• Hello! How can I help you today?", "── input ──"], include_tools=False))
    assert "❯ user\nhi" in out and "Hello! How can I help you today?" in out


def test_doubled_user_echo_is_dedoubled():
    # Kimi echoes the prompt doubled, joined by ✨ ("do x✨ do x") — keep one clean copy.
    out = kt.parse(["create snake✨ create snake", "• done."], include_tools=False)
    assert out[:2] == ["❯ user", "create snake"]


def test_tool_calls_extracted():
    calls = ktool.extract_tool_calls(_SNAKE_CAP)
    assert {"tool": "WriteFile", "target": "snake.py", "status": ""} in calls


def test_code_changes_extracted():
    changes = kcode.extract_code_changes(_SNAKE_CAP)
    assert len(changes) == 1
    c = changes[0]
    assert c["file_path"].endswith("snake.py") and c["tool"] == "WriteFile"
    assert c["diff"].splitlines() == ["+import curses", "+import random", "+def main(stdscr): pass"]


def test_code_changes_extracted_from_the_034_using_shape():
    """0.34.0's tense variant, verbatim from the 2026-08-11 direct-spawn journey leg (run
    2026-08-10_0002): the header keeps the RUNNING form '● Using Write' and never repaints to
    'Used' — the whole leg produced zero 'Used' rows, and the code axis read 0/0 while the
    Write/Edit genuinely happened. The gutter under it is the same numbered body."""
    cap = [
        "● Using Write (snake_zq.py)",
        "     1  def tick():",
        '     2      return "ZQ_CREATE_4417"',
        "     3",
        "● Created snake_zq.py with 2 lines",      # the settle summary — ignored by the code axis
        "● Using Edit (snake_zq.py) · +1 -1",
        "     2 -     return \"ZQ_CREATE_4417\"",
        "     2 +     return \"ZQ_MODIFY_4417\"",
    ]
    changes = kcode.extract_code_changes(cap)
    assert [(c["tool"], c["file_path"]) for c in changes] == [
        ("Write", "snake_zq.py"), ("Edit", "snake_zq.py")]
    assert changes[0]["diff"].splitlines() == ["+def tick():", '+   return "ZQ_CREATE_4417"']
    assert changes[1]["diff"].splitlines() == ['-    return "ZQ_CREATE_4417"',
                                               '+    return "ZQ_MODIFY_4417"']


def test_code_change_header_with_add_and_delete_counts_extracts_path():
    cap = [
        "• Used WriteFile (snake_game.py)",
        "  ╭─  +62 -242 /home/user/agent_observatory_v1/sandbox/snake_game.py  ─────╮",
        "  │   1 - import pygame                                                    │",
        "  │   1 + import curses                                                    │",
        "  │   2   import random                                                    │",
        "  ╰─────────────────────────────────────────────────────────────────────────╯",
    ]
    changes = kcode.extract_code_changes(cap)
    assert len(changes) == 1
    assert changes[0]["file_path"] == "/home/user/agent_observatory_v1/sandbox/snake_game.py"
    assert changes[0]["diff"].splitlines() == ["-import pygame", "+import curses"]


def test_app_routes_kimi_to_this_module():
    import app
    fn, src = app._screen_parser_for("kimi", "kimi")
    assert fn is kt.parse and src == "kimi"


def test_plain_prompt_echo_does_not_merge_into_previous_reply():
    """Regression: Kimi reprints the SUBMITTED prompt as bare text; that echo must not be appended
    to the previous • reply (observed "Hello!\\ncreate a small snake game …"). Plain prose between
    turns is skipped when it exactly matches a known user prompt."""
    cap = [
        "✦ hi",
        "• Hello!",
        "create a small snake game in snake.py",          # bare prompt echo — must NOT merge into Hello!
        "✦ create a small snake game in snake.py",
        "• Created snake.py.",
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    # the first assistant turn is exactly "Hello!" (no snake text appended)
    first_reply = blob.split("● assistant")[1].split("❯ user")[0]
    assert "Hello!" in first_reply and "snake" not in first_reply
    assert "Created snake.py." in blob


def test_streamed_plain_reply_continuations_are_kept():
    """Kimi long replies can start with a bullet and then stream wrapped plain prose chunks between
    Composing/input repaint chrome. Keep those chunks as one assistant turn instead of truncating at
    the first bullet line."""
    cap = [
        "✦ tell a long sotry",
        "• In the year 1847, aboard a ship, Maeve gave birth during a storm so violent",
        "  that the captain swore he saw the Atlantic itself reach up to claim them.",
        "⠇ Composing... 10s · 310 tokens",
        "── input ─────────────────────────",
        "⠋",
        "The boy was named Cormac, after a legendary Irish king.",
        "  By twelve, he had killed a man.",
        "⠇ Composing... 13s · 443 tokens",
        "The man was a dockworker named Flanagan.",
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "❯ user\ntell a long sotry" in blob
    assert blob.count("● assistant") == 1
    assert "Maeve gave birth" in blob
    assert "Atlantic itself reach up" in blob
    assert "The boy was named Cormac" in blob
    assert "Flanagan" in blob
    assert "Composing" not in blob and "── input" not in blob


def test_queued_input_overlay_is_removed_from_streamed_reply():
    """Kimi can repaint the queued input prompt over long streamed story text. Keep the prose and
    strip the prompt/footer chrome whether it appears as separate lines or inline."""
    cap = [
        "tell a long story✨ tell a long story",
        "• Elias spent three days in the empty city, mapping its impossible geometry.",
        "do a tool call test  He recorded them all with the same precision, the same clinical detachment.",
        "❯ do a tool call test",
        "↑ to edit · ctrl-s to send immediately",
        "── input · 1 queued ─────────────────────────",
        "It was carved into the central tower, the highest point in the city.",
        '"We reached the end of possibility." ❯ do a tool call test ↑ to edit · ctrl-s to send immediately — input · 1 queued',
        "✨ do a tool call test",
        '• Tool call test successful!',
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "Elias spent three days" in blob
    assert "He recorded them all with the same precision" in blob
    assert "It was carved into the central tower" in blob
    assert '"We reached the end of possibility."' in blob
    assert "❯ do a tool call test" not in blob
    assert "ctrl-s to send" not in blob
    assert "input · 1 queued" not in blob


_BANNER = [
    "╭──────────────────────────────────────────╮",
    "│  ▐█▛█▛█▌  Welcome to Kimi Code!          │",
    "│  Model: K3                                │",
    "╰──────────────────────────────────────────╯",
]


def test_repaint_cycles_are_deduplicated():
    """Kimi 0.28.1 REPRINTS the whole conversation (welcome box included) on every repaint, so the
    PTY ring holds N copies back to back (observed live: 17 copies of one session served as the
    same turns repeated 17×). parse() must keep only the LAST full copy — chronological, no dups."""
    cycle = (
        _BANNER
        + ["✦ first question", "● First answer."]
        + ["✨ second question", "● Second answer."]
    )
    ring = cycle + cycle  # two repaint cycles
    out = kt.parse(ring, include_tools=False)
    blob = "\n".join(out)
    assert blob.count("first question") == 1
    assert blob.count("second question") == 1
    assert blob.count("First answer.") == 1
    assert blob.count("Second answer.") == 1
    # chronological: first turn before second turn
    assert blob.index("first question") < blob.index("second question")


def test_dot_bullet_reply_and_tool_lines():
    """0.28.1 renders thinking + reply + tool lines ALL on ● (older kimi used •). The reply must
    land in the chat; the ● Used <Tool> line must not."""
    cap = [
        "✨ do the thing",
        "● The user wants the thing done.",            # thinking — kept (same marker stream)
        "● Used Read (briefing.md) · 61 lines",        # tool call — dropped from chat
        "● Done — the thing is complete.",             # reply — kept
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "❯ user\ndo the thing" in blob
    assert "Done — the thing is complete." in blob
    assert "Used Read" not in blob


def test_k3_upsell_tip_is_chrome_not_a_user_turn():
    """0.28.1 paints a '✦ Use Kimi K3 …' upsell tip with the SAME marker as a real user prompt
    (plus its 'Run /model to switch' follow line). It is chrome, never a user turn."""
    cap = [
        "✦ Use Kimi K3 with High thinking effort - for the best balance between token spend and capability",
        "  Run /model to switch to K3 and set thinking effort to High",
        "✨ real question",
        "● Real answer.",
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "Use Kimi K3" not in blob
    assert "Run /model to switch" not in blob
    assert blob.count("❯ user") == 1
    assert "real question" in blob and "Real answer." in blob


def test_moon_tip_spinner_line_is_chrome():
    """The idle spinner's rotating tip accumulates 'Φ · Tip: …' segments on one line — pure chrome,
    never reply prose."""
    cap = [
        "✨ hi",
        "● Hello!",
        "\U0001F318 · Tip: @: mention files \U0001F311 · Tip: @: mention files",
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "Hello!" in blob and "Tip:" not in blob


def test_quoted_banner_mention_does_not_trim_history():
    """A session that merely TALKS about the welcome banner (quoted in code/prose) must not have
    its history cut: the trim only fires on the real box row (leading │) with a user prompt
    after it."""
    cap = (
        _BANNER
        + ["✦ first question", "● First answer."]
        + ['  "│  ▐█▛█▛█▌  Welcome to Kimi Code!          │",']   # quoted code echo, NOT a box row
        + ["some prose mentioning Welcome to Kimi Code"]        # bare mention, NOT a box row
    )
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "first question" in blob and "First answer." in blob


def test_trailing_banner_without_conversation_does_not_trim():
    """A bare banner re-render (no re-printed user prompt after it) is NOT a full repaint — the
    trim must keep the earlier cycle instead of cutting to an empty tail."""
    cycle = _BANNER + ["✦ first question", "● First answer."]
    cap = cycle + _BANNER  # second banner, but no conversation re-print after it
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "first question" in blob and "First answer." in blob


def test_dot_bullet_tool_calls_with_result_suffix():
    """0.28.1: '● Used <Tool> (args) · <result>' — the '· result' suffix is the status."""
    cap = [
        "● Used Read (agent_observatory/x.py) · 206 lines",
        "● Used Edit (agent_observatory/x.py) · +10 -4",
        "● Used Grep (kimi) · 19 matches",
    ]
    calls = ktool.extract_tool_calls(cap)
    assert {"tool": "Read", "target": "agent_observatory/x.py", "status": "206 lines"} in calls
    assert {"tool": "Edit", "target": "agent_observatory/x.py", "status": "+10 -4"} in calls
    assert {"tool": "Grep", "target": "kimi", "status": "19 matches"} in calls


def test_ran_a_command_records_bash_with_command_and_result():
    """Shell calls render as a '● Ran a command' header + the command on the next '$ …' line
    (blank lines may sit between), closed by 'Command executed successfully.'."""
    cap = [
        "● Ran a command",
        "",
        "  $ python3 -m py_compile worm_game.py",
        "",
        "  Command executed successfully.",
    ]
    calls = ktool.extract_tool_calls(cap)
    assert calls == [{"tool": "Bash", "target": "python3 -m py_compile worm_game.py",
                      "status": "Command executed successfully."}]


def test_using_then_used_same_call_collapses():
    """The in-progress '● Using X (args)' and the settled '● Used X (args)' are ONE call."""
    cap = [
        "● Using TaskOutput (bash-a91hdjex)",
        "● Used TaskOutput (bash-a91hdjex)",
    ]
    calls = ktool.extract_tool_calls(cap)
    assert calls == [{"tool": "TaskOutput", "target": "bash-a91hdjex", "status": ""}]


def test_same_file_edits_stay_distinct():
    """Four 'Used Edit' calls on the SAME file are four entries — keyed by full signature,
    never collapsed by (tool, target) alone."""
    cap = [
        "● Used Edit (x.py) · +4 -1",
        "● Used Edit (x.py) · +7",
        "● Used Edit (x.py) · +10 -7",
        "● Used Edit (x.py) · -1",
    ]
    calls = ktool.extract_tool_calls(cap)
    assert [c["status"] for c in calls] == ["+4 -1", "+7", "+10 -7", "-1"]


def test_prose_bullet_is_never_a_tool_call():
    """ANTI-OVER-REACH: '●' is also the thinking/reply bullet — no Used/Using verb, no parens,
    no exact 'Ran a command' header => not a tool call."""
    cap = [
        "● The user wants the thing done.",
        "● Done — the thing is complete.",
        "● Read this carefully before acting",          # bare name, no verb+parens
    ]
    assert ktool.extract_tool_calls(cap) == []


def test_repaint_cycles_dedup_tool_calls():
    """A full-ring capture holds each call once per repaint; extraction trims to the last
    repaint so every call is recorded exactly once."""
    cycle = (
        _BANNER
        + ["✦ do it", "● Ran a command", "", "  $ make it", "", "  Command executed successfully."]
        + ["● Used Read (x.py) · 5 lines"]
    )
    calls = ktool.extract_tool_calls(cycle + cycle)
    assert calls == [
        {"tool": "Bash", "target": "make it", "status": "Command executed successfully."},
        {"tool": "Read", "target": "x.py", "status": "5 lines"},
    ]


# ── 0.28.1 shapes (docs/reference/kimi_tool_call_shapes.md) — canned slices of the real ----
# 0.28.1 PTY ring (hi → story → worm game → full tool self-test).

def test_megaline_segmentation_recovers_settled_rows():
    """ptyd's strip render CONCATENATES CR-overwritten row redraws into mega-lines (§0): a settled
    ● row can sit behind spinner + status-bar + context-meter redraws on ONE physical line. The
    _segment pre-pass must split it back so the tool row is dropped and the reply is kept."""
    mega = ("yolo  K3 thinking: high  ~/sandbox  master [± ↑2]   /help: show commands"
            "context: 14% (35.1k/256k)  🌔 · Tip: @: mention files"
            "● Used TodoList"
            "● Done — everything is clean.")
    out = kt.parse(["✨ tidy up", mega], include_tools=False)
    blob = "\n".join(out)
    assert "❯ user\ntidy up" in blob
    assert "Done — everything is clean." in blob
    for leak in ("yolo", "thinking:", "context:", "Tip:", "Used TodoList", "/help"):
        assert leak not in blob, f"mega-line chrome leaked into chat: {leak!r}"


def test_status_bar_hint_glued_to_prose_is_stripped():
    """The status bar shares a row with whatever it repainted over: a right-side hint
    ("/init: generate AGENTS.md") glued to the END of a real prose segment is cut, prose kept."""
    cap = [
        "✨ continue",
        "● The story ends at the lighthouse.  /init: generate AGENTS.md",
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "The story ends at the lighthouse." in blob
    assert "/init" not in blob


def test_write_gutter_removed_from_chat_and_captured_as_code():
    """0.28.1 renders a Write as a numbered gutter under the '● Used Write (path) · N lines'
    header (§4) — no more ╭─ box. The gutter is CODE: out of the chat, into the code store."""
    cap = [
        "✨ make a small worm game",
        "● I'll create a small terminal worm game in Python.",
        "● Used Write (worm_game.py) · 4 lines",
        "     1  #!/usr/bin/env python3",
        "     2  import curses",
        "     3",
        "     4  WIDTH, HEIGHT = 40, 20",
        "  ... (60 more lines, 64 total, ctrl+o to expand)",
        "● Done — worm_game.py is ready.",
    ]
    blob = "\n".join(kt.parse(cap, include_tools=False))
    assert "I'll create a small terminal worm game" in blob
    assert "Done — worm_game.py is ready." in blob
    for leak in ("Used Write", "import curses", "WIDTH, HEIGHT", "ctrl+o"):
        assert leak not in blob, f"write gutter leaked into chat: {leak!r}"
    changes = kcode.extract_code_changes(cap)
    assert len(changes) == 1
    c = changes[0]
    assert c["tool"] == "Write" and c["file_path"] == "worm_game.py"
    assert c["diff"].splitlines() == [
        "+#!/usr/bin/env python3", "+import curses", "+", "+WIDTH, HEIGHT = 40, 20"]


def test_edit_gutter_captured_with_signs():
    """The Edit gutter carries explicit +/- rows under a '+N -M <path>' summary row (§4)."""
    cap = [
        "● Used Edit (tool_test_tmp.txt) · +1 -1",
        "  +1 -1 tool_test_tmp.txt",
        "     1 - line two: PLACEHOLDER",
        "     1 + line two: EDITED",
        "● Edit applied.",
    ]
    blob = "\n".join(kt.parse(cap, include_tools=False))
    assert "Edit applied." in blob and "PLACEHOLDER" not in blob
    changes = kcode.extract_code_changes(cap)
    assert len(changes) == 1
    assert changes[0]["tool"] == "Edit" and changes[0]["file_path"] == "tool_test_tmp.txt"
    assert changes[0]["diff"].splitlines() == ["-line two: PLACEHOLDER", "+line two: EDITED"]


def test_ran_a_command_dollar_and_output_removed_from_chat():
    """The '● Ran a command' block ($ line + output) is a TOOL region (§3): gone from chat,
    recorded as Bash(<command>) with the trailing output as status."""
    cap = [
        "✨ compile it",
        "● Ran a command",
        "  $ python3 -m py_compile worm_game.py && echo OK",
        "  OK",
        "● Compiles cleanly.",
    ]
    blob = "\n".join(kt.parse(cap, include_tools=False))
    assert "Compiles cleanly." in blob
    for leak in ("Ran a command", "$ python3", "py_compile", "\nOK"):
        assert leak not in blob, f"shell block leaked into chat: {leak!r}"
    calls = ktool.extract_tool_calls(cap)
    assert calls == [{"tool": "Bash", "target": "python3 -m py_compile worm_game.py && echo OK",
                      "status": "OK"}]


def test_bare_tasklist_and_todolist_are_tool_calls():
    """'● Used TaskList' / '● Used TodoList' render WITHOUT a parens arg list (§2) — matched only
    via the bare-name whitelist, dropped from chat, stored with their result body out of chat."""
    cap = [
        "● Used TaskList",
        "  active_background_tasks: 0",
        "  No background tasks found.",
        "● Used TodoList",
        "● All checks done.",
    ]
    blob = "\n".join(kt.parse(cap, include_tools=False))
    assert "All checks done." in blob
    assert "Used TaskList" not in blob and "Used TodoList" not in blob
    assert "active_background_tasks" not in blob
    calls = ktool.extract_tool_calls(cap)
    assert {"tool": "TaskList", "target": "", "status": ""} in calls
    assert {"tool": "TodoList", "target": "", "status": ""} in calls


def test_bare_name_outside_whitelist_is_never_a_tool_call():
    """ANTI-OVER-REACH: '● Used Reading' (not a real tool) and '● Used Read' (no parens, not
    whitelisted) could be prose — no bare match beyond the whitelist."""
    cap = [
        "● Used Read",                 # no parens, not whitelisted — could be prose
        "● Used Reading (x)",          # unknown tool names still match the verb+parens form
    ]
    calls = ktool.extract_tool_calls(cap)
    assert {"tool": "Reading", "target": "x", "status": ""} in calls
    assert all(c["tool"] != "Read" for c in calls)


def test_background_task_lifecycle_rows():
    """'● bash task started in background (…)' / '✗ bash task stopped (…)' (§3) are TOOL rows
    (tool=Bash), never chat."""
    cap = [
        "● bash task started in background (Tool self-test: long sleep to be stopped)",
        "✗ bash task stopped (Tool self-test: long sleep to be stopped · stopped — Tool self-test complete)",
        "● Background task tools work.",
    ]
    blob = "\n".join(kt.parse(cap, include_tools=False))
    assert "Background task tools work." in blob
    assert "bash task" not in blob
    calls = ktool.extract_tool_calls(cap)
    assert {"tool": "Bash", "target": "Tool self-test: long sleep to be stopped",
            "status": "started"} in calls
    assert {"tool": "Bash", "target": "Tool self-test: long sleep to be stopped",
            "status": "stopped"} in calls


def test_agent_run_settled_and_braille_spinner_fold():
    """A sub-agent run (§5): the braille in-progress render and the settled ⏺/● row are ONE call;
    the nested │ detail tree is dropped from chat."""
    cap = [
        "⠼ Explore Agent Running (Agent tool self-test) · 3 tools · 45s · 10.8k tok",
        "⠋ Explore Agent Running (Agent tool self-test) · 3 tools · 45s · 10.8k tok",
        "● Explore Agent Completed (Agent tool self-test) · 3 tools · 48s · 11.4k tok",
        "  · 3 tools · Used Bash (git status --porcelain …) ✓",
        "  │ **Bottom line for the parent agent:** read-only checks passed.",
        "● Agent works.",
    ]
    blob = "\n".join(kt.parse(cap, include_tools=False))
    assert "Agent works." in blob
    for leak in ("Agent Running", "Agent Completed", "Bottom line", "⠼"):
        assert leak not in blob, f"agent-run block leaked into chat: {leak!r}"
    calls = ktool.extract_tool_calls(cap)
    assert calls == [{"tool": "Agent", "target": "Agent tool self-test",
                      "status": "3 tools · 48s · 11.4k tok"}]


def test_agentswarm_panel_row():
    """AgentSwarm renders as a '─ Agent Swarm ─ <title> ─' panel (§5) with a '✓ Completed.'
    footer — recorded as one AgentSwarm call; the panel rows never reach chat."""
    cap = [
        "  ─ Agent Swarm ─ AgentSwarm tool self-test ──────────────────",
        "  001 [⣿⣿⣿⣿⣿⣿⣿⣿] ✓ ## Tool Self-Test Summary …",
        "   ✓ Completed.  ━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        "● AgentSwarm works.",
    ]
    blob = "\n".join(kt.parse(cap, include_tools=False))
    assert "AgentSwarm works." in blob
    assert "Agent Swarm ─" not in blob and "001 [" not in blob
    calls = ktool.extract_tool_calls(cap)
    assert {"tool": "AgentSwarm", "target": "AgentSwarm tool self-test",
            "status": "Completed."} in calls


def test_todo_panel_is_chrome_not_chat():
    """The live todo overlay (§6 — NOT the TodoList tool) repaints under the input box and must
    vanish: the ' Todo' header, its '✓ …' rows and the '… +N more' elision."""
    cap = [
        "✨ test everything",
        "● Working through the list.",
        "  Todo",
        "  ✓ Test cron create/delete",
        "  ✓ Test background Bash + TaskOutput + TaskStop",
        "  … +2 more (2 done) · ctrl+t to expand",
        "● All todos complete.",
    ]
    blob = "\n".join(kt.parse(cap, include_tools=False))
    assert "Working through the list." in blob and "All todos complete." in blob
    for leak in ("Todo", "✓ Test cron", "+2 more", "ctrl+t"):
        assert leak not in blob, f"todo panel leaked into chat: {leak!r}"


def test_collected_answers_stays_chat():
    """The settled AskUserQuestion result (§1) is CHAT: '● Collected your answers' + the Q row +
    the chosen answer are all kept as assistant prose."""
    cap = [
        "● Collected your answers",
        "  Q  AskUserQuestion tool self-test: is this prompt displaying correctly for you?",
        "  →  Yes, works fine",
        "● All done.",
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "Collected your answers" in blob
    assert "is this prompt displaying correctly" in blob
    assert "Yes, works fine" in blob
    assert "All done." in blob
    assert blob.count("● assistant") == 1   # one continuous turn, not split


def test_tool_result_bodies_removed_from_chat():
    """Indented result bodies under a tool header (§2) — TaskOutput's retrieval_status lines and
    the '... (N more lines, ctrl+o to expand)' elision — belong to the tool region, not chat."""
    cap = [
        "● Used TaskOutput (bash-l1dx628b)",
        "  retrieval_status: not_ready",
        "  task_id: bash-l1dx628b",
        "  ... (14 more lines, ctrl+o to expand)",
        "● Used TaskStop (bash-l1dx628b)",
        "  status: killed",
        "● The sleep is stopped.",
    ]
    blob = "\n".join(kt.parse(cap, include_tools=False))
    assert "The sleep is stopped." in blob
    for leak in ("retrieval_status", "task_id", "killed", "ctrl+o", "Used Task"):
        assert leak not in blob, f"tool result body leaked into chat: {leak!r}"
    calls = ktool.extract_tool_calls(cap)
    assert {"tool": "TaskOutput", "target": "bash-l1dx628b", "status": ""} in calls
    assert {"tool": "TaskStop", "target": "bash-l1dx628b", "status": ""} in calls


def test_tool_header_with_parens_in_status():
    """ReadMediaFile's status itself carries PARENS ('· image (image/png, 75 B)') — the args/
    status split must anchor on the first ')' followed by ' · ', not the last ')' in the line."""
    cap = ["● Used ReadMediaFile (tool_test_tmp.png) · image (image/png, 75 B)"]
    calls = ktool.extract_tool_calls(cap)
    assert calls == [{"tool": "ReadMediaFile", "target": "tool_test_tmp.png",
                      "status": "image (image/png, 75 B)"}]


# ── store-level: the kimi growing-turn replace (kimi-gated) --------------------------------

@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    """A scratch chat-history dir (never the real pane_logs/) with history enabled."""
    from observatory import config
    d = tmp_path / "pane_logs" / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    # ARM the direct-terminal door: it ships disarmed per CLI
    # (chat_history.ingress.direct_armed); these tests exercise the mechanism.
    monkeypatch.setattr(config, "CHAT_HISTORY_DIRECT_TERMINAL_KINDS", ("*",))
    return d


def _kpane(pane_id="kimi001a2b3c"):
    return {"pane_id": pane_id, "addr": pane_id, "pid": 4242, "process_start_time": 1718524530.0,
            "created_at": 1718524530.0, "runtime": "kimi", "command": "kimi",
            "cwd": "/home/user/agent_observatory_v1/sandbox"}


def _sections(text, role):
    return text.count(f" - {role}")


def test_kimi_growing_turn_replaces_last_assistant_section(chatdir):
    """Kimi's full-reparse makes the last assistant block of each sweep the SAME turn growing:
    two sweeps whose assistant block sits at the SAME user-turn position are one turn — the
    candidate REPLACES the section in place (one section per turn), no stacked growing copies."""
    from chat_history import store
    pane = _kpane()
    store.append_assistant_message(pane, "Hello", source="kimi", turn_pos=0)
    r = store.append_assistant_message(pane, "Hello! What can I help you with today?",
                                       source="kimi", turn_pos=0)
    assert r.get("appended") and r.get("replaced")
    text = open(r["path"], encoding="utf-8").read()
    assert _sections(text, "assistant") == 1
    assert "Hello! What can I help you with today?" in text


def test_kimi_replace_keeps_dedup_and_new_turns_appending(chatdir):
    """After a replace, the dedup state points at the completion (an older partial is still
    skipped — its pre-replace hash remains in the bucket, so it may report either dedup rule),
    and a block at a NEW turn position (a real new turn) still appends beside it."""
    from chat_history import store
    pane = _kpane()
    store.append_assistant_message(pane, "Hello", source="kimi", turn_pos=0)
    r = store.append_assistant_message(pane, "Hello world", source="kimi", turn_pos=0)
    dup = store.append_assistant_message(pane, "Hello world", source="kimi", turn_pos=0)
    frag = store.append_assistant_message(pane, "Hello", source="kimi", turn_pos=0)
    new = store.append_assistant_message(pane, "A brand new turn", source="kimi", turn_pos=1)
    assert dup.get("skipped") == "duplicate"
    assert frag.get("skipped") in ("duplicate", "fragment") and not frag.get("appended")
    assert new.get("appended") and not new.get("replaced")
    text = open(r["path"], encoding="utf-8").read()
    assert _sections(text, "assistant") == 2


def test_kimi_sync_messages_growing_turn_is_one_section(chatdir):
    """End to end through the sweep's entry point: two kimi full-reparse sweeps of one streaming
    reply land as ONE assistant section holding the completion. SINGLE-SOURCE flow: the user
    turn is recorded by the send route (append_user_message); the sweep sees assistant-only
    streams (parse with emit_user=False) and the file-order position model anchors the
    growing turn's replace."""
    from chat_history import store
    pane = _kpane()
    store.append_user_message(pane, "hi", from_sendbox=True)          # /api/pane/{addr}/send
    early = ["● assistant", "Hello", ""]
    later = ["● assistant", "Hello! What can I help", "you with today?", ""]
    s1 = store.sync_messages(pane, early, source="kimi")
    s2 = store.sync_messages(pane, later, source="kimi")
    assert s1.get("appended") == 1 and s2.get("appended") == 1
    text = open(store._resolve_path(s2["chat_id"]), encoding="utf-8").read()
    assert _sections(text, "user") == 1 and _sections(text, "assistant") == 1
    assert "Hello! What can I help\nyou with today?" in text


def test_claude_growing_turn_replaces_like_kimi(chatdir):
    """The run-2026-07-24_0003 reversal (authorization: that validation's evidence + the FIX
    card of train run 2026-07-24_0005, FOR CLAUDE ONLY): claude STREAMS, so the old "replace
    is kimi-gated, claude appends" pin WAS the bug. Anchored by turn position, a claude
    candidate that extends the stored body REPLACES it in place — kimi's exact shape, by
    delegation. Unanchored (no turn_pos — the on-view sync's shape), it keeps the shared
    append fallback, exactly like kimi."""
    from chat_history import store
    pane = _kpane(pane_id="claude001a2b3c")
    pane["runtime"] = "claude"
    store.append_assistant_message(pane, "Hello", source="claude", turn_pos=0)
    r = store.append_assistant_message(pane, "Hello world", source="claude", turn_pos=0)
    assert r.get("appended") and r.get("replaced")
    text = open(r["path"], encoding="utf-8").read()
    assert _sections(text, "assistant") == 1 and "Hello world" in text
    # …and the unanchored fallback (the view-lane sync supplies no positions) still appends.
    r2 = store.append_assistant_message(pane, "Hello world, again", source="claude")
    assert r2.get("appended") and not r2.get("replaced")
    assert _sections(open(r2["path"], encoding="utf-8").read(), "assistant") == 2



def test_user_head_prefix_repaint_stores_each_turn_once(chatdir):
    """The head-prefix problem class (live kimi 2026-07-22: a full-repaint TUI re-prints the
    conversation top-down, so a mid-repaint capture holds a PREFIX of the user-turn sequence).

    Since the terminal became a real ingress door again (chat_history/ingress.py) these rows ARE
    stored — so the ordinal guard is load-bearing rather than moot, and this pins it: the first
    sweep records both turns, the mid-repaint prefix records nothing (everything visible is
    already held at those positions), and a genuinely repeated send records exactly the one new
    turn."""
    from chat_history import store
    pane = _kpane()
    full = ["❯ user", "hi", "", "❯ user", "tell a long story", ""]
    store.sync_messages(pane, full, source="kimi")                 # candidates held…
    s1 = store.sync_messages(pane, full, source="kimi")            # …confirmed on the re-render
    assert s1.get("users") == 2
    # Mid-repaint sweep: only the head of the sequence is visible again — nothing new.
    s2 = store.sync_messages(pane, ["❯ user", "hi", ""], source="kimi")
    assert s2.get("users") == 0
    # The head-prefix guard holds however many times the repaint is swept.
    s3 = store.sync_messages(pane, ["❯ user", "hi", ""], source="kimi")
    assert s3.get("users") == 0
    rec = store.read_chat(store.lookup_chat_id(pane))
    assert [t["text"] for t in rec["turns_detail"]] == ["hi", "tell a long story"]
    assert {t["source"] for t in rec["turns_detail"]} == {"direct_terminal"}



def test_stream_partial_pairs_fold_markdown_insensitive():
    """Live 2026-07-22: a streamed row persists as partial-then-complete pairs where the partial
    carries an inline-code backtick the completion styles away ("Done — `" → "Done — worm_game.py
    …"). The _keep fold compares markdown-insensitively, so the pair collapses to the completion."""
    cap = [
        "✨ make it",
        "● Done — `",
        "● Done — worm_game.py in the sandbox root, verified it launches.",
        "Run it with: `python3 worm_game.py",
        "Run it with: python3 worm_game.py",
    ]
    out = kt.parse(cap, include_tools=False)
    assert out == ["❯ user", "make it", "", "● assistant",
                   "Done — worm_game.py in the sandbox root, verified it launches.",
                   "Run it with: python3 worm_game.py", ""]


def test_shell_output_skips_repainted_tip_rows():
    """A moon-tip row repainted BETWEEN a command's output rows is chrome, not output (moon glyphs
    are not region markers — one glued into a Bash status live 2026-07-22)."""
    from observatory import kimi_tool_call_history as kt
    cap = [
        "● Ran a command",
        "  $ make test",
        "  40 passed",
        "  🌗 · Tip: /plugins: manage plugins",
        "  coverage: 91%",
        "● All green.",
    ]
    calls = kt.extract_tool_calls(cap)
    assert calls == [{"tool": "Bash", "target": "make test", "status": "40 passed\ncoverage: 91%"}]


def test_non_adjacent_provisional_folds_into_settled():
    """The _emit fold merges only neighbours; a repaint can push the in-progress and settled rows
    of one call apart. The final fold pass drops the early render ("Using Write" / status-less
    "Used Write") when the settled row ("· 67 lines") exists anywhere later."""
    from observatory import kimi_tool_call_history as kt
    cap = [
        "● Using Write (worm_game.py)",
        "● Used Write (worm_game.py)",
        "● Ran a command",
        "  $ python3 -m py_compile worm_game.py",
        "  OK",
        "● Used Write (worm_game.py) · 67 lines",
    ]
    calls = kt.extract_tool_calls(cap)
    assert calls == [
        {"tool": "Write", "target": "worm_game.py", "status": "67 lines"},
        {"tool": "Bash", "target": "python3 -m py_compile worm_game.py", "status": "OK"},
    ]



def test_streamed_fence_block_and_span_markers_fold():
    """Live 2026-07-22 (worm-game reply): each stream tick reprints the whole fence block
    ("``` / <code-so-far> / ```"), leaving ["```", A, "```", B, "```"] chains, and a bold span
    opens as a lone "**" line. The tidy pass folds the chain to the longest completion and drops
    emphasis-only lines."""
    cap = [
        "✨ make a small worm game",
        "● Done — worm_game.py is ready. Run it with:",
        "```",
        "python3 worm",
        "```",
        "python3 worm_game.py",
        "```",
        "Eat the * to grow and score 10 points",
        "**",
        "Die by hitting the walls or your own body",
    ]
    out = kt.parse(cap, include_tools=False)
    assert out == ["❯ user", "make a small worm game", "", "● assistant",
                   "Done — worm_game.py is ready. Run it with:",
                   "```", "python3 worm_game.py", "```",
                   "Eat the * to grow and score 10 points",
                   "Die by hitting the walls or your own body", ""]



def test_kimi_rewrapped_turn_still_replaces(chatdir):
    """The live 2026-07-22 failure: sweep 2's re-parse REWRAPPED earlier lines of the streaming
    story (dewrap/fold changed them as completions arrived), so the candidate was NOT a prefix
    extension of the stored body and the turn appended twice. The turn-position anchor makes the
    replace independent of any prefix relation. SINGLE-SOURCE flow: the user turn is recorded by
    the send route; the sweep sees assistant-only streams (emit_user=False)."""
    from chat_history import store
    pane = _kpane()
    store.append_user_message(pane, "tell a long story", from_sendbox=True)
    early = ["● assistant",
             "The town of Marrow's End sat", "Elena Voss arrived on a Thursday", ""]
    later = ["● assistant",
             "The town of Marrow's End sat where the map ran out — a cluster of slate-roofed "
             "houses pressed against a black-rock coast.",
             "Elena Voss arrived on a Thursday, in the rain, with a station wagon.", ""]
    s1 = store.sync_messages(pane, early, source="kimi")
    s2 = store.sync_messages(pane, later, source="kimi")
    assert s1.get("appended") == 1 and s2.get("appended") == 1
    text = open(store._resolve_path(s2["chat_id"]), encoding="utf-8").read()
    assert _sections(text, "user") == 1 and _sections(text, "assistant") == 1
    assert "black-rock coast" in text and "station wagon" in text



def test_non_adjacent_stream_partial_is_dropped():
    """Live 2026-07-22: kimi reprints a region across stream ticks, so a partial row and its
    completion can land LINES APART — '"Somebody has' … two dialogue lines … '"Somebody has to
    keep the light," Elias said.'. _keep folds only neighbours; the tidy pass drops the partial
    in favour of the later completion."""
    cap = [
        "✨ tell a long story",
        '● "Why do you stay?" Marta asked.',
        '"Somebody has',
        '"For who?"',
        '"The ships that pass."',
        '"Somebody has to keep the light," Elias said.',
        "The sea began to change that autumn.",
    ]
    out = kt.parse(cap, include_tools=False)
    assert out == ["❯ user", "tell a long story", "", "● assistant",
                   '"Why do you stay?" Marta asked.',
                   '"For who?"',
                   '"The ships that pass."',
                   '"Somebody has to keep the light," Elias said.',
                   "The sea began to change that autumn.", ""]


def test_fence_language_tag_row_never_joins_its_content():
    """Live 2026-07-22: the continuation join glued a fence's language-tag row to its content row
    ("```bash" + "python3 worm_game.py" — content opens with a lowercase letter, and the tag row
    has no sentence terminator). Fence rows are structural: never a prose continuation."""
    cap = [
        "✨ make a small worm game",
        "● Run it with:",
        "```bash",
        "python3 worm_game.py",
        "```",
        "One caveat: it needs a real terminal.",
    ]
    out = kt.parse(cap, include_tools=False)
    assert out == ["❯ user", "make a small worm game", "", "● assistant",
                   "Run it with:",
                   "```bash",
                   "python3 worm_game.py",
                   "```",
                   "One caveat: it needs a real terminal.", ""]


def test_overlap_repeat_glue_drops_the_partial_copy():
    """Live 2026-07-22: the repaint restarted EARLIER than the paragraph start, so the line holds
    the full text up to the truncation immediately followed by a repeat of its own tail —
    "…That's the arrangement" + "they follow it in, … That's the arrangement." Drop the partial
    copy, keep the complete reprint."""
    head = '…they look for this light, and '
    tail = ('they follow it in, and they remember, for an hour or two, what they were." He looked '
            'at Tomas, and his eyes were kind and very tired. "I fell off this tower eleven years '
            'ago, boy. The sea kept me. But it lets me tend the lamp, because someone has to, and '
            "I'm already here. That's the arrangement")
    cap = [
        "✨ tell a long story",
        "● The Night of the Herring Moon",
        head + tail + tail + '."',      # full-minus-period glued to the tail's complete reprint
        "The Inheritance",
    ]
    out = kt.parse(cap, include_tools=False)
    assert out == ["❯ user", "tell a long story", "", "● assistant",
                   "The Night of the Herring Moon",
                   head + tail + '."',
                   "The Inheritance", ""]


def test_identical_long_line_from_stale_scrollback_row_is_dropped():
    """Live 2026-07-22: after the repaint-restart fix, a stale scrollback row and its final
    reprint are the SAME long line at two positions in one section — keep the first only.
    Short lines may legitimately repeat and are kept."""
    para = ('"The sea keeps some," Dren said simply. "It always has. That\'s not cruel, it\'s '
            'just true. And those that it keeps — they still need to find their way home."')
    cap = [
        "✨ tell a long story",
        "● The Night of the Herring Moon",
        para,
        "The Inheritance",
        "Yes.",
        para,                 # the final reprint of the same row, later in the strip
        "Yes.",
        "The Light at Vessamar",
    ]
    out = kt.parse(cap, include_tools=False)
    assert out == ["❯ user", "tell a long story", "", "● assistant",
                   "The Night of the Herring Moon",
                   para,
                   "The Inheritance",
                   "Yes.",
                   "Yes.",                 # short repeat is legitimate prose — kept
                   "The Light at Vessamar", ""]


def test_within_line_repaint_glue_is_split():
    """Live 2026-07-22: a region repaint shifted the paragraph by a row, so ONE terminal row held
    the end of a truncated paint glued to the start of its full reprint ("…burns like clockOld
    Marta, who ran…"). No segment marker at the glue point, so the line reaches the tidy pass
    whole; the head is a strict prefix of the tail — keep the tail (the complete reprint)."""
    frag = ('Old Marta, who ran the fish stall at the harbor, was the first to notice — or at '
            'least the first to say it out loud. "Someone\'s still trimming that wick," she said, '
            'wrapping a mackerel in yesterday\'s newspaper. "I\'ve been down this dock every '
            'morning for forty years. That light burns like clock')
    full = frag + 'work, and nobody\'s climbed that hill since Dren fell."'
    cap = [
        "✨ tell a long story",
        "● The Lighthouse at Vessamar",
        frag + full,          # one glued strip row, no marker at the boundary
        "Dren had been the last keeper.",
    ]
    out = kt.parse(cap, include_tools=False)
    assert out == ["❯ user", "tell a long story", "", "● assistant",
                   "The Lighthouse at Vessamar",
                   full,
                   "Dren had been the last keeper.", ""]


# ── "Preparing changes…" progress chrome (live defect 2026-07-24) ─────────────
# While kimi prepares a large Write/Edit it paints a LIVE byte-counter progress line that
# repaints hundreds of times; verified: 2,826 "Preparing changes... N B · Ns elapsed" frames
# stored as chat prose inside ONE assistant section. The chrome rule drops the frames, keeps
# the prose, and the tool extractor still sees exactly the one Write the frames belonged to.

_PROGRESS_CAP = (
    ["✦ make a small python worm game", "● I'll build it in the sandbox."]
    + [f"Preparing changes... {n} B · {n // 60}s elapsed" for n in range(20, 4020, 20)]  # 200 frames
    + ["● Used Write (worm_game.py)",
       "  ╭─  +3 /home/user/agent_observatory_v1/sandbox/worm_game.py  ──────",
       "  │  1 + import curses",
       "  ╰──────────────────────────────────────────────────────────────",
       "● Done — worm_game.py is in the sandbox. Run it with: python3 worm_game.py",
       "── input ──────────────────────────────────────────────────────────"]
)


def test_preparing_changes_progress_frames_never_reach_chat():
    out = kt.parse(_PROGRESS_CAP, include_tools=False)
    blob = "\n".join(out)
    assert "Preparing changes" not in blob
    assert "elapsed" not in blob
    # the real reply prose on both sides of the frame storm survives, as ONE assistant turn
    assert out.count("● assistant") == 1
    assert "I'll build it in the sandbox." in blob
    assert "Done — worm_game.py is in the sandbox. Run it with: python3 worm_game.py" in blob


def test_preparing_changes_frames_are_not_tool_rows():
    calls = ktool.extract_tool_calls(_PROGRESS_CAP)
    # the Write the frames belonged to lands as exactly ONE settled row; frames carry no verb
    assert calls == [{"tool": "Write", "target": "worm_game.py", "status": ""}]


def test_preparing_changes_prose_mention_is_kept():
    # structure-anchored: no `<size> · <N>s elapsed` -> real prose, NEVER dropped
    out = kt.parse(["✦ what are you doing?",
                    "● I am preparing changes to the plan now, one moment.",
                    "── input ──"], include_tools=False)
    assert "I am preparing changes to the plan now, one moment." in "\n".join(out)


def test_glued_progress_frame_row_is_chrome():
    # a strip render can glue several in-place repaints onto ONE row — still pure chrome
    glued = ("Preparing changes... 88 B · 0s elapsed  Preparing changes... 122 B · 0s elapsed"
             " Preparing changes... 7.1 KB · 39s elapsed")
    out = kt.parse(["✦ hi", "● working on it.", glued, "● done.", "── input ──"],
                   include_tools=False)
    blob = "\n".join(out)
    assert "Preparing changes" not in blob and "working on it." in blob and "done." in blob


def test_applying_changes_sibling_progress_is_chrome():
    # frames landing INSIDE an open assistant turn (the live shape) still drop, prose survives
    out = kt.parse(["✦ hi", "● on it.",
                    "Applying changes... 2.4 KB · 3s elapsed",
                    "Applying changes… 2.5 KB · 4s",
                    "● all applied.", "── input ──"], include_tools=False)
    blob = "\n".join(out)
    assert "Applying changes" not in blob and "on it." in blob and "all applied." in blob


def test_todolist_using_args_frame_drops_settles_to_bare_row():
    """Live 2026-07-25 (run-0002 tool sweep): kimi 0.28.1 paints the todo-write's RUNNING frame
    with the first item as args ("● Using TodoList (Test read-only tools)") and SETTLES to the
    bare "● Used TodoList". Kept, the args frame never folds (targets differ) and sat in the
    tool-call store as a phantom second row for one invocation. Drop the frame — the bare row
    is the durable record. A non-whitelist Using(args) row and a settled Used(args) row stay."""
    cap = [
        "● Using TodoList",
        "● Using TodoList (Test read-only tools)",
        "● Used TodoList",
        "● Using Write (x.py)",
        "● Used Write (x.py) · 3 lines",
        "● Used Glob (*.py) · 102 files",
    ]
    calls = ktool.extract_tool_calls(cap)
    assert calls == [
        {"tool": "TodoList", "target": "", "status": ""},
        {"tool": "Write", "target": "x.py", "status": "3 lines"},
        {"tool": "Glob", "target": "*.py", "status": "102 files"},
    ]


# ── store-level: kimi arms the stale-representation gate (run-0002 live evidence) ─────────

def test_kimi_stale_rerepresentation_of_earlier_turn_is_skipped(chatdir):
    """Live 2026-07-25 (run-0002 tool sweep): mid tool-turn repaints re-presented EARLIER turns
    at the new turn position and the append fork stored them — the story re-appended with a
    ONE-char re-parse diff (exact-hash blind), the worm turn re-appended minus one stray line.
    With the gate armed, both re-presentation shapes die at Tier B; the file keeps ONE copy."""
    from chat_history import store
    pane = _kpane()
    story = ("The Lighthouse at the End of the Map\n"
             "Elias Thorne had been the keeper of the Gannet Rock lighthouse for twenty-three "
             "years, and in all that time, the light had never gone out. Not during the storm "
             "of '89 that took the Mercy Anne and her crew of eleven. The mainlanders thought "
             "he was mad. Perhaps he was. But the light stayed on, and ships stayed off the "
             "rocks, and that was the entire arithmetic of his life. " * 3).strip()
    worm = ("I'll create a small terminal-based worm game using Python's built-in curses module "
            "— no dependencies needed. Done — worm_game.py is ready. Run it with: python3 "
            "worm_game.py. Controls: arrow keys or WASD, q to quit.")
    store.append_assistant_message(pane, story, source="kimi", turn_pos=0)
    store.append_assistant_message(pane, worm, source="kimi", turn_pos=1)
    # the live shapes: the story again at the NEW position with a one-char re-parse diff…
    stale_story = store.append_assistant_message(pane, story.replace("keeper", "kee per", 1),
                                                 source="kimi", turn_pos=2)
    # …and the worm turn again minus one stray "•" line (here: one word dropped)
    stale_worm = store.append_assistant_message(pane, worm.replace(" — no dependencies needed", "", 1),
                                                source="kimi", turn_pos=2)
    assert stale_story.get("skipped") == "stale-representation" and not stale_story.get("appended")
    assert stale_worm.get("skipped") == "stale-representation" and not stale_worm.get("appended")
    text = open(stale_story["path"], encoding="utf-8").read()
    assert _sections(text, "assistant") == 2


def test_kimi_gate_keeps_growth_replace_and_genuine_new_turns(chatdir):
    """Arming the gate must not touch kimi's own lanes: the streaming turn still grows in place
    (growth-shaped exemption → the fork), and a genuine new turn that shares vocabulary with an
    earlier one still appends (Tier B's 0.60 bar is nowhere near)."""
    from chat_history import store
    pane = _kpane()
    store.append_user_message(pane, "tell a long story", from_sendbox=True)
    early = ["● assistant", "The town of Marrow's End sat", "Elena Voss arrived on a Thursday", ""]
    later = ["● assistant",
             "The town of Marrow's End sat where the map ran out — a cluster of slate-roofed "
             "houses pressed against a black-rock coast.",
             "Elena Voss arrived on a Thursday, in the rain, with a station wagon.", ""]
    s1 = store.sync_messages(pane, early, source="kimi")
    s2 = store.sync_messages(pane, later, source="kimi")
    assert s1.get("appended") == 1 and s2.get("appended") == 1
    # a genuine NEW turn about the same place — must append, not die as a "re-presentation".
    # The real sweep shape: the follow-up question is stored (send box), and the full re-parse
    # stream re-presents the story (hash-skipped) ahead of the new reply block.
    store.append_user_message(pane, "was that fun?", from_sendbox=True)
    s3 = store.sync_messages(pane, later + ["● assistant",
                                            "Yes — Marrow's End was fun to write; the slate roofs "
                                            "and the sea did most of the work.", ""], source="kimi")
    assert s3.get("appended") == 1
    text = open(store._resolve_path(s3["chat_id"]), encoding="utf-8").read()
    assert _sections(text, "assistant") == 2


# ── tool-turn chrome leaks (live run-0002, 2026-07-25 — verbatim shapes) ──────

def test_tool_turn_chrome_never_leaks_into_chat():
    """The re-run pane's sweep section held: for-path progress frames (with script tails glued
    on), ○ pending todo rows, ● todo ITEM rows (they wear the reply bullet — each closed the
    tool region and landed as prose, then the call's $ command / script body leaked behind
    them). All are panel/tool body — the chat keeps ONLY the reply prose around them."""
    cap = [
        "✦ safely test all your tool calls in the sandbox",
        "● I'll run a quick pass over the tools, all inside the sandbox.",
        "● Using TodoList (Test file tools)",
        "   ● Test file tools",
        "   ○ Test cron/goal/task tools",
        "   ○ Test web/media/agent tools",
        "● Used TodoList",
        "● Running a command",
        "   $ python3 - <<'EOF'",
        "     import zlib, struct",
        "Preparing changes for tool_smoke/test.txt... 99 B · 2s elapsed import zlib, struct def chunk(t, d):",
        "○ Destructive cleanup in sandbox ihdr = struct.pack('>IIBBBBB', 2, 2, 8, 2, 0, 0, 0)",
        "Preparing changes for tool_smoke/test.txt... 99 B · 3s elapsed",
        "     print('png-ok')",
        "EOF",
        "● Ran a command",
        "   png-ok",
        "● File tools work. Now Bash next.",
        "── input ──",
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    for leak in ("Preparing changes", "Test file tools", "Test cron/goal", "Test web/media",
                 "Destructive cleanup", "python3", "import zlib", "ihdr", "png-ok", "EOF"):
        assert leak not in blob, f"tool-turn chrome leaked into chat: {leak!r}"
    assert "I'll run a quick pass over the tools, all inside the sandbox." in blob
    assert "File tools work. Now Bash next." in blob      # mentions, but is not, an item — kept
    assert out.count("● assistant") == 1


def test_preparing_changes_for_path_variant_is_chrome():
    out = kt.parse(["✦ hi", "● on it.",
                    "Preparing changes for tool_smoke/test.txt... 99 B · 2s elapsed",
                    "● done.", "── input ──"], include_tools=False)
    blob = "\n".join(out)
    assert "Preparing changes" not in blob and "on it." in blob and "done." in blob


def test_todo_item_mention_in_prose_is_kept():
    # the echo-rule boundary: only an EXACT bullet-of-the-item drops; prose mentioning it stays
    out = kt.parse(["✦ hi",
                    "● Using TodoList (Test file tools)",
                    "   ○ Test file tools",
                    "● Used TodoList",
                    "● Done — the test file tools row is handled.",
                    "── input ──"], include_tools=False)
    blob = "\n".join(out)
    assert "Done — the test file tools row is handled." in blob
    assert "Test file tools\n" not in blob


# ── dialog/panel chrome (live run-0002 third pane, 2026-07-25 — verbatim shapes) ──

_DIALOG_CAP = [
    "✦ safely test all your tool calls in the sandbox",
    "● Web tools pass. Update todos, then subagent tools.",
    " ⠋ Explore Agent Queued (Probe Agent tool) · 0 tools · 0s",
    "   Press Ctrl+B to run in background",
    "   · 0 tools",
    "   ● Subagent tools",
    "● Agent works. Now AgentSwarm — must be the only tool call in the response.",
    "  001 README.md",
    "  001 Queued...",
    "  001 [⣄⣀⣀⣀⣀⣀⣀⣀] Simple.",
    "● Swarm works. Now the question tool (background) and goal tools.",
    "  question",
    "   Probe    Submit",
    "? This is a tool probe — did this question appear correctly?",
    "   → [1] Yes, it appeared",
    "     [2] No / dismissed",
    "   ↑↓ select  1-3 / ↵ choose  ←/→/tab switch  esc cancel",
    "  Ready to submit your answers?",
    "   ↑/↓ select · 1/2/3 choose · ↵ confirm",
    " ● question task started in background (This is a tool probe — did this question appear correctly?)",
    " ● question task completed in background (This is a tool probe — did this question appear correctly?)",
    "● Collected your answers",
    "Q  This is a tool probe — did this question appear correctly?",
    "- Yes, it appeared",
    "   ▶ Approve CreateGoal?",
    "   Done when: GetGoal returns this goal record",
    "   ▶ 1. Switch to Auto and start",
    "      Best if you want Kimi Code to keep working while you are away. Tools are approved automatically, and questions are skipped.",
    "     2. Keep YOLO and start",
    "     3. Do not start",
    '   Tool "CreateGoal" was not run because the approval request was cancelled.',
    "● Question and goal tools work. Cleaning up now.",
    "── input ──",
]


def test_dialog_and_panel_chrome_never_reaches_chat():
    out = kt.parse(_DIALOG_CAP, include_tools=False)
    blob = "\n".join(out)
    for leak in ("Press Ctrl+B", "· 0 tools", "Subagent tools", "Queued", "001", "Probe",
                 "esc cancel", "↑", "→ [1]", "[2]", "Ready to submit", "Approve CreateGoal",
                 "Done when:", "Switch to Auto", "Keep YOLO", "Do not start", "was not run",
                 "question task", "Best if you want", "may still ask you questions",
                 "goal command", "Submit", "? This is"):
        assert leak not in blob, f"dialog/panel chrome leaked into chat: {leak!r}"
    # the reply prose and the settled Q&A record (§8) survive
    for kept in ("Web tools pass. Update todos, then subagent tools.",
                 "Agent works. Now AgentSwarm — must be the only tool call in the response.",
                 "Swarm works. Now the question tool (background) and goal tools.",
                 "Collected your answers",
                 "Q  This is a tool probe — did this question appear correctly?",
                 "- Yes, it appeared",
                 "Question and goal tools work. Cleaning up now."):
        assert kept in blob, f"real content dropped: {kept!r}"


def test_started_background_question_notification_is_chrome():
    # verbatim ring shape: a ● bulleted header + indented task_id / description detail rows —
    # a tool header whose details are region body, never chat
    out = kt.parse(["✦ hi",
                    " ● Started background question",
                    "   task_id: question-0kr4xt76",
                    "   description: This is a tool probe — did this question appear correctly?",
                    "● noted.", "── input ──"], include_tools=False)
    blob = "\n".join(out)
    assert "Started background question" not in blob and "task_id" not in blob \
        and "description:" not in blob and "noted." in blob


def test_checked_goal_block_is_chrome_not_chat():
    out = kt.parse(["✦ hi",
                    "● Checked goal · no goal",
                    "No current goal.",
                    "● on to the tests.", "── input ──"], include_tools=False)
    blob = "\n".join(out)
    assert "Checked goal" not in blob and "No current goal." not in blob \
        and "on to the tests." in blob


def test_colonless_k27_status_bar_variant_is_chrome_even_glued_mid_prose():
    """Live run-0002 fifth pane (2026-07-25): a rebranded status bar — 'yolo  K2.7 Coding
    thinking  ~/cwd  master [+365]' (no colon, no effort word, 'Coding' between model and
    'thinking') — evaded both the bar rule and the segment lookahead, so it repainted INTO the
    story rows and the glue stored as prose. Both variants die; the prose around the glue stays."""
    cap = [
        "✦ tell a long story",
        "● The Lighthouse Keeper's Last Letter",
        "In the autumn of 1887, a yolo  K2.7 Coding thinking  ~/agent_observatory_v1/sandbox  master [+365]",
        "supply boat named The Gannet threaded its way through the fog.",
        "yolo  K2.7 Coding thinking  ~/agent_observatory_v1/sandbox  master [+365]   /tasks to check progress",
        " yolo  K3 thinking: high  ~/agent_observatory_v1/sandbox  master [+365]",
        "It was delivered at last.",
        "── input ──",
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    for leak in ("yolo", "K2.7 Coding", "thinking", "master [+", "/tasks to check"):
        assert leak not in blob, f"status-bar variant leaked into chat: {leak!r}"
    assert "The Lighthouse Keeper's Last Letter" in blob
    assert "It was delivered at last." in blob


def test_goal_mode_status_bars_and_goal_status_rows_are_chrome():
    """Live run-0002 sixth pane: the goal-mode bars — '<goal title> auto  [goal active · 23s ·
    0 turns]  K2.7 Coding thinking  ~/cwd  master [+365]' (one with a prose tail glued on) and
    'auto swarm  K2.7 Coding thinking  ~/cwd …' — plus the goal status rows ('Started goal (…)
    · active', 'Goal active: …', '0 turns · 0 tokens · 0s') stored as prose. All die; the
    narration bullet 'Starting goal (…)' and the glued prose tail stay."""
    cap = [
        "✦ safely test all your tool calls in the sandbox",
        "● Let me test the goal tools next.",
        "● Starting goal (Sandbox tool test goal)",
        "Started goal (Sandbox tool test goal) · active",
        "Goal active: Sandbox tool test goal",
        "0 turns · 0 tokens · 0s",
        "Run short tool-call smoke tests auto  [goal active · 23s · 0 turns]  K2.7 Coding thinking  ~/agent_observatory_v1/sandbox  master [+365]",
        "Run short tool-call smoke tests auto  [goal active · 25s · 0 turns]  K2.7 Coding thinking  ~/agent_observatory_v1/sandbox  master [+365] subagents. ReadMediaFile - I can create a small PNG image using Python and read it.",
        "auto swarm  K2.7 Coding thinking  ~/agent_observatory_v1/sandbox  master [+365]",
        "● Goal tools work. Moving on.",
        "── input ──",
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    for leak in ("goal active", "Goal active", "0 turns · 0 tokens", "Started goal",
                 "auto swarm", "auto  [", "K2.7 Coding", "master [+"):
        assert leak not in blob, f"goal-mode chrome leaked into chat: {leak!r}"
    assert "Let me test the goal tools next." in blob
    assert "Starting goal (Sandbox tool test goal)" in blob          # the narration bullet stays
    assert "subagents. ReadMediaFile - I can create a small PNG image using Python and read it." in blob
    assert "Goal tools work. Moving on." in blob


def test_task_chip_and_torn_bar_heads_are_chrome():
    cap = [
        "✦ hi",
        "● on it.",
        "● Using TodoList (Run short tool-call smoke tests)",
        "   ● Run short tool-call smoke tests",
        "   ○ Clean up scratch dir",
        "● Working through the list.",
        "Run short tool-call smoke tests auto  K2.7 Coding thinking  [1 task running]  ~/agent_observatory_v1/sandbox  master [+365]",
        "Run short tool-call smoke tests auto swarm  [goal budget, then complete goal.",
        "Run short tool-call smoke tests auto swarm  [goal",
        "auto  [1 task running]  K2.7 Coding thinking  ~/agent_observatory_v1/sandbox  master [+365]",
        "set to auto [update] is fine prose.",
        "● moving on now.",
        "── input ──",
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    for leak in ("Run short", "auto swarm", "K2.7 Coding", "[1 task running]", "master [+"):
        assert leak not in blob, f"bar variant leaked into chat: {leak!r}"
    assert "[goal budget, then complete goal." in blob
    assert "set to auto [update] is fine prose" in blob
    assert "moving on now." in blob


def test_activity_label_prefix_peels_off_thinking_and_bar_rows():
    """Live run-0002 pane 6: the current todo item doubles as the activity label painted at the
    start of live thinking/bar rows ('Run short tool-call smoke tests fine. I can now test
    TaskStop…'). Peel the label: thinking prose stays, bar remnants die, the bare label row dies."""
    cap = [
        "✦ safely test all your tool calls",
        "● Starting the smoke tests.",
        "● Using TodoList (Run short tool-call smoke tests)",
        "   Todo",
        "   ● Run short tool-call smoke tests",
        "   ○ Clean up scratch dir",
        "   … +1 more (0 done) · ctrl+t to expand",
        "● Working through the list.",
        "Run short tool-call smoke tests fine. I can now test TaskStop with a new background task.",
        "Run short tool-call smoke tests short-lived goal? And AgentSwarm? And Read",
        "Run short tool-call smoke tests auto swarm  [goal budget, then complete goal.",
        "Run short tool-call smoke tests",
        "● TaskStop works.",
        "── input ──",
    ]
    out = kt.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "Run short tool-call smoke tests" not in blob
    assert "auto swarm" not in blob
    assert "fine. I can now test TaskStop with a new background task." in blob
    assert "short-lived goal? And AgentSwarm? And Read" in blob
    assert "[goal budget, then complete goal." in blob
    assert "TaskStop works." in blob
