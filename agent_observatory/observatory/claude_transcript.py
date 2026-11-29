"""claude_transcript.py — the dedicated Claude Code terminal parser.

Claude is primarily **JSONL-driven** (`observatory.transcript` reads `~/.claude/projects/.../
*.jsonl`); this module is its **terminal** parser — the fallback used when the JSONL hasn't
resolved/flushed yet, and the place to custom-fix Claude's on-screen parsing in ISOLATION (a
claude tweak here can't blow up codex / wavefront / hermes, which keep using `pty_transcript`).

It parses Claude Code's rendered terminal (post-pyte, ANSI stripped) into the role-marker line
format the browser's ``parseTranscriptLines`` consumes::

    ❯ user
    <content lines>

    ● assistant
    <content lines>
    [tool: Bash(...)]     only when include_tools=True
    [result: ...]

It is the Claude/Codex `❯`/`●` grammar lifted verbatim from ``pty_transcript`` (the Wavefront
`◆`-prompt branches and the Hermes delegation dropped — neither fires on Claude output), and is
gated byte-identical against ``pty_transcript.parse`` for Claude input by
tests/test_claude_transcript.py. Routed by pane kind in app.py; codex (same grammar) and
wavefront stay on ``pty_transcript`` per the isolation request. Stdlib only, no I/O.
"""
import re
from typing import List

# ── Claude Code / Codex role markers ──────────────────────────────────────────
_USER_RE  = re.compile(r'^[❯＞>]\s+(.+)')
_ASST_RE  = re.compile(r'^[●•]\s*(.*)')

# Claude Code draws its reply / tool bullet as "⏺" (U+23FA) in current builds (2.1.3xx, seen on
# Linux and macOS alike), where these rules were written against "●". Every rule in the three
# Claude screen parsers (this one, claude_code_history, claude_tool_call_history) keys on "●", so no
# "⏺" reply, code change or tool call was recognised: each reply row folded into the user turn above
# it, the stored chats held the user turns only, and /api/session_log/<pane>/latest_reply answered
# role "none" — HologramChat never spoke a Claude reply (2026-11-24, claude 2.1.326). Each parser
# normalises the glyph at its door.
_REPLY_BULLET_RE = re.compile(r'^(\s*)⏺')


def normalize_bullets(lines) -> List[str]:
    """``lines`` with a leading ``⏺`` reply bullet rewritten to ``●`` (same count, same order)."""
    return [_REPLY_BULLET_RE.sub(r'\1●', line, count=1) if '⏺' in line else line
            for line in (str(l) for l in (lines or []))]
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
# Claude's model/effort/plan STATUS bar ("Opus 4.8 with high effort · Claude Pro") + the fragments a
# mid-render capture leaves of it ("high · /effort", "· Claude Pro"). These ride into a turn when a
# sweep catches the welcome/status line while a reply is on screen — never prose. Matched ANYWHERE in
# the line (`.search`), since a fragment can start mid-status.
# NOTE: deliberately NOT matching a bare "with high effort" — a real reply ("I'll approach this with
# high effort") contains that phrase. Anchor to the status bar's own shape instead: it starts with the
# model+version, or carries the "· /effort" / "· Claude Pro" middot-delimited segments.
_STATUS_BAR_RE = re.compile(
    r'·\s*/?\s*effort\b|·\s*Claude Pro\b|^(?:Opus|Sonnet|Haiku)\s+[\d.]+\s+with\s', re.IGNORECASE)

# The CLI's MODE status bar under the input box — on screen
# `⏸ manual mode on · ? for shortcuts · ⏮ 4 agents` (claude v2.1.218+). The rules above predate
# the "manual mode" wording, so the row leaked into the parsed conversation as a turn line on
# EVERY sweep (live panes efd120c7d0b7 / 1aeaa912240a, operator-found 2026-07-24), DE-SPACED by
# the strip render: '⏸manualmodeon·?forshortcuts·←4agents'.
# Anchored on STRUCTURE, never a token (the over-broad-chrome-rule feedback: real replies were
# dropped 4×): the `? for shortcuts` input-help segment as ONE segment of a `·`-separated hint
# chain — flanked by the chain's middots or the line's own ends, spaces OPTIONAL (the strip
# render collapses them). Prose that merely mentions shortcuts carries no `·` chain and is
# untouched.
_STATUS_HINT_CHAIN_RE = re.compile(
    r'(?:^|·)\s*\?\s*for\s*shortcuts\s*(?:·|$)', re.IGNORECASE)
# The SAME bar's left FRAGMENT: a re-paint can present only `⏸ manual mode on` (the `·`-chained
# right side paints a frame later, or clips) — seen live 2026-07-24 riding into a served turn as
# a continuation row. The chain rule above needs the middots, so the LEADING ⏸/pause glyph is the
# anchor here (the card's "and/or the leading ⏸/pause glyph"): no reply ever opens a line with it,
# and the mode wording is required right after, so a bare ⏸ alone can still not eat prose.
_MODE_BAR_RE = re.compile(r'^⏸\s*(?:manual|auto)\s*mode\s*on\b', re.IGNORECASE)

# Claude's "working" SPINNER: a cycling glyph + a randomised gerund codeword + "…", optionally
# trailed by the "(<time> · ↓ <tokens> · <thinking…>)" cost meter — e.g. "✢ Determining… (17s · ↓
# 408 tokens)", "· Spelunking…", "✽ Shenaniganing… (1m 3s · ↓ 2.7k tokens · thinking with high
# effort)". The codeword is random, so anchor on the SHAPE (spinner glyph + word + ellipsis), never
# the word. Status, never prose. (`•` is excluded — it is Claude's assistant bullet.)
_SPINNER_RE = re.compile(r'^[✻⊛✱✽✢✶✷✸✺✣∗*·]\s+\S.*…')
# The cost METER alone ("… · ↓ 408 tokens", "· ↑ 14.9k tokens") — catches the spinner line even when
# the glyph frame didn't render. Matched ANYWHERE in the line.
# BOTH arrows. It used to read `↓` only, and claude's SUBAGENT rows plus several spinner frames
# report the UPLOAD side (`✢ Bloviating… (10s · ↑ 224 tokens)`, `◯ Explore  <label>  2s · ↑ 14.9k
# tokens`) — 22 such lines sit in the live claude chat corpus, every one of them a status frame that
# slid past this rule because of the arrow direction alone.
_STATUS_METER_RE = re.compile(r'·\s*[↓↑]\s*[\d.,]+\s*[kKmM]?\s*tokens?', re.IGNORECASE)
# Claude's COLLAPSED tool-activity summary, shown on a ● bullet while a turn works — e.g.
# "Reading 2 files, running 1 shell command…", "Reading 1 file, listing 1 directory…", "Running 1
# shell command…". Tool activity (stored in tool_calls/ + code_history/), NEVER chat prose. Anchored
# start-to-"…" so a real sentence can't match.
_TOOL_SUMMARY_RE = re.compile(
    r'^(?:Reading|Running|Writing|Editing|Listing|Searching|Fetching|Creating|Updating)\s+\d+\s+'
    r'(?:files?|shell commands?|director(?:y|ies)|edits?|items?)'
    r'(?:,\s+(?:reading|running|writing|editing|listing|searching|fetching|creating|updating)\s+\d+\s+'
    r'(?:files?|shell commands?|director(?:y|ies)|edits?|items?))*…\s*$',
    re.IGNORECASE,
)


# ── The newer CLI's WORKING-STATUS box ────────────────────────────────────────
# Newer Claude Code renders its working area as the last prose line of the reply, then a progress
# line, then a hint line:
#     Making 2 scratchpad edits +57 -4, searching for 3 patterns, reading 5 files, running 8 shell
#     commands · 45s…
#     (ctrl+b to run in background)
# `_TOOL_SUMMARY_RE` misses it (no "Making"/`+N -M` shape) and `_STATUS_METER_RE` misses it (this
# meter is elapsed-only, no `↓ N tokens`), so it leaked into chat — and because the elapsed timer
# ticks, text-equality dedup let it in once PER REFRESH (observed live: five boxes at
# 45s/54s/1m3s/1m12s/1m20s).
# Matched by STRUCTURE, never by the verb: comma-joined `<word> <N> <things>` clauses, each with an
# optional `+N -M` edit counter, optionally closed by a `· <elapsed>` meter and/or an ellipsis. The
# gerund codeword is randomised by the CLI, so anchoring on it would be worthless AND would eat real
# prose; the shape is what identifies it.
_ELAPSED = r'\d+\s*[hms](?:\s*\d+\s*[ms])*'          # 45s · 1m 3s · 1m3s · 2h 5m
_COUNT = r'\d[\d.,]*[kKmM]?'                          # 2 · 57 · 1.2k
_DELTA = r'(?:\s*[+-]\d+){1,2}'                       # +57 -4
# What was counted is a TIGHT noun phrase — one or two plain words ("scratchpad edits", "shell
# commands", "directory"). Any connective/function word ends it, which is what separates the status
# line's bare enumeration from real prose that continues past the count: "reading 5 files" is a
# clause, "reading 5 files TO CONFIRM" is a sentence and must stay chat.
_STOP = (r'(?:to|and|then|that|with|so|but|next|now|after|before|when|while|which|because|from|into|'
         r'for|or|if|of|in|on|at|as|the|an?|is|are|was|were|will|would|can|could|should|'
         r'it|its|this|these|those|my|our|your|first|again|instead|rather)')
