"""The wavefront pane's look (2026-10-27 restyle) — no model needed.

The pane printed the model's raw tool markup (```tool fences, ``</parameter>`` tags), literal
``*markdown*``, a ``▸ finish`` line repeating the ``✓ done`` sentence, uncounted diffs and no turn
boundary. These pin the restyle AND the screen grammar the observatory parses
(observatory/wavefront_transcript.py): ◆ prompt, ▸ tool lines, ✓ done, ⊛ notes, ┊ diff rows.

2026-10-30 (Option C + Layout #2): the Tokyo Night palette, and everything a turn draws sits two
columns in under the column-0 ◆ prompt — pinned below, along with the round trip through all three
observatory readers.
"""
from __future__ import annotations

import io
import re

from rich.console import Console

from holo_army.wavefront.tui.markup import clean_reply, render_markdown
from holo_army.wavefront.tui.render import Renderer

_PAL = {"ink": "#E9E3D5", "strong": "#E9E3D5", "accent": "#E6B84A", "code": "#B8923A",
        "dim": "#6B675E", "quote": "#E9E3D5"}


def _renderer(width: int = 100):
    buf = io.StringIO()
    # no_color=False: rich honours a NO_COLOR=1 inherited from the runner's env even under
    # force_terminal, stripping every SGR but bold (see test_polish_tui._console).
    console = Console(file=buf, force_terminal=True, color_system="truecolor", width=width,
                      highlight=False, soft_wrap=False, no_color=False)
    return Renderer("qwen38-27b-vllm", console=console), buf


def _plain(buf) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", buf.getvalue())


def test_clean_reply_drops_tool_markup_and_counts_thinking():
    raw = ("<think>plan the story first then write it</think>The keeper lit the lamp.\n\n"
           "```tool\nwrite_file\npath: story.md\ncontent: x\n```\n"
           "<tool_call><function=read_file><parameter=path>a.md</parameter></function></tool_call>"
           "\nWhich is how it should be.\n</parameter>")
    prose, thought = clean_reply(raw)
    assert thought == 7
    assert prose == "The keeper lit the lamp.\n\nWhich is how it should be."


def test_markdown_is_drawn_not_printed_raw():
    md = ("# The Last Light\n\nShe **kept** it *burning*, `lamp.on()`.\n\n- one\n- two\n"
          "1. first\n> a quote\n\n---\n```python\nprint('hi')\n```")
    out = render_markdown(md, _PAL, width=60).plain
    lines = out.splitlines()
    assert lines[0] == "The Last Light" and "**" not in out
    assert "She kept it burning, lamp.on()." in out
    assert "  • one" in out and "  1. first" in out and "│ a quote" in out
    assert "─" * 8 in out and "  print('hi')" in out
    # fences stay (dim): the observatory's parser drops a fenced block whole, so code lines can
    # never be misread as its markers
    assert "```python" in lines and lines[-1] == "```"


def test_reply_shows_prose_and_one_thought_note_never_the_markup():
    r, buf = _renderer()
    r.assistant_text("<think>a b c</think>Hello **there**.\n```tool\nfinish\nmessage: x\n```")
    out = _plain(buf)
    assert "⊛ thought · 3 words" in out
    assert "Hello there." in out
    assert "```" not in out and "finish" not in out and "**" not in out


def test_tool_line_is_timed_and_keeps_the_parsed_shape():
    r, buf = _renderer()
    r.tool_line("write_file", arg="story.md", ok=True, seconds=0.42)
    line = _plain(buf).rstrip("\n")
    assert line == "  ▸ write_file story.md  ✓  0.4s"
    assert re.match(r"^▸\s+(?!auto)(.+)", line.strip())   # observatory's tool-line pattern


def test_diff_rows_carry_a_gutter_and_the_line_they_land_on():
    r, buf = _renderer()
    r.diff("--- a/app.py\n+++ b/app.py\n@@ -3,2 +3,2 @@\n ctx\n-def foo():\n+def bar():\n")
    out = _plain(buf)
    assert "  ┊ --- a/app.py" in out and "  ┊ +++ b/app.py" in out
    assert "  ┊    3  ctx" in out and "  ┊    4 -def foo():" in out and "  ┊    4 +def bar():" in out
    assert all(l.startswith("  ┊ ") for l in out.splitlines() if l)
    raw = buf.getvalue()
    # Option C: sage-green on a green tint, rose on a rose tint, iris hunk header, slate file headers
    assert "38;2;158;206;106;48;2;19;36;27m+def bar():" in raw
    assert "38;2;247;118;142;48;2;40;19;27m-def foo():" in raw
    assert "38;2;187;154;247m@@ -3,2 +3,2 @@" in raw
    assert "1;38;2;169;177;214m--- a/app.py" in raw
    assert "38;2;86;95;137m  ┊    3 " in raw                  # the dim gutter + line number


