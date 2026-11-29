"""grok_transcript.py — build a conversation transcript from a Grok Build CLI PTY capture.

xAI's ``grok`` CLI paints a full-screen TUI. A captured screen looks like::

       rename/wavefront-holo_terminal ~/…/sandbox          │ 20K / 512K │   <- header + context meter
         ❯ test say hi testing this terminal                    11:28 AM    <- a submitted USER turn
         ◆ user_prompt_submit  [hooks: 2]                                   <- hook / status marker
         ◆ Thought for 0.8s                                                 <- thinking indicator
         Hi! Terminal is responsive and ready. 👋                11:28 AM    <- ASSISTANT prose
         What would you like to work on?                                    <- ASSISTANT prose
         ◆ stop  [hooks: 2]                                                 <- hook / status marker
         Turn completed in 2.5s.                                            <- turn footer
      ╭───╮  │ ❯ │  ╰── Grok Build · always-approve ─╯                      <- live input box + footer
      Shift+Tab:mode  │  Ctrl+x:shortcuts                                   <- shortcut bar

This parser turns that into the SAME role-marker line stream ``pty_transcript.parse`` emits
(consumed by ``parseTranscriptLines()`` in the browser)::

    ❯ user
    <text>

    ● assistant
    <prose lines>
    [tool: …]        only when include_tools=True

so the Conversation view renders Grok exactly like the other agents — only the chrome (the
header/context-meter, the ``◆`` hook/status markers, ``Turn completed``, the live input box,
the footer / shortcut bar, and trailing right-aligned timestamps) is dropped. It is the
deliberate sibling of ``pty_transcript.py``: Grok's TUI uses glyphs (``◆``, the context meter,
its own input box) that don't fit the shared Claude/Codex/Hermes/Wavefront parser, so it gets
its own clean module. Pure parser, stdlib only, no I/O — safe in the read-only observatory/.
"""
import re
from typing import List

from . import screen_dewrap