_NOUN = r'(?:\s+(?!' + _STOP + r'\b)[A-Za-z][\w./+-]*){1,2}'
_CLAUSE = (r'[A-Za-z][A-Za-z\'’-]*'                   # the (random, ignored) verb/gerund
           r'(?:\s+(?:for|to|at|in|on|over|through|across))?'   # "searching FOR 3 patterns"
           r'\s+' + _COUNT +                          # the count — REQUIRED; this is the shape
           _NOUN +                                    # what was counted
           r'(?:' + _DELTA + r')?')
# The SAME row can carry a second, RIGHT-ALIGNED elapsed badge, padded out to the pane's width:
#     Reading 1 file, running 5 shell commands · 2s…                              (2m 15s)
# Anchoring the ellipsis to end-of-line therefore missed the line entirely, and because that badge
# TICKS, text dedup let one through per refresh — 19 of these in the live chat corpus, rendering as
# a ladder of identical bubbles at 2m15s / 2m24s / 2m34s… Tight on purpose: the badge must be an
# ELAPSED shape in parens, behind the run of alignment padding, so a reply ending "(5s)" is safe.
_TRAIL_BADGE = r'(?:\s{2,}\(\s*' + _ELAPSED + r'\s*\))?'
# The badge on its own, anchored — it is one of the box's OWN markers, so it satisfies the
# marker gate in `_is_work_status` exactly like a trailing ellipsis or the `· <elapsed>` meter.
_TRAIL_BADGE_RE = re.compile(r'\s{2,}\(\s*' + _ELAPSED + r'\s*\)\s*$')
_WORK_STATUS_RE = re.compile(
    r'^' + _CLAUSE + r'(?:\s*,\s*' + _CLAUSE + r')*'
    r'(?:\s*·\s*' + _ELAPSED + r')?'
    r'(?:\s*…|\s*\.\.\.)?' + _TRAIL_BADGE + r'\s*$'
)
_WORK_METER_RE = re.compile(r'·\s*' + _ELAPSED + r'\s*(?:…|\.\.\.)?\s*$')
# The MCP call spinner: `Calling example-mcp-vault · 11s…`. Same damage as the work-status ladder —
# the elapsed value TICKS, so byte-equality dedup admits one copy per refresh (live 2026-07-20: the
# same call stored five times at 11s/20s/28s/36s/45s). `_WORK_STATUS_RE` cannot catch it: there is
# no `<verb> <count> <noun>` clause, just a server name.
# Anchored on the STRUCTURE — a single bare token (the server name, no spaces) between the verb and
# the `· <elapsed>` meter, closed by an ellipsis. Prose that happens to start with "Calling" carries
# ordinary words there and no meter, so it is untouched.
# The meter is OPTIONAL: the first frame renders before any time has elapsed
# (`Calling example-mcp-vault…`), and requiring `· <elapsed>` let that frame through as prose —
# caught by the real-capture fixture, not by reasoning.
# Without a meter the server NAME has to carry the proof, so it must look like an identifier
# (a `-` or `_`, as in `example-mcp-vault` / `mcp__foo`) rather than an English word: that is what
# keeps "Calling it done…" prose while catching a genuine first frame.
_MCP_SPINNER_RE = re.compile(
    r'^Call(?:ing|ed)\s*(?:'            # `Calling` while it runs, `Called` once it has finished
    r'\S+\s*·\s*' + _ELAPSED +          # any name, WITH the elapsed meter
    # No meter yet (or none at all): the NAME has to carry the proof. A hyphen, or the `mcp__`
    # prefix — deliberately NOT a bare underscore, which is what fused English prose looks like
    # ("Calling_the_shots", "Called_it_done" both matched an earlier underscore-permitting version).
    r'|\S*-\S*|mcp__\w+'
    r')\s*(?:…|\.\.\.)?\s*$', re.IGNORECASE)
# The MCP COUNTED spinner, the batch form of the row above (run 2026-07-24_0007, stored verbatim as
# assistant turns at 22:38:26 → 22:41:11 while the pane repainted):
#     Calling example-mcp-vault 2 times, running 1 shell command · 3s…
#     Calling example-mcp-vault 2 times…          (no meter yet)
#     Called example-mcp-vault 2 times, ran 1 shell command       (settled summary)
# `_MCP_SPINNER_RE` misses it (a count clause sits between the name and the meter) and
# `_WORK_STATUS_RE` misses it (the first "clause" is the server name, not a verb+count). Anchored
# on the SHAPE the card pins — the counting structure and the `· <N>s…` spinner tail, never the
# tool name: `Call(ing|ed)` + ONE bare token + `<N> times`, then any number of comma-joined
# `<word> <count> <noun>` counting clauses, then the optional elapsed meter and/or ellipsis.
# When NEITHER the meter NOR the ellipsis is present (the settled summary form), the name must
# carry the identifier proof (a `-`/`_`/`mcp__`, exactly `_MCP_SPINNER_RE`'s discipline): that is
# what keeps "Called 911 2 times, reached 1 operator" prose while catching the CLI's own rows.
_MCP_COUNT_SPINNER_RE = re.compile(
    r'^Call(?:ing|ed)\s+(?:'
    r'\S+\s+\d[\d,]*\s+times?\b(?:\s*,\s*\S+\s+\d[\d,]*\s+\S+(?:\s+\S+)?)*'   # name + count + clauses
    r'(?:\s*·\s*' + _ELAPSED + r')\s*(?:…|\.\.\.)?\s*$'            # … WITH the elapsed meter
    r'|\S+\s+\d[\d,]*\s+times?\b(?:\s*,\s*\S+\s+\d[\d,]*\s+\S+(?:\s+\S+)?)*\s*(?:…|\.\.\.)\s*$'  # … WITH ellipsis
    r'|(?:\S*-\S*|mcp__\w+|\S*_\S*)\s+\d[\d,]*\s+times?\b'         # … bare: identifier-named only
    r'(?:\s*,\s*\S+\s+\d[\d,]*\s+\S+(?:\s+\S+)?)*\s*$'
    r')', re.IGNORECASE)
# The CLI's own SYSTEM-EVENT notifications, printed between turns (run 2026-07-24_0007, all three
# stored as assistant turns; the workflow variant stored live on train 2026-07-25_0001's own
# protocol pane): a quoted object name + the fixed verb phrase, whole-line anchored so prose that
# merely mentions a monitor ("The monitor "delta" stream ended up offline") stays chat.
_SYSTEM_EVENT_RE = re.compile(
    r'^(?:Monitor\s+"[^"]*"\s+stream\s+ended'
    r'|Monitor\s+event:\s+"[^"]*"'
    r'|Background\s+command\s+"[^"]*"\s+completed\s*\(\s*exit\s+code\s+\d+\s*\)'
    r'|(?:Dynamic\s+workflow|Workflow)\s+"[^"]*"\s+completed\s*·\s*' + _ELAPSED + r')\s*$')
# The CLI's COMPLETED summary carries no marker at all — no ellipsis, no meter, no counter:
#     Ran 1 shell command
#     Read 1 file, ran 2 shell commands
#     Searched for 3 patterns, read 4 files, listed 1 directory, ran 7 shell commands
# What separates it from prose wearing the same shape is TENSE, and that is not a guess: across the
# live chat_history corpus there are 35,025 unmarked PAST-tense summaries and ZERO unmarked
# present-participle ones — while it is still working the CLI always prints "…" and/or the
# "· <elapsed>" meter ("Searching for 1 pattern…", "Running 1 shell command · 1m 9s…").
# So an unmarked line is status only when EVERY clause opens with one of these completed-tool verbs.
# This is a CLOSED, tool-derived set (the same principle as _TOOL_SUMMARY_RE's verb list above), not
# the spinner's randomised codeword — the anti-overreach rule bans anchoring on THAT, and a gerund
# alone still proves nothing here: "Searching for 3 patterns, reading 5 files" stays chat.
_PAST_TOOL_VERBS = frozenset("""
    ran read searched listed made wrote edited fetched updated created globbed
    added removed deleted renamed moved copied
""".split())
# The hint the same box prints under itself — "(ctrl+b to run in background)", "(ctrl+o to expand)".
_HINT_RE = re.compile(r'^\(\s*ctrl\+[a-z]\s+to\s+[^)]*\)\s*$', re.IGNORECASE)
# The COMPOSER's own keybind hint, printed WITHOUT the parens `_HINT_RE` keys on and sitting on the
# prompt row — so it wore the `❯` glyph and was archived as a user turn ("Press up to edit queued
# messages", live 2026-07-20). Same damage as the choice-dialog rows: it misattributes words to the
# person AND, being a phantom turn, it desynchronises the ordinal user-capture alignment, which then
# re-appends a real turn (the prompt after it was stored twice).
# Shape, not wording: an imperative KEY instruction — "Press/Hit/Tap <key> to <do something>" —
# where the key is a named editing key, never prose. A reply that merely mentions pressing a key
# ("you can press up to see history") does not open with the verb and is untouched.
_KEY_HINT_RE = re.compile(
    r'^(?:press|hit|tap)\s+'
    r'(?:up|down|left|right|enter|return|esc(?:ape)?|tab|space|backspace|shift|ctrl\+\w+)\b'
    r'.{0,40}\bto\s+\w+', re.IGNORECASE)