def test_a_long_diff_shows_its_head_and_a_count():
    r, buf = _renderer()
    body = "\n".join(f"+line {i}" for i in range(100))
    r.diff("--- a/x\n+++ b/x\n@@ -1,0 +1,100 @@\n" + body)
    out = _plain(buf)
    assert "  ┊ … 43 more lines" in out and "line 99" not in out


def test_the_turn_ends_with_one_footer_note():
    r, buf = _renderer()
    r.turn_end("finish", 3, 41.23)
    r.turn_end("no_progress", 1, 2.0)
    out = _plain(buf).splitlines()
    assert out[0] == "  ⊛ done · 3 steps · 41.2s"
    assert out[1] == "  ⊛ stopped: no_progress · 1 step · 2.0s"
    raw = buf.getvalue()
    assert "38;2;187;154;247m⊛" in raw and "38;2;247;118;142m⊛" in raw   # iris done, rose stopped


def test_banner_names_the_harness_and_closes_with_a_rule():
    r, buf = _renderer()
    r.banner(endpoint="http://127.0.0.1:8090/v1", family="qwen3", native_tools=True,
             workspace="/tmp/ws")
    lines = _plain(buf).splitlines()
    assert lines[0].startswith("ᛝ") and "HOLO ARMY" in lines[0] and "wavefront" in lines[0]
    assert "tools: native" in lines[1]
    assert set(lines[-1]) == {"─"}, "the header closes with a rule (the model-info line may wrap)"


class _ScriptedTextClient:
    """TEXT route: first a FENCE-LESS call under prose (the live leak), then prose + a fenced
    finish whose message repeats that prose."""
    base_url = "http://127.0.0.1:8090/v1"

    def __init__(self):
        self.n = 0

    def complete(self, messages, tools=None):
        from holo_army.wavefront.model.client import Reply
        self.n += 1
        if self.n == 1:
            return Reply(text="Let me look at the file first.\n\nread_file\npath: a.txt\n")
        return Reply(text="All good.\n\n```tool\nfinish\nmessage: All good.\n```")


def test_a_turn_shows_prose_and_tool_lines_never_the_call_text(repo_fixture, tmp_path):
    from holo_army.wavefront.loop.controller import new_session, run_turn
    from holo_army.wavefront.model.caps import Caps
    repo = repo_fixture({"a.txt": "x\n"})
    r, buf = _renderer()
    s = new_session(repo, sessions_root=tmp_path / "s", client=_ScriptedTextClient(),
                    caps=Caps(model="stub", family="qwen", native_tools=False, source="props"),
                    renderer=r)
    res = run_turn(s, "check a.txt")
    out = _plain(buf)
    assert res.stop_reason == "finish", res
    assert "Let me look at the file first." in out
    assert "path: a.txt" not in out, "the fence-less call text leaked"
    assert re.search(r"^  ▸ read_file  a\.txt  ✓  \d+\.\ds$", out, re.M), out
    assert "▸ finish" not in out, "finish is drawn once, as ✓ done"
    assert out.count("All good.") == 1, "a finish repeating the prose just shown is not redrawn"
    assert re.search(r"^  ✓ done$", out, re.M)