# A submitted user turn: "❯ <text>" — the leading prompt glyph + the typed message. ONLY the
# real grok prompt glyph ❯ (U+276F); plain ASCII ">" is deliberately excluded so a markdown
# blockquote in an assistant reply ("> quoted text") isn't misread as a user turn.
_USER_RE = re.compile(r'^❯\s+(\S.*)')
# Grok status / hook markers: "◆ user_prompt_submit  [hooks: 2]", "◆ Thought for 0.8s", "◆ stop …".
_HOOK_RE = re.compile(r'^◆\s+(.*)')
# Grok hook-EXECUTION telemetry, printed WITHOUT the ◆ glyph between the user turn and the reply:
# "pre_tool_use ✓ global/settings:pre_tool_use[0].hooks[0] (47ms) post_tool_use ✓ …(48ms)".
# Live 2026-07-19 also paints ``global/imported-from-claude:pre_tool_use[0].hooks[0]`` — the
# signature is ``global/<source>:<event>[n].hooks[m]``, not only the settings path.
_HOOK_STATUS_RE = re.compile(r'global/[\w.-]+:\S+\.hooks\[\d+\]')
# When that telemetry collapses/wraps, grok leaves the bare hook-lifecycle event NAME on its own
# line ("pre_tool_use" / "post_tool_use" …). Only the underscore_names are matched here — they can
# never be normal reply prose — so a line that is exactly one (optionally + a ✓/✗ status tail) is
# chrome. (Single-word events like "stop"/"notification" stay handled by the ◆/global-settings
# forms, so an ordinary reply that just says "stop" is never eaten.)
_HOOK_EVENT_LINE_RE = re.compile(
    r'^(?:pre_tool_use|post_tool_use|user_prompt_submit|subagent_stop|'
    r'session_start|session_end|pre_compact)(?:\s+[✓✗✔×].*)?$'
)
# Turn footer — at line start ("Turn completed in 10s." / live "Worked for 17s.") AND embedded,
# since grok's status bar can repaint OVER the reply mid-capture
# ("20mTurn completed in 10s. imitate tool calls … Running …"). Such a merged line is a transient
# mid-repaint artifact; the clean reply is captured separately, so dropping the whole merged line
# is safe (and keeps stored turns consistent so dedup works). Live grok 0.2.x paints
# "Worked for Xs." (seen 2026-07-19 probe); older fixtures still say "Turn completed in".
#
# The elapsed figure is a COMPOUND duration once a turn runs past a minute: grok paints
# "Worked for 1m33s." (and "1h2m3s" beyond an hour), not just "93s". A seconds-only pattern
# ("[\d.]+\s*s") therefore never matched the footer of a LONG turn, so the completion gate below
# never fired and `parse(require_complete=True)` dropped the whole reply — validation nro 7
# (run 2026-07-26_0002) lost the protocol's story turn AND the tool-sweep turn exactly this way
# (live pane 45119faee24c: "Worked for 1m33s." on screen, zero assistant sections stored). One
# duration pattern now serves all three footer rules.
_DURATION = r'(?:\d+(?:\.\d+)?\s*[hms])+'
_TURN_DONE_RE = re.compile(r'^(?:Turn completed in|Worked for)\b', re.IGNORECASE)
_TURN_DONE_EMBED_RE = re.compile(
    r'(?:Turn completed in|Worked for)\s+' + _DURATION, re.IGNORECASE
)
# CLEAN footer only (whole line is the footer). Used by the completion gate so a mid-repaint
# line like "e└ms.Worked for 26s." or "─────Worked for 1.7s.─────" drops as chrome but does NOT
# mark a corrupted assistant body complete (live 2026-07-19_0011 rework #1).
_TURN_DONE_CLEAN_RE = re.compile(
    r'^(?:Turn completed in|Worked for)\s+' + _DURATION +
    r'\.?(?:\s+stop\s+\[hooks:\s*\d+\])?\s*$',
    re.IGNORECASE,
)
# Grok's lone elapsed-time status token ("6h" / "20m" / "9m" / "45s"), painted by the status bar.
_ELAPSED_RE = re.compile(r'^\d+[hmsd]$')
# Context meter, which only the header line carries ("… │ 20K / 512K │" or "… │ 458 / 200K │").
# The USED figure may render without a K suffix when small (458, not 458K), so the first K is
# optional; the TOTAL is always K-suffixed. This whole header line (powerline branch + cwd + meter)
# is chrome, so matching the meter anywhere on it drops the line.
_METER_RE = re.compile(r'\d+\s*K?\s*/\s*\d+\s*K\b')
# Grok's keybind/shortcut bars: "Shift+Tab:mode │ Ctrl+x:shortcuts" AND the selection-mode bar
# "Esc:unselect │ Tab:scrollback │ Shift+x:dismiss". Structural: ≥2 "<Key>:<action>" segments where
# Key is a real modifier/navigation key, joined by the box-drawing │ (or an ASCII pipe). Real prose
# never strings ≥2 keybind tokens with │ separators, so this can't eat a reply.
_KEYBIND_BAR_RE = re.compile(
    r'^(?:\s*(?:Esc|Tab|Shift|Ctrl|Alt|Enter|Return|Space|Del|Backspace|PgUp|PgDn|'
    r'Home|End|Up|Down|Left|Right|[↑↓←→])(?:\+\w+)?:\S+\s*(?:│|\|)?\s*){2,}$'
)
# A line that begins with box-drawing chrome — the live input box and its borders.
_FRAMED_RE = re.compile(r'^[│┃╭╮╰╯├┤┬┴┼]')
_BORDER_ONLY_RE = re.compile(r'^[╭╮╰╯│┃├┤┬┴┼─━╌╍┄┅┈┉┊┋\s]+$')
# Footer / shortcut bar.
_FOOTER_RE = re.compile(r'Grok Build|always-approve|Shift\+Tab|Ctrl\+x|:mode\b|:shortcuts\b',
                        re.IGNORECASE)