# The scroll-back OVERLAY — "Jump to bottom (ctrl+End) ↓" — which the CLI paints ON TOP of whatever
# transcript row happens to be under it while the pane is scrolled up. Unlike _HINT_RE's own-line
# hints this lands INSIDE a content line, so it both corrupts that row and makes the capture differ
# from the clean one, defeating the turn dedup: the SAME reply is then stored (and shown) TWICE.
# Anchored on the overlay's STRUCTURE, not on the words — a parenthesised ctrl+End/Home nav key
# WITH its directional glyph, sitting at line start or behind the 2+ spaces of its paint column.
# Prose that merely mentions the key ("press ctrl+End to jump") has neither shape and is untouched.
# The CLI paints this overlay with more than one LABEL — the corpus holds two:
#     117x  'Jump to bottom (ctrl+End) ↓'
#      24x  '1 new message (ctrl+End) ↓'  /  '3 new messages (ctrl+End) ↓'
# so anchoring on the words missed a whole variant, which then fused onto the end of a real reply
# ("Now the details of each wiring point.\n3 new messages (ctrl+End) ↓", live crew pane
# b5ff179bec1a). The invariant is the OVERLAY'S SHAPE, not its text: a short label, then the
# parenthesised nav key, then its directional glyph. The label is bounded so the rule cannot reach
# backwards across a sentence, and the key+glyph pair is what proves it is chrome at all.
_SCROLL_OVERLAY_RE = re.compile(
    r'(?:^|(?<=\s{2}))\s*[\w][\w\s]{0,28}?\(\s*ctrl\+(?:End|Home)\s*\)\s*[↓↑]',
    re.IGNORECASE)


# ── CODER-traffic tool UI (leak class 2) ──────────────────────────────────────
# Everything above was found on CONVERSATIONAL traffic. A claude pane doing tool-heavy work paints
# a different screen, and the live evidence pane 7bdf498f5e7c (train run 2026-07-19_0009, archived
# at pane_logs/chat_history/chat_20260719_142210_eb9f4ede.md) shows four more shapes reaching chat
# as prose. Each rule below is anchored on the SHAPE and was counted against the whole live
# chat_history corpus (954,635 claude assistant lines) before being written — the hit counts quoted
# are that census, and in every case a random sample of the hits was inspected.
#
# The SUBAGENT / background-task status row: `◯ Explore  Find all embedded live-PTY pane renderers
# 2s · ↑ 14.9k tokens`. It is the collapsed task box the CLI draws in the chat column while a
# subagent runs — the label after the glyph is the TASK DESCRIPTION, i.e. tool metadata. Anchored on
# the ring glyph at line start: 24 hits in the corpus, all of them this row, and no reply ever opens
# a line with one. The row often renders WITHOUT its meter (the columns are padded to the pane
# width and the meter clips), which is why the meter rule alone could not catch it.
_SUBAGENT_ROW_RE = re.compile(r'^[◯◉○◐◑◒◓]\s')
# The collapsed tool-use COUNTER the CLI prints under a working block — `… +7 tool uses`. Pure tool
# accounting. 25 hits, all leaks. Whole-line anchored so a sentence containing the phrase is safe.
_TOOL_USES_RE = re.compile(r'^…\s*\+\d+\s+tool\s+uses?\s*$')
# A bare spinner CODEWORD alone on a line — `Running…`, `Boondoggling…`, `Whatchamacalliting…`.
# `_SPINNER_RE` needs the leading glyph frame and misses these; a repaint drops the glyph often.
# The codeword is RANDOMISED by the CLI, so the shape is the anchor: one capitalised present
# participle plus an ellipsis and NOTHING else on the line. 66 hits in the corpus, every one a
# spinner frame, and zero in any other CLI's chat. Deliberately requires the `-ing`: the corpus also
# holds 6 repaint-TRUNCATED frames (`Run…`, `Commi…`) which this leaves alone, because a bare
# `Wait…` or `Hmm…` is something a model really can write and no shape distinguishes the two.
_BARE_SPINNER_WORD_RE = re.compile(r'^[A-Z][a-z]{2,}ing…\s*$')
# A bare shell `cd <absolute path>` occupying a whole line — the command ECHO from the tool column,
# never a sentence. Whole-line anchored: a reply that mentions the command inside prose is untouched
# (the same line the harness's tool-echo check draws).
_CMD_ECHO_RE = re.compile(r'^cd\s+(?:~|/)[\w./~-]+$')


# ── MID-REPAINT TEAR (leak class 3) ───────────────────────────────────────────
# The sweep samples the TUI while it is repainting, so two screen REGIONS end up merged into one
# row and the parser accepted the torn row as prose:
#
#     I need acd /home/user/…/2026-07-19_0009ether the standalone ptyd webapp is embedded
#     Upd 178 +    The input box is the LAST ``composer_glyph`` line plus everything below it
#     anywherechon"===-WebSocket usage in crew.js ==="…)
#
# There is no way to un-merge such a row — the two regions are interleaved character by character —
# so the only correct handling is to DROP it. What can be done reliably is DETECTING it, and the
# three rules below are the detectable signatures. Each was counted over the live corpus:
#
# 1. An elided tool-ARGUMENT tail closing the row. The CLI writes `…)` only when it truncates a
#    tool's rendered arguments (`Bash(grep -v node_modules…)`); a reply never ends a line that way.
#    55 hits, all torn tool rows, zero real replies. Anchored at end-of-line, because the same `…)`
#    appears MID-line inside genuine prose that quotes a rule glyph (`(─ Worked for 1m 54s ────…),
#    so the leading-anchored…`) and inside code (`inp.placeholder = "repo path… (~/…)"`), which is
#    exactly why the unanchored form was rejected.
_TORN_ELIDED_TAIL_RE = re.compile(r'…\)\s*$')
# 2. A line-numbered code GUTTER row pasted over a prose row, leaving a 2-4 character STUB of the
#    prose in front of it: `Upd 178 +    The input box…`, `Rea 195      """True once the prompt…`,
#    `Con 16  let sessions = [];grid.js) as the full…`. The stub is what the narrow left column of
#    the reply had room for.
#
#    The SHAPE alone is NOT sufficient, and the first version of this rule wrongly treated it as if
#    it were. An ordinary sentence that opens with a short word, a number and an aligned dash wears
#    exactly the same shape — "Step 12  -  run the migration", "Ver 3  -- the release we shipped" —
#    and was dropped. Worse, the corpus proves the two cannot be told apart by shape at all: of the
#    56,258 rows matching it, 424 open their remainder with a dash and are STILL genuine tears
#    ("New 798  - Ask a question:", "Ran 61        - name: core-web start/status/stop" — YAML and
#    markdown rows inside a code screen). So a line-local rule must either eat real prose or miss
#    real tears, and eating prose is the one thing this module may not do.
#
#    The decision is therefore made from CONTEXT, exactly as `code_screen_flags` above already does
#    for headerless code ("a lone `1 - first item` is a plain numbered list in real prose, so a run
#    only counts as code when it is at least two consecutive gutter rows"). A splice is a code
#    SCREEN bleeding through a reply, and a code screen is never one row tall — so the row counts
#    only inside a RUN with another splice or a genuine gutter row. An isolated sentence among
#    prose, which is what "Step 12  -  run the migration" is, matches nothing whatever its shape.
_TORN_GUTTER_SPLICE_RE = re.compile(
    r'^[A-Za-z][A-Za-z]{1,3}\s{1,4}\d{1,5}(?:\s{2,}|\s[-+]\s*)(\S.*)$')
#: A remainder opening with a DASH used as punctuation is the one splice shape that ordinary prose
#: really does wear ("Step 12  -  run the migration"). It is not enough to reject the row outright —
#: 424 corpus tears open this way too — so it is treated as WEAK evidence: it may ride along inside
#: a run that something else has already established as a code screen, but it can never establish
#: one by itself. That is what keeps a list of such sentences from convicting itself.
_DASH_PROSE_RE = re.compile(r'^-{1,2}(?:\s|$)')


def gutter_splice_flags(lines) -> List[bool]:
    """Per-line "this row belongs to a code screen torn through the reply" flags.

    Context-based for the reason argued above — the shape is ambiguous line-locally. A maximal RUN
    of rows that are each either splice-shaped or a genuine gutter row (`_GUTTER_PLAIN_RE`, the same
    test the headerless-code rule uses) counts as a torn code screen only when it is at least two
    rows long AND contains at least one STRONG splice: one whose remainder is not dash punctuation.

    Both halves of that are load-bearing:

      * the run requirement means one splice-shaped sentence among prose is prose;
      * the strong-splice requirement means a run built only of dash-punctuation rows — a numbered
        list like "Step 12  -  run the migration" / "Step 13  -  verify the output" — cannot
        convict itself, while a real code screen (which always brings ordinary code rows with it)
        still convicts every row in the run, dash rows included.

    When a run does qualify, the genuine gutter rows in it are flagged too: they are the very code
    screen that is bleeding through, and `code_screen_flags` alone misses them here because its own
    run is broken up by the spliced rows. Pure — no I/O."""
    rows = [str(l) for l in (lines or [])]
    match = [_TORN_GUTTER_SPLICE_RE.match(r.strip()) for r in rows]
    shape = [m is not None for m in match]
    strong = [bool(m) and not _DASH_PROSE_RE.match(m.group(1)) for m in match]
    plain = [bool(_GUTTER_PLAIN_RE.match(r)) for r in rows]
    flags = [False] * len(rows)
    i, n = 0, len(rows)
    while i < n:
        if not (shape[i] or plain[i]):
            i += 1
            continue
        j = i
        while j < n and (shape[j] or plain[j]):
            j += 1
        if j - i >= 2 and any(strong[k] for k in range(i, j)):
            for k in range(i, j):
                flags[k] = True
        i = j
    return flags


