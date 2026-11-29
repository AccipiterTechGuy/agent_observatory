"""claude_transcript.parse() — the dedicated Claude Code terminal parser.

Claude is primarily JSONL-driven; this is its TERMINAL parser (the fallback, and the isolated
place to custom-fix claude on-screen parsing without touching codex/wavefront/hermes). It is the
claude/codex `❯`/`●` grammar lifted from pty_transcript with the wavefront/hermes branches dropped,
and MUST stay byte-identical to pty_transcript for claude/codex input — that gate is the first test.
"""
from __future__ import annotations

from observatory import claude_transcript as c


# Claude/Codex captures (no ◆ wavefront prompt, no Hermes box) — both parsers must agree.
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
    """claude_transcript is the canonical parser (pty_transcript was deleted). Spot-check each fixture
    class: real ❯/● turns kept; banner / idle chrome / leaked ANSI artifacts dropped."""
    basic = "\n".join(c.parse(_CASES["basic"], include_tools=False))
    assert "❯ user" in basic and "hello there" in basic
    assert "Hi! How can I help?" in basic and "Let me check the files." in basic
    for name in ("banner", "idle_chrome", "artifacts"):
        blob = "\n".join(c.parse(_CASES[name], include_tools=False))
        assert "Claude Code v" not in blob and "esc to interrupt" not in blob
        assert "[2;1R" not in blob and "[33;1R" not in blob, name
    assert c.parse(_CASES["empty"], include_tools=False) == []


def test_conversation_user_and_assistant():
    out = c.parse(["❯ hello there", "● Hi! How can I help?", ""], include_tools=False)
    assert out == ["❯ user", "hello there", "", "● assistant", "Hi! How can I help?", ""]


def test_tool_calls_only_in_all_mode():
    cap = ["❯ run it", "● Bash(ls -la)", "└ file1.txt", "● Done."]
    all_out = "\n".join(c.parse(cap, include_tools=True))
    assert "[tool: Bash(ls -la)]" in all_out and "[result: └ file1.txt]" in all_out and "Done." in all_out
    conv = "\n".join(c.parse(cap, include_tools=False))
    assert "Bash(ls -la)" not in conv and "file1.txt" not in conv and "Done." in conv


def test_multiline_assistant_continuation_preserved():
    out = c.parse(["● First paragraph.", "", "Second paragraph continues."], include_tools=False)
    text = "\n".join(out)
    assert "First paragraph." in text and "Second paragraph continues." in text


def test_cpr_artifacts_stripped():
    out = "\n".join(c.parse(["❯ hi", "\x1b[2;1R● answer one", "^[[33;1R two"], include_tools=False))
    assert "answer one" in out and "two" in out
    assert "2;1R" not in out and "33;1R" not in out and "\x1b" not in out


def test_banner_and_empty_prompt_dropped():
    out = c.parse(["Claude Code v1.2", "❯", "❯ real", "● answer"], include_tools=False)
    text = "\n".join(out)
    assert "Claude Code v1.2" not in text
    assert "❯ user" in out and "real" in text and "answer" in text


def test_model_effort_status_bar_is_not_prose():
    """Claude's "Opus 4.8 with high effort · Claude Pro" status bar (and the "high · /effort" /
    "· Claude Pro" fragments a mid-render sweep leaves of it) must never become a turn."""
    from observatory import claude_transcript as ct
    for frag in ("high · /effort", "Opus 4.8 with high effort · Claude Pro", "· Claude Pro"):
        out = "\n".join(ct.parse(["❯ hi", "  " + frag, "✻ done"], include_tools=False))
        assert frag not in out, f"status-bar fragment leaked: {frag!r}"
    # real prose with the word "effort" (no "with <level> effort" / "· effort") survives
    out = "\n".join(ct.parse(["❯ hi", "  I put real effort into the fix.", "✻ done"], include_tools=False))
    assert "I put real effort into the fix." in out


def test_status_bar_strip_keeps_real_prose_with_the_word_effort():
    """Audit regression: the status-bar strip must not eat a reply that contains 'with high effort'."""
    from observatory import claude_transcript as ct
    out = "\n".join(ct.parse(["❯ hi", "  I'll approach this with high effort and care.", "✻ done"]))
    assert "approach this with high effort and care" in out
    # the actual status bar + its fragment are still dropped
    assert "Claude Pro" not in "\n".join(ct.parse(["❯ hi", "  Opus 4.8 with high effort · Claude Pro", "✻ done"]))
    assert "/effort" not in "\n".join(ct.parse(["❯ hi", "  high · /effort", "✻ done"]))


def test_manual_mode_status_bar_is_not_prose():
    """Defect C (operator-found 2026-07-24, live panes efd120c7d0b7 / 1aeaa912240a, claude
    v2.1.218): the new status-bar row under the input box — on screen
    `⏸ manual mode on · ? for shortcuts · ⏮ 4 agents` — leaked into the parsed conversation as a
    turn line, DE-SPACED by the strip render, on every sweep. Both forms must be dropped, as a
    lone row AND riding inside a reply."""
    from observatory import claude_transcript as ct
    observed = (
        "⏸ manual mode on · ? for shortcuts · ⏮ 4 agents",      # the spaced on-screen form
        "⏸manualmodeon·?forshortcuts·←4agents",                 # the de-spaced strip render (verbatim)
        "⏸ manual mode on",                                     # the left FRAGMENT (mid-repaint, live 2026-07-24)
        "⏸manualmodeon",                                        # …and its de-spaced twin
    )
    for row in observed:
        out = "\n".join(ct.parse(["❯ hi", "● a real answer", row], include_tools=False))
        assert "for shortcuts" not in out and "manualmodeon" not in out and "manual mode on" not in out, row
        assert "a real answer" in out                            # the reply itself survives
        # …and as the row alone under a user turn: it must never OPEN a turn either
        out2 = ct.parse(["❯ hi", row], include_tools=False)
        assert out2 == ["❯ user", "hi", ""], (row, out2)


def test_shortcuts_hint_chain_rule_keeps_real_prose_mentioning_shortcuts():
    """The over-breach guard: prose that merely MENTIONS `? for shortcuts` — with no `·` hint
    chain around it — is a reply, not the status bar, and must survive (the feedback rule:
    over-broad chrome rules dropped real replies 4×)."""
    from observatory import claude_transcript as ct
    kept = (
        "You can press ? for shortcuts at any time.",
        "The ? for shortcuts hint lives under the input box, by the way.",
        "I switched to manual mode on your request — say the word and I switch back.",
    )
    for line in kept:
        out = "\n".join(ct.parse(["❯ hi", "● " + line], include_tools=False))
        assert line in out, line


def test_working_spinner_and_cost_meter_are_not_prose():
    """Claude's working SPINNER (a cycling glyph + a randomised gerund codeword + "…", with the
    "(<time> · ↓ <tokens> · thinking…)" cost meter) is live status — never chat prose. Covers the
    leak seen on the Current Live Sessions page (✢/✶/✽/· frames + the ↓-tokens meter)."""
    from observatory import claude_transcript as ct
    spinners = [
        "✢ Determining… (17s · ↓ 408 tokens)",
        "✶ Determining… (35s · ↓ 1.1k tokens · thinking with high effort)",
        "✽ Shenaniganing… (1m 3s · ↓ 2.7k tokens · still thinking with high effort)",
        "· Spelunking…",
        "✽ Actualizing…",
    ]
    for s in spinners:
        out = "\n".join(ct.parse(["❯ go", s, "● real reply here."], include_tools=False))
        assert "real reply here." in out
        for bad in ("Determining", "Shenaniganing", "Spelunking", "Actualizing", "tokens"):
            assert bad not in out, f"spinner leaked ({s!r}): {bad}"


def test_collapsed_tool_activity_summary_is_not_prose():
    """Claude's COLLAPSED tool-activity summary, shown on a ● bullet while a turn works
    ("Reading 2 files, running 1 shell command…"), is tool activity — stored via tool_calls/ +
    code_history/, never promoted to a chat bubble (the Current Live Sessions leak)."""
    from observatory import claude_transcript as ct
    cap = [
        "❯ summarize the repo",
        "● I'll take a look at the files.",
        "● Reading 2 files, running 1 shell command…",
        "✢ Determining… (17s · ↓ 408 tokens)",
        "● Reading 3 files, running 3 shell commands…",
        "● Here is the summary: it is a web dashboard.",
    ]
    out = ct.parse(cap, include_tools=False)
    assert [l for l in out if l.startswith(("❯", "●"))] == ["❯ user", "● assistant", "● assistant"]
    blob = "\n".join(out)
    assert "I'll take a look" in blob and "web dashboard" in blob
    for bad in ("Reading 2 files", "Reading 3 files", "shell command", "Determining", "tokens"):
        assert bad not in blob, f"tool summary leaked: {bad}"


