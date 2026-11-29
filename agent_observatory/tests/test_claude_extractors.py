"""Phase B (claude): tool-call + code-change extraction from the terminal screen render.

Anchored to a real captured-shape fixture (tests/fixtures/screens/claude_session.txt). Independent
of the JSONL — proves we recover what claude DISPLAYED.
"""
from __future__ import annotations
import os

from observatory import claude_tool_call_history as T
from observatory import claude_code_history as C

_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "screens", "claude_session.txt")


def _lines():
    return open(_FIXTURE, encoding="utf-8").read().splitlines()


def test_tool_calls_extracted_in_order():
    calls = T.extract_tool_calls(_lines())
    tools = [c["tool"] for c in calls]
    assert tools == ["Write", "Bash", "Read", "Edit"]
    by = {c["tool"]: c for c in calls}
    assert by["Write"]["target"] == "snake.py"
    assert "py_compile" in by["Bash"]["target"]
    assert by["Write"]["status"].startswith("Wrote 150 lines")
    assert by["Bash"]["status"].startswith("OK: compiles")


def test_prose_glyph_lines_not_tools():
    # "● I'll create…" and "● The game is ready…" are prose, not tool calls.
    calls = T.extract_tool_calls(_lines())
    assert not any("game is ready" in c["target"].lower() for c in calls)
    assert not any("i'll create" in c["target"].lower() for c in calls)


def test_code_changes_only_mutating_tools():
    changes = C.extract_code_changes(_lines())
    assert [(c["tool"], c["file_path"]) for c in changes] == [("Write", "snake.py"), ("Edit", "snake.py")]
    # Bash / Read are NOT code changes
    assert all(c["tool"] in ("Write", "Edit", "MultiEdit", "Create", "Update", "NotebookEdit") for c in changes)


def test_code_change_carries_the_preview_diff():
    changes = C.extract_code_changes(_lines())
    write = changes[0]
    assert "Wrote 150 lines" in write["diff"]
    assert "#!/usr/bin/env python3" in write["diff"]      # the preview body the CLI printed
    edit = changes[1]
    assert "speed = 80" in edit["diff"] and "speed = 100" in edit["diff"]   # +/- diff preview


def test_code_headers_with_repaint_glue_after_the_paren_are_caught():
    """The 2026-08-11 direct-spawn failure, verbatim class: with auto-approve settings claude
    repaints the tool block continuously, a fixed-cadence capture lands mid-repaint, and the
    header row arrives FUSED with meter/composer glue. The strict `)\\s*$` anchor read code=0
    on two consecutive journey legs while the tool side's tolerant tail caught every call.
    Trailing glue is ignored, never parsed; the six-name vocabulary + parens do the guarding."""
    got = C.extract_code_changes([
        '● Write(snake_zq.py) · 2s',                      # elapsed-meter glue
        '     1  def tick():',
        '     2      return "ZQ_CREATE_4417"',
        '● Write(still_typing.py)te',                      # composer fragment glued, no space
        '     1  x = 1',
        '● Update(agenda.md) with 1 addition and 0 removals',  # settled summary glue
        '     3 - old line',
        '     3 + new line',
        '● Write(a note) and then I summarised the plan',  # PROSE on a bullet: not a header
    ])
    assert [(c["tool"], c["file_path"]) for c in got] == [
        ("Write", "snake_zq.py"), ("Write", "still_typing.py"), ("Update", "agenda.md")]
    assert 'def tick():' in got[0]["diff"]


def test_empty_and_garbage_safe():
    assert T.extract_tool_calls([]) == [] and C.extract_code_changes([]) == []
    junk = ["random", "● not a tool just prose", "  ⎿  orphan result", "❯ user typed"]
    assert T.extract_tool_calls(junk) == [] and C.extract_code_changes(junk) == []


# ── Headerless code screen: the ● Update(<path>) header scrolled off the top of the capture ─────
import os as _os

_HEADERLESS_FIXTURE = _os.path.join(_os.path.dirname(__file__), "fixtures", "screens",
                                    "claude_headerless_code_screen.txt")


def _headerless_screen():
    return open(_HEADERLESS_FIXTURE, encoding="utf-8").read().splitlines()


def test_headerless_diff_screen_still_reaches_code_history():
    """A capture that starts mid-tool-output has no header to key on, and the transcript parser now
    refuses its rows as prose — so code_history is the only place left that can keep the code. It is
    captured under an honest placeholder path (the real file name scrolled off)."""
    rows = C.extract_code_changes(_headerless_screen())
    assert rows, "headerless diff screen dropped the code entirely"
    first = rows[0]
    assert "unknown file" in first["file_path"]
    assert "from pathlib import Path" in first["diff"]
    assert "_ASSETS = _HERE" in first["diff"]


