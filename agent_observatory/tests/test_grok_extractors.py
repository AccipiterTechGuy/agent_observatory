"""grok (xAI Build CLI) best-effort extractors + the chat numbered-preview drop. Grok exposes file
writes only in reply prose ("Created x.txt …") with a numbered content preview above it."""
from __future__ import annotations

from pathlib import Path

from observatory import grok_tool_call_history as gt
from observatory import grok_code_history as gc
from observatory import grok_transcript
from observatory import history_extractors


def test_tool_calls_from_reply_prose():
    lines = [
        "Created hi2_grok.txt with the word hi.",
        "Wrote snake.py",
        "Updated config.py to add a flag.",
        "◆ Thought for 0.5s",                 # hook, not a tool
        "Created a plan for the refactor",    # no filename -> not a write
        "I wrote snake.py earlier",           # verb not at line start -> ignored
    ]
    got = [(t["tool"], t["target"]) for t in gt.extract_tool_calls(lines)]
    assert got == [("Write", "hi2_grok.txt"), ("Write", "snake.py"), ("Edit", "config.py")]


def test_code_changes_with_numbered_preview_above():
    """The preview above an announcement is that announcement's diff. The `Updated config.py`
    line has no preview at all, so it leaves no CODE entry — code history holds code, or nothing;
    the fact of that invocation lives in the tool-call store (see
    ``test_a_change_without_a_visible_preview_is_a_tool_call_not_a_code_entry``)."""
    lines = [
        "1  hi",
        "2  bye",
        "Created notes.txt with two lines.",
        "Updated config.py to add a flag.",
    ]
    got = gc.extract_code_changes(lines)
    assert [(c["tool"], c["file_path"]) for c in got] == [("Write", "notes.txt")]
    assert got[0]["diff"].splitlines() == ["1  hi", "2  bye"]
    assert ("Edit", "config.py") in [(t["tool"], t["target"]) for t in gt.extract_tool_calls(lines)]



def test_no_false_positive_on_ordinary_prose():
    assert gt.extract_tool_calls(["Created a beautiful design", "It updated automatically."]) == []
    assert gc.extract_code_changes(["Created a beautiful design", "the report.docx mentions costs"]) == []


def test_chat_drops_numbered_preview_so_replies_dedup():
    cap = [
        "❯ Write hi to hi.txt",
        "◆ Thought for 0.5s",
        "11:18 PM",                            # stranded turn timestamp -> chrome
        "1  hi",                               # code preview -> must NOT land in chat
        "Created hi.txt with the word hi.",
        "◆ stop  [hooks: 2]",
        "Turn completed in 2s.",
    ]
    out = grok_transcript.parse(cap, include_tools=False)
    assert "1  hi" not in out
    assert "11:18 PM" not in out
    assert "Created hi.txt with the word hi." in out
    assert "❯ user" in out and "● assistant" in out


def test_chat_drops_flicker_pollution():
    # Audit 2026-06-28: grok's chat had ballooned to 1148 lines (reply repeated 64×). Each line below
    # is a REAL leaked artifact from that capture; NONE may survive into the chat, and the clean reply
    # must (once the varying junk is gone, the repeated clean reply is byte-identical and dedups).
    cap = [
        "❯ write snake",
        "8;2;138;138;138;48;2;20;20;20m⠀⠀⢀⠄",                              # leaked SGR + braille
        "108;108;108;48;2;20;20;20m    post_tool_use",                       # SGR + hook-event name
        "5;104;48;2;6;56;6mself):",                                          # SGR + code fragment
        "200",                                                               # bare gutter/line number
        "151",
        "❙  ◈ 1 more",                                                       # collapse glyphs
        'Search "**/venv/**" (100 matches)  [hooks: 1]',                     # tool line + hooks tag
        "Read /home/user/x/snake_audit_claude.py (1-80 of 236)  [hooks: 1]",
        "⠧ Waiting… 0.3s",                                                   # braille spinner
        "Thoug t for 0.8s",                                                  # flicker-mangled ◆ Thought
        ".  hortcuts",                                                       # mangled Ctrl+. shortcuts
        "Update: v0.2.72 available — press ctrl+u to restart",               # upgrade banner
        "3H    while True:",                                                 # leaked cursor escape + code
        "Created snake_audit_grok.py — a classic Snake game with pygame.",   # THE clean reply (keep)
        "Worked for 1s.",
    ]
    out = grok_transcript.parse(cap, include_tools=False)
    joined = "\n".join(out)
    for leak in ("post_tool_use", "self):", "200", "151", "◈", "❙", "[hooks",
                 "Waiting", "Thoug", "hortcuts", ";20;20m", "⠀", "Update:", "while True"):
        assert leak not in joined, f"flicker junk leaked into chat: {leak!r}"
    assert "Created snake_audit_grok.py — a classic Snake game with pygame." in out


