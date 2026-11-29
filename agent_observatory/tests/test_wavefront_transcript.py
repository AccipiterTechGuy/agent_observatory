"""wavefront_transcript.parse() — the dedicated Wavefront (local-LLM) terminal parser.

Wavefront is terminal-only; this is its parser, isolated so a wavefront-only fix can't touch
claude/codex/hermes. It is the `◆ model ›` grammar lifted from pty_transcript with the claude
`❯`/`●` branches and hermes delegation dropped, and MUST stay byte-identical to pty_transcript
for wavefront input — that gate is the first test.
"""
from __future__ import annotations

from observatory import wavefront_transcript as wf


_CASES = {
    "basic": ["◆ gemma › fix the bug", "Here is the fix applied.", "✓ done", "◆ gemma › "],
    "tool": ["◆ gemma › run it", "▸ read_file app.py", "The file has 100 lines.",
             "▸ write_file out.txt", "Wrote the output.", "✓ done"],
    "multiturn": ["◆ m › first question", "First answer.", "✓ done",
                  "◆ m › second question", "Second answer.", "✓ done"],
    "banner": ["ᛝ HOLO ARMY", "Ready — tools: native", "◆ gemma › hello", "Hi there."],
    "scrolled_prose": ["some assistant prose recovered", "more prose", "◆ gemma › "],
    "waiting_prompt": ["◆ gemma › "],
    "empty": [],
}


def test_wavefront_basic_exchange_is_clean_and_no_chrome_leaks():
    """wavefront_transcript is the CANONICAL wavefront parser now — no longer gated against
    pty_transcript (which is a CLI-agnostic generic fallback). Direct behavioral spec:"""
    assert wf.parse(_CASES["basic"], include_tools=False) == [
        "❯ user", "fix the bug", "", "● assistant", "Here is the fix applied.", ""]
    for name, fx in _CASES.items():   # no ◆ prompt / ✓ finish / banner chrome survives in any fixture
        blob = "\n".join(wf.parse(fx, include_tools=False))
        assert "◆" not in blob and "✓ done" not in blob and "HOLO ARMY" not in blob, name


def test_prompt_is_user_plain_text_is_assistant():
    out = wf.parse(["◆ gemma › fix the bug", "Here is the fix.", "✓ done"], include_tools=False)
    assert out == ["❯ user", "fix the bug", "", "● assistant", "Here is the fix.", ""]


def test_tool_only_in_all_mode():
    cap = ["◆ m › go", "▸ read_file app.py", "Done reading.", "✓ done"]
    all_out = "\n".join(wf.parse(cap, include_tools=True))
    assert "[tool: ▸ read_file app.py]" in all_out and "Done reading." in all_out
    conv = "\n".join(wf.parse(cap, include_tools=False))
    assert "read_file" not in conv and "Done reading." in conv


def test_assistant_prose_recovered_when_prompt_scrolled():
    # wavefront_mode triggered by the trailing waiting-prompt; prose with no active role → assistant.
    out = wf.parse(["recovered first line", "recovered second line", "◆ m › "], include_tools=False)
    text = "\n".join(out)
    assert "recovered first line" in text and "recovered second line" in text and "● assistant" in out


def test_banner_dropped():
    out = "\n".join(wf.parse(["ᛝ HOLO ARMY", "◆ m › hi", "hello back"], include_tools=False))
    assert "HOLO ARMY" not in out and "hello back" in out


def test_finish_tool_message_is_the_reply_and_tool_echo_is_dropped():
    """Regression (live capture): wavefront's harness makes the model end every turn via the `finish`
    tool, rendered as a ```tool echo block + "▸ finish <msg> ✓" + "✓ done  <msg>". The finish MESSAGE
    is the reply — it must be emitted as the assistant turn (previously it was flushed away → 0
    assistant turns), and the ```tool/finish/message: echo must be dropped."""
    cap = [
        "ᛝ◢◣ᛝ HOLO ARMY",
        "Ready — type what you want built and press Enter · /help for commands",
        "◆ gemma-4-12B-it-Q4_K_M.gguf › hi, reply in one short sentence",
        "```tool",
        "finish",
        "message: Hello! How can I help you with your code today?",
        "```",
        "▸ finish Hello! How can I help you with your code today?  ✓",
        "✓ done  Hello! How can I help you with your code today?",
        "◆ gemma-4-12B-it-Q4_K_M.gguf ›",
    ]
    out = wf.parse(cap, include_tools=False)
    blob = "\n".join(out)
    assert "❯ user" in out and "hi, reply in one short sentence" in blob
    assert "● assistant" in out
    assert "Hello! How can I help you with your code today?" in blob
    for chrome in ("```tool", "message:", "HOLO ARMY", "Ready —"):
        assert chrome not in blob, f"chrome leaked: {chrome!r}"
    assert blob.count("Hello! How can I help") == 1   # not duplicated by ▸ finish + ✓ done


