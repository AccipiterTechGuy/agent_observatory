"""hermes_transcript.parse() — Hermes (Nous · MiniMax) PTY-transcript filtering.

We build Hermes's transcript by reading its terminal and KEEPING ONLY the chat prose — never
the raw diffs/code, tool gutter, box borders, MiniMax status footer, input widget, startup
banner, or leaked cursor-position-report artifacts (^[[11;1R). Extracted from pty_transcript.py
into its own dedicated module (sibling of grok_transcript.py); pty_transcript.parse delegates
here when looks_like_hermes fires. These fixtures + assertions are the behavioural spec that
gated the extraction byte-identical.
"""
from __future__ import annotations

from pathlib import Path

from observatory.hermes_transcript import parse, looks_like_hermes, _dewrap_screen_wraps, _WRAP_MIN_WIDTH

_SANDBOX = str(Path.home() / "agent_observatory_v1" / "sandbox")

# A real Hermes capture: it edited a file (printed the +/- diff), ran it, then summarised inside
# its reply box. Only the summary is chat. Note the leaked CPR artifacts (ESC[row;1R).
_HERMES = [
    "┊ ✍",
    "┊ review diff",
    "a/test_demo.py → b/test_demo.py",
    "@@ -1,4 +1,9 @@",
    "+import platform",
    "+def greet(name: str = \"world\") -> str:",
    "-    print(f\"python   : {sys.version.split()[0]}\")",
    "+    info = summarize()",
    "+    raise SystemExit(main())",
    "┊ 💻 preparing terminal…",
    f"┊ 💻 $         python3 {_SANDBOX}/test_demo.py  0.1s",
    "╭─ ⚕ Hermes ────────────────────────────────────────────────╮",
    f"\x1b[11;1R    Modified {_SANDBOX}/test_demo.py:",
    "^[[12;1R^[[13;1R",
    "\x1b[16;1R    - added getpass, os imports",
    "\x1b[19;1R    - new summarize() helper that collects python version, platform, user",
    "Re-ran it — exit 0, output is a clean aligned block.",
    "╰────────────────────────────────────────────────────────────╯",
    "⚕ MiniMax-M3 │ 54.3K/512K │ [█░░░░░░░░░] 11% │ 13h 31m │ ⊙ 17s",
]

_CODE_FRAGMENTS = ["import platform", "def greet", "info = summarize()", "raise SystemExit",
                   "@@", "print(f", "a/test_demo.py"]
_CHROME = ["preparing terminal", "MiniMax", "╭", "╰", "┊", "review diff"]
_ARTIFACTS = ["11;1R", "12;1R", "16;1R", "^[[", "\x1b"]


def test_looks_like_hermes_detects_box_and_gutter():
    assert looks_like_hermes(_HERMES) is True
    assert looks_like_hermes(["❯ hello", "● hi there"]) is False      # plain claude


def test_app_routes_hermes_directly_to_this_module():
    # pty_transcript no longer delegates — app routes hermes STRAIGHT to hermes_transcript, so a
    # hermes fix lands here and never in the shared generic fallback. This is the invariant that
    # replaces the old "pty delegates to hermes" gate.
    import app
    fn, src = app._screen_parser_for("hermes", "hermes")
    assert fn is parse and src == "hermes"


def test_hermes_conversation_drops_code_chrome_and_artifacts():
    out = "\n".join(parse(_HERMES, include_tools=False))
    assert f"Modified {_SANDBOX}" in out and "added getpass" in out and "Re-ran it" in out
    assert "● assistant" in out
    for frag in _CODE_FRAGMENTS:
        assert frag not in out, f"code leaked into chat: {frag!r}"
    for frag in _CHROME:
        assert frag not in out, f"chrome leaked into chat: {frag!r}"
    for frag in _ARTIFACTS:
        assert frag not in out, f"escape artifact leaked into chat: {frag!r}"


def test_hermes_all_mode_shows_command_but_still_no_code():
    out = "\n".join(parse(_HERMES, include_tools=True))
    assert f"Modified {_SANDBOX}" in out
    assert "[tool:" in out and "python3" in out
    for frag in _CODE_FRAGMENTS:
        assert frag not in out, f"code leaked in All mode: {frag!r}"
    for frag in ("11;1R", "^[[", "\x1b", "MiniMax", "╭"):
        assert frag not in out