def test_registered_in_dispatch():
    fns = history_extractors.extractors_for("grok")
    assert fns is not None and fns[0] is gt.extract_tool_calls and fns[1] is gc.extract_code_changes


def test_live_creating_box_writes_code_and_tool():
    """Live 2026-07-19 probe: ``◆ Creating snake.py`` + │-prefixed numbered rows BELOW.

    The pre-fix extractors only saw ``Created <file>`` with preview ABOVE and returned
    empty code_history / tool_calls on a turn that really wrote the file.
    """
    from pathlib import Path
    cap = (Path(__file__).parent / "fixtures" / "grok_live_creating_snake_20260719.txt"
           ).read_text(encoding="utf-8").splitlines()
    code = gc.extract_code_changes(cap)
    tools = gt.extract_tool_calls(cap)
    assert code and code[0]["file_path"] == "snake.py" and code[0]["tool"] == "Write"
    assert "import pygame" in code[0]["diff"] or "import curses" in code[0]["diff"]
    assert any(t["tool"] == "Write" and t["target"] == "snake.py" for t in tools)
    # Chat must drop the numbered code body + Creating header. The fixture is a mid-write
    # screen (hi turn already has Worked for; snake turn not finished), so the completion
    # gate correctly suppresses the incomplete snake narration — only the completed hi
    # reply (and the user prompt) may appear.
    chat = "\n".join(grok_transcript.parse(cap, include_tools=False))
    assert "import pygame" not in chat
    assert "◆ Creating" not in chat
    assert "make a small snake game in snake.py" in chat  # user turn always kept


def test_creating_prose_is_not_a_write():
    """Anti-overreach: 'Creating files is easy…' is prose, not a Write tool call."""
    lines = ["Creating files is easy if you plan first.", "I created a plan for the team."]
    assert gt.extract_tool_calls(lines) == []
    assert gc.extract_code_changes(lines) == []


# ---- VALIDATION nro 7 (grok), run 2026-07-26_0002 — the executed-tool LEDGER (card §4c) ----
#
# The fixture is the operator's live capture from 2026-07-24 (pane_logs/.../7e6cd560efca.log,
# rows 13-23 verbatim): grok's synchronized-update repaint smeared the whole ledger table onto a
# handful of 2000-char lines with the ├──┼──┤ separators embedded, a row wrapped mid-cell across
# the line boundary, and its own scrollbar column painted through the cells. Every named tool in
# it produced ZERO rows before this card.

_LEDGER = (Path(__file__).parent / "fixtures"
           / "grok_live_tool_ledger_smeared_20260724.txt").read_text(encoding="utf-8").splitlines()


def test_smeared_ledger_table_yields_one_row_per_executed_tool():
    rows = gt.extract_tool_calls(_LEDGER)
    targets = [r["target"] for r in rows]
    for name in ("web_search", "web_fetch", "open_page", "open_page_with_find",
                 "search_tool (tasks)", "search_tool (example-mcp-vault)",
                 "run_terminal_command (probe)", "todo_write"):
        assert name in targets, name          # the card's eight; all zero before the fix
    assert len(targets) == len(set(targets))  # no duplicates
    assert all(r["status"] for r in rows)     # every row carries its result cell


def test_ledger_row_wrapped_across_the_captured_line_is_rejoined():
    """The `kill_command_or_subagent` row's result cell was cut by the line boundary
    ("bogus id → "not found" (gra" + "ceful)"). Concatenating the capture rejoins it."""
    row = next(r for r in gt.extract_tool_calls(_LEDGER)
               if r["target"] == "kill_command_or_subagent")
    assert row["status"].endswith("(graceful)")