def test_a_rendered_turn_reads_cleanly_through_every_observatory_parser():
    """The renderer's REAL output at 80 columns, fed to the observatory's three readers of this
    pane: the Conversation parser, the tool-call store and the code-history store."""
    from observatory import wavefront_code_history as code_h
    from observatory import wavefront_tool_call_history as tool_h
    from observatory import wavefront_transcript as wt
    r, buf = _renderer(width=80)
    r.banner(endpoint="http://127.0.0.1:8700/v1", family="qwen3", native_tools=True,
             workspace="/tmp/claude-1000/a-very-long-session-folder-name/scratchpad/wf_ws")
    r.empty_state_hint()
    r.prompt()
    r.console.print("rename greet")                       # what the operator typed after ›
    r.assistant_text("<think>plan it</think>I'll **rename** it.\n\n```js\n/**\n * Adds one.\n */"
                     "\nmessage: not a call\n▸ fake\n```")
    r.tool_line("edit_file", arg="app.py", ok=True, seconds=0.12)
    r.diff("--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n-def greet():\n+def hello():\n"
           "--- a comment removed\n+" + "x" * 200 + "\n")
    r.finish("Renamed it.\n\n- greet → hello")
    r.turn_end("finish", 2, 3.0)
    r.prompt()
    lines = _plain(buf).splitlines()

    assert all(len(l) <= 80 for l in lines), "nothing wraps: every row is cropped to the pane"
    conv = wt.parse(lines, include_tools=False)
    blob = "\n".join(conv)
    assert conv[:2] == ["❯ user", "rename greet"], conv
    # prose → tool → finish: the parser splits the reply around the tool call (by design), so two
    # assistant entries, in order — and nothing said twice
    assert conv.count("● assistant") == 2, conv
    first, second = blob.split("● assistant")[1:]
    assert "I'll rename it." in first and "Renamed it." in second and "• greet → hello" in second
    assert blob.count("Renamed it.") == 1 and blob.count("I'll rename it.") == 1
    for chrome in ("┊", "⊛", "HOLO ARMY", "Ready —", "8700", "Adds one", "message:", "▸ fake",
                   "def hello"):
        assert chrome not in blob, (chrome, conv)

    calls = tool_h.extract_tool_calls(lines)
    assert calls == [{"tool": "Edit", "target": "app.py", "status": "ok"}], calls
    changes = code_h.extract_code_changes(lines)
    assert changes and changes[0]["file_path"] == "app.py"
    assert "-def greet():" in changes[0]["diff"] and "+def hello():" in changes[0]["diff"]
    assert "--- a comment removed" in changes[0]["diff"], "a removed `-- …` row is body, not a header"


def test_clean_reply_edges():
    assert clean_reply("reasoning here</think>Answer.") == ("Answer.", 2)
    assert clean_reply("Use the <parameter> tag in docs.")[0] == "Use the <parameter> tag in docs."
    assert clean_reply("Open the ```toolbar``` menu.")[0] == "Open the ```toolbar``` menu."
    assert clean_reply("<tool_call>" * 3000)[0] == ""          # linear, not quadratic


def test_markdown_edges():
    out = render_markdown("## Why C#\nCall __init__ and snake_case_name.\n```print('hi')```",
                          _PAL).plain.splitlines()
    assert out[0] == "Why C#"
    assert out[1] == "Call __init__ and snake_case_name."
    assert out[2] == "``print('hi')``" or "print('hi')" in out[2]


def test_the_info_line_never_wraps_at_80_columns():
    r, buf = _renderer(width=80)
    r.banner(endpoint="http://127.0.0.1:8700/v1", family="qwen3", native_tools=True,
             workspace="/tmp/claude-1000/a-very-long-session-folder-name/scratchpad/wf_ws")
    assert len(_plain(buf).splitlines()) == 3


def test_a_long_finish_message_is_rendered_as_markdown_below_the_mark():
    r, buf = _renderer()
    r.finish("**Ink.**\n\nThe keeper wrote *every* Sunday.")
    lines = [l.rstrip() for l in _plain(buf).splitlines()]
    assert lines[0] == "  ✓ done"
    assert lines[1] == "  Ink." and "**" not in _plain(buf) and "*every*" not in _plain(buf)
    assert lines[3] == "  The keeper wrote every Sunday."


def test_a_one_line_finish_message_is_drawn_below_the_mark_too():
    """Layout #2: never inline on the mark — a long one-liner wrapped from column 8 back to 0."""
    r, buf = _renderer(width=60)
    r.finish("Renamed `foo` to bar, and while I was in there tidied the three helpers that "
             "called it so the module reads top to bottom.")
    lines = [l.rstrip() for l in _plain(buf).splitlines()]
    assert lines[0] == "  ✓ done"
    assert lines[1].startswith("  Renamed foo to bar,") and len(lines) >= 3
    assert all(l.startswith("  ") and not l.startswith("   ") for l in lines[1:]), lines
    assert "1;38;2;158;206;106m  ✓ done" in buf.getvalue()           # bold sage-green mark
    assert "38;2;115;218;202;48;2;19;36;37mfoo" in buf.getvalue()    # the inline-code chip


