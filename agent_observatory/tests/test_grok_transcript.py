"""test_grok_transcript.py — grok_transcript.parse() unit tests.

The fixture is a REAL captured Grok Build TUI screen (render=screen of a live grok pane,
2026-06-16). Asserts the parser produces the clean ❯ user / ● assistant marker stream the
Conversation view renders, dropping every bit of Grok chrome (header/context-meter, ◆
hook/status markers, Turn-completed, the input box, the footer/shortcut bar, timestamps).
"""
from __future__ import annotations

from pathlib import Path

from observatory import grok_transcript as g


# A real grok screen capture (one user turn + the model's reply + all the TUI chrome).
_CAPTURE = """\
   rename/wavefront-holo_terminal ~/agent_observatory_v1/sandbox                       │ 20K / 512K │


     ❯ test say hi testing this terminal                                                    11:28 AM


     ◆ user_prompt_submit  [hooks: 2]
     ◆ Thought for 0.8s

     Hi! Terminal is responsive and ready. 👋                                               11:28 AM

     What would you like to work on?

     ◆ stop  [hooks: 2]

     Turn completed in 2.5s.



  ╭──────────────────────────────────────────────╮
  │ ❯                                            │
  ╰──────────────────── Grok Build · always-approve ─╯

  Shift+Tab:mode  │  Ctrl+x:shortcuts""".splitlines()


def test_conversation_is_clean_user_and_assistant():
    out = g.parse(_CAPTURE, include_tools=False)
    assert out == [
        "❯ user",
        "test say hi testing this terminal",
        "",
        "● assistant",
        "Hi! Terminal is responsive and ready. 👋",
        "",
        "What would you like to work on?",
        "",
    ]


def test_all_chrome_is_stripped():
    text = "\n".join(g.parse(_CAPTURE, include_tools=False))
    for noise in ("20K / 512K", "user_prompt_submit", "Thought for", "stop",
                  "Turn completed", "Grok Build", "always-approve",
                  "Shift+Tab", "Ctrl+x", "╭", "╰", "│", "11:28 AM"):
        assert noise not in text, f"chrome leaked into conversation: {noise!r}"


def test_timestamp_stripped_from_user_and_assistant():
    out = g.parse(_CAPTURE, include_tools=False)
    assert "test say hi testing this terminal" in out          # no trailing "11:28 AM"
    assert "Hi! Terminal is responsive and ready. 👋" in out


def test_all_mode_surfaces_hooks_as_tool_notes():
    out = g.parse(_CAPTURE, include_tools=True)
    joined = "\n".join(out)
    assert "[tool: user_prompt_submit  [hooks: 2]]" in joined
    assert "[tool: Thought for 0.8s]" in joined
    assert "[tool: stop  [hooks: 2]]" in joined
    # prose + user turn still present and clean
    assert "❯ user" in out and "What would you like to work on?" in out


def test_empty_or_startup_screen_yields_nothing():
    # A fresh grok pane sitting on its input box (no turns) → empty transcript (UI shows a
    # clean placeholder, never the raw box).
    startup = [
        "  ╭───────────────────────────────╮",
        "  │ ❯                             │",
        "  ╰──── Grok Build · always-approve ─╯",
        "  Shift+Tab:mode  │  Ctrl+x:shortcuts",
    ]
    assert g.parse(startup, include_tools=False) == []
    assert g.parse([], include_tools=False) == []


def test_right_edge_scrollbar_is_stripped():
    # Grok paints a █ scrollbar column down the right edge; it must never leak into prose or
    # become fake "█" lines that reflow into "████".
    cap = [
        "     ❯ are you ready                                          11:48 AM        █",
        "     ◆ user_prompt_submit  [hooks: 2]                                          █",
        "                                                                              █",
        "     Yes, ready. What's the task?                             11:48 AM         █",
        "                                                                              █",
        "     ◆ stop  [hooks: 2]                                                        █",
        "     Worked for 1s.                                                            █",
    ]
    out = g.parse(cap, include_tools=False)
    assert out == [
        "❯ user", "are you ready", "",
        "● assistant", "Yes, ready. What's the task?", "",
    ]
    assert "█" not in "".join(out)