def test_column_truncated_tool_name_is_rejoined():
    """The card's wrap shape: the name column cut `search_tool (example-mcp-vault)` in half and
    the remainder landed on the next visual row."""
    cap = ["│ search_tool (example-mcp- │ ✅ │ schemas only — 5 tools listed │",
           "│ vault)                    │    │                              │"]
    rows = gt.extract_tool_calls(["│ Tool │ Result │ Note │"] + cap)
    assert [r["target"] for r in rows] == ["search_tool (example-mcp-vault)"]
    assert rows[0]["tool"] == "search_tool"


def test_spinner_glyph_inside_a_cell_is_stripped():
    cap = ["│ Tool │ Result │",
           "│ web_⠹search │ 200 ⠧OK │"]
    rows = gt.extract_tool_calls(cap)
    assert rows == [{"tool": "web_search", "target": "web_search", "status": "200 OK"}]


def test_mcp_shapes_listing_produces_no_tool_calls():
    """THE TRAP: below the ledger grok DOCUMENTS MCP schemas ("no execute") — a bullet list, and
    a `│ Tool │ Why │` table of what it deliberately did NOT run. Neither is a tool call."""
    listing = [l for l in _LEDGER if "MCP shapes" in l or "tasks__list — no required" in l]
    assert listing                                   # the fixture really carries it
    assert gt.extract_tool_calls(listing) == []
    skipped = ["│ Tool                             │ Why                          │",
               "│ use_tool                         │ Live MCP actions — shape only │",
               "│ scheduler_*                      │ Durable jobs                  │"]
    assert gt.extract_tool_calls(skipped) == []


def test_well_formed_two_column_ledger_is_read():
    """The tidy render (live 2026-07-26 pane 45119faee24c): one row per screen line, two columns,
    no ✅ glyph — the result cell reads "ok (…)". Capture must not depend on the glyph."""
    cap = [
        "     ┌───────────────────────┬──────────────────────┐",
        "     │ Tool                  │ Result               │",
        "     ├───────────────────────┼──────────────────────┤",
        "     │ run_terminal_command  │ ok (shell-ok)        │",
        "     ├───────────────────────┼──────────────────────┤",
        "     │ rm (destructive, sandbox only) │ ok (rm-ok)  │",
        "     └───────────────────────┴──────────────────────┘",
    ]
    rows = gt.extract_tool_calls(cap)
    assert [(r["tool"], r["target"], r["status"]) for r in rows] == [
        ("run_terminal_command", "run_terminal_command", "ok (shell-ok)"),
        ("rm", "rm (destructive, sandbox only)", "ok (rm-ok)"),
    ]


def test_file_mutation_path_still_emits_write_and_edit_beside_the_ledger():
    """KEEP the existing path untouched: prose announcements and ledger rows coexist."""
    cap = ["Created worm_play.py with a curses board.",
           "│ Tool │ Result │",
           "│ write │ ok (_tool_test.txt) │"]
    rows = gt.extract_tool_calls(cap)
    assert rows[0] == {"tool": "Write", "target": "worm_play.py", "status": ""}
    assert {"tool": "write", "target": "write", "status": "ok (_tool_test.txt)"} in rows


def test_a_plain_data_table_is_not_a_tool_ledger():
    """Anti-overreach: grok draws box tables for the user all the time. Without a Tool/Result
    header — and without identifier-shaped names carrying an outcome — nothing is captured."""
    cap = ["│ City      │ Population │",
           "│ Athens  │ 658000     │",
           "│ Tampere   │ 244000     │"]
    assert gt.extract_tool_calls(cap) == []


