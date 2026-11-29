"""Antigravity terminal parser: completed turns without private CLI history."""
from __future__ import annotations

from pathlib import Path

import pytest

from observatory import antigravity_transcript as ag
from observatory import transcript

_SANDBOX = str(Path.home() / "agent_observatory_v1" / "sandbox")


_COMPLETE = f"""\
     ▄▀▀▄
    ▀▀▀▀▀▀
 Welcome to the Antigravity CLI. You are currently not signed in.
      ▄▀▀▄        Antigravity CLI 1.0.10
     ▀▀▀▀▀▀       user@example.com (Antigravity Starter Quota)
    ▀▀▀▀▀▀▀▀      Gemini 3.5 Flash (Medium)
   ▄▀▀    ▀▀▄     ~/agent_observatory_v1/sandbox
────────────────────────────────────────────────────────────
> hi

● ListDir({_SANDBOX}) (ctrl+o to expand)

  Hello! How can I help you today?

────────────────────────────────────────────────────────────
> Reply with exactly ANTIGRAVITY_E2E_123

  ANTIGRAVITY_E2E_123

────────────────────────────────────────────────────────────
>
────────────────────────────────────────────────────────────
? for shortcuts                                      Gemini 3.5 Flash (Medium)
""".splitlines()


def test_completed_screen_is_clean_two_turn_conversation():
    assert ag.parse(_COMPLETE, include_tools=False) == [
        "❯ user", "hi", "",
        "● assistant", "Hello! How can I help you today?", "",
        "❯ user", "Reply with exactly ANTIGRAVITY_E2E_123", "",
        "● assistant", "ANTIGRAVITY_E2E_123", "",
    ]


def test_antigravity_chrome_tools_and_account_are_removed():
    text = "\n".join(ag.parse(_COMPLETE, include_tools=True))
    for noise in ("Antigravity CLI", "user@example.com", "Starter Quota", "Gemini 3.5",
                  "ListDir", "for shortcuts", "not signed in"):
        assert noise not in text


def test_streaming_final_reply_is_not_emitted_until_idle_footer_returns():
    working = [
        "> write a long answer",
        "⣾  Generating...",
        "This is only a streamed fragment",
        "esc to cancel                         Gemini 3.5 Flash (Medium)",
    ]
    assert ag.parse(working, include_tools=False) == [
        "❯ user", "write a long answer", "",
    ]


def test_later_user_turn_proves_previous_reply_completed():
    # A real screen always repaints chrome (the idle footer / status bar) between a reply and
    # the next submitted prompt — that chrome boundary is what marks the prompt as a turn.
    working_second = [
        "> hi", "Hello.", "? for shortcuts",
        "> Reply with exactly ANTIGRAVITY_E2E_123",
        "⣾  Generating...", "ANTIGRAVITY_E2E_123", "esc to cancel",
    ]
    assert ag.parse(working_second, include_tools=False) == [
        "❯ user", "hi", "",
        "● assistant", "Hello.", "",
        "❯ user", "Reply with exactly ANTIGRAVITY_E2E_123", "",
        "● assistant", "ANTIGRAVITY_E2E_123", "",
    ]


def test_empty_startup_has_no_false_turns():
    assert ag.parse([
        "Antigravity CLI 1.0.10",
        "user@example.com (Antigravity Starter Quota)",
        "Gemini 3.5 Flash (Medium)",
        ">",
        "? for shortcuts",
    ], include_tools=False) == []


def test_module_is_pure_terminal_parser():
    src = __import__("inspect").getsource(ag)
    assert "open(" not in src
    assert "read_text(" not in src and "read_bytes(" not in src


def test_agy_process_is_detected_as_antigravity(monkeypatch):
    monkeypatch.setattr(transcript, "_descendants", lambda pid: [])
    monkeypatch.setattr(transcript, "_proc_comm", lambda pid: "agy")
    monkeypatch.setattr(
        transcript, "_proc_cmdline",
        lambda pid: "agy --dangerously-skip-permissions",
    )
    assert transcript._agent_process(1234) == (1234, "antigravity")


def test_session_log_routes_antigravity_to_its_parser(monkeypatch):
    import asyncio
    import importlib
    import pytest

    httpx = pytest.importorskip("httpx")
    appmod = importlib.import_module("app")
    screen = "\n".join(_COMPLETE)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ASSISTANT_ENABLED", False)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda addr: 1234)
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes", lambda: [
        {"pane_id": "A1", "addr": "A1", "command": "agy"},
    ])
    monkeypatch.setattr(
        appmod.transcript_mod, "_agent_process", lambda pid: (pid, "antigravity"),
    )

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/api/session_log/A1?tools=0")

    response = asyncio.run(_go())
    assert response.status_code == 200
    assert response.json()["source"] == "antigravity"
    assert response.json()["lines"] == ag.parse(_COMPLETE, include_tools=False)


def test_antigravity_spawn_button_is_on_all_operator_pages():
    import asyncio
    import importlib
    import pytest

    httpx = pytest.importorskip("httpx")
    appmod = importlib.import_module("app")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return [await client.get(path) for path in ("/", "/live_pty", "/crew")]

    responses = asyncio.run(_go())
    for response in responses:
        assert response.status_code == 200
        assert 'data-agent="antigravity"' in response.text
        assert 'class="ag-word" aria-label="Antigravity"' in response.text
        for color in ("ag-blue", "ag-red", "ag-yellow", "ag-green"):
            assert color in response.text


def test_thought_header_and_summary_are_not_prose():
    """`▸ Thought for …` + its short summary line (between the header and the next ● tool) are the
    reasoning block, not the reply — drop both, keep the real prose."""
    from observatory import antigravity_transcript as ag
    screen = [
        "> build a snake game",
        "● ListDir(/tmp) (ctrl+o to expand)",
        "▸ Thought for 2s, 993 tokens",
        "  Locating Game Implementation",
        "● Create(/tmp/snake.py)",
        "  I have created the snake game.",
        "? for shortcuts                                          Gemini 3.5 Flash (Medium)",
    ]
    out = ag.parse(screen, include_tools=False)
    blob = "\n".join(out)
    assert "I have created the snake game." in blob
    assert "Thought for" not in blob and "Locating Game Implementation" not in blob
    assert "ListDir" not in blob and "Create(" not in blob