_STORY = [
    "╭─ ⚕ Hermes ───────────────────────────────────────────────╮",
    "    The lighthouse keeper's wife had a rule: don't talk to the foghorn.",
    "",
    "    Not because the foghorn was rude. It wasn't.",
    "",
    "    The keeper was a quiet man. He made his rounds, trimmed the wick.",
    "^[[3;1R",
    "^[[8;1R    And the keeper, it turned out, listened to all of it.",
    "^[[17;1R    For thirty-one years.",
    "^[[42;1R^[[42;1R    The wife knew this because once, on her annual visit, "
    "she came up the cliff path in a sea mist and heard them through the open door.",
    "\x1b[5;1R    She stood in the doorway for a long time.",
    "\x1b[19;1R    \"And?\" she said.",
    "^[[22;1R    \"And,\" he said, \"that the supply boat will be late tomorrow, and to save it some tea.\"",
    "^[[22;1R^[[22;1R^[[22;9R",
    "^[[23;1R    The supply boat was late. He had saved it some tea.",
    "    She never made him stop talking to the foghorn. Some rules, she decided, "
    "are not for the people they appear to be about.",
    "╰───────────────────────────────────────────────────────────╯",
    "⚕ MiniMax-M3 │ 60.0K/512K │ [█░░░░░░░░░] 12% │ 13h 40m │ ⊙ 22s",
]


def test_hermes_long_story_fully_captured():
    out = "\n".join(parse(_STORY, include_tools=False))
    for beat in [
        "The lighthouse keeper's wife had a rule: don't talk to the foghorn.",
        "Not because the foghorn was rude. It wasn't.",
        "The keeper was a quiet man.",
        "And the keeper, it turned out, listened to all of it.",
        "For thirty-one years.",
        "The wife knew this because once, on her annual visit,",
        "She stood in the doorway for a long time.",
        '"And?" she said.',
        "The supply boat was late. He had saved it some tea.",
        "Some rules, she decided, are not for the people they appear to be about.",
    ]:
        assert beat in out, f"story beat dropped: {beat!r}"
    assert out.count("● assistant") == 1
    for frag in ("^[[", "\x1b", "1R", "╭", "╰", "MiniMax"):
        assert frag not in out, f"noise leaked into the story: {frag!r}"


_HELLO = [
    "┊ ✍",
    "┊ review diff",
    "a/hello.py → b/hello.py",
    "@@ -0,0 +1,2 @@",
    "+def main():",
    '+    print("hello, world!")',
    f"┊ 💻 $         python3 {_SANDBOX}/hello.py  0.1s",
    "╭─ ⚕ Hermes ──────────────────────────╮",
    "Wrote hello.py and ran it — it prints: hello, world!",
    "╰──────────────────────────────────────╯",
    "⚕ MiniMax-M3 │ 60K/512K │ [█░░░] 12% │ 13h │ ⊙ 5s",
]


def test_hermes_hello_world_file_write_keeps_summary_not_code():
    out = "\n".join(parse(_HELLO, include_tools=False))
    assert "Wrote hello.py and ran it" in out and "it prints: hello, world!" in out
    for frag in ("def main", 'print("hello', "@@", "a/hello.py", "review diff", "╭", "MiniMax"):
        assert frag not in out, f"code/chrome leaked: {frag!r}"


def test_hermes_prose_recovered_when_box_header_lost():
    lines = [
        f"┊ 💻 $         python3 {_SANDBOX}/x.py  0.1s",
        "    The cartographer's son was born with a small, perfectly round birthmark.",
        "",
        "    The boy was four. He did as he was told.",
        "^[[8;1R    By twelve he had stopped looking at the page.",
        "    The map was not there.",
        "⚕ MiniMax-M3 │ 60K/512K │ [█░░░] 12% │ 13h │ ⊙ 9s",
    ]
    out = "\n".join(parse(lines, include_tools=False))
    assert "The cartographer's son was born" in out
    assert "The boy was four." in out
    assert "By twelve he had stopped looking at the page." in out
    assert "The map was not there." in out
    assert "● assistant" in out
    for frag in ("MiniMax", "$         python3", "^[[", "8;1R"):
        assert frag not in out, f"noise leaked: {frag!r}"