def test_numbered_blank_line_does_not_truncate_the_preview():
    """Live 2026-07-26 (pane de1c56bca12c): grok displayed all 133 rows of worm_classic.py, and
    the code store held TWO — the walk stopped at line 3, the file's first blank line, which
    renders as a bare gutter number. A numbered blank continues the preview when it is the next
    line in sequence."""
    cap = [
        "     ◆ Creating worm_classic.py",
        "         1  #!/usr/bin/env python3",
        "         2  \"\"\"Small classic worm game.\"\"\"",
        "         3",
        "         4  import random",
        "         5",
        "         6  CELL = 20",
        "     Created worm_classic.py — a small terminal worm game.",   # the box has ENDED
    ]
    got = gc.extract_code_changes(cap)
    assert len(got) == 1 and got[0]["file_path"] == "worm_classic.py"
    rows = got[0]["diff"].splitlines()
    assert len(rows) == 6
    assert rows[2] == "3" and rows[-1].endswith("CELL = 20")


def test_out_of_sequence_bare_number_still_ends_the_preview():
    """Anti-overreach: grok paints a bare 1-4 digit counter down the right edge too. A number
    that does not continue the preview's own sequence closes it."""
    cap = [
        "     ◆ Creating small.py",
        "         1  print(1)",
        "         2  print(2)",
        "        87",                       # the right-edge gutter counter, not line 3
        "     Some prose after the box.",
    ]
    rows = gc.extract_code_changes(cap)[0]["diff"].splitlines()
    assert rows == ["1  print(1)", "2  print(2)"]


def test_half_painted_result_cell_is_not_recorded():
    """Live 2026-07-26 (pane de1c56bca12c): the ledger is drawn cell by cell, so one sweep caught
    `search_replace` with the result still being written — `OK (` — and the finished
    `OK (probe-v1 → probe-v2)` landed beside it as a SECOND row. The half-written render is
    skipped; the completed one is stored once."""
    half = ["│ Tool │ Result │", "│ search_replace │ OK ( │"]
    whole = ["│ Tool │ Result │", "│ search_replace │ OK (probe-v1 → probe-v2) │"]
    assert gt.extract_tool_calls(half) == []
    assert gt.extract_tool_calls(whole) == [
        {"tool": "search_replace", "target": "search_replace", "status": "OK (probe-v1 → probe-v2)"}]
    # a status that merely CONTAINS an arrow is complete, not dangling
    ok = ["│ Tool │ Result │", "│ image_gen │ OK → images/1.jpg │"]
    assert gt.extract_tool_calls(ok)[0]["status"] == "OK → images/1.jpg"


def test_write_announcement_forms_are_recognised():
    """Grok's write announcement does not keep one shape, and at the board geometry (122x43) it
    is the ONLY surviving trace of the write — the `◆ Creating <file>` box and its numbered
    preview scroll past between two 8 s sweeps. Live 2026-07-26 forms, all previously invisible:
    the write left no tool-call row and no code-history entry at all."""
    forms = {
        "Writing a polished pygame worm game to worm_r2.py.": "worm_r2.py",
        "worm_r2.py is ready — a classic pygame game": "worm_r2.py",
        "Small terminal worm game is ready: worm_small.py": "worm_small.py",
        "Done. Small classic worm game is at worm_classic.py.": "worm_classic.py",
        "Done — worm.py is a small classic worm/snake game.": "worm.py",
    }
    for line, expected in forms.items():
        assert gt.extract_tool_calls([line]) == [
            {"tool": "Write", "target": expected, "status": ""}], line
        # …and with the preview still on screen the SAME announcement carries the code.
        cap = ["         1  #!/usr/bin/env python3", "         2  import curses", line]
        got = gc.extract_code_changes(cap)
        assert len(got) == 1 and got[0]["file_path"] == expected and got[0]["tool"] == "Write", line
        assert got[0]["diff"].splitlines() == ["1  #!/usr/bin/env python3", "2  import curses"]


def test_a_change_without_a_visible_preview_is_a_tool_call_not_a_code_entry():
    """The capture-to-capture stability rule (rework #2). A record whose body is EMPTY hashes
    differently from the one that carries the file, so allowing it means a second code-history
    section lands the moment the preview scrolls away. Code history takes a change only when this
    capture holds the WHOLE preview; the invocation itself is recorded as a tool call."""
    cap = ["     worm.py is ready — a small terminal worm game."]
    assert gc.extract_code_changes(cap) == []
    assert gt.extract_tool_calls(cap) == [{"tool": "Write", "target": "worm.py", "status": ""}]


