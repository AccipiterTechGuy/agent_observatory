"""codex_transcript.parse() — the dedicated Codex CLI terminal parser.

Codex is primarily JSONL-driven; this is its TERMINAL parser (the fallback, and the isolated
place to custom-fix codex on-screen parsing without touching claude/wavefront/hermes). It is the
claude/codex `❯`/`●` grammar with the wavefront/hermes branches dropped, and MUST stay
byte-identical to pty_transcript for codex input — that gate is the first test.
"""
from __future__ import annotations

from observatory import codex_transcript as cx


_CASES = {
    "basic": ["❯ hello there", "● Hi! How can I help?", "● Let me check the files.", ""],
    "tools": ["❯ run it", "● Bash(ls -la)", "└ file1.txt", "● Done."],
    "multiline": ["❯ explain", "● First paragraph.", "", "Second paragraph continues.", "● next"],
    "artifacts": ["❯ hi", "\x1b[2;1R● answer one", "^[[33;1R two"],
    "banner": ["Claude Code v1.2", "❯ hello", "● hi"],
    "idle_chrome": ["esc to interrupt", "❯ real question", "● real answer"],
    "empty": [],
}


def test_fixtures_parse_clean_no_banner_or_artifacts():
    """codex_transcript is the canonical parser (pty_transcript was deleted). Spot-check each fixture
    class: real ❯/● turns kept; banner / idle chrome / leaked ANSI artifacts dropped."""
    basic = "\n".join(cx.parse(_CASES["basic"], include_tools=False))
    assert "❯ user" in basic and "hello there" in basic
    assert "Hi! How can I help?" in basic and "Let me check the files." in basic
    for name in ("banner", "idle_chrome", "artifacts"):
        blob = "\n".join(cx.parse(_CASES[name], include_tools=False))
        assert "Claude Code v" not in blob and "esc to interrupt" not in blob
        assert "[2;1R" not in blob and "[33;1R" not in blob, name
    assert cx.parse(_CASES["empty"], include_tools=False) == []


def test_conversation_user_and_assistant():
    out = cx.parse(["❯ hello there", "● Hi! How can I help?", ""], include_tools=False)
    assert out == ["❯ user", "hello there", "", "● assistant", "Hi! How can I help?", ""]


def test_tool_calls_only_in_all_mode():
    cap = ["❯ run it", "● Bash(ls -la)", "└ file1.txt", "● Done."]
    all_out = "\n".join(cx.parse(cap, include_tools=True))
    assert "[tool: Bash(ls -la)]" in all_out and "[result: └ file1.txt]" in all_out and "Done." in all_out
    conv = "\n".join(cx.parse(cap, include_tools=False))
    assert "Bash(ls -la)" not in conv and "file1.txt" not in conv and "Done." in conv


def test_cpr_artifacts_stripped():
    out = "\n".join(cx.parse(["❯ hi", "\x1b[2;1R● answer one", "^[[33;1R two"], include_tools=False))
    assert "answer one" in out and "two" in out
    assert "2;1R" not in out and "33;1R" not in out and "\x1b" not in out


def test_codex_0_14x_chrome_is_not_conversation():
    """codex 0.14x renders status/footer/tool chrome on the same markers as prose: the `›` input box
    (placeholder + echoed input), the `<model> · <cwd>` footer, `Ready.`/`Working (…)` status, a
    `Ran <cmd>` shell call, `Explored`, an `Added <file> (+N -M)` write summary, and numbered diff
    lines. None may become a turn — only the real sentence does."""
    from observatory import codex_transcript as cx
    screen = [
        "❯ build a snake game",
        "● I’m creating snake.py now.",
        "● Explored",
        "● Ran python3 -m py_compile snake.py",
        "  16 +            return pos",
        "  17 +    stdscr.refresh()",
        "● Added snake.py (+117 -0)",
        "● Working (6s • esc to interrupt)",
        "● Created snake.py — a curses snake game with WASD controls.",
        "● Ready.",
        "› Summarize recent commits",
        "gpt-5.4-mini medium · ~/agent_observatory_v1/sandbox",
    ]
    out = cx.parse(screen, include_tools=False)
    blob = "\n".join(out)
    assert "build a snake game" in blob
    assert "I’m creating snake.py now." in blob
    assert "Created snake.py — a curses snake game with WASD controls." in blob
    for forbidden in ("Explored", "Ran ", "+            return pos", "Added snake.py",
                      "Working (", "Ready.", "Summarize recent commits", "· ~/", "gpt-5.4-mini"):
        assert forbidden not in blob, f"codex chrome leaked into chat: {forbidden!r}"


