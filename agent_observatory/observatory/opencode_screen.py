"""opencode_screen.py — the dedicated opencode CHAT terminal parser.

opencode chat is parsed **purely from the rendered terminal screen** — the observatory
never reads opencode's private SQLite store. This module is the place to custom-fix
opencode's on-screen parsing in ISOLATION (an opencode tweak here can't blow up claude /
codex / wavefront, which keep their own parsers).

It parses the rendered opencode chat terminal (post-pyte, ANSI stripped) into the
role-marker line format the browser's ``parseTranscriptLines`` consumes::

    ❯ user
    <content lines, wrapped-joined>

    ● assistant
    <content lines, wrapped-joined>

opencode's on-screen chat grammar (anchored on the live-captured fixture at
``tests/fixtures/screens/opencode_chat_session.txt``):

* USER messages live in the ``┃`` (U+2503) GUTTER — ``  ┃  <text>`` — wrapped across
  multiple gutter lines.
* ASSISTANT prose lives in the INDENTED zone — ``     <text>`` (≥4 leading spaces, NO
  gutter) — wrapped across multiple indented lines.
* chrome that must NEVER be promoted to prose (always discarded):
    * ``+ Thought: <t>`` — model "thinking" status line
    * ``▣ Build · …`` — completion chip (e.g. ``▣  Build · MiniMax-M3 · 2.6s``)
    * any line containing ``Build · MiniMax`` / ``minimax.io`` /
      ``ctrl+p commands`` / ``<N>K (<pct>%)`` cost — model/footer chrome
    * the ``╹▀▀▀…`` rule line — progress meter
    * the ``┃`` chrome FOOTER (``┃  Build · MiniMax-M3 MiniMax (minimax.io) · thinking``)
      — same chrome family, treated as chrome even though it has a gutter.

Wrapped lines within a turn are joined with a single space. Stdlib only, no I/O.
``include_tools`` is accepted for parity with ``claude_transcript`` /
``codex_transcript`` and intentionally ignored (opencode's chat history is prose-only —
no tool calls surface in chat).
"""
import re
from typing import List

# ── opencode role-zone grammar ────────────────────────────────────────────────
# USER gutter: 2 spaces + the ┃ (U+2503) box-drawing char + ≥1 space + text.
# The trailing group is the user-supplied text (may wrap onto more gutter lines).
_USER_GUTTER_RE = re.compile(r'^  ┃\s+(.*)$')
# BARS-ONLY line: nothing but box bars (┃) + whitespace, at ANY indentation — `  ┃`, `     ┃`,
# `┃ ┃`, `  ┃  ┃`. This is opencode's box padding / the empty input box's left+right edges, NOT
# prose. A lone indented `┃` (the right edge) otherwise slipped past as ASSISTANT prose and two of
# them squashed into a `┃ ┃` turn. Treated as a turn separator (flush + drop), checked BEFORE the
# gutter/indent rules so it can't be misread as a user `┃ <text>` or an assistant line.
_BARS_ONLY_RE = re.compile(r'^[\s┃]*┃[\s┃]*$')
# ASSISTANT prose: ≥4 leading spaces then a non-blank, NO gutter character.
_ASST_INDENT_RE = re.compile(r'^ {4,}\S')