def test_summary_strip_keeps_real_prose_that_mentions_files_and_commands():
    """The tool-summary strip is anchored start-to-"…" so a genuine reply that talks about files /
    commands (and even ends in an ellipsis) survives."""
    from observatory import claude_transcript as ct
    for keep in (
        "This reads 2 files and runs a command, then stops.",
        "Here are 3 of the tests that fail.",
        "42 files matched your query.",
        "Reading the docs first would help, but let me think…",
    ):
        out = "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in out, f"real prose eaten: {keep!r}"


# ── Update()/Fetch() tool-block headers must NOT leak code/diff into chat (real captured shape) ──
import os
_LEAK_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "screens",
                             "claude_code_in_chat_leak.txt")


def _leak_screen():
    return open(_LEAK_FIXTURE, encoding="utf-8").read().splitlines()


def test_update_and_fetch_tool_blocks_do_not_leak_code_into_chat():
    """REAL captured leak (chat_history/chat_20260703_140725…md, 5281 ``Update(`` leaks live): Claude
    renders the Edit tool as ``● Update(<path>)`` and WebFetch as ``● Fetch(<url>)`` — display names
    that were unrecognised, so the numbered code/diff lines under them leaked into the chat kind as
    prose. The header is now a tool block; the Conversation tab keeps ONLY the real assistant prose."""
    from observatory import claude_transcript as ct
    out = ct.parse(_leak_screen(), include_tools=False)
    blob = "\n".join(out)
    # real prose survives, byte-for-byte
    assert "I have a complete plan verified against the code." in blob
    assert "Both scripts are in place and the health check passed. Ready for review." in blob
    # the tool headers + their code/diff bodies are gone from chat
    for leaked in ("Update(", "Fetch(", "SCRIPT_DIR=", "SUITE_ROOT=", "CAP=${CAP",
                   "set -u", "+# Resolve the suite root", "Updated cap_suite_logs.sh",
                   "Received 200 OK", 'cd "$DIR"'):
        assert leaked not in blob, f"claude code/tool chrome leaked into chat: {leaked!r}"


def test_update_fetch_blocks_route_to_tool_kind_in_all_tab():
    """In the All tab the same blocks are TOOL notes (``[tool: …]``) with their bodies as results —
    routed to the tool kind, still never plain chat prose."""
    from observatory import claude_transcript as ct
    allout = "\n".join(ct.parse(_leak_screen(), include_tools=True))
    assert "[tool: Update(~/agent_observatory_v1" in allout
    assert "[tool: Fetch(https://127.0.0.1:8077/health)]" in allout
    # the diff body rides as a tool result marker, not a bare prose line
    assert "[result:" in allout


def test_update_fetch_header_recognition_keeps_real_prose():
    """Prose survival: only ``<Name>(`` / ``<Name>[`` at line start is a tool header — a genuine
    reply that merely USES those words survives (no paren/bracket immediately after the word)."""
    from observatory import claude_transcript as ct
    for keep in (
        "Update the readme first, then re-run the suite.",
        "I'll fetch the logs and update the config after that.",
        "The Edit tool (Update) rewrites the file in place.",
        "Read through the plan once more before we start.",
    ):
        out = "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in out, f"real prose eaten by tool-header rule: {keep!r}"


# ── Leak class 1: the newer CLI's WORKING-STATUS box (one fake chat entry PER REFRESH) ──────────
_STATUS_BOX_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "screens",
                                   "claude_working_status_box_leak.txt")
_HEADERLESS_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "screens",
                                   "claude_headerless_code_screen.txt")


def _screen(path):
    return open(path, encoding="utf-8").read().splitlines()


def test_working_status_box_never_becomes_chat():
    """REAL captured leak (chat_20260710_184139…md): the newer working area renders the reply's last
    prose line, a progress line ("Making 2 scratchpad edits +57 -4, …, running 8 shell commands ·
    45s…") and the "(ctrl+b to run in background)" hint. Neither existing filter matched it, so it
    rode into chat. Progress line + hint are status — chat keeps ONLY the real reply."""
    from observatory import claude_transcript as ct
    blob = "\n".join(ct.parse(_screen(_STATUS_BOX_FIXTURE), include_tools=False))
    assert "I'll write a probe script" in blob            # the real reply survives
    for leaked in ("Making 2 scratchpad edits", "Making 1 scratchpad edit", "Made 1 scratchpad edit",
                   "ctrl+b to run in background", "searching for 3 patterns", "45s", "1m 3s",
                   "Shenaniganing", "tokens"):
        assert leaked not in blob, f"working-status box leaked into chat: {leaked!r}"


def test_status_box_at_three_elapsed_times_collapses_to_one_chat_entry():
    """The elapsed timer ticks every capture, so text-equality dedup let the SAME turn through once
    per refresh (observed live: five boxes at 45s/54s/1m3s/1m12s/1m20s). Normalise the volatile
    fragments away and the repeated captures collapse to ONE assistant entry."""
    from observatory import claude_transcript as ct
    out = ct.parse(_screen(_STATUS_BOX_FIXTURE), include_tools=False)
    assert [l for l in out if l.startswith(("❯ user", "● assistant"))] == ["❯ user", "● assistant"]


def test_refresh_dedup_keeps_a_genuinely_different_second_turn():
    """Dedup is normalise-then-compare against the PREVIOUS block only — a real second reply, even a
    similar one, still gets its own entry."""
    from observatory import claude_transcript as ct
    out = ct.parse(["❯ go", "● First answer.", "● First answer, now with more detail."],
                   include_tools=False)
    blob = "\n".join(out)
    assert out.count("● assistant") == 2
    assert "First answer." in blob and "now with more detail" in blob


def test_work_status_strip_keeps_real_prose_that_counts_things():
    """ANTI-OVERREACH. The filter is structural (comma-joined `<word> N <things>` clauses closed by a
    counter / `· <elapsed>` meter / ellipsis), never the random gerund codeword — so ordinary prose
    that merely mentions making edits or reading files stays chat."""
    from observatory import claude_transcript as ct
    for keep in (
        "Making two edits next, then reading 5 files.",
        "Making 2 edits now, then reading 5 files to confirm.",
        "I am making 2 edits now, then reading 5 files.",
        "This reads 2 files and runs a command, then stops.",
        "Made 3 changes to the plan.",
        "42 files matched your query.",
        "Reading the docs first would help, but let me think…",
    ):
        out = "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in out, f"real prose eaten by the work-status filter: {keep!r}"


# ── Leak class 2: a headerless code screen (● Update(…) scrolled off the top) ───────────────────
def test_headerless_code_screen_yields_no_chat_prose():
    """REAL captured leak (chat_20260717_104842…md opens an assistant entry on ``12 -fallback.``):
    a capture that starts mid-tool-output has no ``● Update(<path>)`` header to swallow its diff, so
    the line-numbered rows passed as prose. They are code — chat keeps only the real reply."""
    from observatory import claude_transcript as ct
    blob = "\n".join(ct.parse(_screen(_HEADERLESS_FIXTURE), include_tools=False))
    assert "Kokoro's ONNX assets are now install-provisioned" in blob
    for leaked in ("-fallback.", "import importlib.util", "_ASSETS = _HERE", "KOKORO_VOICE",
                   "from pathlib import Path", "env-overridable"):
        assert leaked not in blob, f"headerless code screen leaked into chat: {leaked!r}"


def test_headerless_code_screen_rides_as_a_code_note_in_the_all_tab():
    """In the All tab the same rows are ``[code: …]`` notes — routed to the code kind, never prose."""
    from observatory import claude_transcript as ct
    allout = "\n".join(ct.parse(_screen(_HEADERLESS_FIXTURE), include_tools=True))
    assert "[code: 12 -fallback." in allout and "[code: 28 +from pathlib import Path]" in allout


def test_headerless_code_rule_keeps_numbered_prose_lists():
    """ANTI-OVERREACH. A gutter run is two-or-more consecutive numbered rows with a diff marker
    flush against its code — a prose numbered list ("1 - first item") is neither, so it survives."""
    from observatory import claude_transcript as ct
    out = "\n".join(ct.parse(["❯ hi", "● Steps:", "1 - first item", "2 - second item",
                              "3 - third item"], include_tools=False))
    for keep in ("Steps:", "1 - first item", "2 - second item", "3 - third item"):
        assert keep in out, f"numbered prose list eaten by the code-screen rule: {keep!r}"


def test_headerless_code_rule_does_not_disturb_real_tool_blocks():
    """A ``● Update(…)`` block still routes through the tool path (``[result: …]``), unchanged."""
    from observatory import claude_transcript as ct
    allout = "\n".join(ct.parse(_leak_screen(), include_tools=True))
    assert "[tool: Update(~/agent_observatory_v1" in allout
    assert "[result:" in allout