def test_a_long_workspace_is_shortened_so_the_info_line_does_not_wrap():
    r, buf = _renderer(width=120)
    r.banner(endpoint="http://127.0.0.1:8700/v1", family="qwen3", native_tools=False,
             workspace="/tmp/claude-1000/-srv-example-agent-observatory-clone/abc/scratchpad/wf_ws2")
    lines = _plain(buf).splitlines()
    assert "workspace: …/scratchpad/wf_ws2" in lines[1] and len(lines) == 3


# ── Option C + Layout #2 (2026-10-30) ─────────────────────────────────────────────────────────
_READ_VERB_SGR = "1;38;2;125;207;255m"    # bold #7DCFFF
_WRITE_VERB_SGR = "1;38;2;255;158;100m"   # bold #FF9E64


def test_read_tools_are_ice_cyan_and_mutating_tools_warm_orange():
    for name in ("ls", "read_file", "list_dir", "glob", "grep", "search", "find"):
        r, buf = _renderer()
        r.tool_line(name, arg="x", ok=True, seconds=0.0)
        raw = buf.getvalue()
        assert _READ_VERB_SGR + name in raw and _WRITE_VERB_SGR not in raw, name
        assert "38;2;107;118;150m x" in raw, name                     # muted read argument
    for name in ("write_file", "create_file", "edit_file", "patch_file", "bash", "run_shell", "mcp"):
        r, buf = _renderer()
        r.tool_line(name, arg="story.md", ok=False, seconds=0.0)
        raw = buf.getvalue()
        assert _WRITE_VERB_SGR + name in raw and _READ_VERB_SGR not in raw, name
        assert "1;38;2;115;218;202m story.md" in raw, name              # bold teal mutated path
        assert "1;38;2;247;118;142m  ✗" in raw, name                    # rose failure
    r, buf = _renderer()
    r.tool_line("ls", arg=".", ok=True, seconds=0.0)
    raw = buf.getvalue()
    assert "1;38;2;122;162;247m▸ " in raw                                # blue arrow
    assert "1;38;2;158;206;106m  ✓" in raw and "38;2;86;95;137m  0.0s" in raw


def test_tool_arguments_line_up_in_one_column():
    r, buf = _renderer()
    for name, arg in (("ls", "."), ("ls", "sessions"), ("read_file", "a/b.jsonl"),
                      ("write_file", "story.md"), ("edit_file", "story.md")):
        r.tool_line(name, arg=arg, ok=True, seconds=0.0)
    lines = _plain(buf).splitlines()
    assert lines[0] == "  ▸ ls         .  ✓  0.0s"
    assert {l.index(arg) for l, arg in zip(lines, (".", "sessions", "a/b.jsonl", "story.md",
                                                   "story.md"))} == {15}
    # a verb past the column is not cut, and a zero-arg call carries no trailing pad
    r, buf = _renderer()
    r.tool_line("search_codebase", arg="foo", ok=True, seconds=0.0)
    r.tool_line("ls", ok=True, seconds=0.0)
    r.tool_line("ls")
    assert _plain(buf).splitlines() == ["  ▸ search_codebase foo  ✓  0.0s", "  ▸ ls  ✓  0.0s",
                                        "  ▸ ls"]


def test_prose_and_its_wrapped_continuations_sit_two_columns_in():
    r, buf = _renderer(width=50)
    r.assistant_text("<think>one two</think># Plan\n\nI'll read `story.md` first and then append "
                     "**Chapter II** with the incoming signal hook to the end.\n\n- one\n1. two")
    lines = [l.rstrip() for l in _plain(buf).splitlines()]
    assert lines[0] == "  ⊛ thought · 2 words" and lines[1] == ""
    body = [l for l in lines[2:] if l]
    assert body[0] == "  Plan"
    assert all(l.startswith("  ") and len(l) <= 50 for l in body), body
    assert len(body) >= 5, "the long sentence wraps — and every continuation keeps the indent"
    assert "    • one" in lines and "    1. two" in lines
    raw = buf.getvalue()
    assert "38;2;187;154;247m⊛ " in raw and "3;38;2;157;124;216mthought · 2 words" in raw
    assert "1;38;2;122;162;247mPlan" in raw                      # blue h1
    assert "1;38;2;224;175;104m  • " in raw                      # amber bullet
    assert "38;2;192;202;245mI'll read " in raw                  # INK prose
    assert "38;2;115;218;202;48;2;19;36;37mstory.md" in raw      # teal-on-chip inline code
    assert "1;38;2;226;232;240mChapter" in raw                   # STRONG bold


