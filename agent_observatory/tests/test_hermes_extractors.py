"""Phase B (hermes): tool-call + code-change extraction from the terminal screen render.

Anchored to a real captured fixture (``tests/fixtures/screens/hermes_session.txt``) from a live
Hermes (MiniMax-M3) session (Write new file + Edit/patch it + two Bash runs). Independent of
Hermes' private ``~/.hermes/state.db`` storage — proves we recover what Hermes DISPLAYED on screen.
"""
from __future__ import annotations
import os
import re

from observatory import hermes_tool_call_history as T
from observatory import hermes_code_history as C

_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "screens", "hermes_session.txt")


def _lines():
    return open(_FIXTURE, encoding="utf-8").read().splitlines()


def test_tool_calls_extracted_in_order():
    calls = T.extract_tool_calls(_lines())
    tools = [c["tool"] for c in calls]
    assert tools == ["Write", "Bash", "Edit", "Bash"]
    by_tool = {c["tool"]: c for c in calls}
    # The dict-keyed form is ambiguous for tools that appear twice (Bash);
    # we assert the *first* Bash matches the compile step.
    assert by_tool["Write"]["target"] == "hello.py"
    assert by_tool["Edit"]["target"] == "/tmp/ws/hello.py"
    # The two Bash lines must both be present in order
    bash_targets = [c["target"] for c in calls if c["tool"] == "Bash"]
    assert bash_targets == [
        'python3 -m py_compile hello.py && echo "COMPILE OK"',
        'cd /tmp/ws && python3 -c "from hello import greet; greet(\'Alex\')"',
    ]
    # Trailing timing ("  0.1s" / "  0.0s") is stripped
    for cmd in bash_targets:
        assert not re.search(r"\s\d+(?:\.\d+)?s$", cmd), f"timing leaked: {cmd!r}"
    # No explicit status printed on screen for these tools
    for c in calls:
        assert c["status"] == ""


def test_gutter_activity_markers_do_not_create_tools():
    # The fixture has "┊ ✍" twice, "┊ 🔧 preparing patch…", "┊ 🔧 patch … 0.1s",
    # "┊ review diff", "┊ 💻 preparing terminal…". None of these are tools.
    calls = T.extract_tool_calls(_lines())
    # If any of the redundant markers were treated as tools, we'd have:
    #   - 2 extra phantom "Write" from "┊ ✍" (double-counted)
    #   - 1 extra phantom "Edit" from "┊ 🔧 patch"
    #   - 1 extra phantom "Bash" from "┊ 💻 preparing terminal…"
    # The expected count is exactly 4 (1 Write + 1 Edit + 2 Bash).
    assert len(calls) == 4
    tools = [c["tool"] for c in calls]
    assert tools.count("Write") == 1
    assert tools.count("Edit") == 1
    assert tools.count("Bash") == 2
    # No target should contain any of the marker verbs
    for c in calls:
        assert "preparing" not in c["target"].lower()
        assert "review diff" not in c["target"].lower()
        assert "patch" not in c["target"].lower()


def test_box_prose_is_not_a_tool():
    # The "╭─ ⚕ Hermes ─╮ … ╰─╯" box contains prose like
    # "Done. Wrote the file with both print(...) and ..., then compiled it."
    # and "Works — greet('Alex') prints \"Hi, Alex\" then \"4\"."
    # These are PROSE, not tool calls.
    calls = T.extract_tool_calls(_lines())
    assert not any("Done." in c["target"] for c in calls)
    assert not any("Works" in c["target"] for c in calls)
    assert not any("Wrote the file" in c["target"] for c in calls)
    assert not any("Hello, Alex" in c["target"] for c in calls)


def test_code_changes_only_mutating_tools():
    changes = C.extract_code_changes(_lines())
    assert [(c["tool"], c["file_path"]) for c in changes] == [
        ("Write", "hello.py"),
        ("Edit", "/tmp/ws/hello.py"),
    ]
    # Bash is NOT a code change
    assert all(
        c["tool"] in ("Write", "Edit", "MultiEdit", "Create", "Update", "NotebookEdit")
        for c in changes
    )
    assert not any(c["tool"] == "Bash" for c in changes)