def test_counted_clauses_without_a_status_marker_stay_prose():
    """ANTI-OVERREACH regression (auditor NEEDS_FIX, 2026-07-18): the gate first accepted ANY
    comma-joined counted clauses, so real prose wearing that shape was dropped from chat. Matching
    the shape is not enough — an unmarked line needs THREE clauses (the CLI's completed form) before
    it counts as status. Two clauses with no ellipsis / no `· <elapsed>` meter / no `+N -M` counter
    is something an assistant actually says."""
    from observatory import claude_transcript as ct
    for keep in (
        "Making 2 edits, reading 5 files to confirm",      # the auditor's exact repro
        "Searching for 3 patterns, reading 5 files",       # the auditor's second case
        "Reading 5 files to confirm the fix",
        "Editing 2 files and then running the suite",
    ):
        out = "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in out, f"real prose eaten by the work-status gate: {keep!r}"


def test_unmarked_completed_form_with_three_or_more_clauses_is_status():
    """The counterpart the gate must still catch: the CLI's COMPLETED working line carries no
    ellipsis, no meter and no counter — only its bare enumeration. Seen live on pane 72e8816157f6."""
    from observatory import claude_transcript as ct
    for drop in (
        "Searched for 3 patterns, read 4 files, listed 1 directory, ran 7 shell commands",
        "Made 1 scratchpad edit +47, ran 1 shell command",      # 2 clauses, but carries a counter
    ):
        out = "\n".join(ct.parse(["❯ hi", "● real reply.", drop], include_tools=False))
        assert "real reply." in out
        assert drop not in out, f"completed working line leaked into chat: {drop!r}"


def test_unmarked_completed_tool_summaries_are_status_at_any_clause_count():
    """Auditor NEEDS_FIX (2026-07-18, round 2): the CLI's COMPLETED summary carries no marker at all
    — no ellipsis, no meter, no counter — and comes in one- and two-clause forms too ("Ran 1 shell
    command"), which a clause-count rule missed. Every clause opening with a completed-tool verb is
    what identifies it. Live-confirmed on panes 72e8816157f6 / dd87d6f6a9fb / 93cdad9d3171."""
    from observatory import claude_transcript as ct
    for drop in (
        "Ran 1 shell command",
        "Ran 3 shell commands",
        "Read 1 file",
        "Read 1 file, ran 2 shell commands",
        "Searched for 2 patterns, ran 5 shell commands",
        "Searched for 3 patterns, ran 2 shell commands",
        "Listed 1 directory, ran 7 shell commands",
        "Searched for 3 patterns, read 4 files, listed 1 directory, ran 7 shell commands",
    ):
        out = "\n".join(ct.parse(["❯ hi", "● real reply.", drop], include_tools=False))
        assert "real reply." in out
        assert drop not in out, f"completed tool summary leaked into chat: {drop!r}"


def test_tense_is_the_discriminator_not_the_verb_alone():
    """The two rulings above look contradictory — "Searched for 2 patterns, ran 5 shell commands" is
    status while "Searching for 3 patterns, reading 5 files" is prose — and TENSE is what separates
    them. That is measured, not assumed: across the live chat_history corpus there are 35,025
    unmarked past-tense summaries and ZERO unmarked present-participle ones (while working, the CLI
    always prints "…" and/or the "· <elapsed>" meter). So an unmarked gerund line is prose, and a
    sentence that merely CONTINUES past its clause stays prose whatever its verbs."""
    from observatory import claude_transcript as ct
    for keep in (
        "Searching for 3 patterns, reading 5 files",       # unmarked gerund → prose
        "Making 2 edits, reading 5 files to confirm",
        "Read 1 file and tell me what it says",            # imperative + connective
        "I ran 3 shell commands to check.",                # has a subject
        "Ran 3 shell commands, but they all failed to compile.",
    ):
        out = "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in out, f"real prose eaten by the completed-form rule: {keep!r}"


def test_scroll_overlay_is_stripped_so_a_reply_is_not_stored_twice():
    """"Jump to bottom (ctrl+End) ↓" is painted ON TOP of a transcript row while the pane is
    scrolled up. It lands INSIDE a content line, so the overlaid capture no longer matches the
    clean one and the turn dedup can't merge them — the same reply renders TWICE in the panel
    (174 occurrences across the live chat_history corpus). Stripping it restores the prefix
    relationship the merge relies on."""
    from observatory import claude_transcript as ct
    from observatory.transcript_merge import _turn_compatible
    reply = "the suite still passes with zero regressions."
    overlaid = "the suite still passes with  Jump to bottom (ctrl+End) ↓"

    out = "\n".join(ct.parse(["❯ hi", "● " + overlaid], include_tools=False))
    assert "Jump to bottom" not in out          # chrome never reaches the stored chat
    assert "the suite still passes with" in out  # the surviving prose is kept

    # ... and the de-chromed capture now merges into the fuller turn instead of duplicating it
    stripped = ct._SCROLL_OVERLAY_RE.sub("", overlaid).rstrip()
    assert _turn_compatible(["● assistant", reply], ["● assistant", stripped])


def test_scroll_overlay_rule_leaves_prose_about_the_key_alone():
    """Anchored on the overlay's SHAPE (parenthesised nav key + directional glyph, at line start or
    behind its paint column), never on the words — so a reply that TALKS about the hint survives.
    This module's history is over-broad chrome rules eating real replies; this one must not."""
    from observatory import claude_transcript as ct
    for keep in (
        "You can press ctrl+End to jump to bottom of the log.",
        "The overlay reads Jump to bottom (ctrl+End) in the pane.",
        "I sent 3 new messages to the crew today.",
    ):
        out = "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in out, f"prose about the hint was eaten: {keep!r}"


# ── CODER-traffic leaks (train run 2026-07-20_0003) ──────────────────────────────────────────
# Everything above was found on CONVERSATIONAL traffic — claude's first stream validation ran a
# chat-style pane, came back clean, and the card was retired. A claude pane doing TOOL-HEAVY work
# then leaked three further classes into chat. The live evidence is pane 7bdf498f5e7c
# (pane_logs/chat_history/chat_20260719_142210_eb9f4ede.md) and the coder probe of pane
# 990bf88d6c4c (2026-07-20); every fixture below is a line one of those two really rendered.
#
# Each rule gets BOTH tests, as everywhere else in this file: it drops the leak, AND it leaves the
# real prose that wears a similar shape alone. This module's whole history is over-broad chrome
# rules eating real replies.

def test_subagent_status_row_is_not_prose():
    """`◯ Explore  <task label>   2s · ↑ 14.9k tokens` is the collapsed task box the CLI draws in
    the chat column while a subagent runs. The label after the glyph is the TASK DESCRIPTION —
    tool metadata, not something the model said."""
    from observatory import claude_transcript as ct
    cap = ["❯ explore this", "● I'll send an agent to explore.",
           "◯ Explore  Explore working directory                          2s · ↑ 10.5k tokens",
           "◯ Explore  Find all embedded live-PTY pane renderers"]
    out = "\n".join(ct.parse(cap, include_tools=False))
    assert "I'll send an agent to explore." in out         # the real reply survives
    assert "Explore working directory" not in out
    assert "embedded live-PTY pane renderers" not in out
    assert "10.5k tokens" not in out


def test_cost_meter_matches_the_upload_arrow_too():
    """The meter rule read `↓` only, so every `↑` frame slid past it — 22 such lines sit in the
    live claude corpus. Both arrows are the same status frame."""
    from observatory import claude_transcript as ct
    for frame in ("✢ Bloviating… (10s · ↑ 224 tokens)", "· Determining… (3m 41s · ↑ 13.0k tokens)"):
        out = "\n".join(ct.parse(["❯ hi", "● real reply here.", frame], include_tools=False))
        assert "real reply here." in out
        assert "tokens" not in out, frame


def test_tool_use_counter_and_bare_spinner_word_are_not_prose():
    """`… +7 tool uses` is tool accounting; `Running…` / `Boondoggling…` are spinner CODEWORDS the
    CLI randomises (so the shape is the anchor, never the word)."""
    from observatory import claude_transcript as ct
    cap = ["❯ go", "● Here is the answer.", "Running…", "Boondoggling…", "… +7 tool uses"]
    out = "\n".join(ct.parse(cap, include_tools=False))
    assert "Here is the answer." in out
    assert "Running" not in out and "Boondoggling" not in out and "tool uses" not in out


def test_spinner_word_rule_keeps_real_prose_that_ends_in_an_ellipsis():
    """Requires a capitalised present participle ALONE on the line. A sentence that trails off, or
    a one-word reply the model really wrote, must survive."""
    from observatory import claude_transcript as ct
    for keep in ("Waiting for the tests to finish…",     # more than one word
                 "Interesting…",                          # not a participle
                 "Running the suite now…"):               # participle, but a sentence
        out = "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in out, f"real prose eaten by the spinner-word rule: {keep!r}"