def test_announcement_shapes_do_not_fire_on_ordinary_prose():
    """Anti-overreach: the announcement must OPEN the sentence and put a filename in the slot."""
    prose = [
        "the config is at settings.py",
        "Done reading. The answer is in chapter two.",
        "Run it: python3 worm_r2.py",
        "I am writing a note to you about main.py",
        "Everything is ready for the next step",
    ]
    assert gt.extract_tool_calls(prose) == []
    assert gc.extract_code_changes(prose) == []


def test_one_write_yields_one_code_entry_even_when_narrated_twice():
    """Grok narrates the same file twice in a turn — the Creating box with the preview, then a
    closing "x.py is ready". Only the richest record (the one carrying the preview) is kept."""
    cap = [
        "     ◆ Creating worm_small.py",
        "         1  #!/usr/bin/env python3",
        "         2  import curses",
        "     Small terminal worm game is ready: worm_small.py",
    ]
    got = gc.extract_code_changes(cap)
    assert len(got) == 1
    assert got[0]["file_path"] == "worm_small.py"
    assert got[0]["diff"].splitlines() == ["1  #!/usr/bin/env python3", "2  import curses"]
    # the tool store still records the single Write once
    assert [(t["tool"], t["target"]) for t in gt.extract_tool_calls(cap)] == [("Write", "worm_small.py")]


def test_a_second_preview_below_is_not_glued_onto_the_first():
    """A preview is contiguous numbering. Live 2026-07-26 (pane 7098e4df6dc4) an earlier attempt's
    row was still on screen under the box, and "1  import curses" was stored above
    "1  #!/usr/bin/env python3" as one diff."""
    cap = [
        "     ◆ Creating worm_game.py",
        "         1  #!/usr/bin/env python3",
        "         2  import pygame",
        "         1  import curses",          # a different preview: numbering restarts
        "         2  import time",
    ]
    rows = gc.extract_code_changes(cap)[0]["diff"].splitlines()
    assert rows == ["1  #!/usr/bin/env python3", "2  import pygame"]


# ---- SHELL COMMAND ROWS (train card 2026-08-01_0003 — the missing shell branch) ----
#
# The defect (measured 2026-07-31, run 2026-07-31_0004): grok's parser recognised ONLY
# file-write verbs, so a grok pane that RUNS things but writes no file recorded ZERO tool
# calls while kimi's recorded 375 and claude's 62. The settled shell render is one line —
# ``◆ Run <description>  [hooks: N]`` — verified live 2026-08-01 (screens + pane_logs). Grok
# prints the model's one-line description of the command in the arg slot; that text records
# as tool=Bash, target=the command text — the same shape kimi's ``$ <cmd>`` and claude's
# collapsed ``Ran 1 shell command`` rows use.


def test_settled_run_rows_record_as_bash():
    """Verbatim settled rows from the live 2026-08-01 grok panes."""
    lines = [
        "◆ Run Check pygame and curses availability  [hooks: 2]",
        "◆ Run Syntax and game-logic smoke test  [hooks: 2]",
        "◆ Run worm logic test and verify write  [hooks: 2]",
        "◆ Run Confirm cwd and shell in sandbox  [hooks: 1]",
    ]
    got = [(t["tool"], t["target"], t["status"]) for t in gt.extract_tool_calls(lines)]
    assert got == [
        ("Bash", "Check pygame and curses availability", ""),
        ("Bash", "Syntax and game-logic smoke test", ""),
        ("Bash", "worm logic test and verify write", ""),
        ("Bash", "Confirm cwd and shell in sandbox", ""),
    ]


def test_run_row_inside_a_box_edge_records():
    """The 2026-07-19 live fixture's shape: the row sits behind a ``┃`` box edge."""
    rows = gt.extract_tool_calls(
        [" ┃  ◆ Run Check workspace and Python availability  [hooks: 2]"])
    assert rows == [
        {"tool": "Bash", "target": "Check workspace and Python availability", "status": ""}]


