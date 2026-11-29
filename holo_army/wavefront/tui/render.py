"""HA-0.10 — the minimal TUI: ~80% of the Claude-Code feel, cheaply (07 §6.7).

A thin `rich`-backed renderer that a wavefront pane drives over stdout (it's a normal PTY child — NL in,
rendered stream out). Restyled 2026-10-27 (header rule, cleaned + markdown-rendered replies, timed
tool lines, numbered diffs, a turn footer) and again 2026-10-30 (the Option C palette and Layout #2:
the turn drawn two columns in under the column-0 prompt) within the screen grammar listed below.
It does:

  * a **banner** showing the MODEL NAME (so the on-pane header and the observatory grid label agree —
    the label is the model name, never "wavefront"/"claude");
  * **streamed assistant text** (the model's prose for the turn);
  * **one line per tool** — ``▸ <tool> <arg>`` with a trailing ✓/✗ for ok/fail;
  * an **edit_file** result rendered as a **colorized unified diff** (green ``+`` / red ``-``); a gated
    ``bash`` rendered as a highlighted "approval needed" line.

Everything degrades gracefully without a TTY (rich writes plain text), so the same code path serves a
live pane, a captured screenshot, and a headless run.
"""
from __future__ import annotations

import atexit
import re
from typing import Iterable

from rich.console import Console
from rich.padding import Padding
from rich.text import Text

from .markup import clean_reply, render_markdown


# Risk class -> the glyph/style for the one-line tool log.
_TOOL_GLYPH = "▸"

# --- Option C palette (2026-10-30, Tokyo Night / observatory-native; truecolor, rich "#RRGGBB") ---
# Replaces the monochrome bone/gold v3 palette: each token is ONE semantic role, so prompts,
# thoughts, read tools, mutating tools, code and diffs separate at a glance.
VOID = "#0B0D14"        # terminal void; ink on the refused-bash badge
INK = "#C0CAF5"         # assistant prose, quote body
STRONG = "#E2E8F0"      # **bold**, HOLO ARMY wordmark, model headline, h3+ headings
USER_FG = "#FFFFFF"     # what the operator types after the prompt
PROMPT = "#E0AF68"      # ◆ <model> › prompt, wavefront subtitle, tools route, /help, list markers
BLUE = "#7AA2F7"        # horned mask, ▸ tool arrow, # / ## headings, quote bar
READ_VERB = "#7DCFFF"   # read/inspect tool names
WRITE_VERB = "#FF9E64"  # mutating / exec tool names
TEAL = "#73DACA"        # `code`, fenced code, mutated paths, workspace path
CODE_BG = "#132425"     # chip behind inline `code`
READ_ARG = "#6B7696"    # read-only tool arguments
PURPLE = "#BB9AF7"      # ⊛ thought/footer glyph, @@ hunk header
THOUGHT_FG = "#9D7CD8"  # the italic "thought · N words" note
GREEN = "#9ECE6A"       # tool ✓, ✓ done, diff `+`
ADD_BG = "#13241B"      # behind a diff `+` row
RED = "#F7768E"         # tool ✗, refused bash, stopped-turn ⊛, diff `-`
DEL_BG = "#28131B"      # behind a diff `-` row
DIFF_HDR = "#A9B1D6"    # --- a/ · +++ b/ file headers
DIM = "#565F89"         # rules, ┊ gutter + line numbers, context rows, timings, separators

# The horned-mask glyph for the wordmark line (matches the v3 logo: horns + eyes).
_MASK = "ᛝ◢◣ᛝ"

# Tools that only look: cyan verb, muted argument. Anything else mutates or executes: orange verb,
# teal argument (the path it changed / the command it ran).
_READ_TOOLS = frozenset({"ls", "read_file", "list_dir", "glob", "grep", "search", "find"})
# Verbs are padded to this width so consecutive tool arguments line up in one column.
_VERB_COL = 10

# Styling for the rendered reply (tui/markup.py): inline `code` is a chip, fenced code is not.
_PALETTE = {
    "ink": INK,
    "strong": STRONG,
    "accent": BLUE,
    "bullet": f"bold {PROMPT}",
    "code": f"{TEAL} on {CODE_BG}",
    "code_block": TEAL,
    "dim": DIM,
    "quote": INK,
}
# Everything the turn produces sits two columns in from the ◆ prompt (Layout #2).
_INDENT = "  "
# A long diff shows its head and a count — the pane is a log, not a code review.
_DIFF_MAX_LINES = 60
_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)")
# Bold white for the operator's typed text: the terminal echoes it, so the prompt leaves this SGR
# open and the next renderer output closes it.
_INPUT_SGR = "\x1b[1;38;2;255;255;255m"
_RESET_SGR = "\x1b[0m"

