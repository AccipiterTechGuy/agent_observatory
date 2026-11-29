"""codex_transcript.py — the dedicated Codex CLI terminal parser.

Phase E (HISTORY_SPLIT_PLAN.md): this is now Codex's SOLE transcript source — the app reads the
rendered terminal screen only, never Codex's on-disk rollout JSONL. (Historically Codex was
JSONL-driven and this was the fallback; that durable reader is gone.) Isolated here so a codex tweak
can't blow up claude / wavefront / hermes, which keep their own parsers.

It parses the rendered terminal (post-pyte, ANSI stripped) into the role-marker line format the
browser's ``parseTranscriptLines`` consumes::

    ❯ user
    <content lines>

    ● assistant
    <content lines>
    [tool: Bash(...)]     only when include_tools=True
    [result: ...]

It is the Claude/Codex `❯`/`●` grammar lifted verbatim from ``pty_transcript`` (the Wavefront
`◆`-prompt branches and the Hermes delegation dropped — neither fires on Codex output), and is
gated byte-identical against ``pty_transcript.parse`` for Codex input by
tests/test_codex_transcript.py. Routed by pane kind in app.py; wavefront and the
hermes-delegating default stay on ``pty_transcript``. It is intentionally a near-twin of
``claude_transcript`` (same on-screen grammar) so each runtime can be custom-fixed on its own.
Stdlib only, no I/O.
"""
import re
from typing import List

# ── Claude Code / Codex role markers ──────────────────────────────────────────
_USER_RE  = re.compile(r'^[❯＞>]\s+(.+)')
_ASST_RE  = re.compile(r'^[●•]\s*(.*)')
_DONE_RE  = re.compile(r'^[✻⊛✱*]\s+')   # any ✻ line = status/timing, never content

# ── Lines always discarded ────────────────────────────────────────────────────
_RESULT_RE = re.compile(r'^[└⎿⌐]\s+|^\s+[└⎿⌐]\s+')
_BANNER_RE = re.compile(
    r'^Claude Code v\d|^Sonnet\s|^~/|^Feature of the week|'
    r'^▶▶|^⏵⏵|^▸\s+auto|^─{5,}|^━{5,}|^={5,}|^\-{5,}|'
    r'automodeon|shift\+tabtocycle|esctointerrupt|'
    r"You've used \d+%|weekly limit|resets |^\(B$",
    re.IGNORECASE,
)
_EMPTY_PROMPT_RE = re.compile(r'^[❯＞>]\s*$')

# ── codex 0.14x chrome — NEVER conversation prose (the rendered CLI changed since the fixture) ──
# RAW-line chrome, checked before role assignment:
#   ``› …``  the input box — the greyed placeholder suggestion (``› Summarize recent commits``) and
#            the echoed in-progress input (``› create a small simple snake game …``); `›` is U+203A,
#            distinct from the `❯`/`>` SUBMITTED-message marker, so dropping it keeps real user turns.
#   ``<model> · <cwd>``  the footer status bar (``gpt-5.4-mini medium · ~/…/sandbox``).
#   ``<n> +code`` / ``<n> -code``  a numbered diff line from a file write (→ code_history, not chat).
#   ``↳ Interacted with background terminal · …``  the tool-gutter CONNECTOR line codex prints when
#            it drives a `/ps`-managed background process — a TOOL note that leaks INSIDE a real reply
#            (it has no ●/● marker, so it would otherwise ride the open assistant turn as prose). The
#            structural signal is the leading ``↳`` connector glyph column, never the words after it.
#   ``└`` (bare)  the dangling result connector left when the result body is empty — chrome, not prose.
#            (A ``└ <text>`` result WITH a body still falls through to _RESULT_RE below.)
#   ``… esc to interrupt`` codex's INTERRUPT AFFORDANCE — the one token every in-flight status
#            frame carries, wherever it is rendered. The `^Working \(` rule below only recognised
#            the well-formed frame; the live probe caught two it cannot see: the startup frame
#            ``• Starting MCP servers (1/2): codex_apps (0s • esc to interrupt)`` and a
#            repaint-mangled ``• Working  1m 01s • esc to interrupt)`` that lost its opening paren
#            (so neither `^Working \(` nor the bare `^Working <digits>$` form matched) — both
#            landed in chat as prose. Matching the affordance itself is the structural rule: it is
#            the TUI telling the operator a key will cancel the turn, never something a reply says.
#            Checked HERE, on the raw line, so it covers a ●-marked frame, a bare continuation row
#            inside an open turn, and a scrolled-tail row in one place.
#   ``─ Worked for 1m 14s ──────────────`` the turn-timing divider codex closes a turn with. The
#            ``_BANNER_RE`` separator rule below is ANCHORED (``^─{5,}``), and this divider carries
#            its label INSIDE the rule — ONE leading ``─``, the text, then the long run — so it
#            matched nothing and rode into chat as the last "paragraph" of the reply (found by the
#            auditor in this card's own first VALIDATED report, entry 9). The structural signal is
#            the RULE ITSELF: a run of 5+ box-drawing horizontals anywhere on the line. Prose uses
#            the em-dash ``—`` (U+2014); ``─`` (U+2500) is a drawing character a sentence never
#            contains, let alone five in a row — so this is position-independent without being
#            able to eat a real reply.
_CX_LINE_CHROME_RE = re.compile(
    r'^›|^↳|^[└⎿⌐]\s*$|\s·\s+~?/|^\d+\s+[+-]|esc to interrupt|[─━═]{5,}')

