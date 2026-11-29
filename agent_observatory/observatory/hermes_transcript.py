"""hermes_transcript.py — build a conversation transcript from a Hermes (Nous · MiniMax) capture.

Hermes paints each chat reply INSIDE a box (``╭─ ⚕|✻ Hermes ─╮ … ╰─╯``), tool activity in a
``┊`` gutter (✍, 💻 preparing…, 💻 $ cmd, review diff), file writes as RAW unified diffs, and a
``⚕ MiniMax-M3 │ …`` status footer. Only the box PROSE is chat — the rest (especially the
diff/code body, the live input widget, the startup banner, and leaked cursor-position-report
artifacts ``^[[11;1R``) must never leak into the transcript.

This is hermes's dedicated parser (sibling of ``grok_transcript.py`` etc.): the Hermes-specific
glyph rules + box state machine live HERE, in one place. ``app._screen_parser_for`` routes every
hermes capture straight here (live Conversation view, the sweep, and — via ``app._parse_recorded``
— the recordings page), so a hermes fix lands HERE and never in any shared file.

It emits the SAME role-marker line stream the browser's ``parseTranscriptLines`` consumes::

    ❯ user
    <text>

    ● assistant
    <box prose>
    [tool: …]        only when include_tools=True

Self-contained (it carries its own copies of the shared Claude markers Hermes also paints —
``●``/``❯``/``└``/``✻`` — to avoid coupling back to pty_transcript). Pure stdlib, no I/O —
safe in the read-only observatory/ package.

Extracted verbatim from pty_transcript.py (the Wavefront-only branches dropped — Wavefront
never co-occurs with a Hermes capture), and gated byte-identical against the old behaviour by
tests/test_hermes_transcript.py.
"""
import re
from typing import List

from . import screen_dewrap
from . import hermes_code_history

# ── Claude Code role markers Hermes also paints (● user-history, box prose flows through) ──
_USER_RE  = re.compile(r'^[❯＞>]\s+(.+)')
_ASST_RE  = re.compile(r'^[●•]\s*(.*)')
_DONE_RE  = re.compile(r'^[✻⊛✱*]\s+')   # any ✻ line = status/timing, never content
_RESULT_RE = re.compile(r'^[└⎿⌐]\s+|^\s+[└⎿⌐]\s+')
_BANNER_RE = re.compile(
    r'^Claude Code v\d|^Sonnet\s|^~/|^Feature of the week|'
    r'^▶▶|^⏵⏵|^▸\s+auto|^─{5,}|^━{5,}|^={5,}|^\-{5,}|'
    r'automodeon|shift\+tabtocycle|esctointerrupt|'
    r'Welcome to Hermes Agent|hermes dashboard embeds|'
    r"You've used \d+%|weekly limit|resets |^\(B$",
    re.IGNORECASE,
)
_EMPTY_PROMPT_RE = re.compile(r'^[❯＞>]\s*$')
_TOOL_RE = re.compile(
    r'^(Bash|Read|Write|Edit|Glob|Grep|LS|WebFetch|WebSearch|'
    r'Task|Agent|NotebookRead|NotebookEdit|MultiEdit|'
    r'AskFollowupQuestion|TodoRead|TodoWrite|'
    r'mcp__\w+)\s*[\(\[]',
    re.IGNORECASE,
)


def _is_tool_call(text: str) -> bool:
    return bool(_TOOL_RE.match(text.strip()))