# 3. An absolute path glued to the prose in front of it: `Backgroundncommand""cdr/home/user/…`,
#    `Run/home/user/.venvs/chatterbox-tts/bin/python`.
#
#    The first version of this rule asserted that "inside a genuine path the character before a root
#    segment is a `/`", and matched two letters before `/home/`, `/tmp/`, `/etc/` and friends. That
#    premise is FALSE: `tmp`, `etc`, `var`, `opt` and `usr` are ordinary NON-root segment names, so
#    in an ordinary nested path the two characters before them are just the previous segment's last
#    letters. Every one of these real replies was dropped — and through `parse()` a whole assistant
#    turn disappeared, which is the dropped-reply failure this module has already shipped four times:
#        "The cache lives in /home/user/agent_observatory_v1/tmp/build.log on this box."
#        "I put the config under /home/user/project/etc/settings.yaml as you asked."
#        "Homebrew keeps its state in /opt/homebrew/var/log/ by default."
#    The census that justified the rule could not have caught this: counting HITS measures RECALL,
#    not precision, and the corpus contained no nested tmp/etc/var path quoted in prose.
#
#    The corrected test asks the only question that actually separates the two — is the path root
#    glued onto PROSE, or is it a segment of a longer path? Walk back from the root to the nearest
#    token boundary: an empty prefix means the path starts the token (genuine); a prefix containing
#    a `/` means this root is a nested segment of a longer path (genuine); only a non-empty prefix
#    with no `/` in it is prose fused onto a path root, which is a tear.
_PATH_ROOT_RE = re.compile(r'/(?:home|Users|mnt|opt|var|etc|usr|tmp)/')
#: What ends a path token in prose. Quotes and brackets are in here deliberately:
#: `wsl.drvfs_warning(Path("/mnt/c/Users/me/…"))` is a real corpus line and must stay.
_PATH_TOKEN_STOP = frozenset(' \t"\'`([{<=,;:|')


def _has_glued_path(text: str) -> bool:
    """True if a path ROOT is fused directly onto prose (a tear). See the note above."""
    for m in _PATH_ROOT_RE.finditer(text):
        i = m.start()
        while i > 0 and text[i - 1] not in _PATH_TOKEN_STOP:
            i -= 1
        pre = text[i:m.start()]
        if not pre or "/" in pre:
            continue                     # the path starts the token, or this root is nested
        if pre[-1].isalnum():
            return True
    return False


# 4. A shell COMMAND fused onto the prose in front of it, introducing a path — the tear that rule 3
#    structurally cannot see. The card's Evidence section prints this one first, and all three of
#    its live variants share one shape:
#        "I need a" + "cd /home/…/2026-07-19_0009" + "ether the standalone ptyd webapp is embedded"
#        "I need a" + "cd /home/…/2026-07-19_0009/agent_observatoryne" + " ptyd webapp is embedded"
#        "I need a" + "cd /home/…/2026-07-19_0009"
#    Rule 3 walks BACK from the path root and finds a space there (`a` `cd` ` ` `/home/…`), so it
#    correctly calls the path genuine — the fusion is not on the path at all, it is on the COMMAND
#    that introduces it: `a` + `cd` = `acd`.
#
#    Note what the third variant settles: it has NO trailing prose, so the fusion is on the LEFT
#    only. A tail-side rule — "a path token whose end is glued to resuming prose" — cannot catch it,
#    and cannot be written safely anyway: `…/2026-07-19_0009/agent_observatoryne ptyd webapp is
#    embedded` (a tear) and `…/2026-07-19_0009/agent_observatory/tests and passes` (real prose)
#    differ only in words, not in structure, and "path followed by lowercase prose" is what ordinary
#    sentence quoting a path looks like ("See /home/user/notes.md for the rest"). So the left-side
#    command fusion is not a partial fix for these lines — it is the signal they actually share.
#
#    Anchored on a `cd` that is NOT its own word: no English word ends in `-cd`, so letters fused
#    directly onto it are always a repaint artefact. Census over the live corpus: 55 hits in 967,687
#    assistant lines, across 18 distinct fused prefixes — `Exactcd`, `Rancd`, `needpacd`, `Runnicd`,
#    `Bashfcd`, `openccd`, `homecd`, `acccd`, `icd` … — every one a torn command echo, none a word.
#    A properly spaced or quoted command is untouched: "Then cd /home/user/project and run the
#    suite", "Run `cd /home/user/project` first", "I second /home/user/notes.md as the right place".
_FUSED_CMD_PATH_RE = re.compile(r'[A-Za-z]+cd\s+(?:~|/)[\w./~-]*/')


# The BACKGROUND-AGENTS PANEL, drawn at the very bottom of the screen — BELOW the composer box and
# below the composer's own status footer:
#
#       ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt · ← 4 agents · ↓ to manage
#
#       ● main
#       ◯ Explore  Explore working directory                              2s · ↑ 10.5k tokens
#
# The `◯` row is caught by `_SUBAGENT_ROW_RE`, but the `● main` row above it wears claude's own
# ASSISTANT bullet, so it opened an assistant turn and the panel was stored as a chat entry reading
# "main\n◯ Explore …" (live: coder probe 2026-07-20, 20 of 63 captures).
#
# Recognised POSITIONALLY, not by the word "main": the panel is announced by the composer footer's
# own agent chip (`← N agents`), and claude's transcript is always ABOVE the composer — so nothing
# below that footer is ever conversation. Verified against the coder probe's 63 captures: the only
# lines that ever appear below it are the two panel rows themselves. Anchored on the LAST match, so
# even if a reply somehow quoted the chip, the transcript above it is untouched.
_AGENT_PANEL_FOOTER_RE = re.compile(r'←\s*\d+\s+agents?\b')


def _strip_agent_panel(lines: List[str]) -> List[str]:
    """Drop the background-agents panel drawn below the composer footer (see above). Pure."""
    cut = -1
    for i, line in enumerate(lines):
        if _AGENT_PANEL_FOOTER_RE.search(line):
            cut = i
    return lines if cut < 0 else lines[: cut + 1]


# The COMPOSER box — claude's input line, drawn between two horizontal rules at the bottom:
#
#       ────────────────────────────────────────────────────────────────────────────────
#       ❯ add type hints and Args/Returns to each docstring
#       ────────────────────────────────────────────────────────────────────────────────
#         ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 4 agents
#
# A SUBMITTED turn and the composer wear the SAME `❯` glyph, so `_USER_RE` could not tell them
# apart and stored composer content as a message the human had sent. On coder traffic that is not
# hypothetical: newer claude pre-fills the composer with SUGGESTED follow-ups ("add type hints and
# Args/Returns to each docstring"), and the live coder probe parsed exactly that suggestion — which
# nobody ever typed, let alone sent — as a fourth user turn.
#
# The discriminator is the BOX, not the text: the composer is the `❯` line delimited by a rule
# above AND below, while a submitted turn sits bare in the transcript. Verified against the coder
# probe's 63 captures: 63/63 rule-delimited `❯` lines were composer content (the empty prompt plus
# three never-sent suggestions) and 63/63 bare ones were the three prompts really sent. This is the
# claude-side twin of the `│ > …` box row `chat_history.store._is_chrome` already drops for the CLIs
# that frame their composer with verticals; claude frames it with horizontals, so that rule missed.
_RULE_ROW_RE = re.compile(r'^\s*[─━═]{5,}\s*$')
# The SAME border carrying the pane/session TITLE inline (claude v2.1.220 paints it into the
# composer's top edge): `────…──── Windows research synthesis and cross-platform planning ──`.
# Leading 5+ box chars, title text (no box chars of its own), trailing 2+ box chars. Live
# fallout (AU rework #1, train 2026-07-25_0001): a plain-`-`-only rule set never found the
# composer's top edge, and the UNSENT draft below it rendered as a `❯ user` turn on the
# tools=1 lane. Prose never wears 5+ box-drawing chars around its words.
_RULE_TITLED_ROW_RE = re.compile(r'^\s*[─━═]{5,}[^─━═]+[─━═]{2,}\s*$')


def _is_rule_row(text: str) -> bool:
    """A composer/banner horizontal-rule row — plain, or carrying an inline title."""
    return bool(_RULE_ROW_RE.match(text) or _RULE_TITLED_ROW_RE.match(text))