def test_write_detected_from_new_file_hunk():
    # The Write's first hunk is "@@ -0,0 +1,3 @@" (NEW FILE), the Edit's is "@@ -1,3 +1,3 @@"
    changes = C.extract_code_changes(_lines())
    write = changes[0]
    edit = changes[1]
    assert write["tool"] == "Write"
    assert write["file_path"] == "hello.py"
    assert "@@ -0,0 +1,3 @@" in write["diff"]
    assert "+def greet(name):" in write["diff"]
    assert edit["tool"] == "Edit"
    assert edit["file_path"] == "/tmp/ws/hello.py"
    assert "@@ -1,3 +1,3 @@" in edit["diff"]
    # The Edit diff carries the +/- lines from the rendered preview
    assert "-    print(f\"Hello, {name}\")" in edit["diff"]
    assert "+    print(f\"Hi, {name}\")" in edit["diff"]


# ── the NAMED-TOOL family (card §4c) ─────────────────────────────────────────────────────────
# Every MiniMax-M3 tool that is not the shell renders WITHOUT a "$": "┊ <glyph> <name> <args>
# <N.N>s [result…]". The "$"-anchored Bash rule was once the only gutter rule, so the whole family
# dropped. These lines are the live shapes captured 2026-07-26 (validation nro 8).
_NAMED = [
    "  ┊ 📄 fetch     example.com                                   0.0s   "
    "[DuckDuckGo (ddgs) is a search-only backend an...]",
    '  ┊ ⟲ recall   ""                                             0.1s',
    "  ┊ 📚 skills   list all                                       0.1s",
    "  ┊ 📚 skill    sandbox-tool-exercise                          0.0s",
    '  ┊ 🧠 memory   +memory: "TOOLTEST temp marker 2026-07-26"      0.0s   [full]',
    "  ┊ ⚙ proc     ls processes                                    0.0s",
]
_MIXED = [
    "  ┊ 📚 preparing skill_view…",          # RUNNING frame → never a row
    "  ┊ 🔍 preparing web_search…",          # RUNNING frame → never a row
] + _NAMED + [
    '  ┊ 💻 $         python3 -c "print(1)"  0.1s',   # still Bash, not a tool named "$"
    "  ┊ ✍️  write     /tmp/ws/new.py  0.9s",          # redundant — the diff below IS the write
    "a/new.py → b/new.py",
    "@@ -0,0 +1,1 @@",
    "+print(1)",
    "  ┊ ✍️  write     /tmp/ws/new.py  0.9s",         # the settled line CLOSES the painted block
]


def test_named_tools_each_produce_exactly_one_row():
    calls = T.extract_tool_calls(_NAMED)
    assert [c["tool"] for c in calls] == ["fetch", "recall", "skills", "skill", "memory", "proc"]
    by = {c["tool"]: c for c in calls}
    assert by["fetch"]["target"] == "example.com"
    assert by["fetch"]["status"] == "[DuckDuckGo (ddgs) is a search-only backend an...]"
    assert by["recall"]["target"] == '""'
    assert by["skills"]["target"] == "list all"
    assert by["skill"]["target"] == "sandbox-tool-exercise"
    assert by["memory"]["target"] == '+memory: "TOOLTEST temp marker 2026-07-26"'
    assert by["memory"]["status"] == "[full]"
    assert by["proc"]["target"] == "ls processes"
    for c in calls:                      # the timing tail never rides into the args
        assert not re.search(r"\s\d+(?:\.\d+)?s$", c["target"]), c