# ── the status frame, matched by SHAPE because its TEXT cannot be trusted ─────────────────────
# Third live finding in this card, and the one that retires phrase-matching for these lines: the
# probe captured ``Working  37s • esc to inte rupt)`` — pyte's repaint had split "interrupt" AND
# DROPPED a character ("inte rupt" is missing an r). So the `esc to interrupt` literal above misses
# it, `^Working \(` misses it (the paren is gone), and `^Working(\s+\d+)+$` misses it (there is a
# unit and an affordance). Whitespace-insensitive matching would not have saved it either — the
# character loss is real, not just wrapping.
#
# What a repaint CANNOT mangle is the frame's shape: codex's status line opens with its status verb
# and carries an ELAPSED-TIME token (``0s`` / ``37s`` / ``1m``), and it is not a sentence.
# Two discriminators keep real prose safe, and the existing prose-survival tests pin both:
#   * a DURATION token with a unit — "Working through the 3 failing tests" has bare numerals and
#     survives, as does "Working 9 21 items still remain in the queue";
#   * the line must NOT end in sentence punctuation — a frame ends on ``)`` or a digit, so a real
#     sentence like "Working on the migration took 20s." still lands in chat.
#
# The optional ``●``/``•`` prefix is load-bearing: this is checked on the RAW line, before the
# marker is stripped, so that one rule covers a marked frame, a bare continuation row inside an
# open turn, and a scrolled-tail row — the same three paths the other raw-line rules cover.
_CX_STATUS_FRAME_RE = re.compile(
    r'^(?:[●•]\s*)?(?:Working|Starting)\b.*?\b\d+(?:\.\d+)?\s*(?:ms|s|m|h)\b.*[^.!?]$')

# ── the background-terminal tool gutter, UN-GLYPHED (the card's named leak candidate) ─────────
# The ``^↳`` rule above only catches the form that still carries its connector glyph. codex also
# emits the same tool note with NO glyph at all, and the live store proves it is the COMMON case —
# 542 instances across pane_logs/chat_history, in two shapes:
#     Waited for background terminal · <the command it ran>        the command echo → tool_calls
#     Waiting for background terminal     47                       a progress counter → nothing
# Both were reaching chat as assistant prose. The harness leak table has flagged this line since
# the first rework, so check and parser DISAGREED; it never fired end-to-end only because none of
# the three probe prompts starts a background terminal.
#
# Anchored at line start, which is the whole anti-overreach argument and is pinned by the existing
# test: "I interacted with the background terminal to stop the server, then verified it was down."
# is a SENTENCE about the terminal — it starts with "I", not with the gutter's verb. The trailing
# ``[^.!?]$`` adds the same discriminator the status-frame rule uses: a gutter line ends on the
# command or a counter, a real sentence ends on punctuation.
_CX_BG_TERMINAL_RE = re.compile(
    r'^(?:[●•↳]\s*)?(?:Waited for|Waiting for|Interacted with)\s+background terminal\b.*[^.!?]$')