# ── chrome (always discarded, checked BEFORE role assignment) ─────────────────
# OpenCode repaints the thought row in place.  A live 1.18.18 capture caught the left edge
# between writes as ``+ ought: 316ms`` / ``+ ought: 280ms``: the ``+`` survived, while the
# leading ``Th`` did not.  That torn row has the assistant-indent shape, so treating only the
# complete word as chrome fabricated a reply and displaced the following streaming turn's store
# position.  Preserve the existing broad match for an intact ``Thought:`` row; keep only the torn
# alternative narrow by requiring its numeric duration + unit, so ordinary prose such as
# ``+ ought: this matters`` remains prose.
_CHROME_THOUGHT_RE = re.compile(
    r'^\s*\+\s*(?:Thought:\s*|ought:\s*\d+(?:\.\d+)?\s*(?:ms|s)\b)',
    re.IGNORECASE,
)
# The completion CHIP, by its glyph alone. It used to be anchored on `▣ Build`, and a repaint
# that drops a character inside the word walked straight past every chip pattern: validation
# nro 6 (run 2026-07-26_0001) captured `▣  Buil · MiniMax-M3 · 7.9s` live, and a torn `▣ …s.`
# fragment was archived glued onto the reply above it (`Yes.\n\n▣ s.`). `▣` is opencode's chip
# glyph — it opens the completion chip and nothing else — so the glyph IS the rule and no
# amount of tearing inside the chip's text can leak it into a turn.
_CHROME_BUILD_PREFIX_RE = re.compile(r'^\s*▣')
# ``╹▀▀▀▀▀…`` (and the flipped ``╿`` + lower-density variants) — progress meter.
_CHROME_RULE_RE = re.compile(r'^[╹╿]\s*[▀▄█▌▐▍▎▏▁▂▃▄▅▆▇]+\s*$')
# Chrome substrings that mark footer / status chrome even inside a gutter line.
_CHROME_BUILD_RE = re.compile(r'Build\s*·\s*MiniMax')
_CHROME_MINIMAX_RE = re.compile(r'minimax\.io', re.IGNORECASE)
_CHROME_CTRLP_RE = re.compile(r'ctrl\+p commands', re.IGNORECASE)
# ``9.6K (2%)`` cost chip — always chrome.
_CHROME_COST_RE = re.compile(r'\b\d+(?:\.\d+)?K\s*\(\d+%\)\s*·')
# Startup screen: opencode's ASCII-art logo is a line of ONLY block-drawing glyphs (``▄ ▀▀▀▀ ▀▀▀▀
# ▀▀▀▄ …``), and ``Ask anything…`` is the empty-input placeholder. Neither is conversation — without
# this, a sweep that captures the boot screen logged the banner + placeholder as "assistant" prose.
_BLOCK_GLYPHS = '▀▄█▌▐▍▎▏▁▂▃▄▅▆▇▖▗▘▙▚▛▜▝▞▟╹╿─━'
_CHROME_BLOCKART_RE = re.compile(r'^[\s' + _BLOCK_GLYPHS + r']*[' + _BLOCK_GLYPHS + r'][\s' + _BLOCK_GLYPHS + r']*$')
_CHROME_ASK_RE = re.compile(r'Ask anything', re.IGNORECASE)
# opencode status/hint BULLET — `● Tip Use /rename …`, `● Tip Use /status …`. opencode's real prose
# is plain indented text and never starts with `●` (that bullet is reserved for these hints), so any
# `● …` line is chrome, not a turn.
_CHROME_BULLET_RE = re.compile(r'^\s*●\s')
# The completion chip's SPLIT TAIL. opencode paints `▣  Build · MiniMax-M3` first and appends
# `· 14.2s` only when the turn finishes, so the elapsed time frequently lands on its OWN row
# (55 of the validation run's captures hold a duration-less chip). That orphan row carries no
# `▣` and no `Build`, so every chip pattern above slid past it and it was logged as prose —
# appended to the end of the final story reply, and once as a chat entry all by itself.
# A row that is nothing but a separator dot and an elapsed time is a chip fragment, never a
# sentence. Long OpenCode 1.18 turns use compound durations (live: ``· 2m 32s``), so accept one
# or more number/unit components while keeping the whole-row anchor.
_CHROME_CHIP_TAIL_RE = re.compile(
    r'^\s*·\s*(?:\d+(?:\.\d+)?\s*(?:ms|s|m|h)\s*)+$'
)
# opencode's literal marker for "the command printed nothing". It is a string opencode WRITES,
# never something a user types, and it sits in the `┃` gutter exactly like a user message — so
# when its `$ <cmd>` header scrolls off the top it became a chat turn of its own.
#: matched with the gutter still attached — `_is_chrome` sees the raw row, and this marker's
#: whole problem is that it appears INSIDE the `┃` gutter.
_CHROME_NO_OUTPUT_RE = re.compile(r'^[\s┃]*\(no output\)\s*$')
# Braille SPINNER status line — `⠋ Thinking`, `⠙ List files in working directory`, `⠹ Writing…`.
# A braille glyph (U+2800–U+28FF) is opencode's live working/status indicator; it never appears in
# real prose, so any line that begins with one is chrome.
_CHROME_SPINNER_RE = re.compile(r'^\s*[⠀-⣿]')
# The COLLAPSE footer opencode prints under a long command output it truncated on screen — an
# ellipsis row and the literal `Click to expand`. Both are UI affordances, never anyone's words
# (live nro 6: they trailed the `ls -la` listing that leaked into chat).
_CHROME_EXPAND_RE = re.compile(r'^\s*(?:…|\.\.\.)?\s*Click to expand\s*$|^\s*…\s*$')