def test_headerless_capture_does_not_invent_a_change_for_a_normal_screen():
    """Only a run at the very TOP of the capture is headerless — a diff that has its own
    ``● Update(<path>)`` header above it keeps that header, and no placeholder row is added."""
    cap = ["● Update(voice/tts.py)",
           "  ⎿  Updated tts.py with 1 addition",
           "       3 -old = 1",
           "       4 +new = 2"]
    rows = C.extract_code_changes(cap)
    assert [r["file_path"] for r in rows] == ["voice/tts.py"]


# ── tool-call shapes observed live 2026-07-20 (docs/reference/claude_tool_call_rendering.md) ──

def _tools(rows):
    from observatory.claude_tool_call_history import extract_tool_calls
    return [(c["tool"], c["target"], c["status"]) for c in extract_tool_calls(rows)]


def test_header_shapes_the_old_rules_missed():
    """Spaced names, bare names, and trailing text after the closing paren. The old regex required
    a one-word name and `\\)$`, so three of these were dropped on the live run."""
    got = _tools([
        '● Write(snake_game_v3.py)',
        '● Web Search("Claude Sonnet 5 release notes")',
        '● CronList',
        '● Stop Task',
        '● Task Output(non-blocking) bn0npsa8v',
    ])
    assert [t for t, _tg, _s in got] == [
        "Write", "Web Search", "CronList", "Stop Task", "Task Output"]
    assert got[4][1] == "non-blocking bn0npsa8v"        # trailing text kept with the args


def test_collapsed_activity_rows_are_recorded():
    """The biggest miss: these carry NO ● and NO "(ctrl+o to expand)", so every Bash / Read / Edit
    on a run was filtered out of chat (correctly) and then dropped instead of landing here."""
    got = _tools([" Read 1 file, listed 1 directory",
                  " Ran 1 shell command",
                  "  Making 1 scratchpad edit +2…",
                  "● Reading 1 file, running 1 shell command…"])
    assert [t for t, _tg, _s in got] == ["Read", "Bash", "Edit", "Read"]


def test_a_call_seen_twice_is_recorded_once_with_the_settled_status():
    """A screen shows the header, a repaint of it, then the settled result. Keyed on (tool, target)
    so the store's (tool, target, status) dedup cannot file the in-flight and settled forms as two
    separate calls — which is what produced three ×2 pairs in the live run."""
    got = _tools(['● Skill(api)', '  ⎿ \xa0Initializing…',
                  '● Skill(api)', '  ⎿ \xa0Successfully loaded skill'])
    assert got == [("Skill", "api", "Successfully loaded skill")]


def test_result_rows_may_use_a_non_breaking_space():
    """The char after ⎿ is U+00A0 on real output, not a space — a fixture typed by hand will not
    reproduce it, so it is pinned here explicitly."""
    assert _tools(['● Write(snake.py)', '  ⎿ \xa0Wrote 157 lines to snake.py'])[0][2] == \
        "Wrote 157 lines to snake.py"


def test_prose_and_status_rows_on_a_bullet_are_never_tools():
    """`●` is Claude's ASSISTANT BULLET. `● main` (git branch) and `● CronList` are the same shape,
    which is exactly why a bare name is accepted only from KNOWN_TOOLS and never by pattern."""
    assert _tools([
        "● main",
        "● high · /effort",
        '● Agent "Trivial pingbot demo agent" finished · 1s',
        "● There's already snake_game.py and snake_game_v2.py in sandbox.",
        "● I read 5 files to confirm the behaviour.",
        "● Making the change you asked for now.",          # verb, but no COUNT -> prose
    ]) == []


# ── KNOWN_TOOLS: the allowlist that keeps fused prose out of the tool store ────

def test_every_tool_name_seen_in_the_real_fixture_is_in_the_allowlist():
    """The list is only as good as its coverage: a real header missing from it is a tool call the
    store never records. Mined from the captured fixture rather than from a tool surface, because
    what matters is what the CLI actually RENDERS."""
    import re
    from pathlib import Path
    from observatory.claude_tool_call_history import KNOWN_TOOLS
    raw = (Path(__file__).parent / "fixtures" / "screens" /
           "claude_tool_header_and_spinner_leak.txt").read_text(encoding="utf-8")
    pat = re.compile(r"^●\s*([A-Z][A-Za-z]*(?:\s[A-Z][A-Za-z]*)?)\(")
    seen = {m.group(1).strip() for m in (pat.match(l.strip()) for l in raw.splitlines()) if m}
    assert seen, "fixture holds no ●-headers — the guard would pass vacuously"
    assert seen <= KNOWN_TOOLS, f"real tool headers missing from KNOWN_TOOLS: {sorted(seen - KNOWN_TOOLS)}"