# ── Hermes (Nous · MiniMax) TUI markers ───────────────────────────────────────
# Hermes v0.22 paints ☤ (caduceus) where older builds painted ⚕ — on the reply-box top
# (``╭─ ☤ Hermes ─``) and the status footer (``☤ local-qwen │ …``); both glyphs are accepted.
_HERMES_BOX_TOP_RE  = re.compile(r'^[\s│┃|]*[╭┌╒╓╔─━][─━╌╴\s☤⚕✻✶✽✳✱*•]*Hermes\b')  # reply box opens
_HERMES_BOX_BOT_RE  = re.compile(r'^╰[─╌╴╶\s]*╯?\s*$')       # reply box closes
_HERMES_GUTTER_RE   = re.compile(r'^[┊╎┆]\s')               # tool/activity gutter
_HERMES_STATUS_RE   = re.compile(r'^[☤⚕✻✶✽✳✱*•]\s+.*│.*│')    # MiniMax status footer (glyph + ≥2 pipes)
_HERMES_MINIMAX_RE  = re.compile(r'(?:^|[☤⚕✻✶✽✳✱*•]\s*)MiniMax\b|MiniMax-M\d', re.IGNORECASE)
_BORDER_ONLY_RE     = re.compile(r'^[╭╮╰╯│┃├┤┬┴┼─━╌╍┄┅┈┉┊┋╔╗╚╝═║╠╣╦╩╬╪╫\s]+$')  # pure box-drawing chrome (incl. the double-line ╔╝ version box)
_HERMES_DIFF_HDR_RE = re.compile(
    r'^(?:@@ |---\s|\+\+\+\s|diff --git\b|review diff\b)'    # unified-diff / git headers
    r'|^[ab]/\S.*\s(?:→|->)\s[ab]/\S')                       # "a/path → b/path"
_DIFF_BODY_RE       = re.compile(r'^[+\-@ ]')               # consulted ONLY inside an open diff block
_HERMES_TOOL_CMD_RE = re.compile(r'[$❯]\s+(.+?)(?:\s+[\d.]+\s*s)?\s*$')  # "💻 $ cmd  0.1s"

# Leaked terminal control sequences pyte doesn't consume (CPR ^[[11;1R, OSC 11 colour replies).
_ESC_ARTIFACT_RE = re.compile(r'\x1b\[[\d;?]*[A-Za-z]|\^\[\[[\d;]+[A-Za-z]')
_OSC_RGB_ARTIFACT_RE = re.compile(
    r'(?:\x1b\]|\^\[\]|\])1[0-9];rgb:'
    r'[0-9A-Fa-f]{1,4}/[0-9A-Fa-f]{1,4}/[0-9A-Fa-f]{1,4}'
    r'(?:\x07|\x1b\\)?'
)

# Hermes' live input widget (command-hint bar, ›/❯ prompt, queued-count digit, timer glyph).
_HERMES_HINT_RE   = re.compile(r'msg=interrupt|/queue\b|/steer\b|/bg\b|Ctrl\+C\s+cancel', re.I)
_HERMES_PROMPT_RE = re.compile(r'^[‡\s]*[›❯]\s*$')        # the empty live input prompt line
_HERMES_CLOCK_RE  = re.compile(r'^[\s‡]*[⊙⏲⏱◷◴◵◶🕐-🕧]\s*\d*\s*[smhd]?\s*$')  # lone timer glyph
_HERMES_SPINNER_RE = re.compile(
    r'(deliberating|synthesizing|formulating|pondering|cogitating|musing|thinking|analyzing'
    r'|reasoning|crunching|noodling|mulling|ruminating|percolating|brewing|contemplating)\.\.\.',
    re.IGNORECASE,
)
# Hermes' STARTUP tool/skill banner that leaks into the box during the banner→chat transition.
_HERMES_FRAMED_RE = re.compile(r'^[│┃]\s')   # a box-side-framed panel line, never reply prose
_HERMES_BANNER_TEXT_RE = re.compile(
    r'^Welcome to Hermes Agent|^Initializing agent\b|Type your message or /help'
    r'|^✦?\s*Tip:|names your session|\d+\s*tools?\s*·\s*\d+\s*skills?'
    r'|commits behind|Available (?:Tools|Skills)\b|more toolsets'
    r'|NOUS HERMES|Hermes Agent v|provider:\s*minimax|MCPs you can install'
    r'|^commands\.?$|^code_execution,|^delegation,|^session_search,',
    re.IGNORECASE,
)
_HERMES_STATUS_FRAGMENT_RE = re.compile(
    r'(?:\d+(?:\.\d+)?K/512K|[█░]{2,}|[⊙⏱⏲]|\b\d+h\b|\b\d+m\b|\b\d+s\b|^\d+\s*%)'
)
_HERMES_BARE_TOOL_RE = re.compile(r'^(?:💻|✍️?|✎)\s+(.+?)\s*$')
# Hermes appends a column-aligned run time to each tool command, in TWO forms: the parens form
# "cmd (0.1s)" and the bare trailing "cmd  0.1s" (≥2 spaces before the time). When the command
# wraps, the tail (e.g. `nt('syntax ok')"  0.1s`) lands on its own line — match either form so the
# orphaned tail is dropped, not recovered as prose. The ≥2-space guard keeps real prose that ends
# "...in 5s" (single space) intact.
_HERMES_TIMED_CMD_RE = re.compile(r'.+\(\s*\d+(?:\.\d+)?s\s*\)\s*$|.+\s{2,}\d+(?:\.\d+)?s\s*$')
# Hermes' diff-truncation note ("… omitted 21 diff line(s) across 1 additional file(s)/section(s)")
# is file-write rendering chrome, never reply prose.
_HERMES_DIFF_OMIT_RE = re.compile(r'omitted\s+\d+\s+diff\s+line', re.IGNORECASE)
_HERMES_USER_HISTORY_RE = re.compile(r'^[●•]\s+(.+)$')