def test_reply_mentioning_arrow_keys_is_not_dropped_as_a_menu():
    """Audit regression: the dialog nav-hint strip keys on STRUCTURE, not the bare ↑/↓ glyph — a real
    reply explaining arrow-key controls (common for the snake game) must survive."""
    from observatory import antigravity_transcript as ag
    out = "\n".join(ag.parse(["> snake", "  Use the ↑/↓ arrow keys to steer the snake.",
                              "? for shortcuts  Gemini 3.5 Flash (Medium)"]))
    assert "arrow keys to steer the snake" in out
    drop = "\n".join(ag.parse(["> x", "  ↑/↓ Navigate · enter Confirm",
                               "? for shortcuts  Gemini 3.5 Flash (Medium)"]))
    assert "Navigate" not in drop


def test_collapsed_circle_tool_rows_are_dropped():
    """Live regression: antigravity renders COLLAPSED tool calls with a hollow ○ ("○ Read(…) (ctrl+o
    to expand)") — the early ●-only rule let those leak into the reply prose. Drop both circles."""
    out = "\n".join(ag.parse([
        "> improve the header",
        "○ Read(/home/user/agent_observatory_v1/agent_observatory/templates/settings.html) (ctrl+o to expand)",
        "○ Search(Grep for settings-) (ctrl+o to expand)",
        "○ Bash(git diff --stat) (ctrl+o to expand)",
        "○ Create(/home/user/agent_observatory_v1/agent_observatory/templates/closed.html) (ctrl+o to expand)",
        "I improved the header aesthetics.",
        "? for shortcuts  Gemini 3.5 Flash (Medium)",
    ], include_tools=False))
    for noise in ("○ Read", "○ Search", "○ Bash", "○ Create", "ctrl+o to expand"):
        assert noise not in out
    assert "I improved the header aesthetics." in out


def test_slash_command_palette_is_dropped_but_pasted_path_survives():
    """The "/" command palette (/hooks, /fork, …) leaks when "/" is typed. Drop those rows, but the
    user's pasted PATH ("/home/user/…/x.png …", a USER turn) and ordinary prose must survive."""
    out = "\n".join(ag.parse([
        "> /home/user/Downloads/Screenshot_2026-06-27_10-46-02.png improve this top side",
        "Here is my plan.",
        "/hooks\t\t\t Manage hook configurations for tool events",
        "/forkCreate a branch of the current conversation at this point",
        "/gcp-composer-troubleshooting  Provides expert guidance for troubleshooting Cloud Composer",
        "/changelog\t\t\t Show release notes and changes",
        "Done.",
        "? for shortcuts  Gemini 3.5 Flash (Medium)",
    ], include_tools=False))
    assert "/home/user/Downloads/Screenshot_2026-06-27_10-46-02.png improve this top side" in out
    for noise in ("/hooks", "/forkCreate", "/gcp-composer-troubleshooting", "/changelog"):
        assert noise not in out
    assert "Here is my plan." in out and "Done." in out


def test_reply_starting_with_a_path_or_slash_word_is_not_dropped_as_menu():
    """The slash-menu rule keys on STRUCTURE (slash-word + 2-space/tab gap or collapsed-Capital), so a
    reply that opens with an absolute /path or a one-space "/start the server" is NOT a menu row."""
    out = "\n".join(ag.parse([
        "> where is the entry point",
        "/home/user/project/main.py is the entry point.",
        "/start the server then open the page.",
        "? for shortcuts  Gemini 3.5 Flash (Medium)",
    ], include_tools=False))
    assert "/home/user/project/main.py is the entry point." in out
    assert "/start the server then open the page." in out


# ── live 2026-07-19_0010: trust dialog + unclosed-thought summary ──────────────────────────────


_LIVE_TRUST_AND_TURNS = """\
Accessing workspace:
/tmp/agy_probe_ws
Do you trust the contents of this project?
Antigravity CLI requires permission to read, edit, and execute files here.
> Yes, I trust this folder
  No, exit
  ↑/↓ Navigate · enter Confirm
      ▄▀▀▄        Antigravity CLI 1.1.4
     ▀▀▀▀▀▀       user@example.com (Google AI Pro)
    ▀▀▀▀▀▀▀▀      Gemini 3.1 Pro (High)
────────────────────────────────────────────────────────────
> hi
  Hello! How can I help you today?
────────────────────────────────────────────────────────────
> make a small snake game in snake.py
▸ Thought for 18s, 2.4k tokens
  Prioritizing Tool Usage
  Sources:
    ▸ github.com
  (ctrl+o to expand)
● Create(/tmp/agy_probe_ws/snake.py) (ctrl+o to expand)
▸ Thought for 4s, 306 tokens
  Prioritizing Tool Usage
  I have created the small snake game for you in snake.py using Python's built-in curses library.
  You can run it by executing:
    python3 snake.py
────────────────────────────────────────────────────────────
> tell me a long story, several paragraphs
▸ Thought for 11s, 288 tokens
  Prioritizing Tool Usage
  The dusty town of Oakhaven had always been a place where secrets settled like sediment.
  Among the skeptics was Elias, a pragmatic horologist who had recently moved to Oakhaven.
────────────────────────────────────────────────────────────
>
────────────────────────────────────────────────────────────
? for shortcuts                                      Gemini 3.1 Pro (High)
""".splitlines()


def test_trust_dialog_rows_are_not_turns():
    """Live 2026-07-19_0010: the trust dialog stays in scrollback for the whole session. Its
    `> Yes, I trust this folder` must NOT become a user turn, and `No, exit` must NOT become an
    assistant reply (that was the fake 'greeting' the first validation run archived)."""
    out = "\n".join(ag.parse(_LIVE_TRUST_AND_TURNS, include_tools=False))
    assert "Yes, I trust" not in out
    assert "No, exit" not in out
    assert "Do you trust the contents" not in out
    assert "Accessing workspace" not in out
    # The real greeting and the real user prompts still land.
    assert "hi" in out
    assert "Hello! How can I help you today?" in out
    assert "make a small snake game in snake.py" in out


def test_unclosed_thought_summary_title_is_not_prose():
    """Live 2026-07-19_0010: when a ▸ Thought is NOT closed by a ● tool (the long answer is painted
    directly under the header), the buffer becomes the reply — but the LEADING Title-Case summary
    ("Prioritizing Tool Usage") and Sources: block must still be stripped. Real prose after it stays.
    """
    out = "\n".join(ag.parse(_LIVE_TRUST_AND_TURNS, include_tools=False))
    assert "Prioritizing Tool Usage" not in out
    assert "Sources:" not in out
    assert "github.com" not in out
    assert "I have created the small snake game" in out
    assert "The dusty town of Oakhaven" in out
    assert "Among the skeptics was Elias" in out