# A bare / empty input prompt ("❯" with nothing typed).
_EMPTY_PROMPT_RE = re.compile(r'^[❯＞>‡\s]*$')
# Trailing RIGHT-ALIGNED clock ("…<big gap>11:28 AM"): grok right-aligns it to the far edge, so
# it's always preceded by a wide gap. Require ≥4 spaces so an ordinary prose line that merely
# ends in a time ("the meeting is at 9:00 AM") keeps it — only the aligned chrome is dropped.
_TS_RE = re.compile(r'\s{4,}\d{1,2}:\d{2}(?:\s*[AaPp][Mm])?\s*$')
# Grok's right-edge GUTTER COUNTER, in its ride-along form: the 1-4 digit counter painted in the
# far-right column of a row that ALSO carries text, so it lands as "<text><wide gap><digits>"
# ("was that story fun to write? one short line only" + 330 spaces + "8"). `_GUTTER_DIGIT_RE`
# only catches the counter when its row is otherwise empty. Same discipline as the clock above —
# a ≥6-space gap means a right-aligned column, not prose that happens to end in a number.
_GUTTER_COL_RE = re.compile(r'\s{6,}\d{1,4}\s*$')
# Leaked ANSI/CSI artifacts pyte may not consume. Grok also leaks BARE CSI sequences whose ESC byte
# was dropped, so the body survives as plain text: 24-bit SGR colour ("[38;2;200;200;200;48;2;20…m"),
# a lone SGR reset ("[59m"), private-mode toggles ("[?2026l"), and erase ops ("[2K"/"[J"). Strip the
# ESC-prefixed form AND the bare "[<params><final>" form for the SGR/mode/erase finals that leak.
_ESC_ARTIFACT_RE = re.compile(
    r'\x1b\[[\d;?]*[A-Za-z]'        # ESC [ … <letter>
    r'|\^\[\[[\d;]+[A-Za-z]'        # caret-escaped ^[[ … <letter>
    r'|\[[\d;?]{1,}[mhlKJHf]'       # BARE CSI (no ESC): SGR colour/reset, ?mode, erase, CURSOR POSITION
)
# The cursor-position escape can leak with BOTH the ESC and the '[' eaten, so only "<row>H" /
# "<row>f" survives — glued straight onto the text it was meant to position (live 2026-07-26:
# "6HTomas would find fingerprints…" stored as the head of an assistant turn; the operator's
# 2026-07-24 capture leaked the '['-bearing form "[35;105H8  ┆  │ vault_lint_status │ …").
# Anchored at line start and only before an UPPERCASE letter / opening quote — the shape a
# repositioned sentence starts with, never "2hz" or an ordinary lowercase word.
_CURSOR_GLUED_RE = re.compile(r'^\d{1,3};\d{1,3}[Hf]|^\d{1,3}[Hf](?=[A-Z“”"‘’\'])')
# Grok paints a vertical scrollbar / usage column of block glyphs (█ ░ ▒ ▓) down the screen's
# RIGHT edge. Strip that trailing column from every line so it never leaks into prose (or turns
# an otherwise-blank line into a fake "█" content line that reflows into "███████").
_SCROLLBAR_RE = re.compile(r'(?:\s*[█░▒▓⠀-⣿])+\s*$')   # + braille (grok decorates the right edge with ⠀⢀⠄ too)
# The same column does NOT always land at the right edge: a re-wrap (a resize, a synchronized
# repaint) moves it, and it then prefixes the prose it collides with — live 2026-07-26 the
# worm-game turn was stored as "█Done — small worm game is in worm.py." / "█./venv/bin/python …"
# (pane 3705d2cd2d4c). The block glyphs are grok's scrollbar/usage column wherever they appear
# and are never reply text, so they are removed outright (braille stays with the rules above,
# which need to see a spinner row as a whole line).
_BLOCK_GLYPH_RE = re.compile(r'[█░▒▓]')
# U+FFFD is the decoder's marker for a byte sequence it could not read — grok's wide box /
# braille glyphs get split across a read often enough that a capture row can be nothing but
# two of them (live 2026-07-26: an assistant turn stored with '\ufffd\ufffd' as its first
# line, pane 005f7630c557). It is never content, in prose or anywhere else.
_REPLACEMENT_RE = re.compile('\ufffd+')
# Grok redraw artifacts that land on their OWN line: the synchronized-update private-mode escape
# remnant ("2026l" / "026l" / "?2026h", left when a split \x1b[?2026l isn't fully consumed), and a
# lone right-edge GUTTER digit ("7" / "8" — grok paints a 1-column counter down the right edge that,
# on a row with no text, renders as a bare digit). Both are chrome, never reply prose.
_SYNC_REMNANT_RE = re.compile(r'^\??\d*026[hl]$')
_GUTTER_DIGIT_RE = re.compile(r'^\d{1,4}$')   # gutter/line-number counter leaks as a bare 1-4 digit line (105/200 — audit 2026-06-28)
# Grok's STARTUP banner / header chrome (appears before the first real turn, and the header repaints
# each turn): the powerline branch/path line (" master ~/…", with OR without the "│ 458/200K │"
# meter), the version tag "[stable]", and the startup tips ("Tip: Press Ctrl-W …"). The powerline
# glyph is a private-use codepoint (U+E0A0–E0D7) that never appears in prose; the version tag is
# bracket-wrapped; the tip is anchored to its imperative verb so an ordinary reply isn't touched.
_POWERLINE_RE = re.compile(r'[-]')
_VERSION_TAG_RE = re.compile(r'^\[(?:stable|beta|dev|preview|nightly|rc\d*)\]$', re.IGNORECASE)
_GROK_TIP_RE = re.compile(r'^Tip:\s+(?:Press|Use|Run|Try|Type|Hit|Ctrl|Shift|Tab|Esc)\b', re.IGNORECASE)
# Grok's startup MENU items — a label with a right-aligned keybind ("New worktree        ctrl+w").
# Structural: ≥2 spaces then a modifier/key chord at end of line; real prose doesn't column-align a
# trailing keybind (an inline "press ctrl+w" keeps a single space, so it survives).
_MENU_HINT_RE = re.compile(r'\S\s{2,}(?:ctrl|shift|alt|cmd|esc|tab|enter|return)(?:[+\-]\w+)?$', re.IGNORECASE)
# Grok's STARTUP welcome screen: the bare menu labels (New worktree / Resume session / Changelog /
# Quit, when their keybind column wraps away), the "Composer X.Y is here!" version announcement, and
# the wrapped "worktree." tail of the Ctrl-W tip. Whole-line anchored — a real reply is never just
# "Changelog" or "Quit", so prose like "Changelog updated for v2" survives.
_STARTUP_MENU_RE = re.compile(r'^(?:New worktree|Resume session|Changelog|Quit|worktree\.?)$', re.IGNORECASE)
_COMPOSER_RE = re.compile(r'^Composer\s+[\d.]+\s+is\s+here!', re.IGNORECASE)
# Grok renders a written file's content as NUMBERED preview rows ("1  hi", "2  def f():") inside the
# reply. That's CODE — captured separately into code_history — so it must not bloat the chat
# Conversation; its varying presence across Grok's flicker-captures is a top source of un-dedupable
# turns (drop it and the clean "Created x" replies become byte-identical and collapse). A line number
# + ≥2 spaces + content; a markdown list ("1. point") uses a dot after the number, so it is untouched.
# Optional box edge (live write box prefixes each preview row with │).
_NUM_PREVIEW_RE = re.compile(r'^(?:[│┃]\s*)?\d+\s{2,}\S')
# A line that is ONLY a clock ("11:18 PM"): grok's right-aligned turn timestamp, left stranded on its
# own line when the reply above it wraps away (the inline _TS_RE only strips a clock that trails real
# text). A real reply is never just a bare clock, so dropping the whole line is safe.
_BARE_TS_RE = re.compile(r'^\d{1,2}:\d{2}\s*[AaPp][Mm]$')
# Grok FLICKER POLLUTION (audit 2026-06-28 — grok's chat had ballooned to 1148 lines, the reply repeated
# 64×). Its synchronized-update repaints leak a stream of mangled chrome the base rules miss; each is
# unmistakable and never real reply prose. Stripping them all makes the clean reply lines byte-identical
# across captures, so the existing turn-dedup finally collapses the repeats.
#   * leaked 24-bit SGR colour whose ESC + '[' were BOTH dropped, leaving bare "<n>;<n>;<n>…m" — it
#     prefixes colour-coded CODE fragments / hook-event names; drop the whole line (the clean reply is
#     captured WITHOUT colour, so it survives).
#   * the tool-call telemetry tag "[hooks: N]" that rides Read/Search tool lines.
#   * grok's collapse / gutter glyphs ◈ and ❙ ("❙ ◈ 1 more").
#   * a row that STARTS with a braille glyph — grok's "⠧ Waiting… 0.3s" spinner / braille decoration.
#   * a flicker-mangled "◆ Thought for 0.8s" that lost its ◆ and split mid-word ("Thoug t for 0.8s").
#   * a flicker-mangled "Ctrl+. shortcuts" footer tail (". shortcuts" / ".  hortcuts").
_SGR_FRAG_RE = re.compile(r'(?:\d{1,3};){2,}\d{1,3}m')
_HOOKS_TAG_RE = re.compile(r'\[hooks\b')
_COLLAPSE_GLYPH_RE = re.compile(r'[◈❙]')
_SPINNER_RE = re.compile(r'^\s*[⠀-⣿]')
_MANGLED_THOUGHT_RE = re.compile(r'^Thou.{0,3}t\b.*\bfor\s+[\d.]+\s*s\s*$')
# Live repaint: "t p  ◆ Thought for 0.0s" / "─ ───◆oThought for 0.0s───" — ◆/Thought not at column 0.
_THOUGHT_ANYWHERE_RE = re.compile(r"Thought for\s+[\d.]+\s*s\b", re.IGNORECASE)
_FOOTER_FRAG_RE = re.compile(r'^[\s.]*s?hortcuts\s*$')
# Version / startup shards left after a repaint ate the surrounding box ("stable]", "[stable").
_VERSION_SHARD_RE = re.compile(r"^\[?stable\]?$", re.IGNORECASE)
# Hidden-file tip bleed from the startup screen.
_HIDDEN_TIP_RE = re.compile(r"hidden or ignored files", re.IGNORECASE)
# grok's "Update: v0.2.72 available — press ctrl+u to restart" upgrade banner, and a leaked cursor-
# position escape ("[3H" with the '[' dropped → "3H") that prefixes a colour-stripped CODE-preview row.
_UPDATE_NOTICE_RE = re.compile(r'^Update:\s.*\bavailable\b', re.IGNORECASE)
_CURSOR_FRAG_RE = re.compile(r'^\d{1,3}[Hf]\s{2,}\S')
# Live 2026-07-19 probe: repaint frames leak box-drawing runs mixed with text
# ("─ ───◆oThought for 0.0s────…", "trl+s … │ …", "+q … ╰────"), mangled keybind tails
# ("trl+s", "trl+q", "+q"), waiting/status spinners without a leading braille glyph, and
# single-letter / near-empty gutter fragments left when a wide TUI is captured mid-repaint.
# Structure-matched: a real reply is never a lone keybind shard, never mostly box-drawing, and
# never a line whose non-space content is a single letter (or two) stranded by a column glitch.
_BOX_RUN_RE = re.compile(r"[─━═╭╮╰╯┌┐└┘├┤┬┴┼│┃]{5,}")
_MANGLED_KEYBIND_RE = re.compile(
    r"^(?:trl\+[a-z]|[+][qes]|Ctrl\+[a-z]|x\s*shortcuts)\b", re.IGNORECASE
)
_WAITING_RE = re.compile(
    r"(?:Waiting for response|Responding|Thinking|Build anything)\b", re.IGNORECASE
)
_LONE_SHARD_RE = re.compile(r"^[A-Za-z0-9]{1,2}$")
# Lone ◆ / decimal meter shards / "M 0" status crumbs left by mid-repaint captures.
_LONE_DIAMOND_RE = re.compile(r"^◆$")
_DECIMAL_SHARD_RE = re.compile(r"^\d+\.\d{1,3}$")
_STATUS_CRUMB_RE = re.compile(r"^[A-Z]\s+\d+$")
# Grok renders its executed-tool LEDGER as a box-drawing table ("│ web_search │ ✅ │ 200 OK … │").
# That table belongs to the TOOL-CALL store (grok_tool_call_history parses it) and is never chat
# prose — but it only reaches `_FRAMED_RE` when the row starts at column 0. A repaint that
# prefixes the row (a leaked cursor escape + the gutter counter + the ┆ column) left it stored
# verbatim as an assistant "turn" (operator capture 2026-07-24, chat_20260724_205412_429d4c13.md
# section 20:58:10). Structure-anchored: two cell separators on one line IS a table row, wherever
# on the line it starts. `┆`/`┊` are grok's dotted gutter column, likewise never prose.
_TABLE_ROW_RE = re.compile(r'│[^│]*│[^│]*│')
_GUTTER_BAR_RE = re.compile(r'[┆┊]')
# Grok's inline MEDIA affordance, painted when an image/video tool returns: the artifact's path
# inside grok's own session store, then a right-aligned "[Open Image]" / "[Open Video]" button
# label. Both are tool OUTPUT chrome, never reply prose (live 2026-07-26, the step-5 sweep).
# Anchored on the CLI's private session directory and on the whole-line button label.
# The terminal WINDOW TITLE, leaking as a text row when its OSC wrapper is eaten: grok sets
# the title to a truncated conversation summary suffixed with the app name (live 2026-07-26:
# 'Session - grok' and 'er Says Hi Starting Conversation Sessi… - grok' both opened stored
# assistant sections). Whole-line anchored on that suffix — a reply does not end ' - grok'.
_TITLE_BLEED_RE = re.compile(r'^.{0,120}\s-\s[Gg]rok\s*$')
_MEDIA_PATH_RE = re.compile(r'^/\S*/\.grok/sessions/\S+$')
_MEDIA_OPEN_RE = re.compile(r'^\[Open\s+(?:Image|Video|File)\]$', re.IGNORECASE)
# A line whose printable payload is tiny relative to its width is a repaint gutter, not prose
# (e.g. "model" + 100 spaces + "picker." from the startup menu bleed).
_SPARSE_LINE_RE = re.compile(r"\S")