def test_fused_prose_that_looks_like_a_tool_name_is_not_in_the_allowlist():
    """`NowWebSearchandWebFetch` — "Now WebSearch and WebFetch…" with the spaces dropped by a
    mid-repaint capture — appears 19 times in the live corpus. It is shaped exactly like a
    CamelCase tool name, which is the whole reason this is an allowlist and not a pattern: accepting
    it would file prose as a tool call AND strip it out of chat as chrome."""
    from observatory.claude_tool_call_history import KNOWN_TOOLS, extract_tool_calls
    assert "NowWebSearchandWebFetch" not in KNOWN_TOOLS
    assert extract_tool_calls(["● NowWebSearchandWebFetch"]) == []
    # a bare capitalised word is never a tool without the allowlist backing it
    assert extract_tool_calls(["● Something", "● main", "● Anyway"]) == []


def test_the_allowlist_covers_the_tools_this_session_can_actually_call():
    """A name missing here is silently unrecorded, so the common surface is pinned explicitly."""
    from observatory.claude_tool_call_history import KNOWN_TOOLS
    for name in ("Bash", "Read", "Write", "Edit", "Glob", "Grep", "Agent", "Explore",
                 "Skill", "Artifact", "WebFetch", "WebSearch", "Web Search", "ToolSearch",
                 "CronCreate", "CronList", "CronDelete", "Stop Task", "Task Output",
                 "NotebookEdit", "Edit Notebook", "SendMessage", "EndConversation"):
        assert name in KNOWN_TOOLS, f"{name!r} missing from KNOWN_TOOLS"


# ── MCP tool rows (run 2026-07-24_0007: the pane displayed them, the store held ZERO) ─────

def test_mcp_counted_spinner_frames_fold_to_one_row():
    """The ticking batch spinner is ONE call sequence, not N: the meter is stripped and the
    counting clauses canonicalised, so every frame shares one (tool, target)."""
    got = _tools([
        'Calling example-mcp-vault 2 times, running 1 shell command · 3s…',
        'Calling example-mcp-vault 2 times, running 1 shell command · 20s…',
        'Calling example-mcp-vault 2 times, running 1 shell command · 29s…',
    ])
    assert got == [("example-mcp-vault", "example-mcp-vault 2 times, 1 shell command", "")]


def test_mcp_running_settled_pair_collapses_to_one_row():
    """The card's running→settled discipline, MCP shape: the settled `Called … ran …` summary
    re-renders the same batch — canonical target identical — so it folds into the same row,
    and a `⎿` result fills its status."""
    got = _tools([
        'Calling example-mcp-vault 2 times, running 1 shell command · 3s…',
        '⎿ 2 tools ran clean',
        'Called example-mcp-vault 2 times, ran 1 shell command',
    ])
    assert got == [("example-mcp-vault", "example-mcp-vault 2 times, 1 shell command",
                    "2 tools ran clean")]


def test_mcp_single_call_spinner_and_bare_settled_summary():
    """The no-count forms: `Calling <name> · 11s…` (single call) and a settled `Called …`
    summary that never had its running frame captured still record one row each."""
    assert _tools(['Calling example-mcp-vault · 11s…']) == [("example-mcp-vault",
                                                             "example-mcp-vault", "")]
    assert _tools(['Called example-mcp-vault 4 times, ran 2 shell commands']) == [
        ("example-mcp-vault", "example-mcp-vault 4 times, 2 shell commands", "")]


def test_mcp_tool_header_with_mcp_id():
    """The `mcp__<server>__<tool>(args)` header form — the codex card's arming mirrored on the
    claude `●`-bullet shape."""
    got = _tools(['● mcp__example-mcp-vault__vault_search(query="stale gate")'])
    assert got == [("mcp__example-mcp-vault__vault_search", 'query="stale gate"', "")]


def test_calling_prose_is_not_a_tool_row():
    """NON-match (the transcript's own discipline): prose wearing the Call(ing|ed) shape —
    no identifier proof in the name — records nothing."""
    assert _tools(['Calling the shots 2 times, then quitting']) == []
    assert _tools(['Called 911 2 times, reached 1 operator']) == []
    assert _tools(['Calling it done for today']) == []


# --- the repaint-glued frame, both halves of the header's tolerance -----------------------
#
# MEASURED, run 2026-08-10_0002 on 2026-08-11, live claude 2.1.227 under the direct crew spawn.
# Claude paints the bullet and the tool name at different columns by CURSOR ADDRESSING, so the
# ANSI strip the sweep reads has NO GAP between them, and a fixed-cadence capture lands
# mid-repaint with meter/composer glue fused onto the same row. The tool axis recorded these
# rows all along (`^●\s*`); the code axis refused them (`^●\s+`) and a whole journey leg
# reported code=0 with the file demonstrably written, twice.