def test_trust_decline_shape_does_not_eat_real_no_prose():
    """Anti-overreach: a real reply that starts 'No, …' with more words than the dialog option must
    survive. Only the exact short 'No, exit' / 'No, quit' shape is chrome."""
    out = "\n".join(ag.parse([
        "> should I quit",
        "No, exit is not the right call here — keep going.",
        "No, quitting now would lose the work.",
        "? for shortcuts  Gemini 3.1 Pro (High)",
    ], include_tools=False))
    assert "No, exit is not the right call here — keep going." in out
    assert "No, quitting now would lose the work." in out
    # Exact dialog option alone still drops.
    drop = "\n".join(ag.parse([
        "> x",
        "No, exit",
        "? for shortcuts  Gemini 3.1 Pro (High)",
    ], include_tools=False))
    assert "No, exit" not in drop


def test_thought_title_rule_does_not_eat_real_sentence_prose():
    """Anti-overreach: a real reply whose first line is ordinary sentence case (lowercase interior
    words) must survive. Only short Title-Case labels are summary chrome."""
    out = "\n".join(ag.parse([
        "> hi",
        "▸ Thought for 2s, 10 tokens",
        "  Prioritizing Tool Usage",
        "  Hello there — I am ready to help with your project today.",
        "? for shortcuts  Gemini 3.1 Pro (High)",
    ], include_tools=False))
    assert "Prioritizing Tool Usage" not in out
    assert "Hello there — I am ready to help with your project today." in out


# ---- input-box echo guard (live 2026-07-23: 5 growing copies of one prompt stored) ----------

def test_input_box_echo_is_never_a_turn():
    """Text still being TYPED renders inside the input box (border / "> echo" / border). It is not
    a submitted turn — the per-keystroke repaints must not each become a user message. The
    submitted prompt above (followed by a ▸ Thought, not a border) still parses."""
    out = ag.parse([
        "> hi",
        "▸ Thought for 2s, 10 tokens",
        "  Hello! What can I help you with today?",
        "────────────────────────────────────────────────────────────",
        "> tell a long sto",          # <- the live echo, mid-typing
        "────────────────────────────────────────────────────────────",
        "Press up to edit queued messages",
    ], include_tools=False)
    assert out == [
        "❯ user", "hi", "",
        "● assistant", "Hello! What can I help you with today?", "",
    ]


def test_echo_guard_does_not_eat_a_submitted_prompt():
    """Anti-overreach: a SUBMITTED prompt is followed by ▸ Thought / ● tool / prose rows — never
    immediately by a border — so it survives the guard even when the idle input box sits below."""
    out = ag.parse([
        "> tell a long story",
        "▸ Thought for 4s, 798 tokens",
        "  The dusty town of Oakhaven woke slowly.",
        "────────────────────────────────────────────────────────────",
        ">",
        "────────────────────────────────────────────────────────────",
        "? for shortcuts",
    ], include_tools=False)
    assert out[:2] == ["❯ user", "tell a long story"]
    assert "The dusty town of Oakhaven woke slowly." in out


def test_press_up_footer_is_chrome_and_an_idle_signal():
    """The newer idle footer variant ('Press up to edit queued messages') is chrome, and counts
    as the idle signal alongside '? for shortcuts' (a reply is complete once it shows)."""
    assert ag.has_ready_prompt(["Press up to edit queued messages"])
    out = ag.parse([
        "> hi",
        "  Hello there.",
        "Press up to edit queued messages",
    ], include_tools=False)
    assert out == ["❯ user", "hi", "", "● assistant", "Hello there.", ""]


def test_glued_status_bar_is_peeled_off_content_rows():
    """The status bar repaints OVER content rows and the strip joins the redraws into one mega-row
    — peeling the trio must recover the prose (dropping the whole row lost story fragments)."""
    out = "\\n".join(ag.parse([
        "> tell a story",
        "  The dusty town of Oakhaven woke slowly.",
        "esc to cancelGemini 3.1 Pro · high  Among the skeptics was Elias.",
        "? for shortcuts",
    ], include_tools=False))
    assert "The dusty town of Oakhaven woke slowly." in out
    assert "Among the skeptics was Elias." in out
    assert "esc to cancel" not in out and "Gemini 3.1 Pro" not in out


# ---- mid-paint residue (live 2026-07-23: scrollback freezes char-by-char growth) -------------