# ── TORN-REPAINT PROMPT ROWS (live claude, 122x43, 2026-08-02) ────────────────
# Claude repaints its whole viewport as a reply streams, and a capture taken mid-repaint can land a
# stray `❯` in COLUMN 0 of a row that is ordinary reply prose. The row then reads as a submitted
# prompt, and everything downstream believes it: the archive stored the model's own sentences as
# things the operator typed ("afterward, when she  ried to remember that winter…",
# "questions andgletothembstand ingtheolanternvroom…"). Fabricating a user turn is the worst
# outcome this parser can produce — it puts words in a person's mouth — so the rows are refused
# here, at the parser, rather than papered over in the store.
#
# Two signals, both measured against the run's own 47 captures (90 `❯` rows: 83 genuine, 7 torn):
#
#   1. SENTENCE CONTINUATION — the row continues the paragraph above it: the previous non-blank
#      row is a reply WRAP-CONTINUATION row (the 2-space body indent, no role glyph), is NOT a
#      status/tool-summary row, does not end a sentence, and this row opens lower-case.
#      Every clause is there because the corpus put it there. The status/summary exclusion is the
#      one that cost a real turn: `  Listed 1 directory, ran 1 shell command` has no full stop and
#      `tell me a long story…` opens lower-case, so without it a GENUINE prompt was suppressed 24
#      times (cli_corpus/claude). That failure is invisible to the obvious measurement — a
#      suppressed row emits no block — so it was found by measuring the other direction
#      (``cli_shape_rig analyse`` reports ``suppressed_genuine``), which is how any future rule
#      here must be checked.
#   2. GUTTER SPLICE ON THE PROMPT ROW — a line-numbered code screen painted OVER the prompt,
#      leaving the prompt's first 2-4 characters as a stub in front of it: `❯ cre 10
#      scr.timeout(120)` (from "create a small snake game…"), `❯ now 14 +    snake = [(h // 2…`
#      (from "now modify…"). This is the SAME shape `gutter_splice_flags` already convicts in
#      reply prose — the corpus behind that rule is 56,258 rows — and the only reason it missed
#      these is that they wear a prompt glyph. Reusing that regex rather than inventing a second
#      one keeps a single description of the shape. At the live sweep's own sampling rate these
#      were the ONLY rows still reaching the store (cli_corpus/claude, 61 screens).
#   3. DE-SPACED CORRUPTION — the row carries an alphabetic run no real word or sentence has,
#      because a repaint dropped the spaces between words ("andgletothembstand"). 18 is the floor
#      the corpus supports: the longest run in any genuine row is well below it.
#      Flags the 7th torn row, 0/83 genuine.
#
# Both are CORRUPTION-shaped rather than content-shaped: nothing here refuses a row for what it
# SAYS, only for structural evidence that the terminal, not a person, produced it. That
# restraint is not stylistic. A third rule was tried and REMOVED — "the row continues the
# sentence above it and opens lower-case" — because the corpus caught it suppressing a real
# prompt 24 times: `  Listed 1 directory, ran 1 shell command` is a tool-summary row with no full
# stop, and `tell me a long story…` opens lower-case, so a genuine turn matched a rule meant for
# torn prose. Worse, it was invisible to the obvious measurement — a suppressed row emits no
# block, so counting emitted blocks says every genuine turn survived. Any future rule here must
# be checked the other way round: against the rows on SCREEN that were never emitted
# (``cli_shape_rig analyse`` reports that as ``suppressed_genuine``).
_DESPACED_RUN_RE = re.compile(r'[A-Za-z]{18,}')
_SENTENCE_END_RE = re.compile(r'[.!?:;"”)\]]$')
#: A reply's WRAP-CONTINUATION row: claude indents a turn's body, and a wrapped line carries no
#: role glyph of its own. A stray prompt glyph landing mid-paragraph is surrounded by these.
_WRAP_CONT_RE = re.compile(r'^\s{2,}\S')


def torn_prompt_flags(lines) -> List[bool]:
    """Per-line "this `❯` row is a repaint artifact, not a submitted prompt" flags. Pure."""
    rows = [str(l) for l in (lines or [])]
    flags = [False] * len(rows)
    prev = ""
    for i, row in enumerate(rows):
        stripped = row.strip()
        m = _USER_RE.match(stripped)
        if m:
            text = m.group(1)
            p = prev.strip()
            continues = (bool(p) and _WRAP_CONT_RE.match(prev)
                         and not _is_status_or_summary(p)
                         and not _SENTENCE_END_RE.search(p)
                         and text[:1].islower())
            flags[i] = (bool(continues)
                        or _TORN_GUTTER_SPLICE_RE.match(text) is not None
                        or bool(_DESPACED_RUN_RE.search(text)))
        if stripped:
            prev = row
    return flags


def composer_flags(lines) -> List[bool]:
    """Per-line "this is the COMPOSER's own prompt row" flags (see above). Pure — no I/O."""
    rows = [str(l) for l in (lines or [])]
    idx = [i for i, r in enumerate(rows) if r.strip()]      # non-empty rows, in order
    rule = {i for i in idx if _is_rule_row(rows[i])}
    flags = [False] * len(rows)
    for pos, i in enumerate(idx):
        if not _USER_RE.match(rows[i].strip()) and not _EMPTY_PROMPT_RE.match(rows[i].strip()):
            continue
        prev_i = idx[pos - 1] if pos > 0 else None
        next_i = idx[pos + 1] if pos + 1 < len(idx) else None
        if prev_i in rule and next_i in rule:
            flags[i] = True
    return flags


def composer_region_flags(lines) -> List[bool]:
    """Per-line flags for the WHOLE composer region — the input box AND everything below it.

    ``composer_flags`` catches the box's single `❯` row. It cannot catch a MULTI-LINE
    draft's continuation rows (no glyph of their own), and it cannot catch the draft under a
    lane that promotes rows on a signal the glyph rules never see: the colour lane promotes
    any row classified "message" to a typed user turn, so an UNSENT draft rendered as a `❯
    user` turn in /api/session_log (run 2026-07-24_0007, operator's draft "now test the
    skipped ones too" — breaking the three-surface invariant). Text that has not been SENT
    must never render as a turn on ANY lane.

    The composer is ALWAYS the bottom-most element of claude's screen — transcript above,
    the box and the status footer below. So once the box's top edge is found (a `❯` /
    empty-prompt row sitting directly under a rule row), the region runs from that rule row
    to the END of the capture: nothing at or below the composer's top edge is conversation.
    Two safeguards against a quoted shape inside a reply: the LAST candidate box wins (a
    reply quoting the shape keeps everything above the real box), and the box must be
    CONFIRMED by a closing rule row or the status footer below it (a torn capture that lost
    both falls back to ``composer_flags``' row-only cover). Pure — no I/O."""
    rows = [str(l) for l in (lines or [])]
    idx = [i for i, r in enumerate(rows) if r.strip()]
    rule = {i for i in idx if _is_rule_row(rows[i])}
    flags = [False] * len(rows)
    top = -1
    for pos, i in enumerate(idx):
        if not _USER_RE.match(rows[i].strip()) and not _EMPTY_PROMPT_RE.match(rows[i].strip()):
            continue
        prev_i = idx[pos - 1] if pos > 0 else None
        if prev_i in rule:
            top = prev_i                        # LAST box wins (see above)
    if top < 0:
        return flags
    confirmed = any(
        j in rule or _STATUS_HINT_CHAIN_RE.search(rows[j]) or _MODE_BAR_RE.match(rows[j].strip())
        for j in idx if j > top)
    if not confirmed:
        return flags
    for k in range(top, len(rows)):
        flags[k] = True
    return flags


# 5. The Write tool's DIFF display torn through a reply (run 2026-07-24_0007, stored verbatim
#    as an assistant turn at 22:41:02):
#        Good9—MIN_TICK_MS = 55
#        … +81 lines
#        Rea
#    The first row is the tear shape: a 2-6 char prose STUB ("Good") fused to the numbered
#    gutter row that was painting beside it (`9 — MIN_TICK_MS = 55`, the em-dash the story's
#    own punctuation fused mid-repaint). `_TORN_GUTTER_SPLICE_RE` needs whitespace around the
#    stub and a `+`/`-` after the number — this fusion has neither. Anchored on the fused
#    shape AND a code-assignment tail: `<stub?><lineno>—<identifier>…=` — prose wearing the
#    superficial shape ("In 2025—just last year the format changed") carries no assignment
#    and is untouched.
_TORN_WRITE_DIFF_RE = re.compile(r'^[A-Za-z]{0,6}\d{1,5}—[A-Za-z_][\w.]*\s*[-+]?=')
# The Write display's own elision row (`… +81 lines`) — the collapsed body of a long write
# preview. Whole-line anchored (a sentence can mention "+N lines" mid-text), the `…` lead is
# the CLI's own marker. Sibling of `_TOOL_USES_RE` ("… +7 tool uses").
_WRITE_ELISION_RE = re.compile(r'^…\s*\+\d+\s+lines?\s*$')


def _is_tool_ui_or_torn(text: str) -> bool:
    """True if `text` is coder-traffic TOOL UI (leak class 2) or a LINE-LOCAL mid-repaint tear.

    Both classes are handled together because the handling is the same: the row carries no
    recoverable prose, so it is dropped. It is dropped WITHOUT ending the surrounding turn — a tear
    lands in the MIDDLE of a reply, and flushing there would split one reply in two and then throw
    the second half away (the continuation lines after a flush have no open role). Dropping the row
    alone leaves the real prose above and below it in one turn, which is what the screen means.

    The gutter SPLICE is deliberately not here: it cannot be decided from one line (see
    `gutter_splice_flags`), so `parse` applies it as a per-line flag pass instead.
    """
    t = text.strip()
    if not t:
        return False
    return bool(
        _SUBAGENT_ROW_RE.match(t) or _TOOL_USES_RE.match(t) or _BARE_SPINNER_WORD_RE.match(t)
        or _CMD_ECHO_RE.match(t) or _TORN_ELIDED_TAIL_RE.search(t) or _has_glued_path(t)
        or _FUSED_CMD_PATH_RE.search(t) or _TORN_WRITE_DIFF_RE.match(t)
        or _WRITE_ELISION_RE.match(t)
    )