def test_hermes_input_widget_is_filtered():
    lines = [
        "╭─ ⚕ Hermes ──────────────────╮",
        "A real one-line reply.",
        "╰──────────────────────────────╯",
        "‡ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
        "3",
        "⊙ 33s",
        "› ",
    ]
    out = "\n".join(parse(lines, include_tools=False))
    assert "A real one-line reply." in out
    assert out.count("● assistant") == 1
    assert "❯ user" not in out
    for frag in ("msg=interrupt", "/queue", "/steer", "Ctrl+C", "⊙ 33s"):
        assert frag not in out, f"input widget leaked: {frag!r}"


def test_hermes_startup_banner_is_not_chat():
    lines = [
        "Welcome to Hermes Agent! Type your message or /help for commands.",
        "✦ Tip: hermes dashboard embeds the full Hermes TUI in your browser via xterm.js and a WebSocket PTY.",
        "❯",
    ]
    assert parse(lines, include_tools=False) == []


def test_hermes_visible_box_drops_prompt_history_and_osc_color_reply():
    lines = [
        "╰────────────────────────────────────────────────────────╯",
        "⚠ Auxiliary title generation failed: HTTP 402: membership inactive.",
        "────────────────────────────────────────",
        "● tell me a small story",
        "────────────────────────────────────────",
        "╭─ ⚕ Hermes ───────────────────────────────────────────╮",
        "    A stray cat showed up at the dock every morning.",
        "It brought the fisherman a single pearl.",
        "╰───────────────────────────────────────────────────────╯",
        "❯ ]11;rgb:0b0b/0e0e/1414]11;rgb:0b0b/0e0e/1414",
        "\x1b]11;rgb:0b0b/0e0e/1414\x07",
        "^[]11;rgb:0b0b/0e0e/1414",
    ]
    out = "\n".join(parse(lines, include_tools=False))
    assert "❯ user" in out and "tell me a small story" in out
    assert "A stray cat showed up at the dock every morning." in out
    assert "It brought the fisherman a single pearl." in out
    assert out.count("● assistant") == 1
    assert out.count("❯ user") == 1
    for frag in ("Auxiliary title", "]11;rgb", "rgb:0b0b"):
        assert frag not in out, f"Hermes visible-screen noise leaked: {frag!r}"


def test_hermes_user_history_drops_osc_contaminated_prompt_noise():
    lines = [
        "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
        "● ]11;rgb:0b0b/0e0e/1414testing",
        "╭─ ⚕ Hermes ──────────────────╮",
        "Test received.",
        "╰──────────────────────────────╯",
    ]
    out = "\n".join(parse(lines, include_tools=False))
    assert "❯ user\ntesting" not in out
    assert "● assistant\nTest received." in out
    assert "rgb:" not in out and "]11;" not in out


def test_hermes_user_history_keeps_clean_user_turn():
    lines = [
        "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
        "● testing",
        "╭─ ⚕ Hermes ──────────────────╮",
        "Test received.",
        "╰──────────────────────────────╯",
    ]
    out = "\n".join(parse(lines, include_tools=False))
    assert "❯ user\ntesting" in out
    assert "● assistant\nTest received." in out


def test_hermes_live_screen_noise_keeps_only_model_replies():
    lines = [
        "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
        "1",
        "2",
        "3",
        "( ͡° ͜ʖ ͡°) synthesizing...",
        "💻 echo \"Once upon a time\"",
        "date; whoami; uname -srm  ( 0.0s)",
        "A short one, with the test calls woven in.",
        "There once was a sandbox, quiet and wide,",
        "where a tiny shell piped with pride.",
        ".4K/512K│ [█░░] 10%│ 13h 7m│⏲ 14s",
        "12m │ ⏲ 14s",
        "⚕ MiniMax-M3 · 10% · 21m",
    ]
    out = "\n".join(parse(lines, include_tools=False))
    assert "A short one, with the test calls woven in." in out
    assert "There once was a sandbox, quiet and wide," in out
    assert "where a tiny shell piped with pride." in out
    assert "● assistant" in out
    for frag in (
        "msg=interrupt", "/queue", "synthesizing", "💻 echo", "date; whoami",
        "MiniMax", "K/512K", "⏲", "\n1\n", "\n2\n", "\n3\n",
    ):
        assert frag not in out, f"Hermes noise leaked: {frag!r}"


def test_hermes_live_screen_all_mode_shows_bare_command_as_tool_note():
    lines = [
        "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
        "💻 echo \"Once upon a time\"",
        "A short one.",
        "⚕ MiniMax-M3 · 10% · 21m",
    ]
    out = "\n".join(parse(lines, include_tools=True))
    assert "[tool: echo \"Once upon a time\"]" in out
    assert "A short one." in out
    assert "msg=interrupt" not in out and "MiniMax" not in out