_GLUED_WRITE = [
    "●Write(snake_zq.py)ng…(2s · ↓25 tokens)",
    '  ⎿  Wrote2linestosnake_zq.py 1 def tick(): 2     return "ZQ_CREATE_4417"',
]
_GLUED_UPDATE = [
    "●Update(snake_zq.py)·3s",
    "  ⎿  Added1line,removed1line",
    "      1  def tick():",
    '      2 -    return "ZQ_CREATE_4417"',
]


def test_a_glued_header_is_a_code_change_on_both_axes():
    """The two axes must accept the SAME row — that is the only defensible relationship between
    them, and the one-character difference between their anchors is what broke it."""
    for rows in (_GLUED_WRITE, _GLUED_UPDATE):
        changes = C.extract_code_changes(rows)
        assert [(c["tool"], c["file_path"]) for c in changes] == [
            (rows[0].split("(")[0].lstrip("●"), "snake_zq.py")], rows[0]
        assert changes[0]["diff"], "a glued block collected no result and no preview"
        # The tool axis takes the same row (its target keeps whatever glue followed the paren —
        # this test's subject is that BOTH axes see the call, not how each spells the tail).
        targets = [c["target"] for c in T.extract_tool_calls(rows)]
        assert targets and targets[0].startswith("snake_zq.py"), targets


def test_glue_does_not_make_prose_a_code_change():
    """The NON-EMPTY gate is what keeps the open gap safe: a prose row wearing the header shape
    collects no ⎿ result and no line-numbered preview, so it emits nothing — with or without the
    space the strip removed."""
    for prose in ("●Write(a note) and then we moved on",
                  "● Write(a note) and then we moved on"):
        assert C.extract_code_changes([prose, "just prose underneath"]) == []


def test_a_clean_screen_block_is_unchanged_by_the_glue_tolerance():
    """THE PIN on the ordinary case: the properly spaced screen render still parses as before."""
    got = C.extract_code_changes([
        "● Write(snake_zq.py)",
        "  ⎿  Wrote 2 lines to snake_zq.py",
        "      1 def tick():",
    ])
    assert got == [{"tool": "Write", "file_path": "snake_zq.py",
                    "diff": "Wrote 2 lines to snake_zq.py\n1 def tick():"}]


# --- the result that is not the next row --------------------------------------------------
#
# A sweep's frame is a REPAINT, not a transcript. Measured on live strips (run 2026-08-10_0002,
# 2026-08-11): between a ``● Write(…)`` header and its ``⎿ Wrote 2 lines to …`` result sit a
# spinner row, a token meter, a lone ``●`` — and claude's own ``⎿ Tip: …`` hint. The tool axis
# tolerated that all along (its pending row stays open); the code axis required adjacency, and
# the two axes therefore disagreed about the same frames.

_JUNK_THEN_RESULT = [
    "●Update(snake_zq.py)",
    "",
    "*Spelunking… (8s · ↓2 tokens)",
    "  ⎿ \xa0Tip: Use /memory to view and manage Claude memory",
    "✢7 tokens)",
    "●",
    "  ⎿ \xa0Added1line,removed1line",
]
_JUNK_THEN_TIP_ONLY = [
    "●Write(snake_zq.py)",
    "",
    "✶Sprouting… ",
    "  ⎿ \xa0Tip: Use /statusline to set up a custom status line",
    "●",
]


def test_a_result_a_few_repaint_rows_below_its_header_is_still_that_call():
    got = C.extract_code_changes(_JUNK_THEN_RESULT)
    assert [(c["tool"], c["file_path"]) for c in got] == [("Update", "snake_zq.py")]
    assert got[0]["diff"] == "Added1line,removed1line"


def test_the_tip_row_under_a_header_is_never_the_diff():
    """THE REASON THE LOOKAHEAD IS FUSSY: reaching past junk for "any ⎿ row" would file claude's
    own hint as the record of a write — a fabricated change, which is worse than a missing one.
    Only a row that SAYS a file mutation happened may be adopted from a distance."""
    assert C.extract_code_changes(_JUNK_THEN_TIP_ONLY) == []
    # …while the same tip DIRECTLY under the header is still taken, exactly as before: adjacency
    # is the CLI's own association, and this parser has always trusted it.
    assert C.extract_code_changes(_JUNK_THEN_TIP_ONLY[:1] + _JUNK_THEN_TIP_ONLY[3:])


def test_the_lookahead_is_bounded_and_stops_at_the_next_header():
    """A header whose block never arrived may not adopt a much later call's result."""
    far = ["● Write(a.py)"] + ["filler"] * 12 + ["  ⎿  Wrote 2 lines to b.py"]
    assert C.extract_code_changes(far) == []
    between = ["● Write(a.py)", "filler", "● Write(b.py)", "  ⎿  Wrote 2 lines to b.py"]
    assert [c["file_path"] for c in C.extract_code_changes(between)] == ["b.py"]