def test_markdown_blockquote_in_reply_is_not_a_user_turn():
    # An assistant reply containing a "> quoted" markdown blockquote must NOT be split into a
    # bogus user turn — only the real grok glyph ❯ marks a user message (audit defect #1).
    cap = [
        "     ❯ quote something                                  10:00 AM",
        "     ◆ user_prompt_submit  [hooks: 1]",
        "     Sure, here is a quote:",
        "     > to be or not to be",
        "     that is the question.",
        "     Worked for 1s.",
    ]
    out = g.parse(cap, include_tools=False)
    assert out.count("❯ user") == 1                 # only the real user turn
    assert "> to be or not to be" in out            # blockquote stays in the assistant turn
    assert out.index("● assistant") < out.index("> to be or not to be")


def test_real_trailing_time_in_prose_is_kept():
    # A normal prose line that ends in a time (single space) keeps it; only grok's wide
    # right-aligned clock chrome is stripped (audit defect #2).
    cap = [
        "     ❯ when is standup                                  10:00 AM",
        "     ◆ user_prompt_submit  [hooks: 1]",
        "     Standup is at 9:00 AM.",
        "     Worked for 1s.",
    ]
    out = g.parse(cap, include_tools=False)
    assert "Standup is at 9:00 AM." in out


def test_multiple_user_turns_split_correctly():
    cap = [
        "     ❯ first question                       10:00 AM",
        "     ◆ user_prompt_submit  [hooks: 1]",
        "     first answer line",
        "     ◆ stop  [hooks: 1]",
        "     Worked for 1s.",
        "     ❯ second question                      10:01 AM",
        "     ◆ user_prompt_submit  [hooks: 1]",
        "     second answer line",
        "     Worked for 1s.",
    ]
    out = g.parse(cap, include_tools=False)
    assert out == [
        "❯ user", "first question", "",
        "● assistant", "first answer line", "",
        "❯ user", "second question", "",
        "● assistant", "second answer line", "",
    ]


def test_live_header_meter_and_selection_keybind_bar_are_chrome():
    """Regression (live grok capture, no-token session): grok's header renders the meter as
    "458 / 200K" (the USED figure has no K), and it shows a selection-mode keybind bar
    "Esc:unselect │ Tab:scrollback │ Shift+x:dismiss". Both are chrome — neither may leak — while a
    real reply (even one containing a "2:done" colon token) survives."""
    cap = [
        " master ~/agent_observatory_v1/sandbox                     | 458 / 200K |",
        "❯ hi there",
        "◆ Thought for 0.8s",
        "Hey! Ready when you are. See item 2:done below.",
        "Worked for 1s.",
        "Esc:unselect  │  Tab:scrollback  │  Shift+x:dismiss",
    ]
    blob = "\n".join(g.parse(cap, include_tools=False))
    assert "458" not in blob and "200K" not in blob and "master" not in blob
    assert "unselect" not in blob and "scrollback" not in blob and "dismiss" not in blob
    assert "Ready when you are." in blob and "item 2:done below." in blob
    # the documented older formats stay chrome too
    old = "\n".join(g.parse(["x  │ 20K / 512K │", "❯ q", "A.", "Worked for 1s.",
                                  "Shift+Tab:mode │ Ctrl+x:shortcuts"], include_tools=False))
    assert "512K" not in old and "shortcuts" not in old and "A." in old