def test_markdown_palette_takes_optional_code_block_and_bullet_keys():
    pal = dict(_PAL, code="#111111 on #222222", code_block="#333333", bullet="#444444")
    raw = render_markdown("- a\n```\nx = 1\n```\n`y`", pal)
    spans = {raw.plain[s.start:s.end]: str(s.style) for s in raw.spans}
    assert spans["  x = 1\n"] == "#333333"          # fenced code: no chip background
    assert spans["y"] == "#111111 on #222222"       # inline code: the chip
    assert spans["  • "] == "#444444"
    # the legacy palette (no optional keys) still renders: both fall back
    raw = render_markdown("- a\n```\nx\n```", _PAL)
    spans = {raw.plain[s.start:s.end]: str(s.style) for s in raw.spans}
    assert spans["  • "] == _PAL["accent"] and spans["  x\n"] == _PAL["code"]


def test_bash_refused_is_an_indented_rose_badge():
    r, buf = _renderer()
    r.bash_refused("rm -rf build")
    assert _plain(buf).rstrip("\n") == "   bash refused   $ rm -rf build"
    raw = buf.getvalue()
    assert "1;38;2;11;13;20;48;2;247;118;142m bash refused " in raw
    assert "38;2;247;118;142m  $ rm -rf build" in raw


def test_banner_and_hint_in_option_c():
    r, buf = _renderer(width=120)
    r.banner(endpoint="http://127.0.0.1:8700/v1", family="unknown", native_tools=False,
             workspace="/srv/app")
    r.empty_state_hint()
    lines = _plain(buf).splitlines()
    assert lines[0] == "ᛝ◢◣ᛝ HOLO ARMY  ·  wavefront"
    assert lines[1] == ("qwen38-27b-vllm  ·  tools: text  ·  workspace: /srv/app  ·  "
                        "http://127.0.0.1:8700/v1"), "family=unknown is noise, not shown"
    assert lines[3] == "Ready — type what you want built and press Enter · /help for commands"
    raw = buf.getvalue()
    assert "1;38;2;122;162;247mᛝ◢◣ᛝ " in raw and "1;38;2;226;232;240mHOLO ARMY" in raw
    assert "38;2;224;175;104mwavefront" in raw and "1;38;2;224;175;104mtext" in raw
    assert "1;38;2;115;218;202m/srv/app" in raw and "1;38;2;224;175;104m/help" in raw


def test_the_prompt_stays_at_column_0_and_the_typed_goal_echoes_bold_white():
    r, buf = _renderer()
    r.prompt()
    raw = buf.getvalue()
    assert _plain(buf) == "\n◆ qwen38-27b-vllm › "
    assert "1;38;2;224;175;104m◆ " in raw and "1;38;2;224;175;104mqwen38-27b-vllm" in raw
    # the terminal echoes what the operator types: the prompt leaves bold white open for it …
    assert raw.endswith("\x1b[1;38;2;255;255;255m")
    # … and the very next thing the renderer draws closes it first.
    r.tool_line("ls", arg=".", ok=True)
    assert buf.getvalue()[len(raw):].startswith("\x1b[0m")
    r2_buf = io.StringIO()
    r2 = Renderer("m", console=Console(file=r2_buf, width=80))   # not a terminal: plain text only
    r2.prompt()
    assert "\x1b" not in r2_buf.getvalue()
    r3_buf = io.StringIO()   # NO_COLOR honoured: no colour is left open for the echo either
    r3 = Renderer("m", console=Console(file=r3_buf, force_terminal=True, no_color=True, width=80))
    r3.prompt()
    assert "38;2;255;255;255" not in r3_buf.getvalue()