_MENU_OPTION_RE = re.compile(r'^\d{1,2}[.)]\s+\S')


def choice_menu_flags(rows) -> list:
    """Per-row mask: True for every row belonging to a choice DIALOG's option block.

    Claude marks the highlighted row of a choice dialog with the SAME ``❯`` glyph a submitted
    prompt wears, so `/model sonnet` archived its confirmation menu as words the operator typed::

        ❯ 1. Yes, switch to Sonnet 5
          2. No, go back

    Fabricating a user turn is worse than leaking chrome — the record misattributes words to the
    person — and here it did further damage: the user-capture sweep identifies turns by ORDINAL
    POSITION, so a phantom turn desynchronised the alignment and re-appended turns already stored
    (live 2026-07-20: "hi" archived three times).

    A whole CONTIGUOUS RUN is masked, not just the ``❯`` row: the unselected options carry no glyph
    and would otherwise be collected as the previous turn's continuation ("2. No, go back" leaking
    into the transcript). Masking needs BOTH signals, the same discipline as qwen's AskUserQuestion
    rule: the numbered-option SHAPE, **and** a run of at least TWO of them. Either alone
    over-reaches — a user may legitimately type "1. do the thing", and that lone line has no
    sibling. Structural, so any TUI's choice menu is caught, not this one's wording.
    """
    flags = [False] * len(rows)
    i = 0
    while i < len(rows):
        j = i
        while j < len(rows):
            s = str(rows[j]).strip()
            if not s:
                break
            if not _MENU_OPTION_RE.match(s.lstrip('❯＞> ')):
                break
            j += 1
        if j - i >= 2:                      # a RUN of options = a menu; a lone one is a real turn
            for k in range(i, j):
                flags[k] = True
        i = j + 1 if j == i else j
    return flags


def _is_work_status(text: str) -> bool:
    """True if `text` is the newer CLI's working-status progress line.

    Structure-matched (see `_WORK_STATUS_RE`), then GATED — matching the counted-clause shape is
    never enough on its own, because a real sentence can wear it. The line must ALSO carry one of
    the box's own markers:

      * a trailing ellipsis, the `· <elapsed>` meter, or a `+N -M` edit counter — the CLI prints at
        least one of these WHILE IT WORKS ("Searching for 1 pattern…", "Running 1 shell command ·
        1m 9s…"); or
      * failing all of those, every clause opens with a completed-tool verb (`_PAST_TOOL_VERBS`) —
        the finished summary the CLI leaves behind ("Ran 1 shell command", "Read 1 file, ran 2 shell
        commands"), which carries no marker at all.

    An unmarked line whose verbs are NOT completed-tool verbs stays PROSE: "Making 2 edits, reading
    5 files to confirm" and "Searching for 3 patterns, reading 5 files" are things an assistant
    actually says, and the corpus shows the CLI never prints an unmarked gerund summary — so
    dropping them would be pure overreach. That is the line this gate draws.
    """
    t = text.strip()
    if len(t) > 300 or not t:      # bound the backtracking; a status line is never this long
        return False
    if not _WORK_STATUS_RE.match(t):
        return False
    if (t.endswith("…") or t.endswith("...") or _WORK_METER_RE.search(t)
            or _TRAIL_BADGE_RE.search(t) or re.search(r'\s[+-]\d+', t)):
        return True
    # Unmarked → completed form only. Split on clause separators, not digit grouping ("1,024 files"
    # is one clause), and require EVERY clause to open with a completed-tool verb.
    clauses = [c.strip() for c in re.split(r',(?!\d)', t) if c.strip()]
    if not clauses:
        return False
    return all(c.split()[0].lower() in _PAST_TOOL_VERBS for c in clauses)


def _is_status_or_summary(text: str) -> bool:
    """True if `text` is Claude's working spinner / cost meter / collapsed tool-activity summary /
    the newer working-status box (progress line + its ctrl+b hint) / the MCP counted-call spinner
    / the CLI's system-event notification rows — live status that must be stored via the
    tool/code history, never promoted to chat prose."""
    t = text.strip()
    return bool(_SPINNER_RE.match(t) or _STATUS_METER_RE.search(t) or _TOOL_SUMMARY_RE.match(t)
                or _HINT_RE.match(t) or _MCP_SPINNER_RE.match(t) or _MCP_COUNT_SPINNER_RE.match(t)
                or _SYSTEM_EVENT_RE.match(t) or _is_work_status(t))

# ── Claude Code tool-call detection ───────────────────────────────────────────
# Claude Code renders a tool-use block as a ``● <Name>(<args>)`` header followed by the tool's
# output/diff. The header names below are the TERMINAL DISPLAY names — which differ from the internal
# tool names for two of them: the Edit tool renders as ``Update(<path>)`` and WebFetch renders as
# ``Fetch(<url>)``. Both were MISSING here, so ``● Update(~/…/foo.py)`` was not recognised as a tool
# header → it started an assistant TURN and the numbered code/diff lines that follow it leaked into
# chat as prose (5281 ``Update(`` + 25 ``Fetch(`` leaks in the live chat history). Recognising the
# header routes the block to the tool kind: in the All tab it is a ``[tool: …]`` note, and its
# following diff lines are swallowed as tool output (``in_tool``) instead of chat prose; the code
# itself is captured by the separate ``claude_code_history`` extractor, never the chat kind.
# Anchored ``^<Name>\s*[\(\[]`` (a bare word immediately opening a paren/bracket) so ordinary prose —
# "Update the readme first.", "I'll fetch the logs" — never matches (no ``(``/``[`` after the word).
_TOOL_RE = re.compile(
    r'^(Bash|Read|Write|Edit|Update|Glob|Grep|LS|WebFetch|WebSearch|Fetch|'
    r'Task|Agent|NotebookRead|NotebookEdit|MultiEdit|'
    r'AskFollowupQuestion|TodoRead|TodoWrite|'
    r'mcp__[\w-]+)\s*[\(\[]',          # mcp__<server>__<tool> — server names carry hyphens
    re.IGNORECASE,
)
# SUBAGENT tool headers — the display name of a spawned agent, which is the agent TYPE and not a
# fixed tool name: `Explore(Find all embedded live-PTY pane renderers)`, `Search(...)`, `Plan(...)`.
# These leaked as prose because `_TOOL_RE` never knew them (the live evidence pane shows
# `Explore(Find all embedded live-PTY pane renderers)` stored as an assistant chat entry).
# Kept SEPARATE from `_TOOL_RE` on purpose: every name here is also an ordinary English word, so
# unlike the tool names above they require the paren to sit FLUSH against the name — the CLI never
# puts a space there, while prose always does ("Plan (draft) is ready", "the Search (v2) results").
# That one character is what makes recognising them safe.
_SUBAGENT_TOOL_RE = re.compile(
    r'^(?:Explore|Search|Plan|List|Skill|Artifact|Plugin|Plot)\(', )

# Leaked terminal control sequences pyte doesn't consume — CPR (ESC[<row>;<col>R, shown as
# ^[[11;1R) and OSC 11 ; rgb:... color replies. Stripped up front so a stale repaint after an OSC
# reply is never promoted to a submitted user turn.
_ESC_ARTIFACT_RE = re.compile(r'\x1b\[[\d;?]*[A-Za-z]|\^\[\[[\d;]+[A-Za-z]')
_OSC_RGB_ARTIFACT_RE = re.compile(
    r'(?:\x1b\]|\^\[\]|\])1[0-9];rgb:'
    r'[0-9A-Fa-f]{1,4}/[0-9A-Fa-f]{1,4}/[0-9A-Fa-f]{1,4}'
    r'(?:\x07|\x1b\\)?'
)


# A tool header whose DISPLAY name carries a space ("Edit Notebook(…)", "Web Search(…)") or takes no
# arguments at all ("Stop Task", "CronList"). `_TOOL_RE`'s alternation covers neither, so these rode
# into chat as assistant prose — live 2026-07-20, pane cbcd3ebb3614 stored `Stop Task` and
# `Edit Notebook(/tmp/…)` as things the model said.
#
# The name list is IMPORTED from the tool-call extractor rather than restated here: the two modules
# must agree on what a tool is, and a second copy of the list is a second thing to forget to update.
# Parser importing parser — no store, no shared state, no cycle (that module imports only `re`).
#
# The allowlist is load-bearing, not convenience. `●` is Claude's ASSISTANT BULLET: `● CronList` and
# `● main` (a git-branch row) are the same shape, so a bare-name rule keyed on shape would eat prose.
_TOOL_DISPLAY_RE = re.compile(r'^([A-Z][A-Za-z]*(?:\s[A-Z][A-Za-z]*)?)\s*(?:\(|$)')


def _is_tool_header(text: str) -> bool:
    """True if `text` is a tool header the tool-call extractor owns (spaced or argument-less)."""
    from observatory.claude_tool_call_history import KNOWN_TOOLS
    m = _TOOL_DISPLAY_RE.match(text.strip())
    return bool(m and m.group(1).strip() in KNOWN_TOOLS)


def _is_tool_call(text: str) -> bool:
    t = text.strip()
    return bool(_TOOL_RE.match(t) or _SUBAGENT_TOOL_RE.match(t) or _is_tool_header(t))