def test_unbulleted_tool_header_does_not_ride_into_the_reply():
    """The core of leak class 2. A tool header was only recognised on a `●` bullet; on coder
    traffic claude renders it WITHOUT one, so `Explore(...)` / `Bash(...)` were appended to the
    open reply as prose (live: 'I'll send an agent to explore.\\n\\nExplore(Explore working
    directory)' stored as one chat entry)."""
    from observatory import claude_transcript as ct
    cap = ["❯ go", "● I'll send an agent to explore.",
           "Explore(Find all embedded live-PTY pane renderers)",
           "Bash(cd /tmp && ls -la)"]
    conv = "\n".join(ct.parse(cap, include_tools=False))
    assert "I'll send an agent to explore." in conv
    assert "Explore(" not in conv and "Bash(" not in conv and "ls -la" not in conv
    # ...and in the All tab it is a proper tool note, not a dropped line
    allt = "\n".join(ct.parse(cap, include_tools=True))
    assert "[tool: Explore(Find all embedded live-PTY pane renderers)]" in allt


def test_subagent_tool_names_require_a_flush_paren_so_prose_survives():
    """`Explore` / `Search` / `Plan` / `List` are ordinary English words, so — unlike the fixed
    tool names — they only count as a header when the paren is FLUSH against them. The CLI never
    puts a space there; prose always does."""
    from observatory import claude_transcript as ct
    for keep in ("I will Plan (draft) the next step.",
                 "The Search (v2) results are better.",
                 "List (in order) everything you changed."):
        out = "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in out, f"real prose eaten by the subagent-header rule: {keep!r}"


def test_mid_repaint_tears_are_dropped_without_splitting_the_reply():
    """Leak class 3. The sweep samples the TUI mid-repaint and two screen regions merge into one
    row. The row carries no recoverable prose, so it is dropped — but NOT by flushing, because a
    tear lands in the MIDDLE of a reply and flushing there would emit the first half as a turn and
    then discard the second half entirely.

    Covers the two LINE-LOCAL tear signatures only. The gutter splice is deliberately absent: it is
    decided from context now (see `test_a_real_torn_code_screen_takes_its_whole_run_with_it` and
    `test_an_isolated_gutter_shaped_sentence_is_prose`), so a single gutter-shaped row dropped in
    among prose is — correctly — no longer a tear."""
    from observatory import claude_transcript as ct
    cap = ["❯ go", "● First real sentence of the reply.",
           'grepc-rln="<iframe".--include="*.html"p--include="*.js"). 2>/dev/null | grep -v x…)',
           'Backgroundncommand""cdr/home/user/agent_observatory_v1/.train-worktrees/x',
           "Last real sentence of the reply."]
    out = ct.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "First real sentence of the reply." in blob
    assert "Last real sentence of the reply." in blob
    assert out.count("● assistant") == 1, "a tear split one reply into two turns"
    for torn in ("node_modules", "grepc-rln", "Backgroundncommand"):
        assert torn not in blob, torn


def test_tear_rules_keep_the_prose_that_wears_the_same_shape():
    """Every tear rule was counted over the whole live claude corpus (954,635 assistant lines)
    before it was written, and each one has a near-miss that must survive: prose quoting a rule
    glyph before `…)`, a sentence opening with a short word and a number, a numeric table row, and
    a genuine absolute path mentioned in a reply."""
    from observatory import claude_transcript as ct
    for keep in (
        "The label sits inside the rule (─ Worked for 1m 54s ────…), so the anchor cannot see it.",
        "Run 3 times to be sure.",
        "See 12 files in that directory.",
        "The path is /mnt/c/Users/me/agent_observatory_v1 on WSL2.",
        "I checked /home/user/notes.txt and it was empty.",
    ):
        out = "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in out, f"real prose eaten by a tear rule: {keep!r}"


def test_background_agents_panel_is_never_a_chat_turn():
    """The panel below the composer footer — `● main` / `◯ Explore  <label>`. The `● main` row
    wears claude's OWN assistant bullet, so it opened a turn and the panel was stored as a chat
    entry reading "main\\n◯ Explore …" (20 of the coder probe's 63 captures). Recognised
    positionally: claude's transcript is always ABOVE the composer, so nothing below the footer's
    `← N agents` chip is conversation."""
    from observatory import claude_transcript as ct
    cap = ["● The real reply.",
           "────────────────────────────────────────────",
           "❯",
           "────────────────────────────────────────────",
           "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt · ← 4 agents · ↓ to manage",
           "  ● main",
           "  ◯ Explore  Explore working directory"]
    out = "\n".join(ct.parse(cap, include_tools=False))
    assert "The real reply." in out
    assert "main" not in out and "Explore working directory" not in out


def test_composer_content_is_not_a_submitted_user_turn():
    """A SUBMITTED turn and the COMPOSER wear the same `❯` glyph. Newer claude PRE-FILLS the
    composer with a suggested follow-up, and the live coder probe parsed that suggestion — which
    nobody typed, let alone sent — as a fourth user turn. The discriminator is the BOX: the
    composer's prompt row is delimited by a horizontal rule above AND below."""
    from observatory import claude_transcript as ct
    cap = ["❯ read util.py back and explain",
           "● I read it back; nothing needed changing.",
           "────────────────────────────────────────────",
           "❯ add type hints and Args/Returns to each docstring",
           "────────────────────────────────────────────"]
    out = ct.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "read util.py back and explain" in blob        # the real, submitted turn survives
    assert "I read it back; nothing needed changing." in blob
    assert "add type hints" not in blob                   # composer content was never sent
    assert blob.count("❯ user") == 1


def test_composer_rule_keeps_a_submitted_turn_that_sits_near_a_rule():
    """Requires a rule on BOTH sides. A submitted turn sits bare in the transcript, even when a
    divider happens to precede it — dropping those would eat real user messages."""
    from observatory import claude_transcript as ct
    cap = ["────────────────────────────────────────────",
           "❯ this one really was sent",
           "● and here is the answer."]
    blob = "\n".join(ct.parse(cap, include_tools=False))
    assert "this one really was sent" in blob and "and here is the answer." in blob


# ── Rework #1: the two tear rules were eating REAL replies (auditor findings) ─────────────────
# Both rules shipped with a corpus CENSUS behind them, and the census was the wrong instrument:
# counting hits measures RECALL, not precision, on shapes the corpus happens to lack. These tests
# pin the precision side, using the exact sentences that were being destroyed.

def test_nested_paths_in_prose_are_not_torn_lines():
    """`_has_glued_path` replaced a rule whose premise — "inside a genuine path the character
    before a root segment is a `/`" — was simply false: tmp/etc/var/opt/usr are ordinary NON-root
    segment names, so in a nested path the characters before them are the previous segment's
    letters. Every sentence here was dropped by the old rule."""
    from observatory import claude_transcript as ct
    for keep in (
        "The cache lives in /home/user/agent_observatory_v1/tmp/build.log on this box.",
        "I put the config under /home/user/project/etc/settings.yaml as you asked.",
        "Homebrew keeps its state in /opt/homebrew/var/log/ by default.",
        "The venv is at /usr/local/var/pyenv/versions/3.11 right now.",
        "Look in /home/user/.venv/opt/bin for the shim.",
        "See /var/log/syslog, /etc/hosts and /tmp/x for details.",
        'warning = wsl.drvfs_warning(Path("/mnt/c/Users/me/agent_observatory_v1"))',
    ):
        assert not ct._is_tool_ui_or_torn(keep), f"real prose eaten by the glued-path rule: {keep!r}"
        out = "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in out


def test_a_reply_quoting_nested_paths_is_not_dropped_entirely():
    """The failure this rule caused was not cosmetic. Through the full parser BOTH lines of the
    reply matched, so the whole assistant turn disappeared and the user turn was left with no
    answer at all — the dropped-reply failure this module has already shipped four times."""
    from observatory import claude_transcript as ct
    out = ct.parse(["❯ where did you put the build log?", "",
                    "● I wrote it to /home/user/agent_observatory_v1/tmp/build.log and it has the",
                    "  full trace. The config moved to /home/user/project/etc/settings.yaml too.",
                    ""], include_tools=False)
    assert "● assistant" in out, "the entire assistant turn was dropped"
    blob = "\n".join(out)
    assert "/home/user/agent_observatory_v1/tmp/build.log" in blob
    assert "/home/user/project/etc/settings.yaml" in blob


def test_glued_path_tears_are_still_caught():
    """The recall side — the tear the rule exists for must still be dropped."""
    from observatory import claude_transcript as ct
    for torn in (
        'Backgroundncommand""cdr/home/user/agent_observatory_v1/.train-worktrees/x',
        "Run/home/user/.venvs/chatterbox-tts/bin/python tts/eval/r",
        "Conficde/home/user/agent_observatory_v1/.triin-worktrees/2026-07-14_0010/x",
    ):
        assert ct._is_tool_ui_or_torn(torn), f"a real tear stopped being caught: {torn!r}"


def test_an_isolated_gutter_shaped_sentence_is_prose():
    """The gutter splice cannot be decided from one line: of the 56,258 corpus rows matching the
    shape, 424 open their remainder with a dash and are STILL genuine tears — so no line-local rule
    can separate them from "Step 12  -  run the migration". The decision moved to CONTEXT, the same
    way `code_screen_flags` already decides headerless code, and a lone such sentence is prose."""
    from observatory import claude_transcript as ct
    for keep in ("Step 12  -  run the migration",
                 "Ver 3  -- the release we shipped",
                 "Run 3 times to be sure.",
                 "See 12 files in that directory."):
        out = "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))
        assert keep in out, f"real prose eaten by the gutter-splice rule: {keep!r}"