def test_live_header_meter_and_selection_keybind_bar_are_chrome():
    """Regression (live grok capture): grok's header renders the meter as "458 / 200K" (USED figure
    has no K), and a selection-mode keybind bar "Esc:unselect │ Tab:scrollback │ Shift+x:dismiss".
    Both are chrome; a real reply (even one with a "2:done" colon token) survives."""
    cap = [
        " master ~/agent_observatory_v1/sandbox                     | 458 / 200K |",
        "❯ hi there",
        "◆ Thought for 0.8s",
        "Hey! Ready when you are. See item 2:done below.",
        "Worked for 1s.",
        "Esc:unselect  │  Tab:scrollback  │  Shift+x:dismiss",
    ]
    blob = "\n".join(g.parse(cap, include_tools=False))
    assert "458" not in blob and "200K" not in blob and "master" not in blob
    assert "unselect" not in blob and "scrollback" not in blob and "dismiss" not in blob
    assert "Ready when you are." in blob and "item 2:done below." in blob
    old = "\n".join(g.parse(["x  │ 20K / 512K │", "❯ q", "A.", "Worked for 1s.",
                              "Shift+Tab:mode │ Ctrl+x:shortcuts"], include_tools=False))
    assert "512K" not in old and "shortcuts" not in old and "A." in old


def test_hook_telemetry_and_redraw_artifacts_are_chrome():
    """Regression (live grok snake capture, stored history): the hook-execution telemetry — whether
    on one line or split into a bare event name + a "✓ global/settings:…hooks[0] (47ms)" detail — and
    grok's redraw artifacts (the "2026l" synchronized-update remnant, lone right-edge gutter digits
    "7"/"8") are all chrome. A real reply, a numbered list ("Step 7."), and a multi-digit count
    ("200 items") survive."""
    cap = [
        "❯ create snake.py, then stop",
        "pre_tool_use",
        "✓ global/settings:pre_tool_use[0].hooks[0] (47ms)",
        "post_tool_use",
        "✓ global/settings:post_tool_use[0].hooks[0] (48ms)",
        "Created snake.py — a curses snake game.",
        "8",
        "2026l",
        "Run it with:",
        "python snake.py",
        "7",
        "Worked for 1s.",
    ]
    blob = "\n".join(g.parse(cap, include_tools=False))
    assert "pre_tool_use" not in blob and "post_tool_use" not in blob and "global/settings" not in blob
    assert "2026l" not in blob
    assert "\n8\n" not in "\n" + blob + "\n" and "\n7\n" not in "\n" + blob + "\n"
    assert "Created snake.py — a curses snake game." in blob and "python snake.py" in blob
    g2 = "\n".join(g.parse(["❯ q", "Step 7. do the thing", "200 items processed",
                             "Worked for 1s."], include_tools=False))
    assert "Step 7. do the thing" in g2 and "200 items processed" in g2


def test_startup_banner_powerline_header_tip_and_version_are_chrome():
    """Regression (grok stored first turn): the startup banner — powerline branch/path header
    (" master ~/...", with or without the meter), the "Tip: Press Ctrl-W ..." hint, and the
    "[stable]" version tag — is chrome. Inline prose that merely says "tip:" or "[stable]"
    mid-sentence survives (the tip rule needs a line-leading "Tip: <verb>"; the version rule needs
    the WHOLE line)."""
    pl = "\ue0a0"  # powerline branch glyph (private-use; escaped so the test file is encoding-safe)
    cap = [
        pl + " master ~/agent_observatory_v1/sandbox",
        "Tip: Press Ctrl-W to start a parallel task in its own worktree.",
        "[stable]",
        "\u276f hi",
        pl + " master ~/agent_observatory_v1/sandbox                     | 458 / 200K |",
        "Hi - how can I help you today?",
        "Worked for 1s.",
    ]
    blob = "\n".join(g.parse(cap, include_tools=False))
    assert "master" not in blob and pl not in blob and "200K" not in blob
    assert "Tip:" not in blob and "Ctrl-W" not in blob and "stable" not in blob
    assert "Hi - how can I help you today?" in blob
    fp = "\n".join(g.parse(["\u276f q", "Here's a tip: commit often.",
                             "The build is [stable] now.", "Worked for 1s."],
                            include_tools=False))
    assert "Here's a tip: commit often." in fp and "build is [stable] now." in fp