# ── a gutter line that WRAPPED (the second half of the same leak) ─────────────────────────────
# Verified against the live store, and it settles a question the supervisor raised: a tool-gutter
# line DOES wrap at the pane width. 362 lines of exactly 300 columns (config.PANE_SPAWN_COLS) sit
# in pane_logs/chat_history, and every one of the 10 background-terminal lines at >=290 columns is
# followed by a marker-less row holding the REST of its command ("vtt.server --host 127.0.0.1
# --port 18077", "…operator_settings.yaml PYTHONPATH=…"). That row carries no ↳ and no ●, so
# dropping only the first row leaves its tail behind as prose — which is exactly what the
# supervisor observed attaching to a turn.
#
# The structural signal is the WRAP itself: a row that continues a wrapped line is preceded by a
# row that filled the terminal's full width. The width is derived from the capture rather than
# assumed, so this holds at any pane size. _CX_WRAP_MIN_COLS keeps a short screen (where the
# longest line is nowhere near a terminal width) from ever arming the rule, and the cascade only
# ever follows a line we ALREADY dropped as chrome — a wrapped PROSE line is untouched, because
# continuing the open turn is the correct thing to do with it.
_CX_WRAP_MIN_COLS = 100


def wrap_width(clean: List[str]) -> int:
    """The capture's own wrap column, or 0 when this screen shows no evidence of wrapping.

    Evidence is two or more rows of the SAME maximal length at or beyond a plausible terminal
    width: one long row is just a long row, but rows repeatedly stopping at the identical column
    is the terminal breaking them there.
    """
    if not clean:
        return 0
    width = max(len(l) for l in clean)
    if width < _CX_WRAP_MIN_COLS:
        return 0
    return width if sum(1 for l in clean if len(l) == width) >= 2 else 0
# ASSISTANT-content chrome, checked AFTER the ●/• marker is stripped — codex's terse tool-activity
# HEADERS ride the same marker as prose (a real reply is a full sentence; these are not):
#   ``Ready.``  idle · ``Working (6s • esc to interrupt)``  spinner · ``Working  9  21``  the BARE
#   spinner-frame (the "Working" codeword + only its counter numbers, no parenthesis — the settled
#   pyte frame of the animating spinner; the counters VARY per frame, which is exactly why they spam
#   entries) · ``Ran <cmd>``  shell call · ``Explored``  file-read header · ``Added snake.py (+117 -0)``
#   / any ``(+N -M)`` diff-stat summary (the file write/delete → code_history, not chat) · ``You have N usage
#   limit resets available. Run /usage …`` and other ``Run /<cmd> …`` startup notices.
# NOTE: the `(+N -M)` diff-stat is matched ONLY as the codex write SUMMARY (`Added/Edited/Created/
# Deleted <file> (+N -M)`), anchored — a real reply ("the build shrank the binary (+12 -40)") also
# contains a parenthetical diff-stat and must survive. Likewise the bare ``Working <numbers>`` is
# anchored whole-line (`^Working(\s+\d+)+$`) so a real reply ("Working 9 21 items remain…")
# SURVIVES — only a lone "Working" followed by nothing but counter numbers is chrome.
_CX_CONTENT_CHROME_RE = re.compile(
    r'^Ready\.$|^Working \(|^Working(?:\s+\d+)+$|^Ran\s|^Explored\b'
    r'|^(?:Added|Edited|Created|Deleted)\s+\S+\s+\(\+\d+ -\d+\)'
    r'|^You have \d+ usage limit|Run /usage\b')