# ── Screen grammar the observatory parses (observatory/wavefront_transcript.py) ───────────────
# Everything below keeps these line shapes after strip() (Layout #2 indents all but the prompt,
# banner and hint by two columns; the parsers strip leading whitespace):
#   ᛝ… (banner opens) · model-info / "Ready —" (banner body) · ─── rules (always chrome)
#   ◆ <model> › <text>   the prompt / user turn (column 0)   ▸ <tool> <arg>   a tool call
#   ✓ done               the finish mark; the reply is drawn below it   ⊛ …   notes (chrome)
#   ┊ …                  a rendered diff line (chrome)


def _tilde(path: str) -> str:
    """Contract the home prefix to `~` for DISPLAY (the banner must not print the operator's
    username on screen/screenshots). Pure presentation — never used to resolve paths."""
    try:
        import os
        home = os.path.expanduser("~")
        if home and path.startswith(home):
            return "~" + path[len(home):]
    except Exception:
        pass
    return path


def _short_path(path: str, limit: int = 40) -> str:
    """``path`` if it is short, else ``…/<parent>/<leaf>`` — display only."""
    if len(path) <= limit:
        return path
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    return "…/" + "/".join(parts[-2:])


class Renderer:
    """Stateless-ish renderer over a single rich Console. One per pane."""

    def __init__(self, model_label: str, *, console: Console | None = None) -> None:
        self.model_label = model_label or "wavefront"
        self.console = console or Console(highlight=False, soft_wrap=False)
        self._last_prose = ""   # this turn's last reply prose — a finish repeating it is not redrawn
        self._input_open = False   # the prompt left the bold-white input SGR on
        self._atexit = False

    def _close_input(self) -> None:
        """End the operator's bold-white input echo before drawing anything else."""
        if self._input_open:
            self._input_open = False
            try:
                self.console.file.write(_RESET_SGR)
            except (OSError, ValueError):   # stdout already closed at interpreter exit
                pass

    def _reply(self, prose: str) -> None:
        """Rendered markdown, every row (wrapped continuations too) two columns in."""
        md = render_markdown(prose, _PALETTE, width=max(40, self.console.width - 4))
        self.console.print(Padding(md, (0, 0, 0, len(_INDENT)), expand=False))

    # -- header --------------------------------------------------------------------------------
    def banner(self, *, endpoint: str = "", family: str = "",
               native_tools: bool | None = None, workspace: str = "") -> None:
        """The on-pane header (Option C).

        Line 1 — the blue horned-mask glyph + ``HOLO ARMY`` wordmark · ``wavefront``.
        Line 2 — the MODEL NAME headline (matches the grid label) · ``tools: native|text`` ·
                 ``workspace: <cwd>`` · ``family=`` (only when known) · the endpoint.
        """
        self._close_input()
        mark = Text()
        mark.append(f"{_MASK} ", style=f"bold {BLUE}")
        mark.append("HOLO ARMY", style=f"bold {STRONG}")
        mark.append("  ·  ", style=DIM)
        mark.append("wavefront", style=PROMPT)
        self.console.print(mark)

        line = Text()
        line.append(self.model_label, style=f"bold {STRONG}")
        if native_tools is not None:
            line.append("  ·  tools: ", style=DIM)
            line.append("native" if native_tools else "text", style=f"bold {PROMPT}")
        if workspace:
            line.append("  ·  workspace: ", style=DIM)
            # Display-only home->~ contraction: the banner must not show the operator's username.
            # A long path is cut to its last two folders so the info line never wraps (a wrapped
            # tail is not a recognisable banner line to the observatory's Conversation parser).
            line.append(_short_path(_tilde(workspace)), style=f"bold {TEAL}")
        if family and family.strip().lower() not in ("unknown", "none"):
            line.append(f"  ·  family={family}", style=DIM)
        if endpoint:
            line.append(f"  ·  {endpoint}", style=DIM)
        # Cropped, never wrapped: a wrapped tail is not a banner line the observatory recognises.
        self.console.print(line, no_wrap=True, overflow="ellipsis")
        self._rule()

    def _rule(self) -> None:
        """A quiet full-width rule (the observatory treats any ───── line as chrome)."""
        self.console.print(Text("─" * max(20, min(self.console.width, 100)), style=DIM))

    # -- input affordance (POLISH_PLAN P1) -----------------------------------------------------
    def empty_state_hint(self) -> None:
        """A one-time, under-the-banner hint so a human knows the pane is waiting for a goal."""
        self._close_input()
        hint = Text()
        hint.append("Ready — type what you want built and press Enter · ", style=DIM)
        hint.append("/help", style=f"bold {PROMPT}")
        hint.append(" for commands", style=DIM)
        self.console.print(hint)

    def prompt(self) -> None:
        """The branded prompt line printed before each read / after each turn: ``◆ <model> ›``,
        at column 0 — everything the turn draws sits two columns in under it."""
        self._close_input()
        line = Text()
        line.append("◆ ", style=f"bold {PROMPT}")
        line.append(self.model_label, style=f"bold {PROMPT}")
        line.append(" › ", style=f"bold {PROMPT}")
        # A breath above every prompt, so each turn reads as its own block. end="" keeps the
        # cursor right after the prompt, on the same line.
        self._last_prose = ""
        self.console.print()
        self.console.print(line, end="")
        if (self.console.is_terminal and self.console.color_system is not None
                and not self.console.no_color):
            # The goal the operator types is echoed by the terminal in bold white.
            self.console.file.write(_INPUT_SGR)
            self.console.file.flush()
            self._input_open = True
            if not self._atexit:
                # /quit or EOF leaves no further output to close the SGR — don't hand the shell
                # a bold-white prompt.
                atexit.register(self._close_input)
                self._atexit = True

    def help(self, custom=None) -> None:
        """A short, on-brand command hint (full slash-command layer is P2 / HA-2.1).

        ``custom`` is the optional list of operator-defined commands (item 12); when present, each is
        listed as an invocable ``/<name>`` shortcut with its verbatim command line shown."""
        self._close_input()
        line = Text(_INDENT)
        line.append("commands: ", style=DIM)
        line.append("/help", style=f"bold {PROMPT}")
        line.append(" show this · ", style=DIM)
        line.append("/quit", style=f"bold {PROMPT}")
        line.append(" or ", style=DIM)
        line.append("/exit", style=f"bold {PROMPT}")
        line.append(" leave · anything else = a goal to build", style=DIM)
        self.console.print(line)
        if custom:
            self.console.print(Text(f"{_INDENT}operator commands:", style=DIM))
            for c in custom:
                row = Text()
                row.append(f"{_INDENT}  /{c.name}", style=f"bold {PROMPT}")
                row.append("  →  ", style=DIM)
                row.append(c.command, style=INK)
                self.console.print(row)

    def command_output(self, name: str, output: str) -> None:
        """Render the captured output of an operator custom command (``/<name>``)."""
        self._close_input()
        head = Text(_INDENT)
        head.append(f"{_TOOL_GLYPH} ", style=f"bold {BLUE}")
        head.append(f"/{name}", style=f"bold {PROMPT}")
        self.console.print(head)
        if output:
            self.console.print(Padding(Text(output, style="default"), (0, 0, 0, len(_INDENT)),
                                       expand=False))

    # -- streamed assistant text ---------------------------------------------------------------
    def assistant_text(self, text: str) -> None:
        """The model's prose for this step: tool markup and ``<think>`` removed (the tool already
        shows as its own ▸ line; reasoning shows as one ⊛ note), markdown drawn in the palette."""
        self._close_input()
        prose, thought_words = clean_reply(text)
        if thought_words:
            note = Text(_INDENT)
            note.append("⊛ ", style=PURPLE)
            note.append(f"thought · {thought_words} words", style=f"italic {THOUGHT_FG}")
            self.console.print(note)
        if prose:
            self._last_prose = prose
            self.console.print()
            self._reply(prose)

    # -- one line per tool ---------------------------------------------------------------------
    def tool_line(self, name: str, *, arg: str = "", ok: bool | None = None,
                  seconds: float | None = None) -> None:
        """``  ▸ <tool>     <arg>  ✓  0.4s`` — one line per call; verbs padded so args align."""
        self._close_input()
        is_read = name in _READ_TOOLS
        line = Text(_INDENT)
        line.append(f"{_TOOL_GLYPH} ", style=f"bold {BLUE}")
        verb = f"{name:<{_VERB_COL}}" if arg and len(name) <= _VERB_COL else name
        line.append(verb, style=f"bold {READ_VERB if is_read else WRITE_VERB}")
        if arg:
            line.append(f" {arg}", style=READ_ARG if is_read else f"bold {TEAL}")
        if ok is True:
            line.append("  ✓", style=f"bold {GREEN}")
        elif ok is False:
            line.append("  ✗", style=f"bold {RED}")
        if seconds is not None:
            line.append(f"  {seconds:.1f}s", style=DIM)
        self.console.print(line)

    def bash_refused(self, command: str) -> None:
        """A refused bash surfaced in the UI."""
        self._close_input()
        line = Text(_INDENT)
        line.append(" bash refused ", style=f"bold {VOID} on {RED}")
        line.append(f"  $ {command}", style=RED)
        self.console.print(line)

    # -- colorized inline diff -----------------------------------------------------------------
    def diff(self, unified: str) -> None:
        """A unified diff under its tool line: a ``┊`` gutter, the line number each row lands on,
        green additions and rose deletions on a faint tint. Long diffs show their head + a count."""
        if not unified:
            return
        self._close_input()
        gutter = f"{_INDENT}┊ "
        out = Text()
        old = new = 0
        shown = 0
        in_hunk = False   # ---/+++ are file headers only BEFORE the first hunk; inside one, a
                          # removed "-- comment" line also starts with "---"
        lines = unified.splitlines()
        for i, raw in enumerate(lines):
            if shown >= _DIFF_MAX_LINES:
                out.append(f"{gutter}… {len(lines) - i} more lines\n", style=DIM)
                break
            shown += 1
            if not in_hunk and (raw.startswith("+++") or raw.startswith("---")):
                out.append(gutter, style=DIM)
                out.append(raw + "\n", style=f"bold {DIFF_HDR}")
                continue
            m = _HUNK.match(raw)
            if m:
                in_hunk = True
                old, new = int(m.group(1)), int(m.group(2))
                out.append(gutter, style=DIM)
                out.append(raw + "\n", style=PURPLE)
                continue
            if raw.startswith("+"):
                out.append(f"{gutter}{new:>4} ", style=DIM)
                out.append(raw + "\n", style=f"{GREEN} on {ADD_BG}")
                new += 1
            elif raw.startswith("-"):
                out.append(f"{gutter}{old:>4} ", style=DIM)
                out.append(raw + "\n", style=f"{RED} on {DEL_BG}")
                old += 1
            else:
                out.append(f"{gutter}{new:>4} ", style=DIM)
                out.append(raw + "\n", style=DIM)
                old += 1
                new += 1
        # Cropped, never wrapped: a wrapped row's tail has no ┊ and would read as prose.
        self.console.print(out, end="", no_wrap=True, overflow="ellipsis")

    def diffs(self, items: Iterable[tuple[str, str]]) -> None:
        for _path, unified in items:
            self.diff(unified)

    def finish(self, message: str) -> None:
        """``  ✓ done`` on its own line, the finish message — the turn's reply, which the
        observatory reads as one — drawn as indented markdown below it. Never inline on the mark:
        a long one-liner wrapped from column 8 back to column 0."""
        self._close_input()
        prose, _ = clean_reply(message or "")
        if prose and prose == self._last_prose:
            prose = ""   # the reply is already on screen just above — don't print it twice
        self.console.print(Text(f"{_INDENT}✓ done", style=f"bold {GREEN}"))
        if prose:
            self._reply(prose)

    def turn_end(self, stop_reason: str, steps: int, seconds: float) -> None:
        """One quiet ``⊛`` line closing the turn: how it ended, steps, wall time."""
        self._close_input()
        self._last_prose = ""
        how = {"finish": "done", "no_action": "answered"}.get(stop_reason, f"stopped: {stop_reason}")
        line = Text(_INDENT)
        line.append("⊛ ", style=PURPLE if stop_reason in ("finish", "no_action") else RED)
        line.append(f"{how} · {steps} step{'s' if steps != 1 else ''} · {seconds:.1f}s", style=DIM)
        self.console.print(line)