# ── TOOL / CODE block lines (NEVER chat prose) ────────────────────────────────
# opencode renders tool calls + file writes INLINE, in the same `┃` gutter / indented zone as prose:
# a Bash `$ <cmd>` + its output, a `# Wrote <file>` / `← Write|Edit|Read <file>` / `→ Read <file>`
# header, and the written file echoed back as NUMBERED code lines (`  1 import curses`). Those belong
# to the tool_calls / code_history stores — the user wants them FORMATTED OUT of the live Conversation
# (but still stored). Recognise them here so they are dropped instead of promoted to a user/assistant
# turn. `_CODE_LINE_RE` (leading line number) marks an echoed code line; `_TOOL_HEAD_RE` the headers;
# `_THINK_TAG_RE` a stray `<think>`/`</think>` artifact opencode sometimes emits.
_CODE_LINE_RE = re.compile(r'^\d+(?:\s|$)')
_BASH_CMD_RE = re.compile(r'^\$\s')
#: The `~ <Gerund> …` row is opencode's WORKING status (`~ Writing…`, `~ Preparing…`,
#: `~ Editing…`, and — live nro 6 — `~ Finding files...` / `~ Searching content...`, which the
#: three-verb list missed and which was archived as an assistant turn of its own). Any
#: `~`-prefixed gerund is that status line; a reply never opens that way.
_TOOL_HEAD_RE = re.compile(r'^(?:[→←]\s*(?:Read|Write|Edit|Wrote|Created)\b|#\s*Wrote\b|~\s*[A-Z][a-z]+ing\b)')
# The SEARCH-tool row — `✱ Glob "*.py" in . (100 matches)`, `✱ Grep "def main" in . (67 matches)`.
# opencode marks its non-mutating search tools with `✱` and prints them in the assistant INDENT
# zone, so without this rule they read as prose: validation nro 6 (run 2026-07-26_0001) stored
# `✱ Glob "*.py" in . (100 matches) ✱ Grep "def main" in . (67 matches)` as an assistant turn of
# its own in the live chat file. The glyph is opencode's tool marker and never opens a sentence
# (the same `[✻⊛✱*]` status-row convention claude/codex/hermes/wavefront already read as chrome).
_TOOL_GLYPH_RE = re.compile(r'^[✱✻⊛]\s+\S')
# A lone REASONING-MARKUP tag on a row of its own. The rule used to be the bare literal
# `^</?think>$`, which is the one form the live model does NOT always emit: MiniMax-M3 renders the
# NAMESPACED `</mm:think>`, and that slid past both this rule and `_is_chrome`, so it was logged as
# an assistant turn of its own (supervisor's live run 13:44 — 26 namespaced hits alongside 56 bare
# ones in the SAME capture, so both forms ship together).
#
# The namespace is the part that varies, so the namespace is the part matched structurally: any
# `prefix:` (or none), optional attributes, optional self-closing slash. The local NAME stays
# anchored — this is model reasoning markup, not "any XML-ish line", so a reply that legitimately
# consists of a lone `<div>` is untouched.
#
# WHOLE-LINE anchored on purpose: a tag that appears INLINE inside a sentence ("the model emits
# </think> when it is done") is part of that sentence and must not eat it.
_THINK_TAG_RE = re.compile(
    r'^</?\s*(?:[A-Za-z_][\w.-]*:)?(?:think|thinking|thought|reasoning)\b[^<>]*/?>$',
    re.IGNORECASE)


# opencode's TODO PANEL, which it draws INSIDE the `┃` user gutter — the same gutter a typed
# message lives in, so every row of it was archived as words the operator typed::
#
#     ┃  # Todos
#     ┃  [✓] Create small Python game in sandbox
#     ┃  [•] Delete the game file
#
# 26 such rows across the live corpus (114 opencode chats), the single largest leak class for this
# CLI. Fabricating a user turn is the worst outcome — it misattributes words to the person — and it
# also desynchronises the ordinal user-capture alignment, which then re-appends REAL prompts (the
# same chat holds "what tool call is delete somethig…" twice and "# Todos" four times).
#
# Anchored on the panel's two shapes and nothing else: the exact `# Todos` header, and a status-box
# row `[<mark>] <text>`. A markdown heading a user actually types ("# my notes") is not `# Todos`,
# and a checklist someone writes by hand uses `- [ ]`/`* [ ]`, not a bare leading bracket.
_TODO_HEADER_RE = re.compile(r'^#\s*Todos?\s*$', re.IGNORECASE)
_TODO_ITEM_RE = re.compile(r'^\[[\s✓✔✗x•·\-]\]\s+\S')


def _is_todo_panel(text: str) -> bool:
    """True if `text` (gutter already stripped) is a row of opencode's todo panel."""
    t = text.strip()
    return bool(_TODO_HEADER_RE.match(t) or _TODO_ITEM_RE.match(t))


def _is_tool_or_code(text: str, code_lines: bool = True) -> bool:
    """True if `text` (gutter/indent already stripped) is a tool-call / code-echo line, not prose.

    ``code_lines`` gates the leading-line-number (echoed-code) rule. It's ON in the `┃` GUTTER (where
    opencode echoes a written file as ``1 import …``) but OFF in the assistant-prose INDENT zone — a
    real reply there can start with a number (``42 files matched``, ``3 of the tests fail``) and must
    not be eaten. (Code in the gutter is also dropped by the drop_block the Write/`$` header sets.)"""
    if code_lines and _CODE_LINE_RE.match(text):
        return True
    if _is_todo_panel(text):
        return True
    return bool(_BASH_CMD_RE.match(text) or _TOOL_HEAD_RE.match(text)
                or _TOOL_GLYPH_RE.match(text) or _THINK_TAG_RE.match(text))