# ── Defect 3: structural banner-BLOCK match (must survive prose that MENTIONS the banner words) ──
import os as _os
_WF_FIXTURE = _os.path.join(_os.path.dirname(__file__), "fixtures", "screens", "wavefront_session.txt")


def test_full_spawn_banner_block_dropped_from_real_fixture():
    """REAL captured wavefront session: the whole 4-line spawn-banner block (ᛝ wordmark + model-info
    + url + Ready hint) is chrome and is dropped as a BLOCK — never emitted as a chat entry — while
    the genuine user turn and the finish reply survive."""
    out = wf.parse(open(_WF_FIXTURE, encoding="utf-8").read().splitlines(), include_tools=False)
    blob = "\n".join(out)
    for chrome in ("HOLO ARMY", "ᛝ", "tools: native", "workspace:", "family=",
                   "127.0.0.1:8090", "Ready — type"):
        assert chrome not in blob, f"spawn-banner chrome leaked into chat: {chrome!r}"
    assert "Create a small worm game in worm.py using curses" in blob
    assert "increased the starting speed from 0.1 to 0.05" in blob


def test_banner_repeats_every_copy_dropped():
    """The live symptom was ~6 banner copies (one per observatory restart). Each copy re-opens the
    ᛝ block, so ALL are dropped structurally; the real reply between them survives once."""
    cap = []
    for _ in range(6):
        cap += ["ᛝ◢◣ᛝ HOLO ARMY",
                "gemma-4-12B-it-Q4_K_M.gguf  ·  tools: native  ·  workspace: /tmp/ws  ·  family=gemma  ·",
                "http://127.0.0.1:8090/v1",
                "Ready — type what you want built and press Enter · /help for commands"]
    cap += ["◆ gemma › build a snake game", "Snake game created and it compiles.", "✓ done"]
    blob = "\n".join(wf.parse(cap, include_tools=False))
    assert "HOLO ARMY" not in blob and "tools: native" not in blob and "127.0.0.1:8090" not in blob
    assert blob.count("Snake game created and it compiles.") == 1


def test_banner_words_survive_in_genuine_prose():
    """Prose survival (auditor NEEDS_FIX): only a ᛝ-wordmark-OPENED block is chrome. A real reply that
    merely MENTIONS the banner's words — with no ᛝ wordmark opening a block — is prose and survives
    byte-identical. The OLD token filter wrongly ate every one of these."""
    for keep in (
        "The ᛝ◢◣ᛝ HOLO ARMY banner prints once at spawn, then tools: native takes over.",
        "Ready — here is the plan: I'll wire up the HOLO ARMY workspace next.",
        "It runs with tools: native against family=gemma on http://127.0.0.1:8090/v1.",
        "No approval needed for that read-only command.",
    ):
        out = "\n".join(wf.parse(["◆ m › explain the banner", keep, "✓ done"], include_tools=False))
        assert keep in out, f"real prose eaten by banner filter: {keep!r}"


def test_a_refused_bash_row_is_chrome_not_reply():
    """Live 2026-10-25/26 (Lab session through the heads): the refused-bash badge row was filed
    into the assistant block ahead of the reply. It is chrome; prose that mentions it survives."""
    cap = ["◆ m › use the bash tool to run echo hello, then just say hi",
           "▸ bash echo hello  ✗", " bash refused   $ echo hello", "hi", "◆ m ›"]
    assert wf.parse(cap, include_tools=False) == [
        "❯ user", "use the bash tool to run echo hello, then just say hi", "",
        "● assistant", "hi", ""]
    keep = "The bash refused $ prompt means the jail blocked it."
    assert keep in "\n".join(wf.parse(["◆ m › why", keep, "✓ done"], include_tools=False))



# The 2026-10-27 restyle (holo_army/wavefront/tui/render.py): a banner rule, a ⊛ thought note,
# rendered markdown, timed ▸ tool lines, ┊-guttered diff rows and a ⊛ turn footer — exactly the
# lines the renderer now prints (holo_army/tests/test_wavefront_look.py pins those shapes).
_RESTYLED = [
    "ᛝ◢◣ᛝ HOLO ARMY  ·  wavefront",
    "qwen38-27b-vllm  ·  tools: native  ·  workspace: ~/ws  ·  family=qwen3  ·  http://127.0.0.1:8090/v1",
    "─" * 60,
    "Ready — type what you want built and press Enter · /help for commands",
    "",
    "◆ qwen38-27b-vllm › rename foo to bar",
    "⊛ thought · 42 words",
    "",
    "The Plan",
    "I'll rename the function and check the file.",
    "  • read app.py",
    "▸ read_file app.py  ✓  0.0s",
    "▸ edit_file app.py  ✓  0.1s",
    "┊ --- a/app.py",
    "┊ +++ b/app.py",
    "┊ @@ -1,2 +1,2 @@",
    "┊    1 -def foo():",
    "┊    1 +def bar():",
    "┊    2      return 1",
    "✓ done  Renamed foo to bar in app.py.",
    "⊛ done · 3 steps · 4.2s",
    "",
    "◆ qwen38-27b-vllm › ",
]