def test_a_run_of_dash_prose_cannot_convict_itself():
    """A dash-punctuation row is WEAK evidence: it may ride along inside a run something else has
    established as a code screen, but a run built only of such rows is a numbered list, not a torn
    screen. Without this, two adjacent "Step N  -  …" sentences would flag each other."""
    from observatory import claude_transcript as ct
    cap = ["● Here is the plan:", "Step 12  -  run the migration",
           "Step 13  -  verify the output", "Done."]
    blob = "\n".join(ct.parse(cap, include_tools=False))
    for keep in ("Step 12  -  run the migration", "Step 13  -  verify the output", "Done."):
        assert keep in blob, keep


def test_a_real_torn_code_screen_takes_its_whole_run_with_it():
    """Recall for the context rule: a genuine splice run is dropped entirely — including the plain
    gutter rows inside it, which `code_screen_flags` alone misses here because the spliced rows
    break up its own run — while the prose on both sides stays in ONE turn."""
    from observatory import claude_transcript as ct
    cap = ["● I need a clearer picture before committing.",
           "Con 16  let sessions = [];grid.js) as the full term-nal0pagebwithoproperiresize",
           "emb 17 +let lastCols = 0, lastRows = 0;   // only resend when the size changes",
           "Sea 19  function initTerm() {d 4 files, listed 1 directory, ran 4 shell commands",
           "20    term = new Terminal({",
           "Last real sentence of the reply."]
    out = ct.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert out.count("● assistant") == 1, "a tear split one reply into two turns"
    assert "I need a clearer picture before committing." in blob
    assert "Last real sentence of the reply." in blob
    for torn in ("Con 16", "emb 17", "Sea 19", "new Terminal"):
        assert torn not in blob, torn


def test_gutter_splice_rule_leaves_a_plain_numbered_list_alone():
    """A run of plain numbered rows with NO splice in it is the prose numbered list
    `code_screen_flags` already protects, and this rule must not undo that."""
    from observatory import claude_transcript as ct
    cap = ["● Steps:", "1 - first item", "2 - second item", "That is all."]
    blob = "\n".join(ct.parse(cap, include_tools=False))
    assert "1 - first item" in blob and "2 - second item" in blob and "That is all." in blob


# ── Rework #2: the class-3 tear the card printed FIRST was never covered ──────────────────────
# `_has_glued_path` detects prose fused onto a path ROOT. The card's first printed class-3 example
# is fused somewhere else entirely — onto the COMMAND that introduces the path — so it walked
# straight past it, and harness-green could not reveal that: the acceptance panes and the BEFORE
# corpus happen to contain no instance of this shape.

_P = "/home/user/agent_observatory_v1/.train-worktrees/2026-07-19_0009"


def test_command_fused_to_prose_is_a_tear():
    """All three live variants of the card's first class-3 example. They share the fusion `a` +
    `cd` = `acd`; the path itself is space-preceded and perfectly well formed, which is why the
    path-root rule correctly called it genuine."""
    from observatory import claude_transcript as ct
    for torn in (
        f"I need acd {_P}ether the standalone ptyd webapp is embedded",
        f"I need acd {_P}/agent_observatoryne ptyd webapp is embedded",
        f"I need acd {_P}",
    ):
        assert ct._is_tool_ui_or_torn(torn), f"declared class-3 target still leaks: {torn[:70]!r}"


def test_the_fused_command_tear_does_not_reach_chat():
    from observatory import claude_transcript as ct
    out = ct.parse(["❯ q", "", f"● I need acd {_P}ether the standalone ptyd webapp is embedded", ""],
                   include_tools=False)
    assert "ptyd webapp is embedded" not in "\n".join(out)


def test_a_properly_spaced_or_quoted_command_is_not_a_tear():
    """The rule anchors on a `cd` that is NOT its own word — no English word ends in `-cd`, so
    letters fused onto it are always a repaint artefact. A real command the model wrote, spaced or
    quoted, must survive: this module's history is chrome rules eating real replies."""
    from observatory import claude_transcript as ct
    for keep in (
        "Then cd /home/user/project and run the suite.",
        "Run `cd /home/user/project` first, then build.",
        "I second /home/user/notes.md as the right place.",
        "The record /home/x/y was second /home/z in the list.",
    ):
        assert not ct._is_tool_ui_or_torn(keep), f"real prose eaten: {keep!r}"
        assert keep in "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))


def test_prose_that_quotes_a_path_and_keeps_talking_survives():
    """The precision side the supervisor asked for by name. Every one of these ends a path and
    continues in ordinary prose — the very shape a tail-side rule would have had to guess at, and
    the reason no tail-side rule is shipped: the last case here differs from the leaking variant
    only in its words, not in its structure."""
    from observatory import claude_transcript as ct
    for keep in (
        "Check /var/log/syslog.",
        "See /home/user/notes.md for the rest",
        "the file /etc/hosts, then reboot",
        "The output went to (/home/user/build/out.log) as expected.",
        f"It lives in {_P}/agent_observatory/tests and passes.",
    ):
        assert not ct._is_tool_ui_or_torn(keep), f"real prose eaten: {keep!r}"
        assert keep in "\n".join(ct.parse(["❯ hi", "● " + keep], include_tools=False))


def _roles(lines):
    from observatory import claude_transcript as ct
    out, role, got = ct.parse(lines, include_tools=False), None, []
    for l in out:
        if l.startswith("❯ user"):
            role = "user"; continue
        if l.startswith("● assistant"):
            role = "assistant"; continue
        if l.strip():
            got.append((role, l.strip()))
    return got


def test_choice_dialog_options_are_never_archived_as_a_user_turn():
    """`/model sonnet`'s confirmation menu was stored as words the operator typed.

    Claude marks the highlighted row of a choice dialog with the SAME `❯` glyph a submitted prompt
    wears, so `❯ 1. Yes, switch to Sonnet 5` became a user turn and `  2. No, go back` rode along
    as its continuation. Fabricating a user turn misattributes words to the person — and it also
    desynchronised the ordinal user-capture alignment, re-appending turns already stored (live
    2026-07-20: "hi" archived three times).
    """
    got = _roles(["❯ hi", "● Hey!", "❯ /model sonnet",
                  "❯ 1. Yes, switch to Sonnet 5", "  2. No, go back",
                  "❯ tell a story", "● A junior sysadmin inherited a server room."])
    assert got == [("user", "hi"), ("assistant", "Hey!"), ("user", "/model sonnet"),
                   ("user", "tell a story"),
                   ("assistant", "A junior sysadmin inherited a server room.")]
    flat = " ".join(t for _r, t in got)
    assert "Yes, switch to Sonnet 5" not in flat
    assert "No, go back" not in flat          # the UNSELECTED row must go too


def test_a_lone_numbered_line_the_user_typed_survives():
    """Both signals are required — shape AND a sibling. A user may legitimately type "1. do the
    thing"; that lone line has no sibling option and is a real turn. This module's history is
    over-broad chrome rules eating real content, so the anti-over-reach case is locked here."""
    assert ("user", "1. do the thing") in _roles(["❯ 1. do the thing", "● ok"])
    assert ("user", "1. fix the parser") in _roles(["❯ 1. fix the parser", "● sure", "❯ thanks"])


def test_a_longer_option_run_is_masked_whole():
    got = _roles(["❯ pick", "❯ 1. alpha", "  2. beta", "  3. gamma", "● done"])
    assert got == [("user", "pick"), ("assistant", "done")]


def test_work_status_with_a_right_aligned_elapsed_badge_is_still_status():
    """The working-status row can carry a SECOND, right-aligned elapsed badge:

        Reading 1 file, running 5 shell commands · 2s…                        (2m 15s)

    Both gates were anchored to end-of-line, so the badge hid the line from the shape match AND
    from the marker gate — and because the badge TICKS, text dedup let one through per refresh
    (live 2026-07-20: a ladder of identical bubbles at 2m15s / 2m24s / 2m34s / 2m43s / 2m51s;
    19 such rows in the live chat corpus)."""
    from observatory.claude_transcript import _is_status_or_summary as S
    base = "Reading 1 file, running 5 shell commands · 2s…"
    assert S(base + " " * 30 + "(2m 15s)")
    assert S(base + " " * 30 + "(5s)")
    assert S(base)                                            # unchanged, no badge
    assert S("Reading 1 file, running 5 shell commands, recalling 1 memory…")


def test_the_badge_rule_does_not_eat_prose_that_ends_in_parens():
    """Tight on purpose: the badge must be an ELAPSED shape behind alignment padding, so a reply
    that merely ends in parentheses stays chat. This module's history is over-broad chrome rules
    eating real replies."""
    from observatory.claude_transcript import _is_status_or_summary as S
    assert not S("It finished in about two seconds  (5s)")
    assert not S("I read 5 files to confirm the behaviour")
    assert not S("Reading 5 files to confirm the parser is right")
    assert not S("Making 2 edits, reading 5 files to confirm")