# The FULL Hermes startup banner (version box + toolsets list + welcome + wrapping ✦ Tip).
# Its line-wrapped tip continuation ("…/.well-known/skills/… — the skills hub discovers them" /
# "automatically.") used to leak as a fake assistant turn. It must be dropped WHOLE — but only
# because it's the startup screen (no reply box), never by matching "Tip:"/"skills" globally.
_STARTUP = [
    "║ Hermes Agent v0.16.0 (2026.6.5) · upstream f9c8d95e        ║",
    "╚══════════════════════════════════════════════════════════════╝",
    "  ● MiniMax-M3 · 29 tools · toolsets: browser, clarify,",
    "code_execution, computer_use, context_engine, cronjob,",
    "delegation, file, image_gen, kanban, memory, messaging,",
    "session_search, skills, terminal, todo, tts, video, video_gen,",
    "vision, web · provider: minimax-oauth",
    "Welcome to Hermes Agent! Type your message or /help for",
    "commands.",
    "✦ Tip: Any website can expose skills via",
    "/.well-known/skills/index.json — the skills hub discovers them",
    "automatically.",
    " ⚕ MiniMax-M3 · -- · 2m",
    "────────────────────────────────────────────────────────────────",
    "❯",
    "────────────────────────────────────────────────────────────────",
]


def test_hermes_full_startup_banner_dropped_whole():
    # Nothing from the version/welcome/toolsets/tip banner reaches the conversation, including
    # the wrapped tip continuation that used to leak.
    assert parse(_STARTUP, include_tools=False) == []
    assert parse(_STARTUP, include_tools=True) == []


def test_hermes_startup_tip_only_dropped_when_scrolled():
    # Even when the welcome/version has scrolled off and only a ✦ Tip line is visible (no reply
    # box), it's recognised as startup chrome via the ✦ bullet and dropped.
    tip_only = [
        "✦ Tip: web_extract works on PDF URLs — pass any PDF link and it converts to markdown.",
        "────────────────────────────",
        "❯",
    ]
    assert parse(tip_only, include_tools=False) == []


def test_real_reply_mentioning_tip_or_skills_is_kept():
    # "filter on start only": a REAL reply (it opened a ╭─ Hermes box) that happens to say
    # tip/skills/welcome must NOT be dropped — the startup drop is gated on the absence of a box.
    real = [
        "╭─ ⚕ Hermes ──────────────╮",
        "Quick tip: skills like web_extract help. Welcome aboard!",
        "╰──────────────────────────╯",
    ]
    out = parse(real, include_tools=False)
    assert "Quick tip: skills like web_extract help. Welcome aboard!" in out
    assert out.count("● assistant") == 1


def test_hermes_startup_banner_trimmed_from_chat():
    lines = [
        "╭─ Hermes",
        "│      ⠀⠀⠀ delegation: delegate_task            │",
        "│                  Available Skills             │",
        "│      ⠀⠀⠀ autonomous-ai-agents: claude-code    │",
        "╰─",
        "● hello",
        "╭─ Hermes",
        "Welcome to Hermes Agent! Type your message or /help.",
        "Initializing agent...",
        "( •_•)>⌐■-■ musing...",
        "╰─",
        "● hello",
        "╭─ Hermes",
        "Hey! What can I help you with?",
        "╰─",
    ]
    out = "\n".join(parse(lines, include_tools=False))
    assert "Hey! What can I help you with?" in out
    assert "❯ user" in out and "hello" in out
    for frag in ("delegation", "Available Skills", "autonomous-ai", "Welcome to Hermes",
                 "Initializing agent", "musing", "│", "⠀"):
        assert frag not in out, f"banner leaked into chat: {frag!r}"