def test_named_tool_rule_keeps_bash_diff_and_drops_running_frames():
    calls = T.extract_tool_calls(_MIXED)
    tools = [c["tool"] for c in calls]
    # 6 named + 1 Bash + 1 Write (from the diff) — and NOTHING from the two "preparing …" lines
    # or from the redundant "write <path>" line (its diff block is the record).
    assert tools == ["fetch", "recall", "skills", "skill", "memory", "proc", "Bash", "Write"]
    assert not any("preparing" in c["tool"] or "preparing" in c["target"] for c in calls)
    assert not any(c["tool"].lower() == "write" and c["target"].endswith("new.py")
                   for c in calls if c["tool"] != "Write")
    bash = [c for c in calls if c["tool"] == "Bash"][0]
    assert bash["target"] == 'python3 -c "print(1)"'
    write = [c for c in calls if c["tool"] == "Write"][0]
    assert write["target"] == "new.py"


def test_bash_result_tail_becomes_status_not_command():
    line = ('  ┊ 💻 $         rm -rf /tmp/ws/_t && ls /tmp/ws/_t 2>&1 || echo "gone"  60.1s   '
            "[BLOCKED: User denied this command. The user h...]")
    call = T.extract_tool_calls([line])[0]
    assert call["tool"] == "Bash"
    assert call["target"] == 'rm -rf /tmp/ws/_t && ls /tmp/ws/_t 2>&1 || echo "gone"'
    assert call["status"] == "[BLOCKED: User denied this command. The user h...]"


# ── the strip feed's repaint frames (live 2026-07-26) ────────────────────────────────────────
# The sweep extracts from the ANSI-stripped PTY history, where hermes redraws its footer after
# EVERY painted row. A diff therefore arrives shredded by chrome; before the fix the first chrome
# row ended the block, so every stored code change had an empty diff and a NEW file's "@@ -0,0"
# hunk never reached the Write/Edit decision.
_FRAME = [
    "",
    "  (⊙_⊙) reflecting...",
    "",
    " ",
    "",
    " ⚕ MiniMax-M3 │ 22.2K/1M │ [░░░░░░░░░░] 2% │ 8m │ ⏱ 21s ",
    "",
    "─" * 60,
    "─",
    "",
    "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
    "",
    "─" * 60,
    "─",
]
_FRAMED_DIFF = (
    ["a/new.py → b/new.py"] + _FRAME
    + ["@@ -0,0 +1,3 @@"] + _FRAME
    + ["+import sys"] + _FRAME
    + ["+", "  ٩(๑❛ᴗ❛๑)۶ ruminating..."] + _FRAME
    + ['+print("hi")'] + _FRAME
    + ["  ┊ 🔧 patch     /tmp/ws/new.py  0.1s"]
)


def test_repaint_frames_do_not_shred_a_diff_block():
    changes = C.extract_code_changes(_FRAMED_DIFF)
    assert len(changes) == 1
    change = changes[0]
    assert (change["tool"], change["file_path"]) == ("Write", "new.py")   # the @@ -0,0 hunk is reached
    assert change["diff"].splitlines() == [
        "@@ -0,0 +1,3 @@", "+import sys", "+", '+print("hi")',
    ]
    for frag in ("MiniMax", "msg=interrupt", "reflecting", "ruminating", "─", "┊"):
        assert frag not in change["diff"], f"repaint chrome leaked into the diff: {frag!r}"


def test_repaint_frames_keep_the_write_edit_decision_in_tool_calls():
    calls = T.extract_tool_calls(_FRAMED_DIFF)
    assert [(c["tool"], c["target"]) for c in calls] == [("Write", "new.py")]