def test_codex_usage_limit_notice_is_chrome():
    """codex's `• You have N usage limit resets available. Run /usage to use one.` welcome notice is
    chrome, not a reply."""
    from observatory import codex_transcript as cx
    out = cx.parse(["❯ hi", "● You have 2 usage limit resets available. Run /usage to use one.",
                    "● Hi."], include_tools=False)
    blob = "\n".join(out)
    assert "Hi." in blob and "usage limit" not in blob and "Run /usage" not in blob


def test_diff_stat_strip_keeps_real_prose_with_a_parenthetical_diffstat():
    """Audit regression: only the `Added/Edited <file> (+N -M)` summary is chrome — a reply that
    happens to contain a `(+N -M)` parenthetical survives."""
    from observatory import codex_transcript as cx
    out = "\n".join(cx.parse(["❯ hi", "● The build shrank the binary (+12 -40) overall."], include_tools=False))
    assert "shrank the binary" in out
    assert "Added hello.py" not in "\n".join(cx.parse(["❯ hi", "● Added hello.py (+2 -0)"], include_tools=False))


# ── bare "Working <numbers>" spinner frame + ↳/└ tool-gutter connectors (real captured shape) ──
import os as _os
_LEAK_FIXTURE = _os.path.join(_os.path.dirname(__file__), "fixtures", "screens",
                              "codex_working_status_leak.txt")


def _codex_leak_screen():
    return open(_LEAK_FIXTURE, encoding="utf-8").read().splitlines()


def test_bare_working_and_tool_gutter_do_not_leak_into_chat():
    r"""REAL captured leak (chat_history/chat_20260703_235759…md): codex's settled spinner frame
    ``● Working  9  21`` (bare "Working" + only counter numbers, NO parenthesis — the existing
    ``^Working \(`` filter missed it) became a whole reply box, and the ``↳ Interacted with background
    terminal · …`` tool-gutter connector (+ its dangling ``└``) leaked INSIDE real replies. Only the
    genuine assistant prose survives now."""
    from observatory import codex_transcript as cx
    out = cx.parse(_codex_leak_screen(), include_tools=False)
    blob = "\n".join(out)
    # real prose survives, byte-for-byte
    assert "The repo’s committed verify_talk_voicegate.py also passes 17/17 in a backend-free run." in blob
    assert "gold SageNode on the local-LLM lane" in blob
    assert "Filed DECISION: PASS." in blob
    # the bare working frames + the tool-gutter connectors are gone
    for leaked in ("Working  9  21", "Working  1  06", "Interacted with background terminal",
                   "↳", "OBSERVATORY_PORT=18031"):
        assert leaked not in blob, f"codex status/gutter chrome leaked into chat: {leaked!r}"
    # no dangling result connector promoted to prose
    assert not any(l.strip() in ("└", "⎿", "⌐") for l in out), "bare result connector leaked as prose"