def test_wrapped_prompt_echo_tail_is_not_a_phantom_assistant_turn():
    """Regression (grok stored snake capture): grok repaints the submitted prompt as it works; the
    wrapped tail ("curses, then stop" from "...using curses, then stop") must NOT open a phantom
    assistant turn. The user message keeps its words (count stays 1); a real reply that is NOT an
    exact suffix of the prompt survives."""
    cap = [
        "\u276f create a small simple snake game in snake.py using curses, then stop",
        "curses, then stop",
        "Creating snake.py in the sandbox root with a minimal curses implementation.",
        "curses, then stop",
        "Created snake.py - a simple terminal snake game using curses.",
        "Worked for 1s.",
    ]
    out = g.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert blob.count("curses, then stop") == 1  # only the user turn keeps it; both echoes dropped
    assert "Creating snake.py in the sandbox root" in blob
    assert "Created snake.py - a simple terminal snake game" in blob
    g2 = "\n".join(g.parse(["\u276f explain the curses library",
                             "curses is a terminal UI library.", "Worked for 1s."],
                            include_tools=False))
    assert "curses is a terminal UI library." in g2


def test_live_repaint_chrome_and_worked_for_footer():
    """Live 2026-07-19 probe: repaint frames leaked box-drawing runs, mangled keybinds
    (``trl+s``), mid-line ``Thought for``, and the live turn footer ``Worked for 1.4s.``
    into chat. Real greeting prose must survive (anti-overreach)."""
    cap = [
        "❯ hi",
        "trl+s                                                                                     │                   ",
        "─ ───◆oThought for 0.0s──────────────────────────────────────────────────────────────────",
        "+q                                                                                     ╰──────────────────────",
        "t p  ◆ Thought for 0.0s",
        "Hi — what do you want to work on?",
        "Worked for 1.4s.",
        "M 0",
        "4.4",
        "Build anything",
        "stable]     ! for hidden or ignored files: @!.github/workflows.",
    ]
    out = g.parse(cap, include_tools=False)
    blob = "\n".join(out)
    for leak in ("trl+s", "Thought for", "Worked for", "Build anything", "stable]",
                 "hidden or ignored", "────", "+q", "M 0", "4.4"):
        assert leak not in blob, f"chrome leaked: {leak!r}"
    assert "Hi — what do you want to work on?" in blob
    assert "❯ user" in out and "hi" in out
    # Anti-overreach: real prose that mentions working / thinking stays.
    keep = "\n".join(g.parse(
        ["❯ q", "I thought for a while about the design.",
         "She worked for years on the novel.", "Worked for 1s."],
        include_tools=False))
    assert "I thought for a while about the design." in keep
    assert "She worked for years on the novel." in keep


def test_completion_gate_drops_streaming_partials():
    """Live 2026-07-19_0011 rework: when a Worked for / Turn completed footer is on screen,
    only COMPLETE assistant turns are emitted. A still-streaming body (no footer after it)
    must not become a stored growing-prefix entry; the completed prior turn must survive."""
    streaming = [
        "❯ hi",
        "Hi — what would you like to work on?",
        "Worked for 1.4s.",
        "❯ make a small snake game in snake.py",
        "I'll put a small playable Snake game in snake.py — checking the workspace.",
        # no Worked for yet — incomplete
    ]
    out = g.parse(streaming, include_tools=False)
    blob = "\n".join(out)
    assert "Hi — what would you like to work on?" in blob
    assert "I'll put a small playable Snake game" not in blob
    assert out.count("● assistant") == 1

    done = streaming + [
        "Created snake.py — a small terminal Snake game.",
        "Worked for 17s.",
    ]
    out2 = g.parse(done, include_tools=False)
    blob2 = "\n".join(out2)
    assert "Hi — what would you like to work on?" in blob2
    assert "Created snake.py — a small terminal Snake game." in blob2
    assert out2.count("● assistant") == 2

    fixture = Path(__file__).parent / "fixtures" / "grok_live_story_repaint_20260719.txt"
    out3 = g.parse(fixture.read_text(encoding="utf-8").splitlines(), include_tools=False)
    blob3 = "\n".join(out3)
    assert "Hi — what would you like to work on?" in blob3
    assert "Saltmere" not in blob3