def test_empty_and_garbage_safe():
    assert T.extract_tool_calls([]) == [] and C.extract_code_changes([]) == []
    junk = [
        "random prose",                                 # plain text → chrome
        "● not a tool just prose",                      # user line → chrome
        "❯ user typed",                                 # prompt → chrome
        "╭─ ⚕ Hermes ──╮",                              # box border → chrome
        "    Done. Wrote the file",                     # box prose → chrome
        "╰───╯",                                        # box border → chrome
        "  ┊ ✍",                                        # redundant activity marker → chrome
        "  ┊ 🔧 preparing patch…",                      # redundant → chrome
        "  ┊ 🔧 patch     /tmp/ws/hello.py  0.1s",     # redundant (NOT a Bash) → chrome
        "  ┊ 💻 preparing terminal…",                   # redundant → chrome
        "  ┊ review diff",                              # redundant → chrome
        " ⚕ MiniMax-M3 │ 18.5K/1M │ [░░░░░░░░░░] 2%",   # model line → chrome
        "─────────────────────",                        # horizontal rule → chrome
    ]
    assert T.extract_tool_calls(junk) == [] and C.extract_code_changes(junk) == []


def test_a_diff_still_being_painted_is_not_stored_yet():
    # Hermes paints a diff one row per repaint frame, and the sweep runs every ~8s: a block with no
    # terminator yet is a PREFIX of the finished one. Storing it costs a duplicate section (live
    # 2026-07-26: /tmp/worm_smoke.py landed at 919 chars and again, complete, at 4,026). It must
    # wait for the sweep that sees the settled ┊ line — and then land exactly once, whole.
    painting = ["a/new.py → b/new.py"] + _FRAME + ["@@ -0,0 +1,3 @@"] + _FRAME + ["+import sys"]
    assert C.extract_code_changes(painting) == []
    assert T.extract_tool_calls(painting) == []
    finished = painting + _FRAME + ['+print("hi")'] + _FRAME \
        + ["  ┊ ✍️  write     /tmp/ws/new.py  0.9s"]
    changes = C.extract_code_changes(finished)
    assert len(changes) == 1 and changes[0]["tool"] == "Write"
    assert changes[0]["diff"].splitlines() == ["@@ -0,0 +1,3 @@", "+import sys", '+print("hi")']
    assert [(c["tool"], c["target"]) for c in T.extract_tool_calls(finished)] == [("Write", "new.py")]


def test_a_result_tail_cut_off_mid_bracket_still_yields_the_call():
    # Live 2026-07-26: execute_code's result was a traceback, so the row ended with an OPEN bracket
    # and the ``]`` landed two rows later. A closed-bracket rule dropped the whole call.
    line = ("  ┊ 🐍 exec      from hermes_tools import json_parse, shell_quote, retry  0.1s "
            "[Traceback (most recent call last):")
    call = T.extract_tool_calls([line])[0]
    assert call["tool"] == "exec"
    assert call["target"] == "from hermes_tools import json_parse, shell_quote, retry"
    assert call["status"] == "[Traceback (most recent call last):"


def test_a_command_that_merely_ends_in_brackets_keeps_them():
    # The TIMING is what proves a tail is a tail — without one, "[…]" is part of the command.
    line = """  ┊ 💻 $         grep -n "[a-z]" f.py  0.2s"""
    call = T.extract_tool_calls([line])[0]
    assert (call["tool"], call["target"], call["status"]) == ("Bash", 'grep -n "[a-z]" f.py', "")


# ── occurrence ordinals: a genuine repeat is not a repaint (F2, run 2026-07-26_0005) ──
# Live shapes. The three ``skill python-curses-tui`` lines are run 2026-07-26_0003's
# final_pane_strip.txt:2140/2216/2227 (three ``preparing skill_view…`` running frames, a prose box
# between the 1st and the pair) — displayed 3×, stored 1×. The three ``echo probe`` shells are this
# run's own repro, live pane 7b84503383db: "run this command three separate times".
_THREE_SKILL_CALLS = [
    "  ┊ 📚 preparing skill_view…",
    "  ┊ 📚 skill     python-curses-tui  0.0s",
    "╭─ ⚕ Hermes ──────────╮",
    "    i see the sandbox already has a curses helper — reusing it.",
    "╰─────────────────────╯",
    "  ┊ 📚 preparing skill_view…",
    "  ┊ 📚 preparing skill_view…",
    "  ┊ 📚 skill     python-curses-tui  0.1s",
    "  ┊ 📚 skill     python-curses-tui  0.0s",
]
_THREE_BASH_CALLS = [
    "  ┊ 💻 preparing terminal…",
    "  ┊ 💻 $         echo probe  0.1s",
    "  ┊ 💻 preparing terminal…",
    "  ┊ 💻 $         echo probe  0.0s",
    "  ┊ 💻 preparing terminal…",
    "  ┊ 💻 $         echo probe  0.0s",
]