def test_bare_working_strip_keeps_real_prose_with_working_and_numbers():
    """Prose survival: the bare-status rule is anchored whole-line (`^Working(\\s+\\d+)+$`) — a real
    reply that starts with "Working" and contains numbers as part of a SENTENCE survives."""
    from observatory import codex_transcript as cx
    for keep in (
        "Working 9 21 items still remain in the queue.",
        "Working through the 3 failing tests now.",
        "Working on it — 2 files left to patch.",
    ):
        out = "\n".join(cx.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in out, f"real prose eaten by bare-working rule: {keep!r}"


def test_tool_gutter_strip_keeps_real_prose_mentioning_a_terminal():
    """Prose survival: only a line whose gutter COLUMN is the ``↳`` connector glyph is dropped — a
    real reply that talks about interacting with a terminal (no leading ``↳``) survives."""
    from observatory import codex_transcript as cx
    keep = "I interacted with the background terminal to stop the server, then verified it was down."
    out = "\n".join(cx.parse(["❯ hi", "● " + keep], include_tools=False))
    assert keep in out


# ── the scrolled interior of a TALL reply (live-validated 2026-07-19, train run 0006) ──────────
# Live finding: a reply taller than the pane scrolls its own `●` marker off the top, leaving a
# screen of bare continuation rows. The parser discarded ALL of it (role was None), so a
# 10.9k-char story reached chat_history two paragraphs short of its ending and the final screen
# parsed to ZERO lines. Both fixtures below are cut verbatim from that live capture.
import os as _os

_SCREENS = _os.path.join(_os.path.dirname(__file__), "fixtures", "screens")


def _screen(name):
    with open(_os.path.join(_SCREENS, name), encoding="utf-8") as fh:
        return fh.read().splitlines()


def test_scrolled_tail_of_a_tall_reply_is_recovered_not_discarded():
    """A marker-less screen of continuation rows IS the middle of an assistant turn."""
    from observatory import codex_transcript as cx
    out = cx.parse(_screen("codex_scrolled_tail.txt"), include_tools=False)
    blob = "\n".join(out)
    assert out and out[0] == "● assistant", "the scrolled interior produced no assistant turn"
    # the real ending of the story — the text that was being silently dropped
    assert "then build one wide enough for everyone else." in blob
    assert "The bell did not ring the next evening." in blob


def test_scrolled_tail_carries_no_chrome():
    """Recovery must not drag the footer / composer / diff rows in with the prose."""
    from observatory import codex_transcript as cx
    blob = "\n".join(cx.parse(_screen("codex_scrolled_tail.txt"), include_tools=False))
    for leaked in ("›", "↳", "esc to interrupt", "gpt-5.5 high ·"):
        assert leaked not in blob, f"chrome rode in on the scrolled tail: {leaked!r}"


def test_boot_screen_is_NOT_promoted_to_a_reply():
    """Anti-overreach: the banner box + a single tip row carries no marker either, and must stay
    empty — the banner rows start at column 0 (not in the continuation gutter) and one tip row is
    under the row/char floor."""
    from observatory import codex_transcript as cx
    assert cx.parse(_screen("codex_boot_screen.txt"), include_tools=False) == []


def test_a_screen_WITH_a_marker_is_untouched_by_the_scrolled_tail_rule():
    """The rule fires ONLY when zero role markers are present, so every marker-bearing screen
    parses exactly as it did before (this is what keeps the whole suite above byte-identical)."""
    from observatory import codex_transcript as cx
    lines = ["● Here is a reply.", "  a continuation row that is long enough to pass the floor,",
             "  and a second continuation row well over the two-hundred character minimum so the"
             "  tail rule would definitely have fired had a marker not been present here.",
             "› Explain this codebase"]
    out = cx.parse(lines, include_tools=False)
    assert out[0] == "● assistant" and "Here is a reply." in out[1]
    assert sum(1 for l in out if l == "● assistant") == 1, "the tail rule double-emitted a turn"


def test_status_frames_are_caught_by_the_interrupt_affordance_not_the_paren():
    """Live finding (run 0006): `^Working \\(` only sees the WELL-FORMED spinner frame.

    Two frames the live probe caught in chat that it cannot match: codex's startup frame, and a
    repaint-mangled one that lost its opening paren. Both carry `esc to interrupt` — the TUI's
    cancel affordance, which is what the rule now anchors on.
    """
    from observatory import codex_transcript as cx
    for frame in (
        "● Starting MCP servers (1/2): codex_apps (0s • esc to interrupt)",
        "● Working  1m 01s • esc to interrupt)",
        "● Working (11s • esc to interrupt)",
    ):
        blob = "\n".join(cx.parse(["❯ hi", frame], include_tools=False))
        assert "esc to interrupt" not in blob, f"status frame leaked into chat: {frame!r}"
        assert "Starting MCP servers" not in blob


def test_interrupt_affordance_rule_only_eats_the_affordance_line():
    """Anti-overreach: it is a per-LINE rule, so real prose around a status frame survives."""
    from observatory import codex_transcript as cx
    out = "\n".join(cx.parse(
        ["❯ hi",
         "● I am going to compile the game and then explain how the collision handling works.",
         "  Working (3s • esc to interrupt)",
         "  The collision check compares the head cell against the body deque each tick."],
        include_tools=False))
    assert "explain how the collision handling works" in out
    assert "compares the head cell against the body deque" in out
    assert "esc to interrupt" not in out


def test_worked_for_timing_divider_is_not_prose():
    """Auditor finding (rework #1): codex closes a turn with `─ Worked for 1m 54s ────…`.

    The separator rule in _BANNER_RE is start-anchored (`^─{5,}`), but this divider carries its
    label INSIDE the rule — one leading `─`, the text, then the long run — so nothing matched it
    and it rode into chat_history as the reply's last paragraph. Fixture cut verbatim from the
    live capture (evidence_defect2_status_frames.txt, capture 52).
    """
    from observatory import codex_transcript as cx
    blob = "\n".join(cx.parse(_screen("codex_worked_for_divider.txt"), include_tools=False))
    assert "Worked for" not in blob, "the turn-timing divider leaked into chat"
    assert "─" not in blob, "a box-drawing rule leaked into chat"
    # the real summary prose in the same block still lands, byte-for-byte
    assert "It’s a small terminal curses snake game with WASD/arrows" in blob
    assert "Verified with:" in blob


def test_box_rule_check_is_position_independent():
    """The rule is matched ANYWHERE on the line — a centred label is the whole point."""
    from observatory import codex_transcript as cx
    for divider in (
        "─ Worked for 1m 14s ─────────────────────────",
        "────────────── Context left: 42% ────────────",
        "━━━━━━━━━━ done ━━━━━━━━━━",
    ):
        blob = "\n".join(cx.parse(["● Real reply text here.", divider], include_tools=False))
        assert "Real reply text here." in blob
        assert not any(ch in blob for ch in "─━═"), f"divider survived: {divider!r}"


def test_em_dash_prose_survives_the_box_rule():
    """Anti-overreach: prose uses the em-dash U+2014, not five box-drawing U+2500 in a row."""
    from observatory import codex_transcript as cx
    keep = "The refactor — a big one — cut the binary by half; I kept the API unchanged."
    assert keep in "\n".join(cx.parse(["● " + keep], include_tools=False))


def test_repaint_mangled_status_frame_is_dropped_by_SHAPE():
    """Auditor finding (rework #2): the live probe captured `Working  37s • esc to inte rupt)`.

    pyte's repaint split "interrupt" AND dropped a character, so no phrase-based rule can catch
    it — not `esc to interrupt`, not `^Working \\(`, not `^Working(\\s+\\d+)+$`, and not a
    whitespace-insensitive variant either (the character loss is real). The frame is caught by
    SHAPE instead: status verb + an elapsed-time token, not ending as a sentence.
    """
    from observatory import codex_transcript as cx
    for frame in (
        "Working  37s • esc to inte rupt)",          # the exact live capture
        "Working  2m 05s • esc t interrupt)",        # a differently-mangled affordance
        "Working  1m 01s • esc to interrupt)",
        "Working (0s • esc to interrupt)",
        "Starting MCP servers (1/2): codex_apps (0s • esc to inte rupt)",
    ):
        blob = "\n".join(cx.parse(["❯ hi", "● " + frame], include_tools=False))
        assert frame not in blob, f"repaint-mangled status frame leaked into chat: {frame!r}"


def test_status_frame_shape_rule_covers_a_bare_continuation_row():
    """It is a RAW-line rule, so it also catches a frame with no marker riding an open turn."""
    from observatory import codex_transcript as cx
    blob = "\n".join(cx.parse(
        ["❯ hi", "● Here is the real reply text.", "  Working  37s • esc to inte rupt)"],
        include_tools=False))
    assert "Here is the real reply text." in blob
    assert "inte rupt" not in blob


def test_status_frame_shape_rule_does_not_eat_prose():
    """Anti-overreach — the two discriminators that keep real sentences safe.

    A bare numeral is not a duration, and a real sentence ends in sentence punctuation.
    """
    from observatory import codex_transcript as cx
    for keep in (
        "Working 9 21 items still remain in the queue.",   # bare numerals, no unit
        "Working through the 3 failing tests now.",
        "Working on it — 2 files left to patch.",
        "Working on the migration took 20s.",              # a duration, but it IS a sentence
        "Starting the server and then explaining how it works.",
    ):
        blob = "\n".join(cx.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in blob, f"shape rule ate real prose: {keep!r}"


# ── the card's NAMED leak candidate: the background-terminal tool gutter ───────────────────────
# Supervisor finding (rework #3). The `^↳` rule only caught the glyphed form; the live store holds
# 542 instances, mostly UN-glyphed, and they were all reaching chat as assistant prose.

def test_unglyphed_background_terminal_command_echo_is_not_prose():
    """`Waited for background terminal · <cmd>` — the exact line the card names."""
    from observatory import codex_transcript as cx
    line = ("Waited for background terminal · PYTHONPATH=agent_observatory python3 -m pytest "
            "agent_observatory -q -p no:randomly")
    blob = "\n".join(cx.parse(["❯ run the suite", "● " + line], include_tools=False))
    assert "background terminal" not in blob, "the command echo leaked into chat"
    assert "pytest" not in blob


def test_unglyphed_background_terminal_progress_counter_is_not_prose():
    """The other live shape: a progress counter with no command at all."""
    from observatory import codex_transcript as cx
    for counter in ("Waiting for background terminal     47",
                    "Waiting for background terminal  1  06"):
        blob = "\n".join(cx.parse(["❯ run it", "● " + counter], include_tools=False))
        assert "background terminal" not in blob, f"counter leaked into chat: {counter!r}"


def test_background_terminal_rule_keeps_a_real_sentence_about_a_terminal():
    """Anti-overreach, and the reason the rule is anchored at line START.

    This is the pre-existing prose-survival case (a sentence begins with "I", never with the
    gutter's verb), plus a sentence that DOES start with the verb but ends as a sentence.
    """
    from observatory import codex_transcript as cx
    for keep in (
        "I interacted with the background terminal to stop the server, then verified it was down.",
        "I waited for background terminal output before reading the log.",
        "Waiting for background terminal output before continuing.",
    ):
        blob = "\n".join(cx.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in blob, f"real prose eaten by the background-terminal rule: {keep!r}"


def test_wrapped_gutter_line_does_not_leave_its_tail_in_chat():
    """A gutter line WRAPS at the pane width, and the continuation row carries no glyph.

    Fixture laid back out at the 300-col wrap column from the live instance in
    pane_logs/chat_history/chat_20260704_134539_b35fa5f9.md line 168. Dropping only the first row
    would leave `hot=/tmp/research-audit-chrome/shot.png about:blank` behind as prose.
    """
    from observatory import codex_transcript as cx
    blob = "\n".join(cx.parse(_screen("codex_background_terminal_wrapped.txt"), include_tools=False))
    assert "background terminal" not in blob
    assert "about:blank" not in blob, "the wrapped remainder of the command leaked into chat"
    assert "google-chrome" not in blob
    # the real prose on either side of it is untouched
    assert "starting a headless browser to capture the page" in blob
    assert "The screenshot came out blank, so the page had not finished loading." in blob


def test_wrap_cascade_is_not_armed_on_a_screen_that_shows_no_wrapping():
    """The cascade follows a DROPPED chrome line only when the capture evidences wrapping.

    On an ordinary short screen the next line is ordinary prose and must survive — otherwise the
    fix for a wrapped gutter line would start eating replies.
    """
    from observatory import codex_transcript as cx
    blob = "\n".join(cx.parse(
        ["❯ hi", "● Waited for background terminal · pytest -q",
         "  This sentence follows the gutter line and must survive."], include_tools=False))
    assert "This sentence follows the gutter line and must survive." in blob
    assert "pytest -q" not in blob


# ── the 0.144x tool-gutter family (validation nro 4, run 2026-07-25_0005, live-proven) ─────────
# Every shape below was DISPLAYED by the step-5 sweep and leaked into chat as assistant prose.
# They are tool activity (recorded in tool_calls), never conversation.

def _chat(lines):
    return "\n".join(cx.parse(lines, include_tools=False))


def test_tool_gutter_headers_are_not_chat_prose():
    blob = _chat([
        "• Updated Plan",
        "  └ All demonstrations passed; only cleanup remains.",
        "• Viewed Image",
        "  └ sandbox_test_image.png",
        "• Searching the web",
        "• Searched the web for Python official website",
        "• Spawned 019f9498-39bc-7833-9576-53784b541ce9 (gpt-5.6-sol medium)",
        "  └ Create a tiny one-word guessing game",
        "• Closed 019f9498-39bc-7833-9576-53784b541ce9",
        "• Resuming 019f9498-39bc-7833-9576-53784b541ce9",
        "• Resumed 019f9498-39bc-7833-9576-53784b541ce9",
        "  └ Pending init",
        "• Sent input to 019f9498-39bc-7833-9576-53784b541ce9",
        "• Waiting for agents",
        "• Finished waiting",
        "  └ No agents completed yet",
        "• Started `/root/tool_probe` · Main [default]",
        "• Interacted with `/root/tool_probe`",
        "• Deleted tool_test.jddqgt/probe.txt (+0 -1)",
        "    1 -edited",
        "• Edited 2 files (+0 -6)",
        "  └ safe-tool-test/game.py (+0 -3)",
        "    1 -secret = \"sandbox\"",
        "• The plan finished, the image rendered, and the file is gone.",
    ])
    for chrome in ("Updated Plan", "Viewed Image", "Searching the web", "Searched the web",
                   "Spawned", "Closed 019f9498", "Resuming", "Resumed", "Sent input to",
                   "Waiting for agents", "Finished waiting", "Started `/root",
                   "Interacted with `/root", "Deleted tool_test", "Edited 2 files",
                   "sandbox_test_image.png", "Pending init", "No agents completed"):
        assert chrome not in blob, chrome
    assert "The plan finished, the image rendered, and the file is gone." in blob


def test_mcp_gutter_rows_are_not_chat_prose():
    """The Calling/Called headers, the wrapped identity continuation, AND the indented JSON
    result rows — none may ride the open turn."""
    blob = _chat([
        "• Calling codex.list_mcp_resources({})",
        "• Called codex.list_mcp_resources({})",
        "  └ {\"resources\": [{\"server\": \"codex_apps\"}]}",
        "• Called",
        "  └ codex_apps.read_mcp_resource({\"server\":\"codex_apps\",\"uri\":\"plugin://",
        "        plugin_connector_1p\"})",
        "    {\"server\": \"codex_apps\", \"contents\": [{\"uri\":",
        "        \"plugin://x\", \"mimeType\": \"mcp/plugin\"}]}",
        "• Both MCP calls returned plugin metadata.",
    ])
    assert "Calling" not in blob and "Called" not in blob
    assert "plugin_connector" not in blob and "mimeType" not in blob
    assert "Both MCP calls returned plugin metadata." in blob


def test_plan_checklist_rows_are_not_chat_prose():
    blob = _chat([
        "• Updated Plan",
        "  └ All demonstrations passed; only exact cleanup remains.",
        "    ✔ Inspect sandbox and active goal state",
        "    ✔ Exercise safe process, MCP, web, and image-view calls",
        "    □ Clean up exact test artifacts and report coverage",
        "• Every checklist item is now complete.",
    ])
    assert "✔" not in blob and "□" not in blob and "Inspect sandbox" not in blob
    assert "Every checklist item is now complete." in blob


def test_tool_gutter_rule_keeps_real_sentences():
    """Anti-overreach: prose that merely SHARES WORDS with the gutter survives."""
    blob = _chat([
        "• I was waiting for the results when the bell rang.",
        "• He called the shots and she updated the plan twice.",
        "• We viewed the image together and finished waiting.",
        "• She started the engine and interacted with the crew.",
    ])
    assert "waiting for the results" in blob
    assert "called the shots and she updated the plan twice" in blob
    assert "viewed the image together and finished waiting" in blob
    assert "started the engine and interacted with the crew" in blob