def test_hermes_tool_render_leaks_dropped_diff_omit_and_timed_tail():
    """Regression (live snake capture): two tool-rendering fragments must not leak as prose —
    hermes's diff-truncation note ("… omitted N diff line(s) …") and the wrapped tail of a
    column-aligned timed command ("…')\"  0.1s"). A real reply ending "…in 5s" (single space) and
    the actual reply prose both survive."""
    cap = [
        "❯ create a small snake game in snake.py, then stop",
        "┊ 💻 $ python3 -c \"import ast; ast.parse(open('snake.py').read()); print('syntax ok')\"  0.1s",
        "nt('syntax ok')\"  0.1s",
        "… omitted 21 diff line(s) across 1 additional file(s)/section(s)",
        "╭─ ⚕ Hermes ─╮",
        "Created snake.py — a curses snake game. Syntax verified. Stopping.",
        "╰────────────╯",
    ]
    blob = "\n".join(parse(cap, include_tools=False))
    assert "omitted" not in blob and "diff line" not in blob
    assert "0.1s" not in blob and "syntax ok" not in blob
    assert "Created snake.py — a curses snake game. Syntax verified. Stopping." in blob
    # no false positive: single-space "in 5s" prose survives
    survived = "\n".join(parse(["╭─ Hermes ─╮", "The run finished in 5s flat.", "╰──╯"], include_tools=False))
    assert "finished in 5s flat." in survived


# ── de-wrap: rejoin pyte SCREEN character-wraps (the "cut off mid sentence" report) ──────────

def test_dewrap_rejoins_midword_screen_wrap():
    # The pyte grid packs a long reply to its width and splits a word mid-character: '…her vo' / 'ice.'.
    # row1 is the widest line (== grid width) so it is a wrap point; 'ice.' continues it with NO space.
    row1 = "She had been saying things into it for so very long, every single day, that it learned the shape of her vo"
    assert len(row1) >= _WRAP_MIN_WIDTH       # guard: wide enough to be a real terminal wrap
    out = _dewrap_screen_wraps([row1, "ice."])
    assert out == [row1[:-2] + "voice."]      # 'vo' + 'ice.' -> 'voice.', no spurious space


def test_dewrap_rejoins_multi_row_paragraph_exactly():
    # A long paragraph (no sentence punctuation at the cuts) chunked into grid rows like pyte does;
    # de-wrap must reconstruct it byte-for-byte (mid-word joins insert no space).
    para = ("alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike "
            "november oscar papa quebec romeo sierra tango uniform victor whiskey xray yankee zulu")
    W = 100
    rows = [para[i:i + W] for i in range(0, len(para), W)]
    assert len(rows) >= 2 and len(rows[0]) == W
    assert _dewrap_screen_wraps(rows) == [para]


def test_dewrap_joins_with_space_after_sentence_punctuation():
    # A full-width row that ends a clause on '.' gets a single space before the next row, not glued.
    a = "x" * 99 + "."                          # full width 100, ends with a period
    out = _dewrap_screen_wraps([a, "Next sentence."])
    assert out == ["x" * 99 + ". Next sentence."]


def test_dewrap_never_glues_prose_to_box_border():
    # A full-width prose row followed by a box border (structural) must NOT merge, and the line after
    # the border must NOT merge into it either.
    row1 = "y" * 100
    border = "─" * 100
    after = "New paragraph after the border."
    assert _dewrap_screen_wraps([row1, border, after]) == [row1, border, after]


def test_dewrap_noop_when_pane_too_narrow():
    rows = ["short line one", "two", "three"]   # width 14 < _WRAP_MIN_WIDTH -> untouched
    assert _dewrap_screen_wraps(rows) == rows


def test_parse_dewraps_split_word_inside_reply_box():
    # End-to-end through parse(): a Hermes reply box whose prose wrapped mid-word reads as one word.
    body = "She had been saying things into it for so very long, every single day, that it learned the shape of her vo"
    cap = ["╭─ ⚕ Hermes ─╮", body, "ice.", "╰──╯"]   # borders shorter than body so body is the grid width
    blob = "\n".join(parse(cap, include_tools=False))
    assert "the shape of her voice." in blob
    assert not any(l.endswith("vo") for l in parse(cap, include_tools=False))