def test_three_genuine_repeats_are_numbered_1_2_3():
    calls = T.extract_tool_calls(_THREE_SKILL_CALLS)
    assert [(c["tool"], c["target"], c["status"]) for c in calls] == [
        ("skill", "python-curses-tui", "")] * 3, calls
    # The FIRST occurrence carries NO field (its digest must stay the plain one); the repeats are
    # numbered, which is what gives them their own rows in the shared store.
    assert "occurrence" not in calls[0]
    assert [c["occurrence"] for c in calls[1:]] == [2, 3]


def test_repeat_bash_shells_are_numbered_too():
    calls = T.extract_tool_calls(_THREE_BASH_CALLS)
    assert [(c["tool"], c["target"]) for c in calls] == [("Bash", "echo probe")] * 3
    assert [c.get("occurrence") for c in calls] == [None, 2, 3]


def test_the_same_capture_parsed_again_numbers_identically():
    # The stability the store's dedup rests on: hermes' feed is the append-only PTY strip, so a
    # repaint sweep re-parses the same rows and must produce the same ordinals (→ same digests →
    # skipped). Live-verified: a 90x24 resize and back left the three ``echo probe`` occurrences
    # at exactly three in the strip.
    a = T.extract_tool_calls(_THREE_BASH_CALLS)
    b = T.extract_tool_calls(list(_THREE_BASH_CALLS))
    assert a == b


def test_a_re_presented_single_call_carries_no_ordinal():
    # A later sweep whose window holds only ONE of the three renders it as a first occurrence —
    # the plain digest, which the store already has, so it is skipped rather than duplicated.
    only_one = T.extract_tool_calls(["  ┊ 💻 $         echo probe  0.0s"])
    assert len(only_one) == 1 and "occurrence" not in only_one[0]


def test_distinct_calls_are_never_numbered():
    calls = T.extract_tool_calls([
        "  ┊ 💻 $         echo probe  0.1s",
        "  ┊ 💻 $         echo other  0.0s",
        "  ┊ 🔍 fetch     example.com  0.0s",
    ])
    assert [c.get("occurrence") for c in calls] == [None, None, None]


def test_a_repeat_with_a_different_result_is_its_own_first_occurrence():
    # The ordinal counts identical (tool, target, status) rows — a repeat that PRINTED a different
    # result is already a distinct digest and must not be renumbered on top of it.
    calls = T.extract_tool_calls([
        "  ┊ 🔍 fetch     example.com  0.0s   [ok]",
        "  ┊ 🔍 fetch     example.com  0.1s   [rate limited]",
        "  ┊ 🔍 fetch     example.com  0.0s   [ok]",
    ])
    assert [c["status"] for c in calls] == ["[ok]", "[rate limited]", "[ok]"]
    assert [c.get("occurrence") for c in calls] == [None, None, 2]


# ── the GLUED gutter row (live 2026-07-26, pane 0af56f46a533 at the 300x300 spawn geometry) ──
# Hermes repaints its input hint bar and then paints the gutter row into the SAME rendered row.
# Every hermes rule is anchored on a leading ┊, so all three settled shells the pane displayed
# produced ZERO rows until the row is re-anchored.
_GLUED = [
    "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel  ┊ 💻 preparing terminal…",
    "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel  ┊ 💻 $         echo probe  0.1s",
    "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel  ┊ 💻 $         echo probe  0.0s",
    "  ┊ 💻 preparing terminal…",
    "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel  ┊ 💻 $         echo probe  0.0s",
]