# ── the 0.144x TOOL GUTTER, matched as a FAMILY (validation nro 4, run 2026-07-25_0005) ────────
# Every one of these rows was DISPLAYED by the live step-5 sweep (pane c93fb1a82d63) and leaked
# into chat as assistant prose. They are tool activity — recorded in tool_calls, never
# conversation. Codex marks them with the same ``•`` bullet as prose, so the family is matched
# on the ROW's shape with an optional bullet prefix, exactly like the status-frame rule:
#   ``Updated Plan`` · ``Viewed Image`` · ``Finished waiting`` · ``Searching/Searched the web``
#   ``Calling|Called <server>.<method>(…`` / bare ``Calling|Called`` (MCP)
#   ``Spawned|Closed|Resuming|Resumed|Sent input to <uuid>`` · ``Waiting for <uuid|agents>``
#   ``Started `<goal>``` / ``Interacted with `<goal>``` (goal-named sub-agent renders)
#   the multi-file write header ``Edited 2 files (+0 -6)``
# Anti-overreach is structural: the MCP form requires the dotted ``server.method(`` shape, the
# uuid forms require a real uuid, the goal forms require the backtick, and the verb forms are
# anchored at the ROW START — a sentence about waiting/calling/plans begins with its subject
# ("I was waiting for the results…", "He called the shots…"), which the anchors never match.
_CX_TOOL_GUTTER_RE = re.compile(
    r'^(?:[•●]\s*)?(?:'
    r'Updated Plan\b|Viewed Image\b|Finished waiting\b'
    r'|(?:Searching|Searched) the web\b'
    r'|(?:Calling|Called)(?:\s+[\w.]+\.\w+\(|\s*$)'
    r'|(?:Spawned|Closed|Resuming|Resumed|Sent input to)\s+'
    r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
    r'|Waiting for\s+(?:agents(?:\s*$|[^a-z])|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})'
    r'|(?:Started|Interacted with)\s+`'
    r'|(?:Added|Edited|Created|Deleted)\s+\d+\s+files?\s+\(\+\d+ -\d+\)'
    r')')
# …and while a gutter row's block is open, its sub-rows drop too: the indented JSON body of an
# MCP result, the ✔/□ plan checklist, the wrapped identity continuation — all sit at a DEEPER
# indent (>= 4 spaces) than codex's prose continuation gutter (2 spaces), so the block is
# dropped while rows are deeply indented or `└`-led, and ends at the first row that is not.
_CX_GUTTER_SUBROW_RE = re.compile(r'^\s{4,}\S')

# ── tool-call detection (Claude-style names; Codex shows the same in the rendered terminal) ──
_TOOL_RE = re.compile(
    r'^(Bash|Read|Write|Edit|Glob|Grep|LS|WebFetch|WebSearch|'
    r'Task|Agent|NotebookRead|NotebookEdit|MultiEdit|'
    r'AskFollowupQuestion|TodoRead|TodoWrite|'
    r'mcp__\w+)\s*[\(\[]',
    re.IGNORECASE,
)

# Leaked terminal control sequences pyte doesn't consume — CPR (ESC[<row>;<col>R, shown as
# ^[[11;1R) and OSC 11 ; rgb:... color replies. Stripped up front so a stale repaint after an OSC
# reply is never promoted to a submitted user turn.
_ESC_ARTIFACT_RE = re.compile(r'\x1b\[[\d;?]*[A-Za-z]|\^\[\[[\d;]+[A-Za-z]')
_OSC_RGB_ARTIFACT_RE = re.compile(
    r'(?:\x1b\]|\^\[\]|\])1[0-9];rgb:'
    r'[0-9A-Fa-f]{1,4}/[0-9A-Fa-f]{1,4}/[0-9A-Fa-f]{1,4}'
    r'(?:\x07|\x1b\\)?'
)


def _is_tool_call(text: str) -> bool:
    return bool(_TOOL_RE.match(text.strip()))