# ── the STRIP feed (what the archive sweep actually parses) ──────────────────────────────────
# runtime/loops.py hands hermes capture(scrollback=LIVE_PANE_SCROLLBACK) — the ANSI-stripped PTY
# history, not the rendered screen. In that stream hermes redraws its whole footer after EVERY
# painted content row, so one reply arrives as prose / 13 rows of chrome / prose / chrome / …
# Every one of those rows used to close the reply box, after which the "a box is visible but not
# open" rule dropped the rest of the reply: live 2026-07-26 a full protocol run stored 6 user
# turns and ZERO assistant turns. The frame must be TRANSPARENT inside an open box.
_STRIP_FRAME = [
    "",
    "  (⊙_⊙) reflecting...",
    "",
    " ",
    "",
    " ⚕ MiniMax-M3 │ 18.4K/1M │ [░░░░░░░░░░] 2% │ 5m │ ⏱ 2s ",
    "",
    "─" * 121,
    "─",
    "",
    "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
    "",
    "─" * 121,
    "─",
]
_STRIP_REPLY = (
    ["╭─ ⚕ Hermes " + "─" * 108] + _STRIP_FRAME
    + ["    THE CARTOGRAPHER OF HOLLOW PLACES"] + _STRIP_FRAME
    + ["3"] + _STRIP_FRAME                      # the elapsed-seconds counter, painted at col 0
    + ["    There was a woman named Hesper who drew maps of places that no longer existed."]
    + _STRIP_FRAME
    + ["    THE END."] + _STRIP_FRAME
    + ["╰" + "─" * 119] + _STRIP_FRAME
)


def test_strip_feed_repaint_frames_keep_one_whole_assistant_turn():
    out = parse(_STRIP_REPLY, include_tools=False)
    blob = "\n".join(out)
    assert blob.count("● assistant") == 1, blob
    body = "\n".join(out[1:]).strip()
    assert body == (
        "THE CARTOGRAPHER OF HOLLOW PLACES\n"
        "\n"
        "There was a woman named Hesper who drew maps of places that no longer existed.\n"
        "\n"
        "THE END."
    ), repr(body)
    for frag in ("MiniMax", "msg=interrupt", "reflecting", "╭", "╰", "─", "⏱"):
        assert frag not in blob, f"repaint chrome leaked into the reply: {frag!r}"


def test_strip_feed_counter_row_is_chrome_but_indented_numbers_stay_chat():
    # The bare "3" above is the timer; a NUMBER the model actually replied carries the box margin.
    cap = ["╭─ ⚕ Hermes ─" + "─" * 40] + _STRIP_FRAME + ["    42"] + _STRIP_FRAME + ["╰" + "─" * 50]
    out = parse(cap, include_tools=False)
    assert "\n".join(out[1:]).strip() == "42"


def test_streaming_reply_is_withheld_until_its_box_closes():
    # The sweep runs every ~8s; a long reply spans several sweeps. An OPEN box is not a turn yet
    # (hermes' store is append-only, so each growth step would land as its own section), but the
    # already-closed turn before it still is — and require_complete=False still yields the partial.
    settled = ["╭─ ⚕ Hermes " + "─" * 40] + _STRIP_FRAME + ["    Settled reply."] + _STRIP_FRAME \
        + ["╰" + "─" * 50] + _STRIP_FRAME
    streaming = settled + ["╭─ ⚕ Hermes " + "─" * 40] + _STRIP_FRAME \
        + ["    The story so far, still being written"] + _STRIP_FRAME
    out = parse(streaming, include_tools=False)
    assert "\n".join(out).count("● assistant") == 1
    assert "Settled reply." in "\n".join(out)
    assert "still being written" not in "\n".join(out)
    partial = "\n".join(parse(streaming, include_tools=False, require_complete=False))
    assert partial.count("● assistant") == 2 and "still being written" in partial


def test_recovered_prose_without_a_box_header_is_not_held_back():
    # The header-lost recovery path has no ╰──╯ to wait for — require_complete must not eat it.
    lines = [
        f"┊ 💻 $         python3 {_SANDBOX}/x.py  0.1s",
        "    The cartographer's son was born with a small, perfectly round birthmark.",
        "    The map was not there.",
    ]
    out = "\n".join(parse(lines, include_tools=False))
    assert "The cartographer's son was born" in out and "The map was not there." in out


def test_strip_feed_counter_row_with_hermes_own_indent_is_still_chrome():
    # Live 2026-07-26: the counter is painted as ' 1s' (one leading space) and landed at the head of
    # a stored section. Box prose carries hermes' 4-space margin, so 0-2 spaces is still the timer.
    cap = ["╭─ ⚕ Hermes ─" + "─" * 40] + _STRIP_FRAME + [" 1s "] + _STRIP_FRAME \
        + ["    A real reply."] + _STRIP_FRAME + ["╰" + "─" * 50]
    assert "\n".join(parse(cap, include_tools=False)[1:]).strip() == "A real reply."