def test_run_row_with_trailing_scrollbar_decor_records():
    """Grok paints its right-edge scrollbar/braille column through rows under repaint
    pressure (same decor the ledger smear strips) — a decorated hooks tail still records."""
    rows = gt.extract_tool_calls(["◆ Run list the sandbox  [hooks: 1] █"])
    assert rows == [{"tool": "Bash", "target": "list the sandbox", "status": ""}]


def test_chained_command_description_records_whole():
    """A multi-command run (``a && b``) settles as ONE row; the whole description is the
    target, in the same single-target shape the other CLIs' shell rows use."""
    rows = gt.extract_tool_calls(
        ["◆ Run echo one && echo two, verify chained output  [hooks: 2]"])
    assert rows == [
        {"tool": "Bash", "target": "echo one && echo two, verify chained output", "status": ""}]


def test_run_prose_is_not_a_shell_call():
    """Anti-overreach: grok's own reply can OPEN with "Run" — live 2026-08-01 the reply ended
    "Run it" and printed the command on the next line. Without BOTH anchors (the ◆ marker AND
    the [hooks:] suffix) nothing records."""
    prose = [
        "Run it",
        "Run it: python3 worm_r2.py",
        "./venv/bin/python crumb_worm.py",
        "(or python3 crumb_worm.py if pygame is on your system Python)",
        "Run python3 snake.py  [hooks: 1]",     # the hooks tag alone is not enough — no ◆
    ]
    assert gt.extract_tool_calls(prose) == []


def test_in_progress_run_smear_is_not_recorded():
    """The running render (``<desc>… 0.0s`` beside a braille spinner, no [hooks:] tag) is the
    SAME call mid-flight. Recording it would add a second, meter-suffixed row beside the
    settled one; it carries no [hooks:] anchor, so it never matches."""
    smear = [
        "◆ Run Re-run clippy until clean   ⠧ Re-run clippy until clean… 0.0s",
        "◆ Run Final exit-gate cross-checksFinal exit-gate cross-checks… 0.0s2m1s ⇣71.k",
    ]
    assert gt.extract_tool_calls(smear) == []


def test_sibling_tool_rows_stay_ignored():
    """Scope: the card adds the SHELL branch only. List/Read/Search rows keep their old
    lifecycle-hook treatment (ignored) — widening them is a separate decision."""
    rows = gt.extract_tool_calls([
        "◆ List .  [hooks: 1]",
        "◆ Read tiny_worm.py (1-80 of 92)  [hooks: 2]",
        '◆ Search "class Game|def step" in crumb_worm.py (3 matches)  [hooks: 2]',
    ])
    assert rows == []


def test_live_creating_fixture_now_yields_its_two_shell_rows():
    """The 2026-07-19 live fixture carried two ``◆ Run … [hooks: 2]`` rows all along — the
    missing branch left them unrecorded. They now surface as Bash, beside the Write."""
    cap = (Path(__file__).parent / "fixtures" / "grok_live_creating_snake_20260719.txt"
           ).read_text(encoding="utf-8").splitlines()
    tools = gt.extract_tool_calls(cap)
    bash = [t["target"] for t in tools if t["tool"] == "Bash"]
    assert "Check workspace and Python availability" in bash
    assert "Check curses and pygame availability" in bash
    assert any(t["tool"] == "Write" and t["target"] == "snake.py" for t in tools)


def test_shell_rows_coexist_with_write_edit_and_the_ledger():
    """Additive means additive: one screen holding a Write, an Edit, a shell row and a ledger
    row records all four, each through its own branch."""
    cap = [
        "Created worm_play.py with a curses board.",
        "Updated config.py to add a flag.",
        "◆ Run python3 worm_play.py, headless smoke  [hooks: 2]",
        "│ Tool │ Result │",
        "│ write │ ok (_tool_test.txt) │",
    ]
    rows = gt.extract_tool_calls(cap)
    assert {"tool": "Write", "target": "worm_play.py", "status": ""} in rows
    assert {"tool": "Edit", "target": "config.py", "status": ""} in rows
    assert {"tool": "Bash", "target": "python3 worm_play.py, headless smoke", "status": ""} in rows
    assert {"tool": "write", "target": "write", "status": "ok (_tool_test.txt)"} in rows