def _numbered_code_rows(rows: List[str]) -> List[bool]:
    """Mark every row that is an ECHOED CODE line (``<N> <code>``) in EITHER of opencode's renders.

    opencode usually wraps a file echo in the ``┃`` gutter, but it does NOT always: on a narrower
    pane (the live run got a 43x120 pane instead of the usual 300x300) it painted the whole write
    block with NO gutter at all —::

        # Wrote snake.py

           1 import pygame
           2 import random

    Gutterless + indented is exactly the ASSISTANT-prose shape, so the entire snake game was
    logged to the Conversation as two replies — while ``code_history`` and ``tool_calls``, which
    both REQUIRE the gutter, recorded nothing at all. One render, three streams wrong.

    A leading number alone cannot be the signal: a real reply may open with one ("42 files
    matched"). What distinguishes echoed code is that it comes in a RUN — the neighbouring
    non-blank row is numbered too. A lone numbered sentence has no such neighbour and stays prose.
    """
    def content(line: str):
        stripped = _strip_gutter_for_code(line)
        return (stripped if stripped is not None else line).strip()

    is_num = [bool(_CODE_LINE_RE.match(content(r))) for r in rows]
    out = [False] * len(rows)
    for i, num in enumerate(is_num):
        if not num:
            continue
        # nearest non-blank neighbour on either side
        for step in (-1, 1):
            j = i + step
            while 0 <= j < len(rows) and not rows[j].strip():
                j += step
            if 0 <= j < len(rows) and is_num[j]:
                out[i] = True
                break
    return out


def _is_repaint_code_fragment(nxt: str) -> bool:
    """True if the FOLLOWING line is a gutter-wrapped NUMBERED CODE line.

    opencode echoes a written file in the ``┃`` gutter as ``┃    46         head = snake[0]``.
    pyte sometimes captures such a row MID-REPAINT with the gutter AND the line number missing,
    leaving only the tail sitting at the code column::

        ┃    45         head, direction = …
                               = snake[0]          <-- row 46, repainted
        ┃    47         new_head = ((head[0] + …

    That fragment is ≥4-space indented with no gutter, so the ASSISTANT-prose rule matched it and
    a chunk of the snake game landed in the Conversation as a reply (found by the live 3-stream
    probe; a hand-written fixture never contained a half-drawn row).

    The signal is STRUCTURAL, not a vocabulary list: a gutterless line GLUED to a numbered code
    row — no blank line between them — belongs to that code block. Real prose can't be confused
    with it, because opencode always closes a reply with a blank row and its ``▣ Build`` chip
    before the next gutter block, so a genuine prose line is never immediately followed by a
    numbered gutter row. Verified over the 134 live captures of the validation run: this rule
    fires on exactly the 2 repaint fragments and on none of the 48 real prose lines.
    """
    content = _strip_gutter_for_code(nxt)
    return content is not None and bool(_CODE_LINE_RE.match(content))


def _strip_gutter_for_code(line: str):
    """Strip a leading ``┃`` gutter; None when the line has none (so it can't be a code row)."""
    if "┃" not in line:
        return None
    m = re.match(r'^\s*┃\s*', line)
    return line[m.end():] if m else None


#: The chrome rules that identify by WORDS rather than by POSITION — each one is a `.search`
#: anywhere in the row, so it fires wherever its phrase appears, including inside a sentence the
#: operator typed. Grouped as a SET rather than exempted one by one at the call site: the exemption
#: below then derives from the KIND of rule, and a sixth content-keyed pattern added later inherits
#: it instead of quietly re-opening this defect.
_CONTENT_KEYED_CHROME = (
    _CHROME_ASK_RE,      # `Ask anything` — the empty-input placeholder
    _CHROME_BUILD_RE,    # `Build · MiniMax`
    _CHROME_MINIMAX_RE,  # `minimax.io`
    _CHROME_CTRLP_RE,    # `ctrl+p commands`
    _CHROME_COST_RE,     # `9.6K (2%) ·` cost chip
)


def _is_chrome(line: str, in_user_gutter: bool = False) -> bool:
    """True if `line` is opencode footer / status / startup chrome and must be discarded.

    ``in_user_gutter`` marks a ``  ┃ <text>`` row that SURVIVED the composer mask — that is, the
    operator's own submitted turn. The content-keyed rules are not applied to it, and the reason is
    positional rather than a list of exceptions: the footer whose text those rules match is painted
    INSIDE the composer's box (see `_composer_rows`), and that box is already removed by structure.
    What reaches here in a gutter row is therefore the operator QUOTING the chrome, not the chrome.

    MEASURED, and wider than the filed report: five content-keyed rules each eat a submitted turn
    WHOLE — `minimax.io` and `Build · MiniMax` (the two on record), plus `ctrl+p commands`,
    `Ask anything` and the cost chip, which were not. "Ask the agent about minimax.io" is an
    ordinary thing to type at an agent configured against MiniMax.

    THE DIRECTION THIS TRADES IN, stated because it is a trade. If the composer mask ever misses a
    box, a footer row reaching this exemption becomes a fabricated user turn instead of a silent
    drop. That is the correct way to fail here: this card's standing rule is that a leak is visible
    and recoverable while a deletion is neither, and a dropped submission leaves no trace that
    anything was ever there.
    """
    if _CHROME_THOUGHT_RE.match(line):
        return True
    if _CHROME_BUILD_PREFIX_RE.match(line):
        return True
    if _CHROME_RULE_RE.match(line):
        return True
    if _CHROME_BLOCKART_RE.match(line):          # startup ASCII-art logo / any block-art rule
        return True
    if _CHROME_BULLET_RE.match(line):            # `● Tip …` status/hint bullet
        return True
    if _CHROME_CHIP_TAIL_RE.match(line):         # `· 14.2s` — the chip's split-off elapsed time
        return True
    if _CHROME_NO_OUTPUT_RE.match(line):         # `(no output)` — opencode's empty-output marker
        return True
    if _CHROME_SPINNER_RE.match(line):           # `⠋ Thinking` / `⠙ …` braille working spinner
        return True
    if _CHROME_EXPAND_RE.match(line):            # `…` / `Click to expand` collapse footer
        return True
    if in_user_gutter:
        return False
    return any(rx.search(line) for rx in _CONTENT_KEYED_CHROME)