# ── Headerless CODE SCREEN ────────────────────────────────────────────────────
# A sweep can catch the screen mid-tool-output: the ``● Update(<path>)`` header has already scrolled
# off the top, so the capture OPENS on the tool's line-numbered diff/gutter rows —
#     12 -fallback. Voice / language / speed are env-overridable.
#     18 +muxing logic is covered with a fake Kokoro, same pattern as ``tts_piper``…
#     22  """
# With no header there is no tool block to swallow them, so they rode into the turn as prose (real
# leak: chat_20260717_104842…md opens an assistant entry on ``12 -fallback.``). Code belongs in
# code_history, never the chat kind.
# Detected as a RUN, not per line: a lone ``1 - first item`` is a plain numbered list in real prose,
# so a run only counts as code when it is at least two consecutive gutter rows AND at least one of
# them carries a diff marker directly after the line number. That keeps "42 files matched your
# query." — and any single numbered sentence — as prose.
# The marker sits flush against the code it marks ("36 +KOKORO_MODEL = ..."), which is what tells a
# diff row apart from a prose numbered list ("1 - first item" — marker followed by a space).
# The gap between the line number and the code is the SOURCE FILE'S OWN INDENTATION, so it is not
# bounded by anything the CLI controls. `\s{1,6}` missed every row of a deeply-indented file — live
# 2026-07-20, crew pane 10e53c550227: `      749          # gallery_settings and loop_engine…` has
# TEN spaces, so the whole headerless code screen went unflagged and three code rows were archived
# as words the OPERATOR typed.
# The diff mark is followed by the SOURCE FILE'S INDENTATION, not by code — `667 +   """The vetted
# CATALOG…`, `243 +            continue`. Requiring `\S` immediately after the `+`/`-` matched only
# the zero-indent case (`622 +def effective_…`), so an indented diff proved nothing: the mark test
# failed, and the wide-gap test also failed because the gap sits AFTER the mark, not before it.
# Neither proof fired and whole blocks reached chat (live 2026-07-20, crew pane b5ff179bec1a).
# After the mark: either code immediately (`622 +def effective_…`, zero indent) or the source file's
# own INDENTATION (`243 +            continue`). NOT a single space — `1 - first item` is a numbered
# prose list, and permitting one space ate exactly that (caught by the two list tests below).
_GUTTER_MARK_RE = re.compile(r'^\s*\d{1,5}\s{1,16}[-+](?:\S|\s{2,})')
_GUTTER_PLAIN_RE = re.compile(r'^\s*\d{1,5}\s{1,16}\S')         # "38  try:" (context row)
# Rows that CONTINUE a code block but carry no code of their own: a blank source line renders as a
# bare number (`      748`), and a skipped region as the elision marker (`     ...`). They may only
# EXTEND a run, never start one — a lone number in prose ("42") must stay prose.
_GUTTER_CONT_RE = re.compile(r'^\s*(?:\d{1,5}|\.{3}|…)\s*$')
# A run qualifies as code if it carries a diff MARK — or, failing that, if every row has a WIDE gap
# after the line number. A read excerpt is context-only (no +/- anywhere), so the mark test alone
# left the whole block unflagged; the wide gap is the source file's own indentation and is what
# separates `749          # gallery_settings…` from numbered PROSE like "42 files matched" or
# "3 of the tests fail", which carry exactly one space.
_GUTTER_WIDE_RE = re.compile(r'^\s*\d{1,5}\s{3,16}\S')


def code_screen_flags(lines) -> List[bool]:
    """Per-line "this is a line-numbered code/diff row" flags for a capture.

    Shared with ``claude_code_history`` so the parser's idea of a headerless code screen and the
    code extractor's are the SAME rule (one regex pair, no drift). Pure — no I/O."""
    rows = [str(l) for l in (lines or [])]
    flags = [False] * len(rows)
    i, n = 0, len(rows)
    while i < n:
        if not _GUTTER_PLAIN_RE.match(rows[i]):
            i += 1
            continue
        j = i
        marked, all_wide = False, True
        # SKIP UNTIL THE NUMBERS END: a block runs to the last consecutive numbered row. Rows that
        # carry no code of their own — a blank source line (`748`) or the elision marker (`...`) —
        # EXTEND the block rather than ending it; ending there would leave the rest of the file's
        # rows outside the block, and they then land in chat as prose.
        while j < n and (_GUTTER_PLAIN_RE.match(rows[j]) or _GUTTER_CONT_RE.match(rows[j])):
            marked = marked or bool(_GUTTER_MARK_RE.match(rows[j]))
            if _GUTTER_PLAIN_RE.match(rows[j]) and not _GUTTER_WIDE_RE.match(rows[j]):
                all_wide = False          # a shallow-gap row means this is not proven by indent
            j += 1
        if j - i >= 2 and (marked or all_wide):
            # Extend BACKWARD over continuation rows too: a block can OPEN on a blank source line
            # (`      748`), which is a CONT row and so never starts a run. Left unflagged it is the
            # one row of the block that still reaches chat — live 2026-07-20, archived as a user turn.
            while i > 0 and not flags[i - 1] and _GUTTER_CONT_RE.match(rows[i - 1]):
                i -= 1
            for k in range(i, j):
                flags[k] = True
        i = j
    return flags


# ── Refresh dedup ─────────────────────────────────────────────────────────────
# The live page re-parses the pane every few seconds. The SAME on-screen turn is captured again and
# again, and each capture differs only in the fragments that tick: the elapsed timer (`· 45s…`,
# `(1m 3s · ↓ 2.7k tokens)`) and the spinner glyph frame. Byte-equality dedup therefore never fires
# → one chat entry per refresh. Strip exactly those volatile fragments before comparing.
_VOLATILE_METER_RE = re.compile(r'\(\s*' + _ELAPSED + r'[^)]*\)|·\s*' + _ELAPSED + r'|'
                                r'·\s*↓\s*[\d.,]+\s*[kKmM]?\s*tokens?', re.IGNORECASE)
_VOLATILE_GLYPH_RE = re.compile(r'^[✻⊛✱✽✢✶✷✸✺✣∗*·]+\s*')


def _normalise_block(buf: List[str]) -> str:
    """A turn's text with its volatile fragments removed — the refresh-dedup comparison key."""
    parts = []
    for line in buf:
        t = _VOLATILE_GLYPH_RE.sub("", line.strip())
        t = _VOLATILE_METER_RE.sub("", t)
        t = re.sub(r'\s+', " ", t).strip(" …·")
        if t:
            parts.append(t)
    return "\n".join(parts)


def _colour_kinds(colours, n: int) -> List:
    """Normalise the optional colour argument to one kind-or-None per line.

    Accepts what ``colour_transcript`` returns in either form — ``LineColour`` objects or bare kind
    strings — and ``None`` for "this capture has no colour", which is the ONLY thing an uncoloured
    caller must be able to pass to get exactly today's behaviour. Length mismatches degrade to
    None-for-that-line rather than raising: a capture and its render can disagree by a row after a
    mid-repaint fetch, and that must cost one row's colour, not the whole parse.
    """
    if not colours:
        return [None] * n
    out = []
    for i in range(n):
        c = colours[i] if i < len(colours) else None
        out.append(getattr(c, "kind", c))
    return out


#: This parser branches on `include_tools` and can emit tool rows. See the contract test.
EMITS_TOOL_ROWS = True