def test_composer_keybind_hint_is_not_archived_as_a_user_turn():
    """`Press up to edit queued messages` sits on the prompt row wearing the `❯` glyph, so it was
    stored as a typed turn — and, being a phantom turn, it desynchronised the ordinal user-capture
    alignment and the prompt beside it was stored twice (live 2026-07-20)."""
    got = _roles(["❯ name small work py game", "❯ Press up to edit queued messages",
                  "● I'll build it."])
    assert got == [("user", "name small work py game"), ("assistant", "I'll build it.")]


def test_prose_that_mentions_pressing_a_key_survives():
    """Shape, not wording: the hint is an imperative opening with the verb. A reply that merely
    mentions a key does not, and assistant text is never gated by this rule at all."""
    assert ("user", "you can press up to see history, right?") in _roles(
        ["❯ you can press up to see history, right?", "● yes"])
    assert ("assistant", "Press up to edit queued messages is a hint the CLI prints.") in _roles(
        ["● Press up to edit queued messages is a hint the CLI prints."])


def test_mcp_call_spinner_is_status_not_prose():
    """`Calling example-mcp-vault · 11s…` — the elapsed value TICKS, so byte-equality dedup admits
    one copy per refresh. Live 2026-07-20: the same MCP call stored five times at
    11s/20s/28s/36s/45s. `_WORK_STATUS_RE` cannot catch it — there is no `<verb> <count> <noun>`
    clause, just a server name."""
    from observatory.claude_transcript import _is_status_or_summary as S
    assert S("Calling example-mcp-vault · 11s…")
    assert S("Calling example-mcp-vault · 45s…")
    assert S("Calling mcp__foo · 1m 3s…")
    # the FIRST frame renders before any time has elapsed — the fixture caught this
    assert S("Calling example-mcp-vault…")
    assert S("Calling example-mcp-vault·6s…")      # fused, as the real capture renders it
    assert S("Callingexample-mcp-vault·28s…")      # fused with NO space after the verb
    assert S("Called example-mcp-vault")           # completed: past tense, no ellipsis
    assert S("Calledexample-mcp-vault")            # completed AND fused
    assert S("Calling somename · 12s…")            # any name is fine WITH a meter


def test_prose_beginning_with_calling_survives():
    """Structure, not the word: a single bare token between the verb and a `· <elapsed>` meter,
    closed by an ellipsis. Real sentences carry ordinary words there and no meter."""
    from observatory.claude_transcript import _is_status_or_summary as S
    assert not S("I'm calling the API now to check")
    assert not S("Calling it done for today")
    assert not S("Calling the vault service was the right move · it worked")
    assert not S("Calling example-mcp-vault now")      # no meter, no ellipsis
    assert not S("Calling it done…")                   # ellipsis, but not an identifier
    assert not S("Calling the shots today…")
    assert not S("Called it a day")
    assert not S("Called the vault-service yesterday")
    assert not S("Called example-mcp-vault yesterday")   # trailing words -> prose
    # Allowing a fused name (no space after the verb) briefly let snake_case PROSE match.
    # The name must carry a hyphen or the mcp__ prefix — never a bare underscore.
    assert not S("Calling_the_shots")
    assert not S("Called_it_done")
    assert not S("Called-out the issue")
    assert not S("Calling-card design notes")


def test_spaced_and_argumentless_tool_headers_stay_out_of_chat():
    """Live 2026-07-20, pane cbcd3ebb3614 stored `Stop Task` and `Edit Notebook(/tmp/…)` as things
    the model SAID. `_TOOL_RE`'s alternation covers neither a display name with a space nor one
    taking no arguments, so both rode in as prose — while the tool-call extractor was correctly
    recording them, i.e. they landed in BOTH streams."""
    got = _roles(["❯ go", "● Stop Task", "● Edit Notebook(/tmp/x/scratchpad/t.ipynb)",
                  '● Web Search("foo")', "● All three passed."])
    assert got == [("user", "go"), ("assistant", "All three passed.")]


def test_the_tool_name_allowlist_does_not_eat_prose():
    """`●` is Claude's ASSISTANT BULLET — `● CronList` and `● main` (a git-branch row) are the same
    shape, which is why the rule is an allowlist and why the name must be followed by `(` or end of
    line. A sentence that merely opens with a tool's name is prose."""
    assert ("assistant", "main") in _roles(["● main"])
    assert ("assistant", "Stop Task is the tool I used to halt it.") in _roles(
        ["● Stop Task is the tool I used to halt it."])
    assert ("assistant", "Read the file and tell me what it says.") in _roles(
        ["● Read the file and tell me what it says."])


# ── REGRESSION GUARD: a real captured screen must stay leak-free ──────────────

def test_real_capture_produces_no_known_leak_class():
    """The whole point of this file, pinned against REAL bytes rather than remembered ones.

    `tests/fixtures/screens/claude_tool_header_and_spinner_leak.txt` is a live capture from pane
    cbcd3ebb3614 (2026-07-20), the run whose chat held four leak classes at once. Every class fixed
    for claude is asserted absent here, so a future parser change cannot quietly reopen one — the
    failure mode this module has repeated all session.

    Note the rows are FUSED (`●Stop Task`, `●Calling example-mcp-vault·6s…`): the capture drops
    spaces on a mid-repaint sample, so any rule anchored on `● ` with a literal space would pass a
    hand-typed fixture and fail on this one. That is exactly why the fixture is a real capture.
    """
    from pathlib import Path
    from observatory import claude_transcript as ct

    fixture = Path(__file__).parent / "fixtures" / "screens" / \
        "claude_tool_header_and_spinner_leak.txt"
    lines = fixture.read_text(encoding="utf-8").splitlines()
    chat = "\n".join(ct.parse(lines, include_tools=False))

    # tool headers belong to tool_calls, never to chat
    assert "Stop Task" not in chat
    assert "Edit Notebook(" not in chat
    assert "Task Output(" not in chat
    # the MCP spinner ladder — a ticking meter must never reach chat
    assert "Calling example-mcp-vault" not in chat
    assert "Called example-mcp-vault" not in chat      # the COMPLETED form leaks too
    # the composer keybind hint must never be attributed to the operator
    assert "Press up to edit queued messages" not in chat
    # …and the scroll overlay must not ride into a turn
    assert "Jump to bottom" not in chat


def test_the_regression_fixture_still_contains_the_leaks_it_guards():
    """A guard whose input silently lost its leaks passes for the wrong reason. This asserts the
    fixture still HAS the rows, so the test above is proving something."""
    from pathlib import Path
    raw = (Path(__file__).parent / "fixtures" / "screens" /
           "claude_tool_header_and_spinner_leak.txt").read_text(encoding="utf-8")
    assert "Stop Task" in raw
    assert "Edit Notebook(" in raw
    assert "Calling example-mcp-vault" in raw
    assert "Called example-mcp-vault" in raw


# ── "skip until the numbers end": headerless code screens ────────────────────

def test_headerless_code_screen_with_wide_indent_is_not_a_user_turn():
    """A capture that opens mid-tool-output has no `● Update(…)` header to anchor a tool block, so
    the file's line-numbered rows must be recognised on their own — "skip until the numbers end".

    Live 2026-07-20, crew pane 10e53c550227: three rows of a read excerpt were archived as words
    the OPERATOR typed. Three separate gaps, all fixed here and all pinned by this real capture:

      * the gap after the line number is the SOURCE FILE's indentation, not something the CLI
        bounds — `749          # gallery_settings…` has TEN spaces and `\\s{1,6}` matched none of it;
      * a read excerpt is CONTEXT-ONLY, so the `+`/`-` diff-mark proof never fired;
      * the block OPENED on a blank source line (`748`), a continuation row that cannot start a run.
    """
    from pathlib import Path
    from observatory import claude_transcript as ct
    fixture = Path(__file__).parent / "fixtures" / "screens" / "claude_headerless_code_wide_indent.txt"
    chat = "\n".join(ct.parse(fixture.read_text(encoding="utf-8").splitlines(), include_tools=False))
    assert "gallery_settings and loop_engine are preserved" not in chat
    assert "path = settings_path()" not in chat
    assert "748" not in chat
    assert "Now add effective readers" in chat          # the REAL prose must survive


def test_the_wide_indent_fixture_still_contains_the_code_rows():
    from pathlib import Path
    raw = (Path(__file__).parent / "fixtures" / "screens" /
           "claude_headerless_code_wide_indent.txt").read_text(encoding="utf-8")
    assert "gallery_settings and loop_engine are preserved" in raw and "      748" in raw