def _squash(text: str) -> str:
    """Collapse internal whitespace runs to a single space and trim."""
    return " ".join(text.split())


# opencode's WIDE-screen layout (≥ ~160 cols) paints a right-hand STATUS SIDEBAR — the session
# title, ``Context`` / ``N tokens`` / ``X% used`` / ``$Y spent`` / ``LSP`` / ``LSPs are disabled`` —
# far to the right, separated from the conversation column by a big whitespace gutter. The parser
# reads the full-width rendered line, so without trimming, that sidebar merges INTO the turns
# (e.g. ``9,464 tokens $0.00 spent Hello there friend LSP``). Cut each line at the first big interior
# gap (≥8 spaces that FOLLOW real left content) and keep only the conversation column. Narrow
# captures (no sidebar) have no such gap, so this is a no-op there; a leading-indent-only line is
# untouched (the gap must come after a non-space), and opencode wraps prose at the content width with
# single spaces, so a real reply is never cut.
_SIDEBAR_GAP_RE = re.compile(r'(?<=\S)\s{8,}\S')


def _normalise_canvas_origin(rows: List[str]) -> List[str]:
    """Move OpenCode's centered conversation canvas back to its canonical two-space origin.

    OpenCode 1.18 centers the entire narrow chat canvas in a wide PTY.  The parser's grammar is
    intentionally expressed at the canvas origin (``  ┃`` user gutter, four-plus-space assistant
    prose), while `_strip_right_sidebar` quite correctly rejects content that begins 40 columns
    deep.  The progress rule under the composer is a structural, content-independent origin marker:
    find that rule and remove the common centering pad from rows inside the canvas.  Bottom status
    rows at their normal two-space origin and a still-farther-right sidebar remain untouched or
    remain deep enough for the existing sidebar guard to reject.
    """
    origins: List[int] = []
    for raw in rows:
        stripped = str(raw).lstrip(" ")
        if stripped and _CHROME_RULE_RE.match(stripped):
            origins.append(len(str(raw)) - len(stripped))
    deep = [origin for origin in origins if origin >= 16]
    if not deep:
        return list(rows)
    origin = min(deep)
    remove = origin - 2
    normalized: List[str] = []
    for raw in rows:
        line = str(raw)
        indent = len(line) - len(line.lstrip(" "))
        normalized.append(line[remove:] if indent >= origin else line)
    return normalized


def _strip_right_sidebar(line: str) -> str:
    # Sidebar-ONLY row: the content sits alone deep in the right status column (≥40 leading spaces,
    # nothing on the left) — drop it whole, else it reads as a far-indented assistant line
    # ("9,464 tokens" / "$0.00 spent" / "1% used"). A real reply is left-aligned at ~4-7 spaces.
    stripped = line.lstrip()
    if stripped and (len(line) - len(stripped)) >= 40:
        return ""
    # Mixed row: left conversation content + big gap + sidebar → keep the left segment only.
    m = _SIDEBAR_GAP_RE.search(line)
    return line[:m.start()].rstrip() if m else line