# ── the strip feed's REPAINT FRAME ────────────────────────────────────────────
# The archive sweep hands hermes the ANSI-stripped PTY history (runtime/loops.py:
# capture(scrollback=LIVE_PANE_SCROLLBACK)), not the rendered screen. In that stream hermes
# redraws its whole footer after EVERY painted content row, so one reply arrives as
#
#     ╭─ ⚕ Hermes ─…            <- box opens
#     <prose row>
#     '' / '(⊙_⊙) reflecting…' / ' ' / '⚕ MiniMax-M3 │ … │ ⏱ 21s' / ──── / ⚕ ❯ msg=interrupt…
#     <prose row>
#     …
#     ╰─…╯                      <- box closes
#
# Every one of those chrome rows used to CLOSE the box (flush + hermes_box_open = False), so the
# next prose row hit the "a box is visible but not open" rule and was dropped — live 2026-07-26
# a full protocol run stored 6 user turns and ZERO assistant turns. Inside an open box the frame
# is therefore TRANSPARENT: only ╰──╯ (or a new box / the ┊ gutter / a ● user row) closes a turn.
_HERMES_RULE_ONLY_RE = re.compile(r'^[─━╌╴\s]+$')     # the frame's horizontal rules (NOT ╰──╯)
# The elapsed-time counter, repainted at column 0 — as a bare number while it counts seconds and
# as a duration token once it rolls over ('10s', '1m', '1s'; live 2026-07-26 four of those landed
# INSIDE a stored story). Box prose always carries hermes' left margin, so the col-0 anchor keeps
# a reply that really is "10s" out of the filter — hermes indents box prose by 4, the counter by
# 0-1 (live: ' 1s' landed at the head of a stored section), so the margin separates them cleanly.
_HERMES_FRAME_COUNTER_RE = re.compile(r'^ {0,2}\d{1,4}(?:\.\d+)?\s*[smhd]?(?:\s+\d{1,3}\s*[smhd])?$')
# The spinner by SHAPE — kaomoji + lower-case verb + ellipsis ("(⊙_⊙) reflecting…", "ಠ_ಠ mulling…").
# _HERMES_SPINNER_RE enumerates verbs and one live run painted 17 of them (reflecting / processing /
# brainstorming are not in that list), so inside the box the shape rule is the one that must hold.
_HERMES_KAOMOJI_SPINNER_RE = re.compile(r'^[^A-Za-z]*[a-z]{3,}\.\.\.$')


def _is_frame_chrome(stripped: str, raw: str) -> bool:
    """True if ``stripped`` is one of the strip feed's per-row repaint-frame rows.

    Blank rows are NOT included — the caller keeps them (they may be a real paragraph gap; the
    frame's own padding collapses at flush). ``raw`` is the un-stripped row: the elapsed-seconds
    counter is always painted at column 0, while real box prose carries hermes' left margin, so
    an INDENTED number stays chat.
    """
    if not stripped:
        return False
    return bool(
        _HERMES_HINT_RE.search(stripped)
        or _HERMES_PROMPT_RE.match(stripped)
        or _HERMES_CLOCK_RE.match(stripped)
        or _HERMES_SPINNER_RE.search(stripped)
        or _HERMES_KAOMOJI_SPINNER_RE.match(stripped)
        or _HERMES_STATUS_RE.match(stripped)
        or _HERMES_MINIMAX_RE.search(stripped)
        or ("│" in stripped and _HERMES_STATUS_FRAGMENT_RE.search(stripped))
        or _HERMES_RULE_ONLY_RE.match(stripped)
        or _HERMES_FRAME_COUNTER_RE.match(raw)
    )