def test_the_restyled_pane_reads_as_one_clean_exchange():
    """Conversation: the user's goal, then the model's prose + its finish message — no banner rule,
    no ⊛ notes, no ┊ diff rows (which, unmarked, used to leak in as assistant text)."""
    out = wf.parse(_RESTYLED, include_tools=False)
    blob = "\n".join(out)
    assert out[:2] == ["❯ user", "rename foo to bar"], out
    assert "I'll rename the function and check the file." in blob
    assert "Renamed foo to bar in app.py." in blob
    for chrome in ("┊", "⊛", "─────", "HOLO ARMY", "tools: native", "Ready —", "def bar"):
        assert chrome not in blob, (chrome, out)


def test_the_restyled_tool_lines_still_reach_the_all_tab():
    out = wf.parse(_RESTYLED, include_tools=True)
    assert "[tool: ▸ read_file app.py  ✓  0.0s]" in out
    assert "[tool: ▸ edit_file app.py  ✓  0.1s]" in out
    assert not any(line.startswith("┊") or "┊" in line for line in out)


def test_a_multi_line_finish_drawn_below_the_mark_is_still_the_reply():
    """render.finish puts a long message (a story) under a bare "✓ done" line."""
    out = wf.parse(["◆ m › tell a story", "✓ done", "Ink.", "", "The keeper wrote every Sunday.",
                    "⊛ done · 1 step · 8.8s", "", "◆ m › "], include_tools=False)
    assert out[:2] == ["❯ user", "tell a story"]
    blob = "\n".join(out)
    assert "Ink." in blob and "The keeper wrote every Sunday." in blob and "⊛" not in blob


def test_prose_then_a_bare_done_with_a_body_is_one_reply():
    """Prose, then "✓ done" with the finish body below it: one assistant entry, not two."""
    out = wf.parse(["◆ m › q", "The answer is 4.", "✓ done", "Because 2 + 2.", "⊛ done · 1 step · 1.0s",
                    "◆ m › "], include_tools=False)
    assert out.count("● assistant") == 1, out
    assert "The answer is 4." in out and "Because 2 + 2." in out


# Layout #2 (2026-10-30): the same exchange two columns in under the column-0 prompt, aligned tool
# verbs, a zero-arg call, a diff followed by indented prose, and "  ✓ done" above an indented reply.
_LAYOUT2 = [
    "ᛝ◢◣ᛝ HOLO ARMY  ·  wavefront",
    "qwen3.8  ·  tools: text  ·  workspace: ~/ws  ·  http://127.0.0.1:8700/v1",
    "─" * 60,
    "Ready — type what you want built and press Enter · /help for commands",
    "",
    "◆ qwen3.8 › rename foo to bar",
    "  ⊛ thought · 42 words",
    "",
    "  I'll rename the function and check the file.",
    "  ▸ ls  ✓  0.0s",
    "  ▸ read_file  app.py  ✓  0.0s",
    "  ▸ edit_file  app.py  ✓  0.1s",
    "  ┊ --- a/app.py",
    "  ┊ +++ b/app.py",
    "  ┊ @@ -1,2 +1,2 @@",
    "  ┊    1 -def foo():",
    "  ┊    1 +def bar():",
    "  ┊    2      return 1",
    "  ✓ done",
    "  Renamed foo to bar in app.py. The one caller",
    "  in main.py was updated too.",
    "",
    "    • app.py",
    "    • main.py",
    "  ⊛ done · 3 steps · 4.2s",
    "",
    "◆ qwen3.8 › ",
]


def test_layout2_pane_reads_as_one_clean_exchange():
    out = wf.parse(_LAYOUT2, include_tools=False)
    assert out == [
        "❯ user", "rename foo to bar", "",
        "● assistant", "I'll rename the function and check the file.", "",
        "● assistant", "Renamed foo to bar in app.py. The one caller", "in main.py was updated too.",
        "", "• app.py", "• main.py", "",
    ], out


def test_layout2_tool_notes_drop_the_alignment_padding():
    notes = [l for l in wf.parse(_LAYOUT2, include_tools=True) if l.startswith("[tool:")]
    assert notes == ["[tool: ▸ ls  ✓  0.0s]", "[tool: ▸ read_file app.py  ✓  0.0s]",
                     "[tool: ▸ edit_file app.py  ✓  0.1s]"]
    # the indent and the padding change nothing: identical to the un-indented 2026-10-27 shape
    flat = [l.strip() for l in _LAYOUT2]
    flat = [l.replace("read_file  ", "read_file ").replace("edit_file  ", "edit_file ") for l in flat]
    assert wf.parse(flat, include_tools=True) == wf.parse(_LAYOUT2, include_tools=True)
    assert wf.parse(flat, include_tools=False) == wf.parse(_LAYOUT2, include_tools=False)