def _composer_rows(rows: List[str]) -> List[bool]:
    """Mark every row belonging to the INPUT COMPOSER, which opencode draws in the user gutter.

    THE DEFECT THIS CLOSES, measured live in Phase 3B. opencode paints the composer box in the same
    ``  ┃`` gutter as a submitted user message, so text the operator had TYPED BUT NEVER SUBMITTED
    was extracted as a user turn and written to the durable transcript — with no ``input_seq``,
    because no ledger event exists for text that was never sent. Words attributed to the operator
    that they did not say: the same class as item 1's heading forgery, arriving through the sweep
    door instead of the API door. The API door already has
    ``test_a_send_with_no_committed_event_records_nothing``; this is the sweep door's.

    THE DISCRIMINATOR IS STRUCTURAL, NOT POSITIONAL. "The last gutter block on screen" is wrong and
    would eat a real turn whenever the composer is empty. What actually separates them is that
    opencode draws its status FOOTER *inside the composer's own box*, in the same contiguous gutter
    run, directly under the typed text:

        ┃                                    ┃
        ┃  reply with only the token PC…     ┃  reply with only the token QQ…
        ┃                                    ┃
        <blank — box closed>                 ┃  Build · MiniMax-M3 … (minimax.io)
        + Thought: 8ms                       ╹▀▀▀▀▀▀▀▀…
        PC7781XX                              /tmp/… 7.9K (1%) ctrl+p commands
        SUBMITTED — survives                 COMPOSER — dropped

    So: a contiguous run of gutter rows FOLLOWED BY THE PROGRESS RULE is the composer, and the whole
    run goes. A submitted turn's run is closed by a BLANK row, so it is untouched — and an EMPTY
    composer is still dropped (its run is bars + footer, with no text to lose), which is what makes
    this safe rather than merely selective.

    IDENTIFY ON STRUCTURE, NOT ON THE FOOTER'S TEXT. The first version of this keyed on
    `Build · MiniMax` / `minimax.io` — one provider's strings, in a multi-provider CLI. The same box
    under `Build · gpt-5 OpenAI (openai.com)` fabricated the turn again and the whole suite stayed
    green, including the pin added with the fix, because that pin used the MiniMax frame too. The
    anti-overreach half was general and the identify half was the instance.
    """
    mask = [False] * len(rows)
    run: List[int] = []

    def _close() -> None:
        if not run:
            run.clear()
            return
        # (1) THE GENERAL SIGNAL, and the one that has to carry this: what opencode draws directly
        # UNDER the run. The composer box is followed by the progress rule `╹▀▀▀…`; a submitted
        # turn's box is followed by a blank row.
        #
        # WHAT THAT WAS MEASURED OVER, stated honestly because the first version of this sentence
        # said "all 12 real frames on disk, exactly two shapes, no third" — and that was exhaustive
        # over ONE driver's output. The in-tree captures under tests/fixtures/, which predate the
        # matrix driver and are the only opencode evidence it did not produce, carry 17 gutter runs
        # in 8 shapes-worth of context: 8 BLANK, 2 RULE, 1 EOF and 6 that are NEITHER — a run
        # followed straight by `+ Thought: 844ms` or by prose, with no blank between. There IS a
        # third shape. It does not break this rule (not RULE, so not masked, and those runs are
        # tool output and TODO panels that must survive) but the claim was wrong and the wider
        # corpus is the one that says so.
        #
        # `.strip()` is load-bearing —
        # `_CHROME_RULE_RE` is anchored `^[╹╿]` and the real row carries two leading spaces, so
        # matching it raw is a silent no-op that looks like a working rule.
        nxt = rows[run[-1] + 1].strip() if run[-1] + 1 < len(rows) else ""
        followed_by_rule = bool(_CHROME_RULE_RE.match(nxt))
        # (2) The provider chrome, kept as a second condition and NOT as the primary one. It was
        # the primary, and that was the defect: `Build · MiniMax` / `minimax.io` are ONE provider's
        # strings, opencode is multi-provider, and the same box under `Build · gpt-5 OpenAI
        # (openai.com)` fabricated the turn again with every test still green. Content-keyed rules
        # identify the instance; this one stays only because it costs nothing and still catches a
        # configuration whose rule row is not on screen.
        #
        # AND IT IS THE SECOND EATER OF A SUBMITTED TURN, which the filed report missed because a
        # control can only see one cause at a time. `_is_chrome` and this condition BOTH drop a box
        # containing `minimax.io`; disabling either alone leaves the turn dropped by the other, so
        # the report's control — composer mask off, still dropped — correctly concluded "not ONLY
        # the composer mask" and was read as "not the composer mask". Fixing one would have shipped
        # a half-fix reading as a whole one.
        #
        # The restriction is this function's OWN stated invariant, not a new rule: a submitted
        # turn's run is closed by a BLANK row, and the fallback exists for a composer whose rule row
        # is off SCREEN — which is the EOF/no-blank case. So a blank-closed run is never the
        # composer, and the fallback has no business there. Strictly fewer rows are masked than
        # before, so this can only ever un-delete.
        blank_closed = run[-1] + 1 < len(rows) and not rows[run[-1] + 1].strip()
        provider_chrome = not blank_closed and any(
            _CHROME_BUILD_RE.search(rows[i]) or _CHROME_MINIMAX_RE.search(rows[i]) for i in run)
        if followed_by_rule or provider_chrome:
            for i in run:
                mask[i] = True
        run.clear()

    for idx, raw in enumerate(rows):
        line = _strip_right_sidebar(raw.rstrip())
        if _USER_GUTTER_RE.match(line) or _BARS_ONLY_RE.match(line):
            run.append(idx)
        else:
            _close()
    _close()
    return mask