def test_the_reference_demo_round_trips_through_every_observatory_parser():
    """The operator-approved Option C mockup (/home/user/cli_artifact), replayed through the REAL
    renderer at 80 columns: two turns, aligned read/write tools, a zero-arg call, a diff followed by
    indented prose, and a one-line + a multi-line finish."""
    from observatory import wavefront_code_history as code_h
    from observatory import wavefront_tool_call_history as tool_h
    from observatory import wavefront_transcript as wt
    r, buf = _renderer(width=80)
    r.banner(endpoint="http://127.0.0.1:8700/v1", family="unknown", native_tools=False,
             workspace="/tmp/scratchpad/wf_demo")
    r.empty_state_hint()
    r.prompt()
    r.console.print("tell a story")
    r.tool_line("ls", ok=True, seconds=0.0)
    r.tool_line("ls", arg="sessions", ok=True, seconds=0.0)
    r.tool_line("read_file", arg="sessions/9fedae03e4db/transcript.jsonl", ok=True, seconds=0.0)
    r.tool_line("write_file", arg="story.md", ok=True, seconds=0.0)
    r.finish('Told a story — **"The Lighthouse at the End of the Directory,"** about a keeper who '
             "tends a light no one seems to need, until one night something out in the dark "
             "answers — written to `story.md`.")
    r.turn_end("finish", 4, 41.7)
    r.prompt()
    r.console.print("add chapter two")
    r.assistant_text("<think>Read story.md and append chapter two</think>"
                     "I'll read `story.md` first and append **Chapter II — The Handshake**.")
    r.tool_line("read_file", arg="story.md", ok=True, seconds=0.0)
    r.tool_line("edit_file", arg="story.md", ok=True, seconds=0.1)
    r.diff("--- a/story.md\n+++ b/story.md\n@@ -12,2 +12,4 @@\n"
           " The beam swept across the silent sectors.\n"
           "-No signal had ever returned from the outer ring.\n"
           "+## Chapter II — The Handshake\n"
           "+At 03:14 UTC, a single carrier wave blinked back from the outer ring.\n")
    r.assistant_text("  Indented prose straight after the diff, not a context row.")
    r.finish("## Summary of updates\n- Replaced the closing line of Chapter I in `story.md`\n"
             "- Added **Chapter II — The Handshake** with the incoming signal hook")
    r.turn_end("finish", 2, 4.8)
    r.prompt()
    lines = _plain(buf).splitlines()

    assert all(len(l) <= 80 for l in lines)
    # Layout #2: only the banner, the hint and the ◆ prompt sit at column 0
    for l in lines:
        if l.strip() and not l.startswith(("ᛝ", "qwen38-27b-vllm  ·", "─", "Ready", "◆")):
            assert l.startswith("  "), l

    conv = wt.parse(lines, include_tools=False)
    blob = "\n".join(conv)
    users = [conv[i + 1] for i, l in enumerate(conv) if l == "❯ user"]
    assert users == ["tell a story", "add chapter two"], conv
    assert "Told a story — \"The Lighthouse at the End of the Directory,\" about a keeper" in blob
    assert "I'll read story.md first and append Chapter II — The Handshake." in blob
    assert "Indented prose straight after the diff, not a context row." in blob
    assert "Summary of updates" in blob and "• Added Chapter II — The Handshake" in blob
    for chrome in ("┊", "⊛", "✓ done", "HOLO ARMY", "Ready —", "8700", "carrier wave",
                   "family="):
        assert chrome not in blob, (chrome, conv)

    all_tab = wt.parse(lines, include_tools=True)
    notes = [l for l in all_tab if l.startswith("[tool:")]
    assert notes == ["[tool: ▸ ls  ✓  0.0s]", "[tool: ▸ ls sessions  ✓  0.0s]",
                     "[tool: ▸ read_file sessions/9fedae03e4db/transcript.jsonl  ✓  0.0s]",
                     "[tool: ▸ write_file story.md  ✓  0.0s]",
                     "[tool: ▸ read_file story.md  ✓  0.0s]",
                     "[tool: ▸ edit_file story.md  ✓  0.1s]"], notes

    assert tool_h.extract_tool_calls(lines) == [
        {"tool": "Ls", "target": "", "status": "ok"},
        {"tool": "Ls", "target": "sessions", "status": "ok"},
        {"tool": "Read", "target": "sessions/9fedae03e4db/transcript.jsonl", "status": "ok"},
        {"tool": "Write", "target": "story.md", "status": "ok"},
        {"tool": "Read", "target": "story.md", "status": "ok"},
        {"tool": "Edit", "target": "story.md", "status": "ok"},
    ]
    changes = code_h.extract_code_changes(lines)
    assert [(c["tool"], c["file_path"]) for c in changes] == [("Write", "story.md"),
                                                              ("Edit", "story.md")]
    assert changes[1]["diff"].splitlines() == [
        "--- a/story.md", "+++ b/story.md", "@@ -12,2 +12,4 @@",
        " The beam swept across the silent sectors.",
        "-No signal had ever returned from the outer ring.",
        "+## Chapter II — The Handshake",
        "+At 03:14 UTC, a single carrier wave blinked back from the outer ring."]