def test_a_gutter_row_glued_behind_the_hint_bar_is_still_a_tool_call():
    calls = T.extract_tool_calls(_GLUED)
    assert [(c["tool"], c["target"], c["status"]) for c in calls] == [("Bash", "echo probe", "")] * 3
    assert [c.get("occurrence") for c in calls] == [None, 2, 3]


def test_a_gutter_row_glued_behind_a_rule_or_the_footer_is_recovered_too():
    rows = [
        "──────────────────────────────────────  ┊ 🔍 fetch     example.com  0.0s   [ok]",
        " ⚕ MiniMax-M3 │ 21.1K/1M │ [░░░░] 2% │ 8m │ ⏱ 8s   ┊ 📚 skills    list all  0.1s",
    ]
    assert [(c["tool"], c["target"]) for c in T.extract_tool_calls(rows)] == [
        ("fetch", "example.com"), ("skills", "list all")]


def test_unglue_never_eats_a_row_whose_prefix_is_not_chrome():
    # A ┊ inside real content keeps its whole row — the rule only fires on hermes' own chrome.
    assert C.unglue_gutter("the box drawing char ┊ appears in this prose") == \
        "the box drawing char ┊ appears in this prose"
    assert C.unglue_gutter("  ┊ 💻 $ ls  0.1s") == "  ┊ 💻 $ ls  0.1s"
    assert C.unglue_gutter("no gutter here at all") == "no gutter here at all"
    assert T.extract_tool_calls(["+    render(grid, sep='┊')  0.1s"]) == []


def test_a_glued_diff_terminator_still_closes_the_block():
    # The block-end rule is ^┊ too: a glued terminator must still end (and store) the change.
    rows = ["a/new.py → b/new.py", "@@ -0,0 +1,2 @@", "+import sys", '+print("hi")',
            "⚕ ❯ msg=interrupt · /queue · /bg · Ctrl+C cancel  ┊ ✍️  write     /tmp/ws/new.py  0.9s"]
    changes = C.extract_code_changes(rows)
    assert len(changes) == 1 and changes[0]["tool"] == "Write" and changes[0]["file_path"] == "new.py"


# ── the unglue predicate must prove the WHOLE prefix is chrome (AU rework #2) ──
# A rule that fires on how a prefix STARTS throws away whatever follows it: a legitimate diff
# context row `⚕ decorative prose or diff context ┊ column` became `┊ column`, which the
# code-history extractor reads as a block TERMINATOR — the row and the rest of the diff were lost.
_KEEP_WHOLE = [
    " ⚕ decorative prose or diff context ┊ column",        # the AU's exact repro
    " + 🎉 celebrate the ┊ column marker",                  # diff context row with an emoji
    "⚕ ❯ msg=interrupt · /queue but here is REAL prose ┊ col",   # hint-bar-ish, then prose
    " ⚕ MiniMax-M3 │ 2% │ and then real prose ┊ col",       # footer-ish, then prose
    "  ( •_•)>⌐■-■ musing... and more words ┊ col",         # spinner-ish, then prose
    "12s of work later ┊ col",                              # counter-ish, then prose
    "+     draw(grid) ┊ separator = True",                  # ordinary code with a ┊ in it
    "⚕ MiniMax says hello ┊ col",                           # the model name inside prose
]
_CUT_TO_GUTTER = [
    "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel  ┊ 💻 $         echo probe  0.1s",
    "──────────────────────────  ┊ 🔍 fetch     example.com  0.0s   [ok]",
    " ⚕ MiniMax-M3 │ 21.1K/1M │ [░░░░░░░░░░] 2% │ 8m │ ⏱ 8s   ┊ 📚 skills    list all  0.1s",
    "  ( •_•)>⌐■-■ musing...  ┊ 💻 $ ls  0.1s",
    " 8   ┊ 💻 $ ls  0.1s",
]