# ---- VALIDATION nro 7 (grok), run 2026-07-26_0002 — live findings on pane 45119faee24c ----

def test_compound_duration_footer_completes_a_long_turn():
    """THE LOST-TURN BUG. Grok paints "Worked for 1m33s." the moment a turn runs past a minute,
    and the completion gate only knew the seconds-only form — so `require_complete=True` dropped
    the whole reply. Live: the protocol's story turn AND the tool-sweep turn were both stored as
    NOTHING (chat_20260726_092431_641efe52.md held the user sends with no assistant section)."""
    for footer in ("Worked for 1m33s.", "Worked for 1h2m3s.", "Turn completed in 2m5s.",
                   "Worked for 1m30s.  stop  [hooks: 1]"):
        out = g.parse(["❯ tell a long story", "Once upon a time, a tower kept names.", footer],
                      include_tools=False)
        assert "● assistant" in out, footer
        assert "Once upon a time, a tower kept names." in out, footer
        assert footer.split()[0] not in "\n".join(out), footer     # the footer itself stays chrome


def test_seconds_only_footer_still_completes_and_mangled_one_still_does_not():
    """The compound-duration widening must not weaken the rework-#1 rule: a footer merged into a
    repaint line drops as chrome WITHOUT completing a corrupted body."""
    assert "● assistant" in g.parse(["❯ hi", "Hi there.", "Worked for 1.7s."], include_tools=False)
    mangled = g.parse(["❯ hi", "Hi there.", "e└ms.Worked for 26s."], include_tools=False)
    assert "● assistant" not in mangled and "Hi there." not in mangled


def test_bare_cursor_escape_glued_to_prose_is_stripped():
    """Live section 09:29:01 opened with "6HTomas would find fingerprints…" — a cursor-position
    escape whose ESC and '[' were both eaten, glued onto the sentence it repositioned."""
    out = g.parse(["❯ hi", "6HTomas would find fingerprints on the glass.", "Worked for 2s."],
                  include_tools=False)
    assert "Tomas would find fingerprints on the glass." in out
    assert not any(l.startswith("6H") for l in out)


def test_ansi_escape_plus_tool_table_row_is_not_a_chat_turn():
    """The operator's 4d.2 capture: an assistant "turn" whose whole body was
    "[35;105H8  ┆  │ vault_lint_status │ MCP read │ ✅ │ Payload shape OK: … │" — a raw ANSI
    cursor escape plus the box-drawing TOOL LEDGER row (which belongs to the tool-call store)."""
    row = ("[35;105H8  ┆  │ vault_lint_status │ MCP read │ ✅ │ "
           "Payload shape OK: findings, totals, exit_code │")
    assert g.parse([row, "Worked for 3s."], include_tools=False) == []
    # …while a normal grok prose turn beside it is stored intact.
    out = g.parse(["❯ hi", row, "Connected MCP servers right now: tasks and the vault.",
                   "Worked for 3s."], include_tools=False)
    assert "Connected MCP servers right now: tasks and the vault." in out
    assert not any("vault_lint_status" in l for l in out)


def test_right_edge_gutter_counter_is_stripped_from_a_text_row():
    """Grok's 1-4 digit gutter counter rides the far-right column of a row that also carries
    text ("…one short line only" + a wide gap + "8"). Only the aligned column goes."""
    out = g.parse(["❯ hi", "The lighthouse turned." + " " * 40 + "8", "Worked for 2s."],
                  include_tools=False)
    assert "The lighthouse turned." in out
    # a number that is genuinely part of the sentence survives (single space, not a column)
    out2 = g.parse(["❯ hi", "There were 8 lamps.", "Worked for 2s."], include_tools=False)
    assert "There were 8 lamps." in out2