def parse(lines: List[str], include_tools: bool = False, colours=None) -> List[str]:
    """Convert an opencode chat PTY capture into the transcript marker-line format.

    ``include_tools=False`` (Conversation tab) → user + assistant text only;
    ``include_tools=True`` is accepted for parity with the claude/codex parsers and
    intentionally ignored — opencode's chat history is prose-only (tool calls are
    surfaced through the ``tool_calls/`` store, never mixed into chat prose).

    ``colours`` is the OPT-IN colour path (``colour_transcript``), and opencode is the CLI it was
    worth building for. Every leak class in this file comes from one fact: opencode draws the user's
    message and the tool output it runs in the SAME ``┃`` gutter, with no glyph to tell them apart —
    so `_is_tool_or_code` has to guess from the text which one it is looking at. The terminal does
    not guess: measured live, a user block's gutter is painted in an accent colour and every other
    row's gutter is painted in one of the pane's own background colours, i.e. to be invisible.
    With colours supplied, a gutter row is a user turn when it was PAINTED as one; without them,
    nothing changes at all.

    SCOPE, precisely — colour decides the GUTTER zone and nothing else here. The indented assistant
    zone stays entirely shape-driven (`_is_chrome`, `_is_tool_or_code`, `_numbered_code_rows`), and
    not by omission: opencode paints its whole screen, so its real reply and its tool status line
    are drawn the same as far as the relations can see —

        '  Done. hello.py now prints bye.'  -> chrome   (text on the panel background)
        '  + Thought: 110ms'                -> chrome   (text on the panel background)

    — and deciding that zone on colour would delete genuine replies. Those rules are load-bearing.
    """
    out: List[str] = []
    role = None        # "user" | "assistant" | None
    buf: List[str] = []
    drop_block = False  # inside a gutter TOOL/CODE block (Bash `$ cmd` + its output, or echoed code)
    shell_glue = False  # the row just above was a dropped `$ <cmd>` header or one of its OUTPUT
                        # rows, with NO boundary row since — see the indent-zone carry below

    def flush() -> None:
        nonlocal role, buf
        if not role:
            buf = []
            return
        # Group the turn's wrapped lines into PARAGRAPHS, split on the blank-line markers a
        # blank screen row leaves in `buf`. Each paragraph's wrapped lines are space-joined;
        # paragraphs are emitted as separate content lines under a SINGLE role marker (blank
        # line between them), so `_extract_assistant_blocks` rejoins them into one message —
        # a multi-paragraph reply stays ONE bubble instead of one bubble per paragraph.
        paras: List[str] = []
        cur: List[str] = []
        for b in buf:
            if b:
                cur.append(b)
            elif cur:
                paras.append(_squash(" ".join(cur)))
                cur = []
        if cur:
            paras.append(_squash(" ".join(cur)))
        paras = [p for p in paras if p]
        if paras:
            out.append("❯ user" if role == "user" else "● assistant")
            for i, p in enumerate(paras):
                if i:
                    out.append("")   # paragraph break, preserved inside the single block
                out.append(p)
            out.append("")
        role = None
        buf = []

    rows = _normalise_canvas_origin(list(lines or []))
    # Which rows are ECHOED CODE (`<N> <code>`), in EITHER render — see _numbered_code_rows.
    numbered = _numbered_code_rows(rows)
    # The input composer, which opencode draws in the SAME gutter as a submitted turn.
    composer = _composer_rows(rows)
    kinds = [getattr(colours[i], "kind", colours[i]) if colours and i < len(colours) else None
             for i in range(len(rows))]
    # Did the gutter-marker pass actually run over this capture? Only then does an UNMARKED gutter
    # row mean "not the user's" — see `colour_transcript.LineColour.gutter_checked`.
    checked = [bool(getattr(colours[i], "gutter_checked", False)) if colours and i < len(colours)
               else False for i in range(len(rows))]
    for idx, raw in enumerate(rows):
        line = _strip_right_sidebar(raw.rstrip())   # drop the wide-screen status sidebar first

        # THE COMPOSER IS NOT CONVERSATION. Treated as a boundary rather than skipped silently:
        # it closes whatever turn was open, exactly as the blank row below it would.
        if composer[idx]:
            flush()
            drop_block = False
            shell_glue = False
            continue

        # Empty / pure-whitespace → PARAGRAPH break within the current turn (NOT a role
        # boundary — opencode's boundary is the gutter↔indent zone change, handled below).
        # Flushing here split one multi-paragraph reply into a bubble per paragraph. Mark a
        # paragraph break instead; a blank row also ends any tool/code block.
        if not line.strip():
            if role and buf and buf[-1]:
                buf.append("")
            drop_block = False
            shell_glue = False
            continue

        # Chrome → discard. STRUCTURAL chrome anywhere; content-keyed chrome everywhere EXCEPT a
        # surviving user-gutter row, which is the operator's submitted turn. Composer rows never
        # reach this line — they `continue` above — so a gutter row here has already been cleared
        # of being the composer's own box by structure rather than by its words.
        if _is_chrome(line, in_user_gutter=bool(_USER_GUTTER_RE.match(line))):
            continue

        # Bars-only line (box padding / the empty box's edges, ANY indentation) → close any open
        # prose turn and drop it. Checked BEFORE the gutter/indent rules so a lone `┃` can't be read
        # as a user `┃ <text>` or as assistant prose. Do NOT clear drop_block: opencode pads a tool
        # block with bars-only lines, so one is INTERNAL to the block; only a blank line ends it.
        if _BARS_ONLY_RE.match(line):
            flush()
            shell_glue = False     # a boundary row: whatever follows starts fresh
            continue

        # USER gutter with text: `  ┃  <text>`
        m = _USER_GUTTER_RE.match(line)
        if m:
            text = _squash(m.group(1))
            if not text:
                # Gutter line with no recoverable text after chrome stripping —
                # treat as a turn closer (matches the bare `  ┃` boundary case).
                flush()
                drop_block = False
                continue
            # Tool / code echoed IN the gutter (Bash `$ cmd` + its output, a `# Wrote`/`← Write`
            # header, the written file as numbered code) is NOT chat prose — drop it and the rest of
            # its contiguous block (the command output / the code body) so it never lands in the
            # Conversation. tool_calls / code_history still capture it. drop_block clears at the next
            # boundary (blank line / bare `┃`).
            # COLOUR FIRST, where there is any. A gutter row the terminal painted as a message is a
            # message — no text test may take it away, which is the fix for the "user text that
            # happens to look like a command" half of this leak class. A gutter row painted as
            # code/diff is the tool half, and is dropped without asking `_is_tool_or_code` whether
            # it looks like code. Rows with no colour keep today's rule exactly.
            if kinds[idx] == "message":
                drop_block = False
                shell_glue = False
            elif checked[idx] or kinds[idx] in ("code", "diff") or drop_block \
                    or _is_tool_or_code(text):
                flush()            # close any real prose turn that preceded the tool block
                drop_block = True
                # Only a SHELL block can spill into the indent zone (see the carry below): the
                # `$ <cmd>` header itself, or one of its output rows — an anonymous content row
                # inside the block. A write/read header, an echoed code row and a todo-panel row
                # are their own shapes, each already recognised where it lands.
                shell_glue = bool(_BASH_CMD_RE.match(text)) or not (
                    _TOOL_HEAD_RE.match(text) or _CODE_LINE_RE.match(text)
                    or _is_todo_panel(text) or _THINK_TAG_RE.match(text))
                continue
            else:
                shell_glue = False
            # A WRAPPED code line whose own row lost its line number, at the very top of a
            # capture: the sweep's screen can begin in the MIDDLE of a write block, so the block's
            # opening header is not in this capture and nothing above marks the row as code. It is
            # still code — the row BELOW it is a numbered code line (the same structural signal the
            # indent zone already uses). Live nro 6 stored `border_radius=4)` as a USER turn.
            if _is_repaint_code_fragment(rows[idx + 1] if idx + 1 < len(rows) else ""):
                flush()
                drop_block = True
                shell_glue = False
                continue
            if role != "user":
                flush()
                role = "user"
                buf = [text]
            else:
                buf.append(text)
            continue

        # ASSISTANT prose: ≥4 leading spaces, NO gutter — collect / continue
        m = _ASST_INDENT_RE.match(line)
        if m:
            text = line.strip()
            if not text:
                continue
            # STILL INSIDE a SHELL COMMAND's output whose gutter simply stopped being painted.
            # Live nro 6 the `$ ls -la …` listing was guttered for six rows and then not (rows
            # 62-70 vs 71-76 of the capture), so the tail of the listing sat in this zone and was
            # archived as TWO chat turns of directory entries. The carry is deliberately narrow —
            # GLUED to the row above: only a `$ <cmd>` header or one of its output rows arms it,
            # and any boundary opencode draws (a blank row, or the bare `┃` it pads blocks with)
            # disarms it. So a reply that follows a command block is still a turn, including in
            # the real 2026-07-20 capture whose whole screen holds no blank row at all.
            if shell_glue:
                continue
            # Indented tool headers (`→ Read`, `← Write|Edit`, `# Wrote`, `$ cmd`) are tool activity,
            # not prose — drop them. But NOT a bare leading number here (`code_lines=False`): an
            # assistant reply can start with one (`42 files matched`); echoed code lives in the gutter.
            if _is_tool_or_code(text, code_lines=False):
                flush()
                continue
            # An echoed CODE line rendered without its gutter (see _numbered_code_rows). The
            # leading-number rule is deliberately OFF in this zone so a reply may open with a
            # number, so the RUN is what identifies it.
            if numbered[idx]:
                flush()
                continue
            # A repaint-mangled CODE row that lost its gutter + line number (see
            # _is_repaint_code_fragment). Dropped like chrome — WITHOUT flushing, so a fragment
            # that repaints in the middle of a reply can't split one paragraph into two turns.
            if _is_repaint_code_fragment(rows[idx + 1] if idx + 1 < len(rows) else ""):
                continue
            if role != "assistant":
                flush()
                role = "assistant"
                buf = [text]
            else:
                buf.append(text)
            continue

        # Anything else outside a recognised zone → discard.

    flush()
    return out