def test_a_prefix_that_only_looks_like_chrome_keeps_its_whole_row():
    for row in _KEEP_WHOLE:
        assert C.unglue_gutter(row) == row, f"content eaten: {row!r} -> {C.unglue_gutter(row)!r}"


def test_a_whole_chrome_row_prefix_is_still_cut():
    for row in _CUT_TO_GUTTER:
        assert C.unglue_gutter(row).startswith("┊"), row


def test_a_diff_row_carrying_a_gutter_char_survives_in_code_history():
    """The consequence the over-broad rule had: a ``┊``-bearing row was cut down to ``┊ …``, which
    the extractor reads as a block TERMINATOR — that row AND the rest of the diff were lost. A
    ``┊`` is content until it LEADS the row (a real gutter row does, and a glued one is
    re-anchored first), so the whole block must be stored."""
    rows = [
        "a/box.py → b/box.py",
        "@@ -1,4 +1,5 @@",
        " draw the ┊ column separator",
        "+    render(grid, sep='┊')",
        # an ADDED line (its source text starts with "🎉"); a CONTEXT row that begins with a glyph
        # is a different, accepted case — see test_a_glyph_LEADING_diff_row_… below.
        "+ 🎉 celebrate the ┊ column marker",
        "  ┊ ✍️  write     /tmp/ws/box.py  0.4s",
    ]
    changes = C.extract_code_changes(rows)
    assert len(changes) == 1, changes
    assert changes[0]["diff"].splitlines() == [
        "@@ -1,4 +1,5 @@",
        " draw the ┊ column separator",
        "+    render(grid, sep='┊')",
        "+ 🎉 celebrate the ┊ column marker"], changes[0]["diff"]


def test_the_same_block_through_the_tool_call_extractor_is_one_write():
    rows = [
        "a/box.py → b/box.py",
        "@@ -0,0 +1,2 @@",
        "+    render(grid, sep='┊')",
        "+ 🎉 celebrate the ┊ column marker",
        "  ┊ ✍️  write     /tmp/ws/box.py  0.4s",
    ]
    assert [(c["tool"], c["target"]) for c in T.extract_tool_calls(rows)] == [("Write", "box.py")]


def test_a_prose_row_with_a_gutter_char_is_not_read_as_a_tool_call():
    assert T.extract_tool_calls([" ⚕ decorative prose or diff context ┊ column  0.1s"]) == []


def test_a_glyph_LEADING_diff_row_is_still_read_as_hermes_activity_chrome():
    """ACCEPTED LIMITATION — operator ruling 2026-07-26 ("symbol missing is fine"), pinned here so
    it is a known shape and not a surprise.

    Inside a diff body, a row whose CONTENT begins with a symbol glyph is treated as hermes' own
    activity marker and skipped (run 0003's D7 rule, live-proved: while a file tool runs hermes
    repaints ``  ✍️ /path/to/file`` into every frame, indented exactly like a context row, and it
    landed inside stored Write bodies). The rule matches the live corpus: across the two full
    captures of this run — 13k+ rows of real hermes output — EVERY symbol-leading row is chrome
    (``✍️ <path>``, ``💻 <cmd>``, ``📖 <path>``, ``🔧 <path>``, the ⚕ footer and hint bar, the ⚠/❌
    error rows, the banner art). No genuine diff content row began with one.

    What this costs: a context row of source that really does start with an emoji is dropped from
    the stored diff — the row only, never the block (the rest is kept, which is what rework #2
    fixed). Tightening it further means re-opening a defect that live evidence justified, for a
    shape the live corpus does not contain."""
    rows = [
        "a/x.py → b/x.py",
        "@@ -1,2 +1,2 @@",
        " 🎉 celebrate the ┊ column marker",     # dropped: reads as an activity marker
        " context after",                        # kept — the block does NOT end here
        "  ┊ 💻 $ true  0.1s",
    ]
    body = C.extract_code_changes(rows)[0]["diff"].splitlines()
    assert body == ["@@ -1,2 +1,2 @@", " context after"], body