# Hermes STARTUP banner signature — the version box, the toolsets list, the welcome greeting,
# and the `✦ Tip:` hints (which wrap across lines, so "✦ Tip: …" / "…/.well-known/skills/… —
# the skills hub discovers them" / "automatically." leak their continuation as fake prose).
# These strings appear ONLY at startup, never inside a real reply. Used start-anchored: the
# WHOLE capture is dropped only when one of these is present AND no ╭─ Hermes reply box has
# opened yet (a real reply always opens a box) — so this can never filter good chat content.
_HERMES_STARTUP_RE = re.compile(
    r'Welcome to Hermes Agent'
    r'|Hermes Agent v\d'
    r'|·\s*\d+\s*tools?\s*·\s*toolsets:'
    r'|\bprovider:\s*minimax'
    r'|^[✦✧❉❊✸✹✺∗*]\s*Tip:',      # the ✦ bullet, NOT a bare "Tip:" (which a real reply may use)
    re.IGNORECASE,
)


def sweep_signature_lines(lines: List[str]) -> List[str]:
    """The repaint-frame-free view of a hermes capture — the archive sweep's SKIP SIGNATURE.

    Hermes never goes quiet. Its footer repaints a ticking clock (``⏲ 59s │ ✓ 6m``) every
    second, and while it sits at the prompt it also paints a bare elapsed-seconds counter at
    column 0. On the strip feed those repaints ARRIVE AS NEW ROWS: an idle pane grew its
    capture by 44 rows in 12 s (live 2026-07-26, pane 7b84503383db). So ptyd's
    ``last_activity`` tracks wall clock and the raw capture hash changes forever — the archive
    sweep's activity pre-gate AND its content watcher (``runtime.loops._archive_chat_history_once``)
    could never skip an idle hermes pane, and every sweep re-parsed it and re-synced three stores
    that never changed.

    Dropping the repaint-frame rows (``_is_frame_chrome``: the footer, the hint bar, the rules,
    the spinner, the clock, the counter) and the blank padding they leave behind yields exactly
    the rows that carry CONTENT, so an idle pane's signature repeats and the sweep skips it,
    while any new prose / ``┊`` gutter / diff row changes it on the next tick.

    Signature ONLY — never a parse. The sweep still parses the FULL capture when it does run, so
    nothing here can drop data from a transcript. The one-directional worst case is a row wrongly
    masked: that pane is swept LATE (until the next unmasked row lands), never wrongly.
    """
    out: List[str] = []
    for raw in lines or []:
        line = _OSC_RGB_ARTIFACT_RE.sub("", _ESC_ARTIFACT_RE.sub("", str(raw).rstrip()))
        # A repaint can glue the hint bar in front of a ``┊`` tool row (the 300x300 spawn
        # geometry does it to every one). Re-anchor before judging, or the chrome prefix would
        # mask a row that carries a real tool call and the sweep would skip the pane that ran it.
        line = hermes_code_history.unglue_gutter(line)
        stripped = line.strip()
        if not stripped:
            continue                       # the frame's blank padding
        if _is_frame_chrome(stripped, line):
            continue
        out.append(stripped)
    return out


def looks_like_hermes(lines: List[str]) -> bool:
    """True if a capture is Hermes output (a reply box, the ┊ gutter, the MiniMax footer, the
    input hint bar, a bare tool line, or the startup banner anywhere). Kept as a public helper for
    callers that want to sniff a hermes capture; routing is now by kind via ``app._screen_parser_for``."""
    clean = [
        _OSC_RGB_ARTIFACT_RE.sub("", _ESC_ARTIFACT_RE.sub("", str(raw).rstrip()))
        for raw in lines
    ]
    return any(
        _HERMES_BOX_TOP_RE.search(c)
        or _HERMES_GUTTER_RE.match(c.strip())
        or _HERMES_STATUS_RE.match(c.strip())
        or _HERMES_MINIMAX_RE.search(c.strip())
        or _HERMES_HINT_RE.search(c.strip())
        or _HERMES_BARE_TOOL_RE.match(c.strip())
        or _HERMES_BANNER_TEXT_RE.search(c.strip())
        for c in clean
    )