def _strip_ts(text: str) -> str:
    """Drop grok's RIGHT-EDGE columns from a text row: the aligned turn clock and the gutter
    counter. Both are painted at the far edge behind a wide gap, so the row's prose is
    everything left of it."""
    return _GUTTER_COL_RE.sub("", _TS_RE.sub("", text)).rstrip()


def _is_sparse_gutter(stripped: str) -> bool:
    """True when non-space chars are few and separated by huge gaps — a repaint gutter, not prose."""
    if len(stripped) < 40:
        return False
    payload = "".join(stripped.split())
    if len(payload) > 24:
        return False
    # At least one run of 8+ spaces (column gap) AND a short total payload.
    return bool(re.search(r"\s{8,}", stripped))


def _is_chrome(stripped: str) -> bool:
    """True for any non-conversation Grok TUI line (header, input box, footer, separators)."""
    return (
        _METER_RE.search(stripped) is not None        # header context meter
        or _FRAMED_RE.match(stripped) is not None      # input-box framed lines
        or _BORDER_ONLY_RE.match(stripped) is not None  # pure box-drawing
        or _FOOTER_RE.search(stripped) is not None      # Grok Build · always-approve / shortcuts
        or _KEYBIND_BAR_RE.match(stripped) is not None  # Esc:unselect │ Tab:scrollback │ …
        or _HOOK_STATUS_RE.search(stripped) is not None  # pre_tool_use ✓ global/settings:…hooks[0] (47ms)
        or _HOOK_EVENT_LINE_RE.match(stripped) is not None  # bare collapsed "pre_tool_use" / "post_tool_use"
        or _SYNC_REMNANT_RE.match(stripped) is not None  # 2026l / 026l synchronized-update remnant
        or _GUTTER_DIGIT_RE.match(stripped) is not None  # lone right-edge gutter digit 7 / 8
        or _POWERLINE_RE.search(stripped) is not None   #  master ~/… branch/path header (any meter state)
        or _VERSION_TAG_RE.match(stripped) is not None  # [stable] version tag
        or _GROK_TIP_RE.match(stripped) is not None     # Tip: Press Ctrl-W … startup hint
        or _TURN_DONE_RE.match(stripped) is not None    # Turn completed in Xs. / Worked for Xs.
        or _TURN_DONE_EMBED_RE.search(stripped) is not None  # 20mTurn completed in 10s. … (repaint overlay)
        or _ELAPSED_RE.match(stripped) is not None      # lone elapsed-time token 6h / 20m / 9m
        or _MENU_HINT_RE.search(stripped) is not None   # New worktree        ctrl+w (startup menu item)
        or _STARTUP_MENU_RE.match(stripped) is not None  # bare New worktree / Resume session / Changelog / Quit
        or _COMPOSER_RE.match(stripped) is not None     # Composer 2.5 is here! version banner
        or _NUM_PREVIEW_RE.match(stripped) is not None  # "1  hi" numbered file-content preview (code)
        or _BARE_TS_RE.match(stripped) is not None      # lone "11:18 PM" stranded turn timestamp
        or _SGR_FRAG_RE.search(stripped) is not None    # leaked 24-bit SGR colour (code/hook fragment)
        or _HOOKS_TAG_RE.search(stripped) is not None   # [hooks: N] tool-call telemetry tag
        or _COLLAPSE_GLYPH_RE.search(stripped) is not None  # ◈ / ❙ collapse + gutter glyphs
        or _SPINNER_RE.match(stripped) is not None      # ⠧ Waiting… braille spinner / decoration
        or _MANGLED_THOUGHT_RE.match(stripped) is not None  # flicker-mangled "Thoug t for 0.8s"
        or _THOUGHT_ANYWHERE_RE.search(stripped) is not None  # "t p  ◆ Thought for 0.0s" mid-line
        or _FOOTER_FRAG_RE.match(stripped) is not None  # mangled "Ctrl+. shortcuts" footer tail
        or _UPDATE_NOTICE_RE.match(stripped) is not None  # "Update: vX available — press ctrl+u …" banner
        or _CURSOR_FRAG_RE.match(stripped) is not None  # leaked "3H  <code>" cursor-escape + code preview
        or _BOX_RUN_RE.search(stripped) is not None     # box-drawing run mixed into a repaint line
        or _TABLE_ROW_RE.search(stripped) is not None   # │ tool │ ✅ │ result │ ledger row (tool-call store's)
        or _GUTTER_BAR_RE.search(stripped) is not None  # ┆ / ┊ dotted gutter column
        or _TITLE_BLEED_RE.match(stripped) is not None  # 'Session - grok' window-title bleed
        or _MEDIA_PATH_RE.match(stripped) is not None   # ~/.grok/sessions/…/images/1.jpg artifact path
        or _MEDIA_OPEN_RE.match(stripped) is not None   # [Open Image] / [Open Video] affordance
        or _MANGLED_KEYBIND_RE.match(stripped) is not None  # trl+s / +q / x shortcuts shards
        or _WAITING_RE.search(stripped) is not None     # Waiting for response / Build anything
        or _LONE_SHARD_RE.match(stripped) is not None   # single-letter gutter shard
        or _LONE_DIAMOND_RE.match(stripped) is not None  # bare ◆
        or _DECIMAL_SHARD_RE.match(stripped) is not None  # "4.4" meter crumb
        or _STATUS_CRUMB_RE.match(stripped) is not None  # "M 0" status crumb
        or _VERSION_SHARD_RE.match(stripped) is not None  # bare "stable]" shard
        or _HIDDEN_TIP_RE.search(stripped) is not None  # startup "hidden or ignored files" tip
        or _is_sparse_gutter(stripped)                  # "model" + 100 spaces + "picker."
    )