def test_numbered_prose_is_not_swallowed_as_a_code_block():
    """The wide-gap proof is what separates code from prose: a source row carries the file's own
    indentation, while "42 files matched" carries exactly one space. Both proofs still require a
    RUN of two or more rows, so a lone number can never trigger either."""
    from observatory import claude_transcript as ct

    def chat(rows):
        return "\n".join(ct.parse(rows, include_tools=False))

    assert "42 files matched" in chat(["❯ hi", "● 42 files matched", "● 3 of the tests fail"])
    assert "1. first item" in chat(["❯ hi", "● 1. first item", "● 2. second item"])
    assert "748" in chat(["❯ hi", "● 748"])
    assert "12 remain" in chat(["❯ hi", "● I counted 3 issues", "● 12 remain"])


def test_scroll_overlay_matches_every_label_the_cli_uses():
    """The overlay has more than one wording. The corpus holds 117 "Jump to bottom (ctrl+End) ↓"
    and 24 "N new message(s) (ctrl+End) ↓", and anchoring on the words missed the second entirely —
    it fused onto the end of a real reply on live crew pane b5ff179bec1a:

        'Now the details of each wiring point.\n3 new messages (ctrl+End) ↓'

    The invariant is the SHAPE: a short label, the parenthesised nav key, its directional glyph."""
    from observatory.claude_transcript import _SCROLL_OVERLAY_RE as R
    assert R.sub("", "Now the details of each wiring point.  3 new messages (ctrl+End) ↓").rstrip() \
        == "Now the details of each wiring point."
    assert R.sub("", "the suite still passes with  Jump to bottom (ctrl+End) ↓").rstrip() \
        == "the suite still passes with"
    assert R.sub("", "1 new message (ctrl+End) ↓").strip() == ""


def test_indented_diff_rows_are_recognised_as_code():
    """The diff mark is followed by the SOURCE FILE'S INDENTATION, not by code:

        667 +   \"\"\"The vetted CATALOG the Settings tick-grid renders
        243 +            continue          # a flag, not a path

    Requiring `\\S` immediately after the `+` matched only the zero-indent case
    (`622 +def effective_…`), so an indented diff proved nothing — the mark test failed, and the
    wide-gap test also failed because that gap sits AFTER the mark, not before it. Neither proof
    fired and whole blocks reached chat (live 2026-07-20, crew pane b5ff179bec1a)."""
    from observatory import claude_transcript as ct
    rows = ["❯ go", "● note",
            "  243 +            continue          # a flag, not a path",
            '  244 +          if "$" in word or "`" in word:',
            "  245 +              return False       # shell expansion",
            "  248 +        return True", "● done"]
    chat = "\n".join(ct.parse(rows, include_tools=False))
    assert "continue" not in chat and "return False" not in chat and "return True" not in chat
    assert "note" in chat and "done" in chat


def test_clean_rows_after_a_fused_first_line_are_still_dropped():
    """A mid-repaint tear can fuse prose onto the first code row (`Now 666 +def …`). That single
    line is the carded torn class and cannot be split by any rule — but the CLEAN rows following it
    must still be recognised, so the block does not drag a whole file into chat."""
    from observatory import claude_transcript as ct
    rows = ["❯ go", "● Now 666 +def wavefront_exec_catalog() -> list[dict[str, Any]]:",
            '   667 +   """The vetted CATALOG the Settings tick-grid renders',
            "   668 +   ``holo_army.wavefront.gate.catalog`` so the escape-class",
            "   670 +",
            "   671 +   Imported lazily and best-effort, mirroring the soldier.",
            "● Real reply after the block."]
    chat = "\n".join(ct.parse(rows, include_tools=False))
    assert "The vetted CATALOG" not in chat
    assert "Imported lazily" not in chat
    assert "Real reply after the block." in chat


# ── run-2026-07-24_0007 chrome families (FIX 2 of train 2026-07-25_0001) ─────
# The 0007 tool-call sweep stored spinner/system-event/gutter rows as assistant turns while the
# pane repainted under scroll-back (evidence: tests/fixtures/chat/evidence_chat_20260724_222426
# _34b1b054.md). Each family is pinned with its VERBATIM evidence line plus a prose NON-match.

def test_mcp_counted_call_spinner_is_status_not_prose():
    """The batch form of the MCP spinner — every verbatim variant from the evidence file."""
    from observatory.claude_transcript import _is_status_or_summary as S
    assert S("Calling example-mcp-vault 2 times, running 1 shell command · 3s…")
    assert S("Calling example-mcp-vault 2 times, running 1 shell command · 20s…")
    assert S("Calling example-mcp-vault 2 times, running 1 shell command · 29s…")
    assert S("Calling example-mcp-vault 2 times…")
    assert S("Calling example-mcp-vault 4 times…")
    assert S("Calling example-mcp-vault 4 times · 9s…")
    assert S("Called example-mcp-vault 2 times, ran 1 shell command")
    # the mangled repaint frame (char-drops and all — the anchor is the structure, not the name)
    assert S("Called example-mcp-vaul  2 times,  an 1 shell command")


def test_prose_wearing_the_calling_shape_survives():
    """NON-match: ordinary sentences that open with "Calling"/"Called" are prose — the count
    must directly follow the FIRST token, and a bare settled row needs an identifier name."""
    from observatory.claude_transcript import _is_status_or_summary as S
    assert not S("Calling the shots 2 times, then quitting")          # no counting tail / meter
    assert not S("Called 911 2 times, reached 1 operator")            # "911" is no identifier
    assert not S("We called the vault twice and it answered every time")
    assert not S("Calling it done for today")                          # no count at all


def test_system_event_rows_are_status_not_prose():
    """The CLI's own monitor/background notifications — verbatim from the evidence file."""
    from observatory.claude_transcript import _is_status_or_summary as S
    assert S('Monitor "two-line monitor smoke test" stream ended')
    assert S('Background command "Background bash smoke test" completed (exit code 0)')
    assert S('Monitor event: "two-line monitor smoke test"')
    # the workflow-completion sibling — verbatim from the 2026-07-25_0001 protocol pane
    assert S('Dynamic workflow "Minimal single-agent workflow self-test" completed · 4s')
    assert S('Workflow "nightly reindex" completed · 1m 3s')


def test_prose_mentioning_monitors_and_background_commands_survives():
    """NON-match: the quoted-name + fixed-verb-phrase anchor, whole-line — prose that talks
    ABOUT these things carries other words and is untouched."""
    from observatory.claude_transcript import _is_status_or_summary as S
    assert not S('The monitor "delta" stream ended up offline')
    assert not S('Background command "deploy" completed (exit code 0) — see the log')
    assert not S('I set up a monitor "watcher" that streams results')
    assert not S('The dynamic workflow "delta" completed · 4s')       # leading article
    assert not S('Dynamic workflow "delta" completed on time')        # no elapsed meter


def test_write_diff_gutter_bleed_is_torn_not_prose():
    """The Write display torn through a reply — the verbatim evidence rows, and the whole
    3-row block through parse() (the "Rea" stub is the store gate's job, tested there)."""
    from observatory import claude_transcript as ct
    assert ct._is_tool_ui_or_torn("Good9—MIN_TICK_MS = 55")
    assert ct._is_tool_ui_or_torn("… +81 lines")
    rows = ["❯ go", "● Setting it up.", "Good9—MIN_TICK_MS = 55", "… +81 lines", "● Done."]
    chat = "\n".join(ct.parse(rows, include_tools=False))
    assert "MIN_TICK_MS" not in chat and "+81 lines" not in chat
    assert "Setting it up." in chat and "Done." in chat


def test_prose_with_digits_emdash_and_plus_lines_survives():
    """NON-match: the fused-stub rule needs the code-assignment tail; the elision rule is
    whole-line `… +N lines` — a sentence mentioning either shape mid-text stays chat."""
    from observatory import claude_transcript as ct
    assert not ct._is_tool_ui_or_torn("In 2025—just last year—the format changed completely")
    assert not ct._is_tool_ui_or_torn("Section9—A New Hope")
    assert not ct._is_tool_ui_or_torn("… +5 stars in the review")
    assert not ct._is_tool_ui_or_torn("… +81 lines of code, roughly speaking")


# ── the composer REGION strip (FIX 3's parse half — the unsent-draft leak) ────

def test_multi_line_composer_draft_never_renders_as_turns():
    """The draft's continuation rows carry no `❯` of their own, so `composer_flags` alone let
    them through. The region strip refuses the box AND everything below it; the submitted
    turn above the box survives (shape lane)."""
    from observatory import claude_transcript as ct
    rows = ["❯ hi", "● Hello!", "─" * 40, "❯ now test the skipped ones too",
            "and a second draft row", "─" * 40, "⏸ manual mode on · ? for shortcuts"]
    out = ct.parse(rows, include_tools=False)
    chat = "\n".join(out)
    assert "now test the skipped ones too" not in chat
    assert "second draft row" not in chat
    assert "❯ user" in out and "Hello!" in chat          # the real turns survive