def parse(lines: List[str], include_tools: bool = True, colours=None) -> List[str]:
    """Convert a Claude Code PTY capture into the transcript marker-line format.

    ``include_tools=False`` (Conversation tab) → user + assistant text only;
    ``include_tools=True`` (All tab) → also tool calls + results as ``[tool: …]`` / ``[result: …]``.

    ``colours`` is the OPT-IN colour path (see ``colour_transcript``): per-line kinds read from the
    terminal's own attributes, from a capture rendered with them preserved. Default ``None`` means
    every existing caller — the archive sweep, ``/api/session_log``, every test — gets byte-for-byte
    what it got before; the colour path is additive, never a change to what callers receive.

    When colours ARE supplied they decide exactly two things, both of which the shape rules only
    ever approximated: which rows are a typed MESSAGE, and which are CODE/DIFF. Everything else
    still runs today's rules, deliberately — a row colour is unsure about (``chrome`` at low
    confidence, and every kind under a CLI that paints its whole screen) must fall through to the
    rules that already handle it rather than be dropped on a colour's say-so.

    What that does and does NOT mean for "no shape heuristic consulted": on a fully-coloured capture
    ``code_screen_flags`` — the line-number-and-spacing rule this replaces — is not called at all.
    The anti-over-reach guards (``choice_menu_flags``, ``composer_flags``, ``gutter_splice_flags``)
    still run, and run FIRST. They say what a row is NOT; colour is the stronger signal for what a
    row IS; letting colour outrank them re-opened a leak class those guards had closed.
    """
    out: List[str] = []
    role = None        # "user" | "assistant" | None
    buf: List[str] = []
    in_tool = False    # inside a tool-call block (results follow)
    last_block = None  # (role, normalised text) of the block flushed last — refresh dedup

    raw_lines = _strip_agent_panel([raw.rstrip() for raw in normalize_bullets(lines)])
    osc_dirty = [bool(_OSC_RGB_ARTIFACT_RE.search(raw)) for raw in raw_lines]
    clean = [
        _SCROLL_OVERLAY_RE.sub("", _OSC_RGB_ARTIFACT_RE.sub("", _ESC_ARTIFACT_RE.sub("", raw))).rstrip()
        for raw in raw_lines
    ]

    def flush():
        nonlocal role, buf, last_block
        if not role:
            buf = []
            return
        while buf and not buf[-1].strip():
            buf.pop()
        if buf:
            block = (role, _normalise_block(buf))
            # REFRESH DEDUP: consecutive captures of the same on-screen turn differ only in their
            # volatile fragments (the elapsed timer, the spinner glyph frame), so byte-equality
            # dedup downstream let the SAME turn through once per refresh. Normalise those away and
            # collapse a block that repeats the one just emitted.
            if block == last_block:
                role = None
                buf = []
                return
            last_block = block
            out.append("❯ user" if role == "user" else "● assistant")
            out.extend(buf)
            out.append("")
        role = None
        buf = []

    kinds = _colour_kinds(colours, len(clean))
    # FULLY coloured means every row carries a kind, and then the shape rule is not consulted AT
    # ALL — not called, not computed. That is the acceptance criterion for this work stated as
    # code: if `code_screen_flags` still had to run, colour would be an extra opinion rather than a
    # replacement. A PARTIAL colour list (a capture and its render disagreeing by a row) keeps the
    # shape rule as the per-row fallback, which is the whole point of keeping it.
    fully_coloured = bool(kinds) and all(k is not None for k in kinds)
    if fully_coloured:
        is_code = [k in ("code", "diff") for k in kinds]
    elif any(kinds):
        is_code = [k in ("code", "diff") if k else flag
                   for k, flag in zip(kinds, code_screen_flags(clean))]
    else:
        is_code = code_screen_flags(clean)
    is_menu = choice_menu_flags(clean)   # choice-dialog option rows — never chat, never a user turn
    is_composer = composer_flags(clean)
    is_composer_region = composer_region_flags(clean)   # the box AND everything below it
    is_splice = gutter_splice_flags(clean)
    is_torn_prompt = torn_prompt_flags(clean)   # a `❯` painted into reply prose

    for idx, (line, raw_had_osc) in enumerate(zip(clean, osc_dirty)):
        stripped = line.strip()

        # Empty line
        if not stripped:
            if role and buf:
                buf.append("")
            continue

        # OSC color replies are terminal-control artifacts; don't promote leftover text to chat.
        if raw_had_osc:
            continue

        # Banner / status bar / separator → always discard
        if _BANNER_RE.match(stripped) or _EMPTY_PROMPT_RE.match(stripped):
            continue

        # The COMPOSER's own prompt row (see `composer_flags`) — text that has not been SENT.
        # Ends the turn above it (the composer is always below the transcript) but is never stored.
        # The REGION flag (see `composer_region_flags`) extends the same refusal to the draft's
        # continuation rows and everything below the box — the unsent-draft leak the colour lane
        # otherwise promotes to a `❯ user` turn (run 2026-07-24_0007).
        if is_composer[idx] or is_composer_region[idx]:
            flush()
            in_tool = False
            continue
        # model/effort/plan status bar (+ its mid-render fragments), and the mode status bar's
        # `·`-chained hint row ("⏸ manual mode on · ? for shortcuts · ⏮ 4 agents", Defect C)
        if _STATUS_BAR_RE.search(stripped) or _STATUS_HINT_CHAIN_RE.search(stripped) \
                or _MODE_BAR_RE.match(stripped):
            continue

        # Claude Code turn-complete spinner (✻ / ⊛ / *), the working spinner (✢ Determining… + its
        # cost meter), and the collapsed tool-activity summary ("Reading 2 files, running 1 shell
        # command…") — all live status / tool activity, never prose. Drop them (and end any tool
        # block); they are persisted via the tool_calls / code_history stores.
        if _DONE_RE.match(stripped) or _is_status_or_summary(stripped):
            flush()
            in_tool = False
            continue

        # CODER-traffic tool UI + MID-REPAINT TEARS (leak classes 2 and 3). Dropped WITHOUT
        # flushing: unlike the status frames above — which the CLI prints between turns, so ending
        # the turn there is right — a tear lands in the MIDDLE of a reply, with real prose on both
        # sides. Flushing on it would emit the first half as a turn and then silently discard the
        # second half (after a flush there is no open role, so the following lines fall through to
        # "unknown line outside any turn"). Dropping just the row keeps the reply whole.
        # Guarded on `not in_tool`: inside a tool block these lines are already routed away from
        # chat, and swallowing them here would only strip legitimate `[result: …]` notes out of the
        # All tab. The leak this rule exists for is a row reaching the CHAT kind.
        if not in_tool and (_is_tool_ui_or_torn(stripped) or is_splice[idx]):
            continue

        # Choice-DIALOG option rows (`❯ 1. Yes, switch to Sonnet 5` / `  2. No, go back`). Dropped
        # whole — the selected row wears the user glyph and would be archived as a typed turn, the
        # unselected ones would ride along as its continuation. See `choice_menu_flags`.
        if is_menu[idx]:
            continue

        # Headerless CODE SCREEN: a line-numbered diff/gutter row with its ``● Update(…)`` header
        # scrolled off the top of the capture. There is no tool block to swallow it, so without this
        # it opened/continued a turn as prose. It is code — it belongs to code_history (which reads
        # the same run via `code_screen_flags`); here it only ends the current turn and, in the All
        # tab, leaves a `[code: …]` note. Never the chat kind.
        if is_code[idx] and not in_tool:
            flush()
            if include_tools:
                if not out or not out[-1].startswith("[code: "):
                    out.append("● assistant")
                out.append(f"[code: {stripped}]")
            continue

        # Tool-result line (Claude Code └ prefix)
        if _RESULT_RE.match(line):
            if include_tools and in_tool:
                out.append(f"[result: {stripped}]")
            continue

        # ── A TYPED MESSAGE, as the terminal drew it ──────────────────────────
        # claude pads a user message's background across the row; nothing else in a real capture is
        # drawn that way (measured live — see `colour_transcript`). That makes the whole block
        # visible AT ONCE, including its continuation rows, which is what the `❯` rule cannot do: a
        # wrapped message's later rows carry no glyph, and a repaint that clips the glyph column
        # loses the turn entirely.
        #
        # POSITION IS DELIBERATE, and it was wrong once. This branch used to sit at the top of the
        # loop, ahead of the composer / choice-menu / splice guards — so a row those guards exist to
        # reject could be promoted to a typed turn by its colour alone, re-opening the leak class
        # `test_choice_dialog_options_are_never_archived_as_a_user_turn` closed. The anti-over-reach
        # guards are cheap, they are pinned by their own real-capture fixtures, and colour is a
        # stronger signal for what a row IS than for what it is NOT. So: guards first, then colour,
        # then the glyph rule it replaces.
        #
        # (For the record, claude's real dialog cannot trigger that: measured on a live `/model`
        # picker — `tests/fixtures/raw/claude_live_choice_dialog.ansi` — the selection highlight
        # carries NO background at all, 0.00 coverage on every row. The ordering is fixed because
        # depending on that measurement holding for every dialog of every future version is exactly
        # the kind of assumption this series keeps paying for.)
        if kinds[idx] == "message":
            m_user = _USER_RE.match(stripped)
            text = m_user.group(1).strip() if m_user else stripped
            starts_block = idx == 0 or kinds[idx - 1] != "message" or role != "user"
            if starts_block:
                flush()
                in_tool = False
                role = "user"
                buf = [text] if text else []
            elif text:
                buf.append(text)
            continue

        # ── Claude Code user prompt: ❯ text ──────────────────────────────────
        m = _USER_RE.match(stripped)
        if m and _KEY_HINT_RE.match(m.group(1).strip()):
            continue          # the composer's own keybind hint, not a typed turn — see _KEY_HINT_RE
        if m and is_torn_prompt[idx]:
            # A repaint artifact wearing a prompt glyph (see torn_prompt_flags). It is REPLY prose,
            # so it keeps flowing into the open assistant turn instead of opening a user one.
            if role:
                buf.append(m.group(1))
            continue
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
            elif _is_status_or_summary(content):
                # ● bulleted collapsed tool-activity summary ("● Reading 2 files, running 1 shell
                # command…") — tool activity, not prose. Drop it; never start an assistant turn.
                flush()
                in_tool = False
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

        # ── UNBULLETED tool header (leak class 2) ─────────────────────────────
        # A tool header was only ever recognised on a `●` bullet line. On coder traffic claude
        # renders the header WITHOUT one — under a running reply, under a subagent box, or with the
        # bullet column clipped by a repaint — so `Explore(Find all embedded live-PTY pane
        # renderers)` and `Bash(git status)` fell through to the continuation branch below and were
        # appended to the open reply as prose. Route them the same way the bulleted form is routed:
        # end the prose turn, open a tool block (so the tool's own output rows that follow are
        # swallowed as results rather than becoming chat), and note the call in the All tab.
        if _is_tool_call(stripped):
            flush()
            in_tool = True
            if include_tools:
                out.append("● assistant")
                out.append(f"[tool: {stripped}]")
                out.append("")
            continue

        # ── Plain text content (continuation of the current turn) ──────────────
        if role:
            buf.append(stripped)
        # Unknown line outside any turn → discard

    flush()
    return out