# ── the SCROLLED INTERIOR of a tall reply (live-validated 2026-07-19, run 0006) ───────────────
# pyte keeps no usable history past the visible screen, so a reply TALLER than the pane eventually
# renders as a screen with NO role marker on it at all: the `●` that opened the turn has scrolled
# off the top, and every visible row is a bare continuation row in the `● ` gutter. The main loop
# below assigns those rows to `role`, which is None on such a screen, so they were all discarded —
# the LIVE probe caught a 10.9k-char story losing its final two paragraphs exactly this way (the
# fullest chat entry stopped at "…which platform went west.", two paragraphs short of the end, and
# the final screen parsed to ZERO lines).
#
# The recovery is deliberately narrow, and it is a STRUCTURAL claim, not a vocabulary one: a codex
# screen carrying not one `❯`/`●` marker, whose substance is rows sitting in the continuation
# gutter, IS the middle of an assistant turn — there is nothing else it can be. Guards, so this can
# never promote chrome:
#   * ZERO role markers anywhere on the screen. A screen with any marker takes the completely
#     unchanged path below, so every previously-passing screen parses byte-identically.
#   * the rows must sit in the GUTTER (`^  \S` — two leading spaces, codex's continuation indent).
#     The startup banner box rows (`╭──`, `│ >_ OpenAI Codex`) begin at column 0 and are excluded.
#   * at least 2 such rows AND _MIN_TAIL_CHARS of text — a boot screen's lone `  Tip: …` row can
#     never reach that, a scrolled reply interior always does.
_GUTTER_ROW_RE = re.compile(r'^  \S')
_MIN_TAIL_ROWS = 2
_MIN_TAIL_CHARS = 200


def _scrolled_tail(clean: List[str], osc_dirty: List[bool]) -> List[str]:
    """Rows of a marker-less screen that are the scrolled interior of an assistant turn, else []."""
    rows: List[str] = []
    for line, had_osc in zip(clean, osc_dirty):
        stripped = line.strip()
        if not stripped:
            if rows:
                rows.append("")
            continue
        if had_osc:
            continue
        if _USER_RE.match(stripped) or _ASST_RE.match(stripped):
            return []          # a marker IS present — not a scrolled interior; leave the old path
        if (_BANNER_RE.match(stripped) or _EMPTY_PROMPT_RE.match(stripped)
                or _CX_LINE_CHROME_RE.search(stripped) or _CX_STATUS_FRAME_RE.match(stripped)
                or _CX_BG_TERMINAL_RE.match(stripped) or _CX_TOOL_GUTTER_RE.match(stripped)
                or _DONE_RE.match(stripped)
                or _RESULT_RE.match(line) or _CX_CONTENT_CHROME_RE.search(stripped)):
            continue
        if not _GUTTER_ROW_RE.match(line):
            continue           # not in the continuation gutter (banner box, stray column-0 text)
        rows.append(stripped)
    while rows and not rows[-1].strip():
        rows.pop()
    body = [r for r in rows if r.strip()]
    if len(body) < _MIN_TAIL_ROWS or sum(len(r) for r in body) < _MIN_TAIL_CHARS:
        return []
    return rows


#: This parser branches on `include_tools` and can emit tool rows. See the contract test.
EMITS_TOOL_ROWS = True