def test_full_prompt_echo_is_a_turn_boundary_not_prose():
    """Live 3b failure: with the story still on screen, the sweep stored the stale story tail,
    the echoed prompt and the genuine short reply as ONE assistant section. Grok paints the FULL
    prompt at the head of the answer zone, so it is a boundary — everything above it is an older
    turn (incomplete here, so it drops) and the reply starts clean."""
    cap = [
        "❯ was that story fun to write? one short line only",
        "◆ Thought for 0.4s",
        "Tomas would find fingerprints on the inside of the lantern glass.",   # stale scroll-back
        "was that story fun to write? one short line only",                    # the full echo
        "Yes — it was fun letting the lighthouse get stranger as it went.",
        "Worked for 4s.",
    ]
    out = g.parse(cap, include_tools=False)
    bodies = "\n".join(out)
    assert "Yes — it was fun letting the lighthouse get stranger as it went." in bodies
    assert "fingerprints" not in bodies
    assert bodies.count("was that story fun to write? one short line only") == 1   # user turn only


def test_media_affordance_rows_are_not_chat_prose():
    """The step-5 sweep's image/video tools paint the artifact path inside grok's own session
    store plus an [Open Image] button label — tool output, never reply prose."""
    cap = [
        "❯ test the media tools",
        "/home/user/.grok/sessions//home/user/x/019f/images/2.jpg",
        "[Open Image]",
        "Sandbox tool smoke test — results",
        "Worked for 1m30s.",
    ]
    out = g.parse(cap, include_tools=False)
    assert "Sandbox tool smoke test — results" in out
    assert not any(".grok/sessions" in l or "[Open" in l for l in out)


def test_scrollbar_column_glued_to_prose_is_removed():
    """The block-glyph column does not always sit at the right edge: a re-wrap moves it onto the
    prose. Live 2026-07-26 the worm turn stored as `█Done — small worm game is in worm.py.`"""
    out = g.parse(["❯ make a small python worm game",
                   "█Done — small worm game is in worm.py.",
                   "█./venv/bin/python worm.py",
                   "Worked for 32s."], include_tools=False)
    assert "Done — small worm game is in worm.py." in out
    assert "./venv/bin/python worm.py" in out
    assert not any("█" in l for l in out)


def test_user_prompt_submit_marker_ends_the_turn_above_it():
    """With a long reply on screen the `❯ <prompt>` row scrolls out of the viewport, and the
    sweep's capture opens on grok's repaint of that prompt (live 2026-07-26, pane 6d785bc1251c:
    the stored worm-game section began "make a small python worm game"). `◆ user_prompt_submit`
    is grok's own submitted marker, so everything above it is an earlier turn — and the
    finished turn before it must not swallow the next one either."""
    cap = [
        "       make a small python worm game",                 # the echo; no ❯ row captured
        "     ◆ user_prompt_submit  [hooks: 1]",
        "     ◆ Thought for 2.7s",
        "     I'll make a small terminal-based worm game.",
        "     Worked for 32s.",
    ]
    out = g.parse(cap, include_tools=False)
    assert out == ["● assistant", "I'll make a small terminal-based worm game.", ""]


def test_a_finished_turn_does_not_absorb_the_next_one_when_the_prompt_row_scrolled_off():
    cap = [
        "     Here is the end of the previous answer.",
        "     Worked for 12s.",
        "       second question",
        "     ◆ user_prompt_submit  [hooks: 1]",
        "     Second answer.",
        "     Worked for 2s.",
    ]
    out = g.parse(cap, include_tools=False)
    assert out == ["● assistant", "Here is the end of the previous answer.", "",
                   "● assistant", "Second answer.", ""]