# ── de-wrap pyte SCREEN character-wraps ───────────────────────────────────────
# Hermes prints a long reply as ONE logical line; the pyte grid (fixed width W) hard-wraps it into
# full-width rows, splitting words MID-CHARACTER ("…the shape of her vo" / "ice."). The raw ring
# (render=strip) keeps "voice." intact, but hermes chat is parsed from the SCREEN render, so the
# split leaks into the Conversation and reads as cut mid-word (and the differing wrap point even
# defeats turn-dedup, so the same reply repeats). A screen row whose visible length == W is a wrap
# continuation point; the next prose row continues it. Structural rows (borders, gutters, box
# header/footer, role markers, blanks) are never merged and never count as a full prose row, so
# prose is never glued to chrome. Word-boundary wraps (the space falls at the edge -> the row is
# W-1 after the grid trims it) simply stay as a line break — no mangled word, which is the point.
_WRAP_MIN_WIDTH = screen_dewrap.WRAP_MIN_WIDTH   # kept as a name for tests; the floor lives in screen_dewrap


def _is_wrap_barrier(line: str) -> bool:
    """A row that must never be merged as a wrap continuation, nor counted as a full prose row."""
    s = line.strip()
    if not s:
        return True
    if s[0] in "│┃┊╎┆╭╮╰╯├┤┬┴┼":
        return True
    return bool(
        _BORDER_ONLY_RE.match(s) or _HERMES_BOX_TOP_RE.match(s) or _HERMES_BOX_BOT_RE.match(s)
        or _HERMES_GUTTER_RE.match(s) or _HERMES_STATUS_RE.match(s) or _HERMES_FRAMED_RE.match(s)
        or _HERMES_PROMPT_RE.match(s) or _USER_RE.match(s) or _ASST_RE.match(s)
    )


def _dewrap_screen_wraps(lines: List[str]) -> List[str]:
    """Rejoin pyte SCREEN character-wraps so a word split across the grid edge ('vo' / 'ice') is one
    token again ('voice'). Thin wrapper over the shared screen_dewrap mechanism with hermes' own
    chrome barrier (borders, box header/footer, gutters, status, role markers)."""
    return screen_dewrap.dewrap(lines, _is_wrap_barrier)