def parse(lines: List[str], include_tools: bool = True) -> List[str]:
    """Convert a Codex CLI PTY capture into the transcript marker-line format.

    ``include_tools=False`` (Conversation tab) → user + assistant text only;
    ``include_tools=True`` (All tab) → also tool calls + results as ``[tool: …]`` / ``[result: …]``.
    """
    out: List[str] = []
    role = None        # "user" | "assistant" | None
    buf: List[str] = []
    in_tool = False    # inside a tool-call block (results follow)

    raw_lines = [raw.rstrip() for raw in lines]
    osc_dirty = [bool(_OSC_RGB_ARTIFACT_RE.search(raw)) for raw in raw_lines]
    clean = [
        _OSC_RGB_ARTIFACT_RE.sub("", _ESC_ARTIFACT_RE.sub("", raw))
        for raw in raw_lines
    ]

    # A reply taller than the pane scrolls its own `●` marker off the screen; recover that
    # marker-less interior as assistant prose (see _scrolled_tail). Returns [] — leaving the loop
    # below completely unchanged — for every screen that still carries a role marker.
    tail = _scrolled_tail(clean, osc_dirty)
    if tail:
        return ["● assistant", *tail, ""]

    def flush():
        nonlocal role, buf
        if not role:
            buf = []
            return
        while buf and not buf[-1].strip():
            buf.pop()
        if buf:
            out.append("❯ user" if role == "user" else "● assistant")
            out.extend(buf)
            out.append("")
        role = None
        buf = []

    wrap_w = wrap_width(clean)
    carry = False      # the previous row was DROPPED chrome that filled the width — this row is its tail
    gutter = False     # inside a dropped tool-gutter block (0.144x family): its sub-rows drop too

    for line, raw_had_osc in zip(clean, osc_dirty):
        stripped = line.strip()

        # Empty line
        if not stripped:
            carry = False
            if role and buf:
                buf.append("")
            continue

        # Inside a dropped tool-gutter block: its deeply-indented sub-rows (MCP JSON, plan
        # checklist, the wrapped identity continuation) and `└` rows drop with it. The first
        # row at any other indent ENDS the block and is handled normally (prose continuation
        # sits in the 2-space gutter — it can only be the reply resuming).
        if gutter:
            if _CX_GUTTER_SUBROW_RE.match(line) or _RESULT_RE.match(line) \
                    or re.match(r'^\s*[✔□]\s', line):
                continue
            gutter = False

        # Continuation of a wrapped chrome line (see wrap_width): drop it, and keep carrying while
        # the rows themselves keep filling the width — a long command can wrap more than once.
        if carry:
            carry = bool(wrap_w) and len(line) >= wrap_w
            continue

        # OSC color replies are terminal-control artifacts; don't promote leftover text to chat.
        if raw_had_osc:
            continue

        # Banner / status bar / separator → always discard
        if _BANNER_RE.match(stripped) or _EMPTY_PROMPT_RE.match(stripped):
            continue

        # codex input-box (`› …`), footer (`<model> · <cwd>`), numbered diff line → never prose.
        # Just skip (don't flush) so it can't be appended to the open turn, and a real continuation
        # of that turn still lands correctly.
        if (_CX_LINE_CHROME_RE.search(stripped) or _CX_STATUS_FRAME_RE.match(stripped)
                or _CX_BG_TERMINAL_RE.match(stripped)):
            carry = bool(wrap_w) and len(line) >= wrap_w
            continue

        # The 0.144x tool gutter (MCP / plan / sub-agent / search / image / multi-file headers):
        # tool activity, never conversation — drop the header and open its sub-row block.
        if _CX_TOOL_GUTTER_RE.match(stripped):
            gutter = True
            continue

        # Turn-complete spinner (✻ / ⊛ / *)
        if _DONE_RE.match(stripped):
            flush()
            in_tool = False
            continue

        # Tool-result line (└ prefix)
        if _RESULT_RE.match(line):
            if include_tools and in_tool:
                out.append(f"[result: {stripped}]")
            continue

        # ── user prompt: ❯ text ──────────────────────────────────────────────
        m = _USER_RE.match(stripped)
        if m:
            flush()
            in_tool = False
            role = "user"
            buf = [m.group(1)]
            continue

        # ── assistant line: ● text or tool ───────────────────────────────────
        m = _ASST_RE.match(stripped)
        if m:
            content = m.group(1).strip()
            # codex status (`Ready.`, `Working (…)`) + executed shell command (`Ran <cmd>`, a tool
            # call) ride the same ● / • marker as prose — drop them (Ran is captured in tool_calls).
            # `.search` (not `.match`): the `(+N -M)` diff-stat sits at the END of `Added <file> …`.
            if _CX_CONTENT_CHROME_RE.search(content):
                flush()
                in_tool = False
                continue
            if _is_tool_call(content):
                flush()
                in_tool = True
                if include_tools:
                    out.append("● assistant")
                    out.append(f"[tool: {content}]")
                    out.append("")
            else:
                flush()
                in_tool = False
                role = "assistant"
                buf = [content] if content else []
            continue

        # Inside a tool block — capture as result or skip
        if in_tool:
            if include_tools and stripped:
                out.append(f"[result: {stripped}]")
            continue

        # ── Plain text content (continuation of the current turn) ──────────────
        if role:
            buf.append(stripped)
        # Unknown line outside any turn → discard

    flush()
    return out