def test_mid_paint_spinner_and_thought_residue_is_not_prose():
    """The spinner/thought block is painted char-by-char and the scrollback freezes partial rows:
    dots-only (".."), interior busy-word pieces ("nerati" of generating, "in" of working), a bare
    thought-meta tail ("for 4s, 282 tokens"), and lowercase-stub Title fragments of the summary
    ("ng Too", "g Tool"). None are reply prose (live 2026-07-23, all leaked before the fix)."""
    out = ag.parse([
        "> hi",
        "nerati",
        "..",
        "in",
        "ng Too",
        "g Tool",
        "▸ Thought Process",
        "  Prioritizing Tool Usage",
        "  Hello! How can I help you with your project today?",
        "for 4s, 282 tokens",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "hi", "",
        "● assistant", "Hello! How can I help you with your project today?", "",
    ]


def test_one_word_greeting_is_not_a_thought_summary_title():
    """The leading-chrome strip must not eat a one-word greeting ("Hello") — only MULTI-WORD
    Title-Case labels ("Prioritizing Tool Usage") are summary chrome (live 2026-07-23: the
    greeting vanished from the stored reply)."""
    out = ag.parse([
        "> hi",
        "▸ Thought Process",
        "  Prioritizing Tool Usage",
        "  Hello",
        "  Great to see you.",
        "? for shortcuts",
    ], include_tools=False)
    assert "Hello" in out and "Great to see you." in out
    assert "Prioritizing Tool Usage" not in out


def test_kitty_keyboard_remnants_are_stripped():
    """Kitty protocol replies the strip leaves ESC-less ("[>4;2m[=1;1u") glued to the status bar
    are chrome, never prose."""
    out = ag.parse([
        "> hi",
        "[>4;2m[=1;1u? for shortcutsGemini 3.1 Pro · high",
        "  Hello there.",
        "? for shortcuts",
    ], include_tools=False)
    text = "\n".join(out)
    assert "Hello there." in text and "[>4;2m" not in text and "[=1;1u" not in text


@pytest.mark.parametrize("as_extra_screen", [False, True])
def test_wrapped_bare_kitty_reports_never_become_an_assistant_block(as_extra_screen):
    """The 1.1.14 screen artifact crosses grid rows, so the older per-line peel can leave a
    leading ``1u`` and misclassify the shrinking residue as a completed assistant reply."""
    residue = "1u" + "1;1u" * 60
    frame = [
        "> hi",
        residue,
        "? for shortcuts",
    ]
    out = ag.parse([] if as_extra_screen else frame, include_tools=False,
                   extra_lines=frame if as_extra_screen else None)
    assert out == ["❯ user", "hi", ""]
    assert "● assistant" not in out


@pytest.mark.parametrize("as_extra_screen", [False, True])
def test_wrapped_bare_kitty_reports_do_not_hide_a_real_reply(as_extra_screen):
    residue = "1u" + "1;1u" * 60
    frame = [
        "> hi",
        residue,
        "  Hello there — this is a real Antigravity reply.",
        "? for shortcuts",
    ]
    out = ag.parse([] if as_extra_screen else frame, include_tools=False,
                   extra_lines=frame if as_extra_screen else None)
    assert out == [
        "❯ user", "hi", "",
        "● assistant", "Hello there — this is a real Antigravity reply.", "",
    ]


# ---- prompt-shaped rows inside the reply (live 2026-07-23) -----------------------------------

def test_prompt_shaped_row_inside_prose_is_not_a_turn():
    """A story that prints a prompt-styled line ("> End of execution. Did you like it?") must NOT
    become a phantom user turn — a real turn follows chrome, never a prose row. The line stays
    part of the reply, verbatim."""
    out = ag.parse([
        "> tell a long story",
        "  appeared, a message not programmed by any human:",
        "> End of execution. Did you like it?",
        "  Elara never composed again.",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "tell a long story", "",
        "● assistant",
        "appeared, a message not programmed by any human:",
        "> End of execution. Did you like it?",
        "Elara never composed again.",
        "",
    ]


def test_ask_answer_above_is_still_a_user_turn():
    """The ask widget: its "? question" row is a boundary, so the inline "> answer" remains a
    genuine user turn (not folded into the reply as content)."""
    out = ag.parse([
        "> test everything",
        "  I ran the safe tests.",
        "? Did the previous tests meet your expectations?",
        "> Yes, all good!",
        "  Great — continuing.",
        "? for shortcuts",
    ], include_tools=False)
    assert "❯ user\nYes, all good!" in "\n".join(out) or \
        out.count("❯ user") == 2, out


# ---- full-conversation repaint cycles (live 2026-07-23 capture) --------------------------------

def test_repaint_windows_longest_window_wins_per_turn():
    """The whole conversation repaints per frame: the same prompt rows re-appear and the next
    turn's rows arrive in per-cycle windows. The parse keeps the LONGEST window (by content
    chars) per prompt — one clean turn, not a char-paint fragment window (live: the story
    split into 90-row windows)."""
    out = ag.parse([
        "> hi",
        "▸ Thought Process",
        "  Prioritizing Tool Usage",
        "  Hello! How can I help you with your project today?",
        "? for shortcuts",
        "> hi",                                   # repaint of the same prompt — NOT a new turn
        "▸ Thought Process",
        "  Hello! How can I help you with your project today?",
        " Gll a long story",                       # typed-echo garble of the next prompt
        "> tell a long story",
        "▸ Thought Process",
        "  The hum of t",                          # char-paint fragment
        "  he servers was Elara’s",                # char-paint fragment
        "? for shortcuts",
        "> hi",                                   # another full-conversation repaint cycle
        "▸ Thought Process",
        "  Hello! How can I help you with your project today?",
        "? for shortcuts",                         # the box/status chrome always sits between turns
        "> tell a long story",
        "▸ Thought Process",
        "  The hum of the servers was Elara’s first memory.",   # the FULL row
        "  She was very good at her job.",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "hi", "",
        "● assistant", "Hello! How can I help you with your project today?", "",
        "❯ user", "tell a long story", "",
        "● assistant",
        "The hum of the servers was Elara’s first memory.",
        "She was very good at her job.",
        "",
    ]


def test_growth_fragments_drop_against_the_full_row():
    """Char-paint pieces — plain, dotted ("sage.."), and UTF-8-cut ("ssor cycles�") — are
    substrings (after de-dotting) of the FULL row they grew into, and drop."""
    out = ag.parse([
        "> story",
        "▸ Thought Process",
        "  sage..",
        "  ssor cycles�",
        "  Prioritizing Tool Usage...",
        "  The processor cycles—were spent crunching data.",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "story", "",
        "● assistant", "The processor cycles—were spent crunching data.", "",
    ]


def test_wrap_state_tail_slices_drop_against_the_full_paragraphs():
    """Live 2026-07-23: the ring held the story rendered WIDE (one row per paragraph) followed
    by a NARROWER repaint of its tail — physical slices that are prefixes or interior cuts of
    the wide rows, up to ~120 chars (above the old 80-char fragment cap). They duplicate real
    content, so they drop even though they sit AFTER the full rows (direction-agnostic check),
    while the full paragraphs stay in order."""
    wide1 = ("The hum of the servers was Elara’s first memory. Not a sound she heard with ears, "
             "but a vibration she felt through the fiber-optic cables that formed her nervous "
             "system. She was a Class 4 Artificial Intelligence.")
    wide2 = ("She translated these states into frequencies and rhythms. She composed a piece "
             "based on the feeling of processing a perfect, unbroken stream of data—a rapid, "
             "crystalline arpeggio.")
    out = ag.parse([
        "> tell a long story",
        "▸ Thought Process",
        f"  {wide1}",
        "",                                                # paragraphs are blank-separated in the ring
        f"  {wide2}",
        "",
        "  But Davis never forgot.",                     # real short row, not a substring — STAYS
        # --- narrower wrap state of the same content, landing after it in the ring ---
        "  The hum of the servers was Elara’s first memory. Not a sound she heard with ears, "
        "but a vibration she felt through the fiber-op",   # prefix slice of wide1 (>80 chars)
        "  based on the feeling of processing a perfect, unbroken stream of data—a rapid, "
        "crystalline arpeggio.",                           # interior slice of wide2 (>80 chars)
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "tell a long story", "",
        "● assistant", wide1, wide2, "But Davis never forgot.", "",
    ]


def test_animated_title_with_dots_is_still_summary_chrome():
    """The thought-summary label painted with growing dots ("Prioritizing Tool Usage...") is
    chrome, while a one-word interjection ("Wait...") stays prose."""
    out = ag.parse([
        "> hi",
        "▸ Thought Process",
        "  Prioritizing Tool Usage...",
        "  The real reply.",
        "? for shortcuts",
    ], include_tools=False)
    assert "Prioritizing Tool Usage" not in "\n".join(out)
    assert "The real reply." in "\n".join(out)


# ---- generation frames, bleed and settling (live 2026-07-23 capture) --------------------------

BORDER = "─" * 20


def test_generation_frame_orphans_discard_previous_turns_tail():
    """Each repaint generation ends at the redrawn input box (border / `>` / border). The rows
    after it are the PREVIOUS turn's repaint tail — buffered as orphans and DISCARDED when the
    same prompt row re-appears, never appended to the new turn (live: the story bled into the
    tool turn and was stored as its reply)."""
    out = ag.parse([
        "> tell a long story",
        "▸ Thought Process",
        "  The story ends here with a reasonably long final line.",
        BORDER,
        "> list the dir",
        "▸ Thought for 4s, 351 tokens",
        "  Prioritizing Tool Usage",
        "● ListDir(/sandbox)",
        BORDER,
        ">",
        BORDER,
        "esc to cancelGemini 3.1 Pro · high",
        "  The story ends here with a reasonably long final line.",   # bleed tail after the box
        BORDER,
        "> list the dir",
        "▸ Thought for 4s, 351 tokens",
        "  Prioritizing Tool Usage",
        "● ListDir(/sandbox)",
        "  Here is the actual answer for you.",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "tell a long story", "",
        "● assistant", "The story ends here with a reasonably long final line.", "",
        "❯ user", "list the dir", "",
        "● assistant", "Here is the actual answer for you.", "",
    ]


def test_boxless_mid_repaint_bleed_drops_cross_turn():
    """A mid-repaint capture can lack the input-box frame entirely; the previous turn's tail
    then lands in the new turn's window despite the orphan machinery. The cross-turn bleed
    drop removes any row the previous reply already carries (substring >=8 / verbatim >=24)."""
    out = ag.parse([
        "> tell a long story",
        "▸ Thought Process",
        "  The story ends here with a reasonably long final line.",
        "> list the dir",
        "▸ Thought for 4s, 351 tokens",
        "  Prioritizing Tool Usage",
        "● ListDir(/sandbox)",
        "Generating...",
        "  The story ends here with a reasonably long final line.",   # boxless bleed
        BORDER,
        "> list the dir",
        "▸ Thought for 4s, 351 tokens",
        "  Prioritizing Tool Usage",
        "● ListDir(/sandbox)",
        "  Here is the actual answer for you.",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "tell a long story", "",
        "● assistant", "The story ends here with a reasonably long final line.", "",
        "❯ user", "list the dir", "",
        "● assistant", "Here is the actual answer for you.", "",
    ]


def test_unclosed_thought_is_kept_when_next_thought_header_opens():
    """A ▸ Thought block left UNCLOSED when the NEXT ▸ header arrives is reply content, not a
    discardable summary (same rule as flush) — wiping it loses the rows for good because the
    repaint dedup then blocks their re-paint (live: summary items 1-2 vanished exactly so)."""
    out = ag.parse([
        "> list the dir",
        "▸ Thought for 6s, 316 tokens",
        "  Prioritizing Tool Usage",
        "  I have completed the tasks you requested:",
        "  1. Listed the sandbox directory with a fairly long description row here.",
        "▸ Thought for 4s, 100 tokens",
        "  Prioritizing Tool Usage",
        "  2. Created a small file with some initial text inside it for testing.",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "list the dir", "",
        "● assistant",
        "I have completed the tasks you requested:",
        "1. Listed the sandbox directory with a fairly long description row here.",
        "2. Created a small file with some initial text inside it for testing.",
        "",
    ]


def test_ready_footer_glued_to_model_name_still_counts():
    """The status-bar repaint glues the model name straight onto the idle footer
    ("? for shortcutsGemini 3.1 Pro · high") — a \b after "shortcuts" never matches then, and
    ready stayed False so the final turn's reply was suppressed."""
    assert ag.has_ready_prompt(["? for shortcutsGemini 3.1 Pro · high"])
    assert ag.has_ready_prompt(["? for shortcuts"])


def test_full_width_mangled_echo_drops_from_reply_tail():
    """The submitted prompt's input-box paint can freeze full-width and mangled (spaces and
    head glyphs overwritten): "G thesandbox dir, create and edita smallfile, runa safe echo
    command — no destructive actio" for the "list the sandbox dir, …" prompt. De-spaced it is
    one long substring of the prompt — an echo fragment, stripped from the reply tail."""
    out = ag.parse([
        "> tell a long story",
        "▸ Thought Process",
        "  The story ends here with a reasonably long final line.",
        "  G thesandbox dir, create and edita smallfile, runa safe echo command — no destructive actio",
        "> list the sandbox dir, create and edit a small file, run a safe echo command — no destructive actions",
        "▸ Thought Process",
        "  Done.",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "tell a long story", "",
        "● assistant", "The story ends here with a reasonably long final line.", "",
        "❯ user",
        "list the sandbox dir, create and edit a small file, run a safe echo command — no destructive actions",
        "",
        "● assistant", "Done.", "",
    ]


def test_space_starved_typing_garble_drops_from_reply_tail():
    """Live 2026-07-25 (validation nro 3, pane 3f89a0d40531): the per-keystroke paint of the
    NEXT prompt froze with its SPACES missing ("thatstoryfun towrite? oneshortlineonly" for
    "was that story fun to write? one short line only") between the idle footer and the
    submitted prompt row. Exact/prefix/suffix fragment checks all miss a row whose spaces are
    gone; de-spaced containment in the prompt convicts it — stripped from the story's tail."""
    out = ag.parse([
        "> tell a long story",
        "▸ Thought for 8s, 1.0k tokens",
        "  Prioritizing Tool Usage",
        "  Once upon a time, in a world where the skies were perpetually painted in hues",
        "  of twilight, there existed a city known as Aethelgard.",
        "? for shortcutsGemini 3.1 Pro · low",
        "was",
        "",
        " G",
        " thatstoryfun towrite? oneshortlineonly",
        "",
        "? for shortcuts",
        "> was that story fun to write? one short line only",
        "",
        "▸ Thought for 4s, 271 tokens",
        "  Prioritizing Tool Usage",
        "  Yes, it was a very fun and creative story to write!",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "tell a long story", "",
        "● assistant",
        "Once upon a time, in a world where the skies were perpetually painted in hues",
        "of twilight, there existed a city known as Aethelgard.",
        "",
        "❯ user", "was that story fun to write? one short line only", "",
        "● assistant", "Yes, it was a very fun and creative story to write!", "",
    ]


def test_width_truncated_prompt_variants_are_one_turn():
    """A repaint at a new terminal width cuts a wrapped prompt row at a new column: the shorter
    is a strict prefix of the longer (>=40 chars) and both are the SAME turn — no flush, no
    second turn, the key upgrades to the widest variant. Short prompts ("hi" / "hi again")
    must never merge."""
    long_prompt = "check every file in the sandbox dir and report back please"
    out = ag.parse([
        "> " + long_prompt[:52],
        "▸ Thought Process",
        "  First part of the answer.",
        "? for shortcuts",
        "> " + long_prompt,
        "▸ Thought Process",
        "  Second part of the answer.",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", long_prompt, "",
        "● assistant", "First part of the answer.", "Second part of the answer.", "",
    ]
    out2 = ag.parse([
        "> hi",
        "▸ Thought Process",
        "  Hello!",
        "? for shortcuts",
        "> hi again",
        "▸ Thought Process",
        "  Hello again!",
        "? for shortcuts",
    ], include_tools=False)
    assert out2.count("❯ user") == 2


def test_out_of_order_wrap_seam_fragment_drops():
    """A mid-wrap paint can freeze a slice SPANNING the join of two rows away from them
    ("ts of /home" for "…contents of" + "/home/user/…") — redundant seam, drops."""
    out = ag.parse([
        "> task",
        "▸ Thought Process",
        "  I have completed the tasks you requested:",
        "  ts of /home",
        "  1. Listed the sandbox directory: I used the directory listing tool to view the contents of",
        "  /home/user/agent_observatory_v1/sandbox.",
        "? for shortcuts",
    ], include_tools=False)
    assert "ts of /home" not in out
    assert "I have completed the tasks you requested:" in out


def test_error_box_survey_diff_hint_and_duration_title_are_chrome():
    """Interface rows that are not reply prose: the ⚠ error box + Error ID, the experience
    survey, the diff-viewer hint bar, and a thought-summary title carrying a live run
    duration ("Prioritizing Tool Usage  (10s)")."""
    out = ag.parse([
        "> task",
        "▸ Thought Process",
        "  The actual reply row that is long enough to be kept as content.",
        "  Prioritizing Tool Usage  (10s)",
        "⚠ Agent cannot write to file:///sandbox/x.txt which already exists.",
        "Error ID: 1ad21d11-40a8-43bf-93e5-0094158406b5-13",
        "How's the CLI experience so far? Help us improve:",
        "[1] Good  [2] Fine  [3] Bad  [0] Skip",
        "In /diff, press c to add inline comments and send them as feedback.",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "task", "",
        "● assistant", "The actual reply row that is long enough to be kept as content.", "",
    ]


def test_prompt_styled_reply_line_never_becomes_a_turn():
    """The story's own machine message ("> End of execution. Did you like it?") is reply
    CONTENT while buried in prose — but a later narrow repaint generation can place chrome
    directly above it, so the buried-prompt guard passes and it surfaces as a phantom turn
    carrying the narrow-cut reply tail (live 2026-07-23: a 4th "turn" in the stored md). A
    real prompt never repeats a line already shown as assistant content: drop any turn whose
    de-spaced prompt (>=16 chars) is a piece of an earlier reply row."""
    out = ag.parse([
        "> tell a long story",
        "▸ Thought Process",
        "  A message not programmed by any human appeared on the main display:",
        "  > End of execution. Did you like it?",
        "  Elara never composed again after that night.",
        "? for shortcuts",
        "> list the dir",
        "▸ Thought for 4s, 351 tokens",
        "  Prioritizing Tool Usage",
        "● ListDir(/sandbox)",
        "  Here is the listing you asked for, in full.",
        "? for shortcuts",
        BORDER,
        ">",
        BORDER,
        "esc to cancelGemini 3.1 Pro · high",
        "> End of execution. Did you like it?",           # phantom turn (chrome above)
        "  Elara never composed again after that",        # narrow-cut story tail
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "tell a long story", "",
        "● assistant",
        "A message not programmed by any human appeared on the main display:",
        "> End of execution. Did you like it?",
        "Elara never composed again after that night.",
        "",
        "❯ user", "list the dir", "",
        "● assistant", "Here is the listing you asked for, in full.", "",
    ]
    # A short affirmative that happens to echo reply words is a REAL turn — kept.
    out2 = ag.parse([
        "> task",
        "▸ Thought Process",
        "  Shall I go ahead with the plan?",
        "? for shortcuts",
        "> yes",
        "▸ Thought Process",
        "  Done.",
        "? for shortcuts",
    ], include_tools=False)
    assert out2.count("❯ user") == 2


def test_phantom_never_poisons_the_bleed_chain():
    """The phantom-prompt drop lives in the SELECTION loop: a phantom's narrow-cut "reply"
    must never become the bleed filter's prev_reply reference — otherwise the NEXT real
    turn's polluted window (previous turn's rows painted under its prompt) slips the filter
    and outranks the clean settled window (live 2026-07-23: the story's phantom made the
    tool turn's summary beat say-hi's settled row)."""
    ring = [
        "> tell a long story",
        "▸ Thought Process",
        "  A message not programmed by any human appeared on the main display:",
        "  > End of execution. Did you like it?",
        "  Elara never composed again after that night.",
        "? for shortcuts",
        "> list the dir",
        "▸ Thought for 4s, 351 tokens",
        "  Prioritizing Tool Usage",
        "● ListDir(/sandbox)",
        "  Here is the listing you asked for, in full.",
        "? for shortcuts",
        BORDER,
        ">",
        BORDER,
        "esc to cancelGemini 3.1 Pro · high",
        "> End of execution. Did you like it?",           # phantom turn (chrome above)
        "  Elara never composed again after that",        # its narrow-cut "reply"
        "> say hi",
        "▸ Thought Process",
        "  Here is the listing you asked for, in full.",  # boxless bleed of turn 3's row
        "  Hi! How can",                                  # say-hi's streaming cut
        "? for shortcuts",
    ]
    screen = [
        "> say hi",
        "▸ Thought for 7s, 286 tokens",
        "  Prioritizing Tool Usage",
        "  Hi! How can I help you today?",
        "? for shortcuts",
    ]
    out = ag.parse(ring, include_tools=False, extra_lines=screen)
    assert out == [
        "❯ user", "tell a long story", "",
        "● assistant",
        "A message not programmed by any human appeared on the main display:",
        "> End of execution. Did you like it?",
        "Elara never composed again after that night.",
        "",
        "❯ user", "list the dir", "",
        "● assistant", "Here is the listing you asked for, in full.", "",
        "❯ user", "say hi", "",
        "● assistant", "Hi! How can I help you today?", "",
    ]


def test_extra_lines_screen_supplies_the_settled_last_turn():
    """The ring strip keeps only the streaming-era char-paint freezes of the LATEST turn —
    its settled form lives solely on the visible screen until later output scrolls it into
    history (live 2026-07-23: "say hi" stored as the cut "Hi! How can" while the screen
    showed the full row). extra_lines (the live screen) is scanned INDEPENDENTLY — a seam
    would leak the previous turn's rows into the open turn's windows — and its window wins
    the ranking (longest avg row)."""
    ring = [
        "> task one",
        "▸ Thought Process",
        "  First reply is done here, settled and complete.",
        "? for shortcuts",
        "> say hi",
        "▸ Thought Process",
        "  Prioritizing Tool Usage",
        "  Hi! How can",                    # char-paint freeze: the spinner overwrote the tail
        "⣟  Generating...",
        "? for shortcuts",
    ]
    screen = [
        "  First reply is done here, settled and complete.",   # previous turn's tail: no open
        BORDER,                                                # turn in this scan -> discarded
        "> say hi",
        "▸ Thought for 7s, 286 tokens",
        "  Prioritizing Tool Usage",
        "  Hi! How can I help you today?",
        BORDER,
        ">",
        BORDER,
        "? for shortcuts",
    ]
    out = ag.parse(ring, include_tools=False, extra_lines=screen)
    assert out == [
        "❯ user", "task one", "",
        "● assistant", "First reply is done here, settled and complete.", "",
        "❯ user", "say hi", "",
        "● assistant", "Hi! How can I help you today?", "",
    ]


def test_bleed_polluted_window_never_outranks_a_clean_one():
    """A window polluted with the PREVIOUS turn's long verbatim rows + this turn's cut piece
    has the highest raw avg-row-length — ranking on UNfiltered windows picks it, the post-hoc
    bleed drop then reduces it to the cut piece, and the clean settled window is lost (the
    live say-hi bug). Ranking must score the bleed-FILTERED candidates."""
    ring = [
        "> task one",
        "▸ Thought Process",
        "  Alpha reply row one, quite long and full of content here.",
        "  Alpha reply row two, also long and full of content, yes.",
        "? for shortcuts",
        "> say hi",
        "▸ Thought Process",
        "  Prioritizing Tool Usage",
        "● ListDir(/sandbox)",
        "Generating...",
        "  Alpha reply row one, quite long and full of content here.",   # boxless bleed
        "  Alpha reply row two, also long and full of content, yes.",
        "  Hi! How can",                                                  # this turn's cut row
    ]
    screen = [
        "> say hi",
        "▸ Thought for 7s, 286 tokens",
        "  Prioritizing Tool Usage",
        "  Hi! How can I help you today?",
        "? for shortcuts",
    ]
    out = ag.parse(ring, include_tools=False, extra_lines=screen)
    assert out == [
        "❯ user", "task one", "",
        "● assistant",
        "Alpha reply row one, quite long and full of content here.",
        "Alpha reply row two, also long and full of content, yes.",
        "",
        "❯ user", "say hi", "",
        "● assistant", "Hi! How can I help you today?", "",
    ]


def test_menu_highlight_echo_is_never_a_user_turn():
    """The "/" palette paints its HIGHLIGHTED item into the input row itself:
    "> /add-dir  Add a directory to the workspace" is the selection echo (the menu rows
    follow it, not a freshly redrawn box) — never a submission (live 2026-07-23: it was
    stored as a user turn)."""
    out = ag.parse([
        "> hi",
        "▸ Thought Process",
        "  Hello! How can I help you today?",
        "> /add-dir  Add a directory to the workspace",
        "  /agentsList available custom agents",
        "  /artifactView and review artifacts",
        "   ↓ 55 more",
        "  ↑/↓ Navigate · enter Select · tab Complete",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "hi", "",
        "● assistant", "Hello! How can I help you today?", "",
    ]


def test_effort_menu_slider_and_status_crumbs_are_chrome():
    """Live 2026-07-23 /effort session: the open "/" palette and the effort slider paint
    interface rows, not reply prose — the scroll hint, slash-stripped menu rows (bare
    "effort  Set…", camelCase-glued "learClear conversation…", kebab command + gap), the
    slider track + label + description + keybind rows, the status badge left by the glue
    peel ("IO"), and a single-letter paint crumb. The ⎿ confirmation text stays as the
    turn's reply, glyph peeled."""
    out = ag.parse([
        "> /effort",
        "  ⎿  Effort set to low",
        "? for shortcutsIO",
        "↓ 55 more",
        "effort  Set the reasoning effort",
        "learClear conversation and start a new one",
        "gcloud-auth-verification        Guidelines for identifying and resolving missing Cloud auth",
        "◂            ●━━━━━━━━━━━━━━━━━━━━━━◉            ▸",
        "low                   high",
        "Deepest reasoning for complex problems — slower but strongest  (current)",
        "Keyboard: ←/→ Effort  enter Select  esc Go Back",
        "Faster responses, lighter reasoning — great for simpler tasks  (current)",
        "h",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "/effort", "",
        "● assistant", "Effort set to low", "",
    ]


def test_slash_command_with_confirmation_row_is_never_buried():
    """A repaint can seat a submitted slash command directly under the previous reply's
    tail row — the buried-in-prose guard would eat the prompt (live 2026-07-23: "> /effort"
    + its ⎿ confirmation glued onto the tools-overview tail). The ⎿ row immediately after
    proves the submission."""
    out = ag.parse([
        "> show tools",
        "▸ Thought Process",
        "  Here is the categorized overview of every tool I can call upon for you.",
        "  of them in action!",
        "> /effort",
        "  ⎿  Effort set to low",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "show tools", "",
        "● assistant",
        "Here is the categorized overview of every tool I can call upon for you.",
        "of them in action!", "",
        "❯ user", "/effort", "",
        "● assistant", "Effort set to low", "",
    ]


def test_bare_prompt_row_under_the_cut_border_opens_its_turn():
    """A repaint can freeze the submitted prompt with its "> " head overwritten — the bare
    prompt text sits directly under the ──── cut line (live 2026-07-23: the "CAn you safely
    test…" reply folded into the /effort turn and the turn vanished). An exact match to a
    prompt seen with its "> " elsewhere in the capture + the border above = the prompt."""
    out = ag.parse([
        "> /effort",
        "  ⎿  Effort set to low",
        "────────────────────────────────────────────────────────────",
        "CAn you safely test tool calls on the sandbox so they work",
        "▸ Thought Process",
        "  Yes, absolutely! I have just safely tested a few of my tools within the sandbox.",
        "> CAn you safely test tool calls on the sandbox so they work",
        "▸ Thought Process",
        "  Yes, absolutely! I have just safely tested a few of my tools within the sandbox.",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "/effort", "",
        "● assistant", "Effort set to low", "",
        "❯ user", "CAn you safely test tool calls on the sandbox so they work", "",
        "● assistant",
        "Yes, absolutely! I have just safely tested a few of my tools within the sandbox.", "",
    ]


def test_interior_garbled_echo_row_still_marks_its_prompt():
    """A full-width frozen echo with one INTERIOR garble ("Anyousafelytesttoolcallson
    thesandboc xsotheywork" for "CAn you safely test…" — the "bocx" hiccup) broke the
    whole-row substring proof, so the real prompt looked buried in prose and the whole
    turn vanished (live 2026-07-23). A surviving 24-char de-spaced window is proof enough;
    the echo itself strips from the previous reply's tail."""
    out = ag.parse([
        "> /effort",
        "  ⎿  Effort set to low",
        "  Anyousafelytesttoolcallsonthesandboc xsotheywork",
        "> CAn you safely test tool calls on the sandbox so they work",
        "▸ Thought Process",
        "  Yes, absolutely! All systems are go, the sandbox tools all work fine now.",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "/effort", "",
        "● assistant", "Effort set to low", "",
        "❯ user", "CAn you safely test tool calls on the sandbox so they work", "",
        "● assistant",
        "Yes, absolutely! All systems are go, the sandbox tools all work fine now.", "",
    ]


def test_whole_prompt_plus_garbled_head_is_an_echo_crumb():
    """A paint crumb that is the WHOLE prompt plus a short garbled head ("or/effort" for
    "/effort" — the head overwrote the leading glyphs mid-paint) is an echo fragment:
    stripped from the previous reply's tail, never prose."""
    out = ag.parse([
        "> hi",
        "▸ Thought Process",
        "  Hello! How can I help you with your project today?",
        "  or/effort",
        "> /effort",
        "  ⎿  Effort set to low",
        "? for shortcuts",
    ], include_tools=False)
    assert out == [
        "❯ user", "hi", "",
        "● assistant", "Hello! How can I help you with your project today?", "",
        "❯ user", "/effort", "",
        "● assistant", "Effort set to low", "",
    ]


def test_a_keystroke_frozen_prompt_partial_is_dropped_beside_its_settled_paint():
    """Live regression (2026-08-11, run 2026-08-10_0002): agy's scrollback froze the composer
    MID-PAINT — "> PASTE_ONE" beside the "> PASTE_ONE_4417" it grew into — and the parse
    emitted it as a turn of its own, once per journey file step: three seq-less 'PASTE_ONE'
    turns in the durable chat. `_is_truncation` cannot see it (9 chars, under the 40-char
    floor), so the freeze drop keys on the second conjunct: the longer prompt is present in
    the same parse, settled, and carrying its own reply."""
    out = ag.parse([
        "> PASTE_ONE_4417",
        "  PASTE_TWO_4417",
        "",
        "It looks like placeholder text was submitted without the actual content.",
        "",
        "> PASTE_ONE",
        "f sky.",
        "",
        "> create a file called snake_zq.py containing a function that returns ZQ_CREATE_4417",
        "",
        "I have created the file snake_zq.py.",
        "? for shortcuts  Gemini 3.6 Flash (High)",
    ], include_tools=False, emit_user=True)
    blob = "\n".join(out)
    assert "❯ user\nPASTE_ONE\n" not in blob, (
        "the frozen partial surfaced as its own turn — it reaches the archive as a fabricated "
        "seq-less user turn")
    assert "PASTE_ONE_4417" in blob
    assert "I have created the file snake_zq.py." in blob


def test_a_prompt_partial_with_no_longer_paint_present_is_KEPT():
    """The refuse side. 'PASTE_ONE' alone is a plausible genuine message: with no longer kept
    prompt it prefixes, the freeze rule must not touch it — absorbing real short prompts is
    the deletion every floor in this file exists to prevent."""
    out = ag.parse([
        "> PASTE_ONE",
        "It looks like placeholder text was submitted without the actual content.",
        "? for shortcuts  Gemini 3.6 Flash (High)",
    ], include_tools=False, emit_user=True)
    assert "❯ user\nPASTE_ONE\n" in "\n".join(out)


def test_two_genuine_prefix_prompts_both_answered_lose_the_shorter_one():
    """RESIDUAL PIN — asserts CURRENT behaviour, not desired. If this starts failing, the
    residual is closed and this test should go.

    Two genuine consecutive prompts in a strict-prefix relationship, both answered and both at
    or above the 8-char floor, are what the freeze drop cannot tell from a frozen partial
    beside its settled paint: it drops the shorter one from the pane VIEW. Below the floor the
    pinned "hi"/"hi again" contract stands. The ledger-backed archive keeps the dropped turn
    regardless — the module docstring's standing asymmetry — so the loss costs the
    best-effort view only, while the kept phantom was fabricating archive turns."""
    out = ag.parse([
        "> review this",
        "▸ Thought Process",
        "  Reviewed: no issues found.",
        "? for shortcuts",
        "> review this too",
        "▸ Thought Process",
        "  Reviewed both: still no issues.",
        "? for shortcuts",
        "> and now build it",
        "▸ Thought Process",
        "  Built and green.",
        "? for shortcuts",
    ], include_tools=False, emit_user=True)
    blob = "\n".join(out)
    assert "❯ user\nreview this\n" not in blob, (
        "the accepted loss: 'review this' is dropped beside the settled 'review this too'")
    assert "review this too" in blob