def parse(lines: List[str], include_tools: bool = True, require_complete: bool = True) -> List[str]:
    """Convert a Hermes PTY capture into the transcript marker-line format.

    Keeps ONLY the reply-box prose (+ the real user history Hermes repaints as ``● text``),
    dropping every chrome class: the ┊ tool gutter, raw diff/code bodies, the live input
    widget, the startup banner, box borders, the MiniMax status footer, and leaked CPR/OSC
    artifacts. ``include_tools=True`` surfaces the executed ``$ cmd`` as a ``[tool: …]`` note.

    ``require_complete=True`` (the default, grok's convention): a reply that OPENED a
    ``╭─ ⚕ Hermes ─╮`` box but has not yet painted its ``╰──╯`` is still streaming, and is not
    emitted. The archive sweep runs every ~8s while a long reply takes a minute, so without this
    the same turn lands once per sweep, each time a little longer — hermes' store is the
    append-only DEFAULT, whose fragment gate only catches the SHORTER re-presentation, so each
    growth step would append a new section (the duplicate class claude's nro-1 run went red on).
    Nothing is lost by waiting: the strip feed the sweep reads keeps the whole reply, so the turn
    is stored complete, in one section, the first sweep after the box closes. A block whose box
    header did NOT survive the render (the recovery path below) is unaffected — it has no ``╰``
    to wait for. Callers that intentionally want the in-flight partial pass ``False``.
    """
    lines = _dewrap_screen_wraps(lines)   # rejoin pyte char-wraps BEFORE any stripping/chrome filtering
    out: List[str] = []
    role = None        # "user" | "assistant" | None
    buf: List[str] = []
    in_tool = False    # inside a tool-call block (results follow)
    in_diff = False    # inside a Hermes raw-diff block (file write) — drop the whole body
    hermes_box_open = False  # explicit Hermes reply box is open; numeric-only prose may be real here
    asst_from_box = False    # the open assistant block was started by a ╭─ Hermes box header …
    box_closed = False       # … and its ╰──╯ has been painted (see require_complete)

    raw_lines = [str(raw).rstrip() for raw in lines]
    osc_dirty = [bool(_OSC_RGB_ARTIFACT_RE.search(raw)) for raw in raw_lines]
    clean = [
        _OSC_RGB_ARTIFACT_RE.sub("", _ESC_ARTIFACT_RE.sub("", raw))
        for raw in raw_lines
    ]
    has_hermes_box = any(_HERMES_BOX_TOP_RE.search(c) for c in clean)

    # START-ONLY banner drop: a Hermes startup screen (the version/welcome/toolsets/✦-Tip
    # banner shown BEFORE any chat) is never conversation — drop the whole capture so its
    # line-wrapped tip/skills-hub continuations can't leak as fake assistant prose. Anchored to
    # the startup signature AND the absence of a reply box: a real reply always opens a ╭─ Hermes
    # box (and header-lost recovered prose never carries the startup greeting), so good chat
    # content is never touched — exactly the "filter on start only" rule.
    if not has_hermes_box and any(_HERMES_STARTUP_RE.search(c) for c in clean):
        return []

    def flush():
        nonlocal role, buf, asst_from_box, box_closed
        if not role:
            buf = []
            asst_from_box = box_closed = False
            return
        if role == "assistant" and require_complete and asst_from_box and not box_closed:
            role, buf = None, []          # still streaming inside its box — not a turn yet
            asst_from_box = box_closed = False
            return
        while buf and not buf[-1].strip():
            buf.pop()
        while buf and not buf[0].strip():
            buf.pop(0)
        # A repaint frame pads EVERY content row with blank rows (see _is_frame_chrome), so a
        # strip-fed turn arrives with a blank run between each of its lines. Collapse any run to
        # ONE gap: that is exactly hermes' own paragraph spacing on screen, so the durable .md and
        # the screen-parsed views (/api/session_log, the recording view) carry the same body.
        if buf:
            collapsed = []
            for row in buf:
                if not row.strip():
                    if not collapsed or not collapsed[-1].strip():
                        continue
                    collapsed.append("")
                else:
                    collapsed.append(row)
            buf = collapsed
        if buf:
            out.append("❯ user" if role == "user" else "● assistant")
            out.extend(buf)
            out.append("")
        role = None
        buf = []
        asst_from_box = box_closed = False

    for line, raw_had_osc in zip(clean, osc_dirty):
        stripped = line.strip()

        # Empty line
        if not stripped:
            if role and buf:
                buf.append("")
            continue

        # OSC colour replies are terminal-control artifacts; don't promote leftover text to chat.
        if raw_had_osc:
            continue

        # A repaint frame INSIDE an open reply box is transparent — it neither ends the turn nor
        # closes the box (see _is_frame_chrome). Without this the strip feed lost every reply.
        if hermes_box_open and _is_frame_chrome(stripped, line):
            continue

        # Banner / status bar / separator → always discard
        if _BANNER_RE.match(stripped) or _EMPTY_PROMPT_RE.match(stripped):
            continue

        # Live input widget (hint bar / ›❯ prompt / queued-count digit / timer) → never chat.
        if (_HERMES_HINT_RE.search(stripped)
                or _HERMES_PROMPT_RE.match(stripped)
                or _HERMES_CLOCK_RE.match(stripped)
                or _HERMES_SPINNER_RE.search(stripped)
                or (not hermes_box_open and re.fullmatch(r'\d{1,3}', stripped))
                or (not hermes_box_open and "│" in stripped and _HERMES_STATUS_FRAGMENT_RE.search(stripped))):
            flush()
            in_tool = in_diff = False
            hermes_box_open = False
            continue
        # Reply box opens (╭─ ⚕|✻ Hermes ─╮) → start a clean assistant turn.
        if _HERMES_BOX_TOP_RE.match(stripped):
            flush()
            in_tool = in_diff = False
            hermes_box_open = True
            role = "assistant"
            buf = []
            asst_from_box, box_closed = True, False
            continue
        # Reply box closes (╰────╯) → commit the turn.
        if _HERMES_BOX_BOT_RE.match(stripped):
            box_closed = True
            flush()
            in_tool = in_diff = False
            hermes_box_open = False
            continue
        # MiniMax status footer (⚕ MiniMax-M3 │ … │ 10% │ …) → end of turn, never content.
        if _HERMES_STATUS_RE.match(stripped) or _HERMES_MINIMAX_RE.search(stripped):
            flush()
            in_tool = in_diff = False
            hermes_box_open = False
            continue
        # Bare Hermes tool/edit lines can appear without the ┊ gutter after scrollback wrapping.
        bare_tool = _HERMES_BARE_TOOL_RE.match(stripped)
        if bare_tool:
            flush()
            in_diff = False
            hermes_box_open = False
            if include_tools and stripped.startswith("💻"):
                out.append("● assistant")
                out.append(f"[tool: {bare_tool.group(1).strip()}]")
                out.append("")
            continue
        if (not hermes_box_open and _HERMES_TIMED_CMD_RE.match(stripped)
                and not _HERMES_GUTTER_RE.match(stripped)):
            # A bare/orphaned timed-command line (no ┊ gutter) — drop it. Gutter commands
            # (┊ 💻 $ cmd  0.1s) fall through to the gutter handler, which surfaces [tool: …].
            flush()
            in_tool = in_diff = False
            hermes_box_open = False
            continue
        # Tool/activity gutter (┊ ✍ / ┊ 💻 preparing… / ┊ 💻 $ cmd / ┊ review diff).
        if _HERMES_GUTTER_RE.match(stripped):
            in_diff = False
            hermes_box_open = False
            if include_tools:
                mt = _HERMES_TOOL_CMD_RE.search(stripped)
                if mt and ("$" in stripped or "❯" in stripped):
                    flush()
                    out.append("● assistant")
                    out.append(f"[tool: {mt.group(1).strip()}]")
                    out.append("")
            continue
        # Open raw-diff block (Hermes prints file writes as unified diffs) → drop the body.
        if in_diff:
            if not stripped or _DIFF_BODY_RE.match(line):
                continue
            in_diff = False   # a non-diff line ends the block — fall through to normal handling
        # Diff/git header → start dropping the block.
        if _HERMES_DIFF_HDR_RE.match(stripped):
            in_diff = True
            continue
        # Pure box-drawing border line → chrome.
        if _BORDER_ONLY_RE.match(stripped):
            continue

        # Hermes startup banner / diff-truncation note that leaked INTO a reply box → never chat;
        # drop without closing the turn.
        if (_HERMES_FRAMED_RE.match(stripped) or _HERMES_BANNER_TEXT_RE.search(stripped)
                or _HERMES_DIFF_OMIT_RE.search(stripped)):
            continue

        # Hermes prompt history: after a user submits text, the TUI repaints it as "● <text>"
        # outside the reply box. Treat it as the user's turn.
        if not hermes_box_open:
            hm = _HERMES_USER_HISTORY_RE.match(stripped)
            if hm:
                text = hm.group(1).strip()
                if text:
                    flush()
                    in_tool = False
                    role = "user"
                    buf = [text]
                    flush()
                continue

        # When an explicit Hermes reply box is visible, only prose inside that box is chat.
        if has_hermes_box and not hermes_box_open:
            flush()
            in_tool = False
            continue

        # Claude Code turn-complete spinner (✻ / ⊛ / *)
        if _DONE_RE.match(stripped):
            flush()
            in_tool = False
            continue

        # Tool-result line (Claude Code └ prefix)
        if _RESULT_RE.match(line):
            if include_tools and in_tool:
                out.append(f"[result: {stripped}]")
            continue

        # ── Claude Code user prompt: ❯ text ──────────────────────────────────
        m = _USER_RE.match(stripped)
        if m:
            flush()
            in_tool = False
            role = "user"
            buf = [m.group(1)]
            continue

        # ── Claude Code assistant line: ● text or tool ───────────────────────
        m = _ASST_RE.match(stripped)
        if m:
            content = m.group(1).strip()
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

        # ── Plain text content ────────────────────────────────────────────────
        if role:
            # Continuation of the current Hermes assistant (or Claude) turn.
            buf.append(stripped)
        else:
            # Hermes: plain text with no active role = assistant content. Recovers reply prose
            # whose box header didn't survive a scrollback render.
            role = "assistant"
            buf = [stripped]

    flush()
    return out