def test_wrapped_user_prompt_stays_in_the_user_turn():
    """At 122 cols a long prompt word-wraps under its own text column. The shared de-wrap treats
    the ❯ row as a barrier, so the tail row was left homeless and opened an ASSISTANT block made
    of the user's own words (live 2026-07-26, pane c6583807375f, the step-5 prompt)."""
    cap = [
        "     ❯ safely test all your tool calls in the sandbox (~/x/sandbox) — including any"
        "                    9:56 AM",
        "       destructive ones ONLY inside the sandbox — keep every call short, this is a test.",
        "     ◆ user_prompt_submit  [hooks: 1]",
        "     On it — running the safe sweep now.",
        "     Worked for 48s.",
    ]
    out = g.parse(cap, include_tools=False)
    assert out.count("● assistant") == 1
    assert "destructive ones ONLY inside the sandbox — keep every call short, this is a test." in out
    assert out.index("destructive ones ONLY inside the sandbox — keep every call short, this is a test.") \
        < out.index("● assistant")            # it belongs to the user turn, above the reply
    assert "On it — running the safe sweep now." in out


def test_undecodable_bytes_are_not_prose():
    """Live 2026-07-26 (pane 005f7630c557): a capture row of two U+FFFD replacement characters —
    a wide glyph split across a read — opened the stored worm-game section."""
    out = g.parse(["❯ make a small python worm game",
                   "��",
                   "I'll put together a small Python worm game.",
                   "Worked for 37s."], include_tools=False)
    assert out == ["❯ user", "make a small python worm game", "",
                   "● assistant", "I'll put together a small Python worm game.", ""]


def test_row_col_cursor_escape_is_stripped():
    """The cursor-position escape also leaks in its row;col form with the ESC and '[' eaten
    (live 2026-07-26, pane 7098e4df6dc4: "11;10H make" opened the stored worm-game section)."""
    out = g.parse(["❯ make a small python worm game", "11;10H make",
                   "a small playable worm game in Python.", "Worked for 35s."],
                  include_tools=False)
    assert not any("11;10H" in l for l in out)
    assert "a small playable worm game in Python." in out


def test_window_title_bleed_is_not_prose():
    """grok sets the terminal title to a truncated conversation summary + " - grok"; with its OSC
    wrapper eaten it lands as a text row and opened stored sections (live 2026-07-26)."""
    out = g.parse(["❯ tell a long story", "Session - grok",
                   "er Says Hi Starting Conversation Sessi… - grok",
                   "“For hard nights,” he said.", "Worked for 1m14s."], include_tools=False)
    assert "“For hard nights,” he said." in out
    assert not any(l.rstrip().endswith("- grok") for l in out)
    # a reply that merely mentions grok survives
    keep = g.parse(["❯ hi", "I am grok - ready when you are, and this line stays.",
                    "Worked for 1s."], include_tools=False)
    assert "I am grok - ready when you are, and this line stays." in keep


def test_prompt_repaint_at_the_prompt_column_is_a_turn_boundary():
    """At 122x43 the ❯ row scrolls out of nearly every capture, so grok's repaint of the prompt
    has nothing to be matched against and read as prose — live 2026-07-26 the stored worm-game
    section of pane 09fce33f271e began "make a small python worm game". Grok renders it two
    columns past its own reply column (the width of the "❯ " glyph), which the ◆ marker rows in
    the same capture give away."""
    cap = [
        "       make a small python worm game",          # the repaint, at the prompt column
        "",
        "     ◆ Thought for 0.9s",                       # a marker row IS the reply column
        "",
        "     Small worm game is ready: worm_game_small.py",
        "     Worked for 34s.",
    ]
    out = g.parse(cap, include_tools=False)
    assert out == ["● assistant", "Small worm game is ready: worm_game_small.py", ""]


def test_reply_prose_at_the_reply_column_is_never_taken_for_the_prompt():
    """Anti-overreach: only a row standing ALONE at the prompt column is the repaint. Reply prose
    sits one column to the left and is untouched, blank lines around it or not."""
    cap = [
        "     ◆ Thought for 0.4s",
        "",
        "     A line of the reply.",
        "",
        "     Another line of the reply, alone between blanks.",
        "     Worked for 3s.",
    ]
    out = g.parse(cap, include_tools=False)
    assert "A line of the reply." in out
    assert "Another line of the reply, alone between blanks." in out