def test_composer_draft_is_not_promoted_by_colour_either():
    """The run-0007 leak, at its own layer: the draft rows classified "message" (claude pads
    the input row's background) must STILL not render as a turn — the region strip runs ahead
    of the colour promotion, like every other anti-over-reach guard."""
    from observatory import claude_transcript as ct
    rows = ["❯ hi", "● Hello!", "─" * 40, "❯ now test the skipped ones too", "─" * 40,
            "⏸ manual mode on · ? for shortcuts"]
    colours = [None, None, None, "message", None, None]      # the draft row pads its background
    out = ct.parse(rows, include_tools=False, colours=colours)
    assert "now test the skipped ones too" not in "\n".join(out)
    assert "❯ user" in out and "Hello!" in "\n".join(out)


def test_a_quoted_composer_shape_inside_a_reply_survives():
    """The strip's safeguard: a `❯`-under-a-rule shape that is NOT the bottom box (no closing
    rule or status footer below it) is quoted content, not the composer — kept."""
    from observatory import claude_transcript as ct
    rows = ["❯ hi", "● the box looks like this:", "─" * 40, "❯ quoted example", "● see?"]
    chat = "\n".join(ct.parse(rows, include_tools=False))
    assert "quoted example" in chat and "see?" in chat


def test_mcp_tool_header_with_hyphenated_server_routes_out_of_chat():
    """An `mcp__<server>__<tool>(args)` header whose SERVER name carries hyphens is a tool
    header, not the start of an assistant turn — the tool-call extractor records it (FIX 4),
    the chat lane must not leak it. (`mcp__\\w+` stopped at the first hyphen.)"""
    from observatory import claude_transcript as ct
    rows = ["❯ go", "● mcp__example-mcp-vault__vault_search(query=\"stale gate\")",
            "⎿ 3 matches", "● the search ran clean."]
    chat = "\n".join(ct.parse(rows, include_tools=False))
    assert "vault_search" not in chat and "3 matches" not in chat
    assert "the search ran clean." in chat


# ── rework #1 (AU, train 2026-07-25_0001): the TITLED composer border ─────────
# Live on protocol pane 77b5d425d742: claude draws the session title INLINE in the composer's
# top border ('────…──── Windows research synthesis and cross-platform planning ──'), which
# _RULE_ROW_RE rejects — the box went unrecognised and the UNSENT draft 'go ahead, test those
# too' rendered as a 7th ❯ user turn on /api/session_log?tools=1 (the .md, ?tools=0 and the
# recording view correctly held 6). The strip must see a title-carrying border as a border.

_TITLED_TOP = "─" * 40 + " Windows research synthesis and cross-platform planning ──"


def test_titled_composer_border_is_still_the_composer():
    """The verbatim live shape: title inline in the top border, draft row, plain bottom
    border, auto-mode footer. On BOTH lanes (prose AND tools) the draft is not a turn."""
    from observatory import claude_transcript as ct
    rows = ["❯ hi", "● Done — anything else?", _TITLED_TOP,
            "❯ go ahead, test those too", "─" * 60,
            "  ⏵⏵ auto mode on (shift+tab to cycle) · ← 4 agents"]
    for tools in (False, True):
        chat = "\n".join(ct.parse(rows, include_tools=tools))
        assert "go ahead, test those too" not in chat, f"draft leaked (include_tools={tools})"
        assert "Done — anything else?" in chat


def test_titled_border_draft_is_not_promoted_by_colour_either():
    """Same hole through the colour lane: a draft row classified 'message' under a titled
    border must not be promoted (the region strip runs ahead of colour)."""
    from observatory import claude_transcript as ct
    rows = ["❯ hi", "● Done — anything else?", _TITLED_TOP,
            "❯ go ahead, test those too", "─" * 60,
            "  ⏵⏵ auto mode on (shift+tab to cycle) · ← 4 agents"]
    colours = [None, None, None, "message", None, None]
    out = ct.parse(rows, include_tools=False, colours=colours)
    assert "go ahead, test those too" not in "\n".join(out)
    assert "❯ user" in out and "Done — anything else?" in "\n".join(out)


def test_a_titled_rule_row_with_no_box_below_is_not_a_region():
    """NON-match: a title-carrying border that does NOT box a prompt (a bare banner rule
    inside the conversation) starts no region — content below it survives."""
    from observatory import claude_transcript as ct
    rows = ["❯ hi", "● first part of the reply", _TITLED_TOP, "● second part of the reply"]
    chat = "\n".join(ct.parse(rows, include_tools=False))
    assert "second part of the reply" in chat


# ---- torn-repaint prompt rows (live claude 122x43, 2026-08-02) ----------------
# A mid-repaint capture can paint a stray `❯` into column 0 of a row that is reply PROSE. The row
# then reads as a submitted prompt and the archive stores the model's own sentences as things the
# operator typed. The fixture IS the live capture that did it (pane 1a46bf94a0aa, screen 41 of 47);
# the corpus behind the rule is that run's 90 `❯` rows — 83 genuine, 7 torn — and the rule flags
# 7/7 torn and 0/83 genuine.

import os as _torn_os

_TORN_FIXTURE = _torn_os.path.join(_torn_os.path.dirname(__file__), "fixtures",
                                   "screens", "claude_torn_prompt_repaint.txt")
_GENUINE_FIXTURE = _torn_os.path.join(_torn_os.path.dirname(__file__), "fixtures",
                                      "screens", "claude_live_prompts_intact.txt")


def _torn_rows():
    with open(_TORN_FIXTURE, encoding="utf-8") as fh:
        return fh.read().splitlines()


def test_the_gutter_splice_class_is_refused_on_a_prompt_row():
    """The tear class that actually reaches the store at the live sweep's own sampling rate: a
    line-numbered code screen painted OVER the prompt, leaving its first characters as a stub.
    Measured on cli_corpus/claude (61 live screens): with the sweep sampling every ~8s these were
    the ONLY rows still being archived as things the operator typed."""
    for row in ("❯ cre 10     scr.timeout(120)",
                "❯ now 14 +    snake = [(h // 2, w // 2 - i)]"):
        assert c.torn_prompt_flags([row])[0] is True, row
    # …and the shape stays a SHAPE: an ordinary sentence that merely opens with a short word and
    # a number is not a splice.
    assert c.torn_prompt_flags(["❯ now delete snake_zq.py"])[0] is False


def test_a_torn_prose_row_is_not_a_user_turn():
    """The live capture, verbatim: `❯ afterward, when she  ried to remember…` is the story still
    streaming, with a stray glyph painted into column 0 by a repaint. Before the guard this screen
    archived that sentence as something the operator typed."""
    rows = _torn_rows()
    assert any(r.startswith("❯ afterward, when she") for r in rows), "fixture lost its torn row"
    out = c.parse(rows, include_tools=False)
    users = [out[i + 1] for i, l in enumerate(out) if l == "❯ user"]
    assert not any("afterward, when she" in u for u in users)
    assert users == []          # this capture holds no submitted prompt at all


def test_a_prompt_after_a_tool_SUMMARY_row_survives():
    """The continuation rule's exclusion, pinned against the exact rows that broke it: a tool
    summary has no full stop, and a real prompt may open lower-case, so without the
    status/summary test a GENUINE turn was suppressed 24 times in cli_corpus/claude."""
    flags = c.torn_prompt_flags([
        "  Listed 1 directory, ran 1 shell command",
        "❯ tell me a long story about a lighthouse, several paragraphs"])
    assert flags[1] is False
    # …while the same row after mid-sentence reply PROSE is still refused.
    flags = c.torn_prompt_flags([
        "  weeks. She said she had no thought about it at the time, but that",
        "❯ afterward, when she tried to remember that winter, what she remembered"])
    assert flags[1] is True


def test_the_guard_costs_no_genuine_prompt():
    """The other half of the same live run: a capture that DOES hold submitted prompts keeps
    every one of them. A guard that quietly ate a real turn would be the worse defect."""
    with open(_GENUINE_FIXTURE, encoding="utf-8") as fh:
        out = c.parse(fh.read().splitlines(), include_tools=False)
    users = [out[i + 1] for i, l in enumerate(out) if l == "❯ user"]
    assert users == ["ZQINGRESSBOX", "ZQINGRESSTTY",
                     "tell me a long story about a lighthouse, several paragraphs"]


def test_a_prompt_after_an_unpunctuated_reply_line_is_still_a_prompt():
    """The continuation rule needs all three of its parts. A genuine prompt can follow a short
    reply line with no full stop — what makes the live case a tear is that the row above it is a
    WRAP-CONTINUATION row of a paragraph, not a role-marked line."""
    out = c.parse(["● ok", "", "❯ and then restart the service", ""], include_tools=False)
    assert out[:2] == ["● assistant", "ok"]
    assert "❯ user" in out and "and then restart the service" in out


def test_a_despaced_repaint_row_is_not_a_user_turn():
    """The second signal: a repaint that drops the spaces between words leaves an alphabetic run
    no sentence has. Nothing a person types reaches it."""
    flags = c.torn_prompt_flags(["  get to work.",
                                  "❯ questions andgletothembstand ingtheolanternvroom while"])
    assert flags[1] is True
    ok = c.torn_prompt_flags(["  get to work.", "❯ questions and get to them standing there"])
    assert ok[1] is False