def _wrap_barrier(line: str) -> bool:
    """Chrome barrier for the shared screen de-wrap: anything grok treats as chrome (its big flicker
    filter), plus the `❯ user` marker — never merged into a wrapped prose line, never a full prose
    row, so the flicker junk can't get glued into a reply."""
    s = line.strip()
    return _is_chrome(s) or bool(_USER_RE.match(s))


def parse(lines: List[str], include_tools: bool = True, require_complete: bool = True) -> List[str]:
    """Convert a Grok PTY capture into the transcript marker-line format.

    ``include_tools=False`` (Conversation tab) → user + assistant prose only.
    ``include_tools=True``  (All tab) → also surface the ``◆`` hook/status markers as
    ``[tool: …]`` notes. Returns a flat list of strings for ``parseTranscriptLines()``.

    By default only assistant turns closed by a clean ``Worked for`` / ``Turn completed in``
    footer are emitted. Inline Grok repaints a growing reply across several archive sweeps;
    storing those unfinished bodies produced multiple durable prefixes and captured corrupted
    mid-repaint frames. Callers that intentionally need the visible partial turn (for example a
    diagnostic recording) may pass ``require_complete=False``.

    MEASURED, validation nro 7 rework #1 — why this gate stays, and what it costs. The cost is
    real: grok's sweep is fed the VISIBLE SCREEN only, so a reply longer than the viewport has
    scrolled its own opening away by the time the footer lands, and the turn is first stored at
    that moment — the section can only begin mid-reply. Emitting the streaming block instead was
    tried live on a 122x43 pane (the board geometry) and is WORSE: consecutive 8-second sweeps see
    windows of ~1,000 characters of prose while the stream advances ~1,200, so the windows do not
    overlap, neither the growth guard nor the tail-overlap merge can chain them, and ONE story
    landed as TEN separate sections (pane b4a23bd51947, 11:40:04→11:41:25, kept as
    train_runs/2026-07-26_0002/rework1_evidence/streaming_exemption_duplicate_storm.md). Duplicate
    turns are the failure this whole series exists to prevent, so the truncation is the better
    trade until the FEED changes — a turn that never fully fits one capture cannot be assembled
    from captures. That is a ``runtime/loops.py`` question (shared code, off-limits to a per-CLI
    card), and grok's ring is no help: 2 MB of it holds ZERO newlines and ZERO carriage returns —
    it repaints by cursor address, so the scrolled rows were never expressed as history at all.
    """
    out: List[str] = []
    role = None            # "user" | "assistant" | None
    buf: List[str] = []
    last_user = ""         # the most recent submitted user text — to drop grok's wrapped prompt-echo
    asst_complete = False

    def flush():
        nonlocal role, buf, asst_complete
        if role == "assistant" and require_complete and not asst_complete:
            role, buf, asst_complete = None, [], False
            return
        if role:
            while buf and not buf[-1].strip():
                buf.pop()
            if buf:
                out.append("❯ user" if role == "user" else "● assistant")
                out.extend(buf)
                out.append("")
        role = None
        buf = []
        asst_complete = False

    # Strip the invisible artifacts and the right-edge scrollbar column BEFORE the shared
    # de-wrap, not after. The de-wrap decides "this row was packed to the grid edge, so the next
    # row continues it" from the row's own width and last character — and grok paints its
    # scrollbar glyph in the LAST column of every row, which pads each row to the full grid and
    # ends it on a non-space. Every prose row therefore looked packed, so whole paragraphs fused
    # with that padding left INSIDE the text: live 2026-07-26 a story turn landed as 39 lines of
    # up to 1,692 chars with 60-space holes mid-sentence (pane bb2cd4efb456). Cleaning first
    # restores the real row widths, so only a genuine wrap is rejoined.
    clean = [_REPLACEMENT_RE.sub(
                 "", _BLOCK_GLYPH_RE.sub(
                     "", _SCROLLBAR_RE.sub("", _ESC_ARTIFACT_RE.sub("", str(raw).rstrip()))))
             for raw in lines]
    clean = screen_dewrap.dewrap(clean, _wrap_barrier)
    user_cont_indent = None   # the column grok wraps a long ❯ prompt onto (see the prose branch)
    # THE PROMPT COLUMN. Grok renders a submitted prompt two columns past its own reply column —
    # the width of the "❯ " glyph it paints there — and repaints it when the ❯ row itself has
    # scrolled out of the capture, which at 122x43 is most of the time. With no ❯ to match
    # against, that repaint reads as prose and opens the stored turn with the user's own words
    # (live 2026-07-26: the worm-game section of pane 09fce33f271e began "make a small python
    # worm game"). The column is readable from the capture itself: grok's ◆ marker rows sit ON
    # the reply column, so prompt column = their indent + 2. A prose row standing alone at that
    # column is the repaint, and — like the ◆ user_prompt_submit marker — a TURN BOUNDARY.
    marker_indents = [len(l) - len(l.lstrip(" ")) for l in clean
                      if _HOOK_RE.match(l.strip()) and l.strip()]
    prompt_col = min(marker_indents) + 2 if marker_indents else None
    blank_above = True
    for line in clean:
        raw_indent = len(line) - len(line.lstrip(" "))
        # Strip the right-aligned turn clock BEFORE chrome classification. A real user turn
        # ("❯ are you ready          10:00 AM") has a ≥4-space gap before the clock; without
        # stripping first, the sparse-gutter rule (live 2026-07-19 repaint frames) treats that
        # gap as a column glitch and drops the whole user line.
        stripped = _CURSOR_GLUED_RE.sub("", _strip_ts(line.strip()).strip())

        # Blank → soft separator inside the current turn.
        if not stripped:
            if role and buf:
                buf.append("")
            blank_above = True
            continue
        was_blank_above, blank_above = blank_above, False

        # CLEAN turn footer CLOSES the current assistant body — it completes the turn and ends
        # it. Ending it matters as much as completing it: grok's `❯ <prompt>` line is what used
        # to separate one turn from the next, and once a long reply pushes it off the visible
        # screen (the sweep sees the screen only) the following turn's prose ran straight into
        # the finished one's buffer. Embedded / box-wrapped footers still fall through to the
        # chrome drop and do NOT complete a body (rework #1).
        if _TURN_DONE_CLEAN_RE.match(stripped) is not None:
            if role == "assistant":
                asst_complete = True
                flush()
            continue
        # Embedded / mangled footer: chrome only (drop line, do not complete).
        if (_TURN_DONE_RE.match(stripped) is not None
                or _TURN_DONE_EMBED_RE.search(stripped) is not None):
            continue

        # ◆ hook/status markers. Never prose; they also mark the boundary between the user's
        # submission and the model's reply, so a pending user turn is committed here.
        m_hook = _HOOK_RE.match(stripped)
        if m_hook:
            # ``user_prompt_submit`` is grok's OWN marker that a prompt was just submitted, so
            # everything painted above it belongs to an earlier turn — including the prompt
            # ECHO grok repaints where the `❯` line was (live 2026-07-26: with the `❯` row
            # scrolled off, "make a small python worm game" opened the stored assistant section
            # of pane 6d785bc1251c). Closing here drops that echo with the incomplete block it
            # sits in, and keeps the next turn's reply in a section of its own.
            if m_hook.group(1).strip().startswith("user_prompt_submit"):
                flush()
                if include_tools:      # the All tab still shows the marker, heading its turn
                    role, asst_complete = "assistant", False
                    buf = [f"[tool: {m_hook.group(1).strip()}]"]
                continue
            if role == "user":
                flush()
            if include_tools:
                note = m_hook.group(1).strip()
                if note:
                    if role != "assistant":
                        flush()
                        role = "assistant"
                        asst_complete = False
                    buf.append(f"[tool: {note}]")
            continue

        # Pure chrome (header/context-meter, input box + borders, footer/shortcut bar).
        if _is_chrome(stripped):
            continue

        # A submitted user message: "❯ <text>" (single line).
        m_user = _USER_RE.match(stripped)
        if m_user and not _EMPTY_PROMPT_RE.match(stripped):
            text = m_user.group(1).strip()
            if text:
                flush()
                role = "user"
                buf = [text]
                last_user = text
                asst_complete = False
                # Grok word-wraps a long prompt under its own text column — 2 past the ❯ row's
                # indent, the width of the "❯ " glyph. The shared de-wrap deliberately treats the
                # ❯ row as a barrier (so flicker junk can never be glued into it), which leaves
                # that continuation row homeless: at 122 cols the tail of the step-5 prompt
                # ("destructive ones ONLY inside the sandbox …") opened an ASSISTANT block of
                # the user's own words (live 2026-07-26, pane c6583807375f). Remember the column.
                user_cont_indent = raw_indent + 2
            continue

        # Grok repaints the submitted prompt in its output area as it works — in FULL above the
        # reply it is about to stream, and, when that echo wraps, as the bare tail of it
        # ("curses, then stop" from "…using curses, then stop"). Either way the line is the
        # user's own words, never a reply.
        #
        # The FULL echo is also a TURN BOUNDARY: grok paints the whole prompt at the head of the
        # answer zone, so whatever stands above it belongs to an EARLIER turn. Flushing there is
        # what stops a scrolled-back remnant of the previous reply from being glued onto the new
        # one — live 2026-07-26 the short 3b turn was stored as ONE section holding a stale tail
        # line of the story, the echoed prompt, and only then the genuine 63-char reply (pane
        # 45119faee24c, section 09:29:01). The stale head is an INCOMPLETE body, so the flush
        # drops it and the reply starts clean. A mere wrapped TAIL fragment is NOT a boundary —
        # it repaints repeatedly mid-stream, so it is dropped in place and the reply keeps going.
        prose = stripped
        # The prompt repaint at grok's prompt column, with no ❯ row left in the capture to match
        # it against: a turn boundary, never prose (see `prompt_col` above). Only a row that
        # stands ALONE there qualifies — reply prose lives one column to the left.
        if (prompt_col is not None and raw_indent == prompt_col and was_blank_above
                and role != "user" and len(prose) <= 300):
            flush()
            last_user = prose
            continue
        # The wrap-continuation of the ❯ prompt above: same column, still the user's words.
        if role == "user" and user_cont_indent is not None and raw_indent == user_cont_indent:
            buf.append(prose)
            last_user = (last_user + " " + prose).strip()
            continue
        if last_user and len(prose) >= 6 and last_user.endswith(prose):
            if prose == last_user:
                flush()
            continue

        # Otherwise it's assistant prose.
        if role != "assistant":
            flush()
            role = "assistant"
            asst_complete = False
        buf.append(prose)

    flush()
    return out
