"""kimi_transcript.py — the dedicated Kimi Code CLI (Moonshot K2.7) terminal parser.

Kimi is launched ``--auto`` — kimi's Never Ask mode (see config.AGENT_ARGV). An earlier build
accepted ``--no-thinking`` to
suppress the streamed chain-of-thought, but current kimi (0.28.1) rejects that flag as an unknown
option and exits before the TUI renders, so it is gone — kimi now streams its DIM reasoning above
the BRIGHT reply (both rendered on ``●`` marker lines once the pyte capture strips colour). The
rendered screen is::

    ✦ <user text>                       — the submitted prompt (echoed, often doubled by a ✨)
    •/● Used WriteFile (snake.py)        — a TOOL call            -> tool_calls store, dropped here
    ╭─  +58 /…/snake.py  ──────          — a code-diff header     -> code_history store, dropped here
    │  1 + import curses                 — a numbered diff line   -> code_history store, dropped here
    •/● Created snake.py — a … game.     — the assistant REPLY    -> chat
      continuation prose                 — wrapped/streamed reply -> chat
    ── input ───────────                 — the live input box     (chrome)
    🌑🌒🌓 / ⠋ Composing… · N tokens       — spinners               (chrome)

(Older kimi rendered tool/reply lines on ``•``; 0.28.1 renders them on ``●`` — both are accepted.
0.28.1 also paints a "✦ Use Kimi K3 …" upsell tip with the user-prompt marker; it is chrome.)

Kimi REPAINTS (spinner + input box redraw) and SCROLLS, so app.py routes it as a HISTORY-KIND:
the Conversation serves the clean accumulated chat_history, not the size-dependent live screen.
Each repaint REPRINTS the whole conversation (welcome box included) into the PTY ring, so parse()
trims everything before the final banner — else every turn would appear once per repaint.

ptyd's ``strip`` render ANSI-strips the byte stream, so CR-overwritten row redraws CONCATENATE
into mega-lines (observed >2000 chars) holding many visual segments: status bar, spinner tips and
a settled ``●`` row glued together (``…context: 10% (23.7k/256k)  🌔 · Tip: …  ● Used TodoList…``).
The ``_segment`` pre-pass splits those back into parseable rows before anything line-based runs
(shape contract: docs/reference/kimi_tool_call_shapes.md §0).

This module emits the shared ``❯ user`` / ``● assistant`` marker stream. Pure stdlib, no I/O.
"""
import re
from typing import List

from . import screen_dewrap

# Submitted user prompt: a line carrying the ✦ / ✨ marker. Kimi echoes the prompt and often
# DOUBLES it joined by ✨ ("do x✨ do x"), so the text is taken from the LAST marker segment.
_KIMI_USER_RE = re.compile(r'[✦✨]')
# A bulleted line: "• <text>" (older kimi) or "● <text>" (0.28.1: thinking + reply + tool lines
# all render on ●) — either the assistant REPLY or a tool line (disambiguated below).
_KIMI_BULLET_RE = re.compile(r'^\s*[•●]\s+(.*\S)\s*$')
# Tool call: "•/● Used/Using <Tool>(args)" (done) and the "⠴ Using <Tool>" spinner (in-progress).
_KIMI_TOOL_RE = re.compile(r'^\s*[•●]\s+(?:Used|Using)\s+[A-Za-z]\w*\b', re.IGNORECASE)
_KIMI_TOOL_SPINNER_RE = re.compile(r'^\s*[⠀-⣿]\s+(?:Used|Using)\s+[A-Za-z]', re.IGNORECASE)
# Shell + background + sub-agent tool headers (0.28.1 shapes doc §3/§5). These open a TOOL REGION:
# everything under them (gutter, $ command, output, result lines, agent trees) is dropped from chat
# until the next reply bullet / user marker.
_KIMI_RAN_RE = re.compile(r'^\s*[•●]\s+Ran a command\s*$', re.IGNORECASE)
_KIMI_RUNNING_RE = re.compile(r'^\s*[•●]\s+Running a command\b', re.IGNORECASE)
_KIMI_BG_TASK_RE = re.compile(r'^\s*[•●✗]\s+(?:bash|question) task (?:started|stopped|completed)\b', re.IGNORECASE)
# The background-QUESTION launch block: "● Started background question" + indented task_id /
# description detail rows — a tool header like the bash-bg rows; the details are region body.
_KIMI_BG_QSTART_RE = re.compile(r'^\s*[•●]\s+Started background question\b', re.IGNORECASE)
# The goal-check status block: "● Checked goal · no goal" + the "No current goal." body — a
# tool-status header (the store's extractor has no GetGoal family; the row is never the reply).
_KIMI_CHECKED_GOAL_RE = re.compile(r'^\s*[•●]\s+Checked goal\b', re.IGNORECASE)
_KIMI_AGENT_RUN_RE = re.compile(r'^\s*[•●⏺]\s+\w+\s+Agent\s+(?:Running|Completed)\b', re.IGNORECASE)
_KIMI_AGENT_SPINNER_RE = re.compile(r'^\s*[⠀-⣿]\s+\w+\s+Agent\s+Running\b', re.IGNORECASE)
# A nested agent-run detail row ("  · 3 tools · Used Bash (…) ✓") — region body, never chat.
_KIMI_AGENT_DETAIL_RE = re.compile(r'^\s*·\s*\d+\s+tools?\s*·', re.IGNORECASE)

# ── mega-line segmentation (shapes doc §0) ────────────────────────────────────
# Break BEFORE each segment-start marker so a CR-concatenated mega-line becomes parseable rows.
# ``•`` is deliberately NOT a marker (too common in prose; nested reply bullets arrive on their
# own rows). Padding-only segments carry no information and are dropped; trailing strip-render
# padding is removed so downstream width logic (screen_dewrap) measures the VISIBLE row.
_KIMI_SEGMENT_RE = re.compile(
    r'(?=[✦✨●⏺✗])'                                 # conversation / tool / status glyphs
    r'|(?=[\U0001F311-\U0001F318])'                  # moon-phase spinner glyphs
    r'|(?=[⠀-⣿])'                                   # braille spinner glyphs
    r'|(?=╭)'                                        # box top-left (welcome / input box)
    r'|(?=\b(?:yolo|auto)\s+(?:\w+\s+)*K[\w.]+(?:\s+\w+)*\s+thinking:?)'   # the status bar (all mode chips)
    r'|(?=\[goal active\b)'                            # the goal-mode bar's chip
    r'|(?=\bcontext:\s*\d+(?:\.\d+)?%)'              # the context meter
)


def _segment(lines: List[str]) -> List[str]:
    """Split CR-concatenated mega-lines into their visual segments.

    ptyd's strip render joins every redraw of one terminal row into a single physical line, so a
    settled ``● Used TodoList`` row can sit behind dozens of spinner/status-bar redraws on the
    SAME line — invisible to every line-anchored rule below. Breaking before each known
    segment-start glyph restores one segment per row; segments that are pure padding vanish.
    Lines without a marker pass through untouched (fast path for already-clean captures).

    One repaint burst can also glue a spinner TIP and the row it repainted into ONE segment
    ("⠇ working... · Tip: /goal …      The town of Marrow's End sat where the map ran out — …"):
    the segment STARTS with the braille/moon glyph, so a line-anchored chrome rule would drop the
    whole segment — content and all (observed live: every streamed completion row of the story
    turn vanished this way, 2026-07-22). The tip prefix is peeled off instead (padding-separated,
    repeatable for glue chains), keeping the content that followed it.
    """
    out: List[str] = []
    for raw in lines:
        line = str(raw)
        if not _KIMI_SEGMENT_RE.search(line):
            out.append(line)
            continue
        for seg in _KIMI_SEGMENT_RE.split(line):
            for _ in range(3):                       # peel a glued tip chain: tip + tip + content
                peeled = _KIMI_GLUED_TIP_RE.sub("", seg, count=1)
                if peeled == seg:
                    break
                seg = peeled
            if seg.strip():
                out.append(seg.rstrip())
    return out

# A spinner TIP glued to the row it repainted: the moon/braille tip prefix, lazily up to the
# padding gap (2+ spaces) before the real content. Applied by _segment (shapes doc §0/§7).
_KIMI_GLUED_TIP_RE = re.compile(
    r'^\s*(?:[\U0001F311-\U0001F318]\s*·\s*Tip:|[⠀-⣿]\s*(?:working\.{3}|Composing…)\s*·\s*Tip:)'
    r'.*?(?=\s{2,}\S)')

# ── chrome ────────────────────────────────────────────────────────────────────
# The live input box: a ─ rule, optionally labelled "input".
_KIMI_INPUT_SEP_RE = re.compile(r'^\s*[─—-]+(?:\s*input\b(?:\s*·[^─—-]*)?)?\s*[─—-]*\s*$', re.IGNORECASE)
# Moon-phase spinner (U+1F311–U+1F318) — a line that is only moon glyphs + whitespace.
_KIMI_MOON_RE = re.compile(r'^[\U0001F311-\U0001F318\s]+$')
# The idle spinner's rotating tip: one or more "🌘 · Tip: …" segments (they accumulate on one
# line as the spinner repaints). Pure chrome — never reply prose.
_KIMI_TIP_SPINNER_RE = re.compile(r'^\s*(?:[\U0001F311-\U0001F318]\s*·\s*Tip:.*)+$')
# The real welcome-BOX row ("│  ▐█▛█▛█▌  Welcome to Kimi Code!") — a leading │ keeps quoted
# mentions of the banner in code/prose from counting as a repaint boundary.
_KIMI_WELCOME_BOX_RE = re.compile(r'^\s*│.*Welcome to Kimi Code')
# Braille spinner status ("⠋ Thinking… · N tokens", "⠴ Using …"): a leading braille glyph.
_KIMI_BRAILLE_RE = re.compile(r'^\s*[⠀-⣿]')
# Kimi repaint/backspace artifacts can leave standalone token-counter fragments after ANSI stripping.
_KIMI_TOKEN_FRAGMENT_RE = re.compile(r'^\s*\d+(?:\.\d+)?k?(?:\s+tokens?)?\s*$', re.IGNORECASE)
_KIMI_REPAINT_FRAGMENT_RE = re.compile(r'^\s*[)d]\s*$')
# Welcome box + session header + update notice + the bottom status bar.
_KIMI_BANNER_RE = re.compile(
    r'Welcome to Kimi Code|Send\s+/help\b|^\s*Directory:|^\s*Session:\s|^\s*API Key:|^\s*Model:\s'
    r'|^\s*[✦✨]\s*Update:|Run\s+/upgrade\b|the new Kimi Code is here'
    r'|^\s*yolo\s+agent\b|ctrl[-+]?[a-z]:\s|context:\s*\d+(?:\.\d+)?%'
    r'|^\s*Interrupted by user\b'
    # The "✦ Use Kimi K3 …" upsell tip (+ its "Run /model to switch" follow line) is painted with
    # the SAME ✦ marker as a real user prompt — it is chrome, never a user turn.
    r'|^\s*[✦✨]\s*Use Kimi K3\b|^\s*Run\s+/model\s+to\s+switch\b',
    re.IGNORECASE,
)
_KIMI_INPUT_HELP_RE = re.compile(r'^\s*↑\s*to edit\b.*ctrl-s\s+to send\b', re.IGNORECASE)
# ── 0.28.1 chrome (shapes doc §6/§7) ──────────────────────────────────────────
# The status bar: "yolo [swarm] K3 thinking: high  ~/cwd  master [± ↑2]  <right-side hint>",
# the colon-less rebrand variant (live run-0002): "yolo  K2.7 Coding thinking  ~/cwd …",
# and the goal-mode forms (live run-0002): "auto [swarm] K2.7 Coding thinking  ~/cwd …" and
# "<goal title> auto  [goal active · Ns · N turns]  K2.7 Coding thinking  ~/cwd …". The
# invariant core is the K-model + "thinking" + the ~/cwd tail; the left chips (yolo/auto/goal
# title/[goal active · …]) vary. First rule: the yolo-led bar (also without the cwd tail).
_KIMI_STATUS_BAR_RE = re.compile(r'^\s*yolo\s+(?:\w+\s+)*K[\w.]+(?:\s+\w+)*\s+thinking:?\b', re.IGNORECASE)
# Any-left-chip form, anchored by the K-model … thinking … ~/cwd core; bracket chips
# ("[1 task running]", "[goal active · …]") may sit between "thinking" and the cwd.
_KIMI_STATUS_BAR_CORE_RE = re.compile(
    r'^\s*\S.*?K[\w.]+(?:\s+\w+)*\s+thinking:?(?:\s+\w+)*(?:\s+\[[^\]]*\])*\s+~', re.IGNORECASE)
# The same bar glued to a prose TAIL (it repaints from column 0 over a longer row): peel the
# bar (core + cwd + optional git segment) and keep the tail for the region/chrome rules. A
# 2+-space-separated remainder after the git segment is the bar's right-side hint zone (the
# rotating "/tasks …", "/plugins: …", "Try /dance …" tips) and goes with it; a single-space
# tail is the row's old prose and is KEPT (live shapes, run-0002 pane 6).
_KIMI_STATUS_BAR_GLUE_RE = re.compile(
    r'^\s*\S.*?K[\w.]+(?:\s+\w+)*\s+thinking:?(?:\s+\w+)*(?:\s+\[[^\]]*\])*\s+~/\S+'
    r'(?:\s+\w+\s*\[[^\]]*\])?(?:\s{2,}\S.*)?', re.IGNORECASE)
# A TORN bar head (repaint cut before the K-model): "<goal-title> yolo|auto swarm  <glued
# prose>", "… yolo|auto  [N task running] …". Peel the head; the bracket/tail is re-judged.
# "swarm" or the "[N task" chip is required — prose like "set to auto [update]" never peels.
_KIMI_BAR_HEAD_RE = re.compile(
    r'^\s*(?:\S.*?\s)?(?:yolo|auto)\s+swarm\s+(?=\[)'
    r'|^\s*(?:\S.*?\s)?(?:yolo|auto)\s+(?=\[\d+\s+task)', re.IGNORECASE)
# The same fragment glued at the END of a prose row ("…· active auto swarm  [goal",
# "…complete goal auto swarm "). The goal chip always tears at exactly "[goal" (the ● inside
# "[goal ● active · …]" is a segment split point), so only that literal, at end-of-row, strips
# — a prose tail after it ("[goal budget, then complete goal." — kimi's own text) is KEPT.
_KIMI_BAR_HEAD_TAIL_RE = re.compile(
    r'\s+(?:yolo|auto)\s+swarm\s*(?:\[goal)?\s*$', re.IGNORECASE)
# Goal lifecycle status rows: "● Started goal (<title>) · active", "● Goal active: <title>",
# the "N turns · N tokens · Ns" stats row (all ●-bulleted). The model's own "Starting goal (…)"
# narration bullet is reply prose and stays.
_KIMI_GOAL_STATUS_RE = re.compile(
    r'^\s*[•●]?\s*(?:Started|Stopped|Completed) goal\s*\([^)]*\)\s*·'
    r'|^\s*[•●]?\s*Goal active:\s|^\s*\d+\s+turns?\s*·\s*\d+\s+tokens?\s*·', re.IGNORECASE)
# A right-side hint row on its own ("/help: show commands", "/web: use the Web UI…", …).
_KIMI_HINT_RE = re.compile(r'^\s*/(?:help|init|web|compact|goal|model|sessions)\s*:', re.IGNORECASE)
# A hint glued to the END of a real content segment (2+ spaces before the slash) — strip the
# tail, keep the prose (the status bar shares a row with whatever it repainted over).
_KIMI_HINT_TAIL_RE = re.compile(
    r'\s{2,}/(?:help|init|web|compact|goal|model|sessions)\s*:.*$', re.IGNORECASE)
# The input footer / hint rows ("↑ to edit · ctrl-s to steer immediately",
# "@: mention files | ! to run a shell command", "ctrl-s to add guidance…" tips).
_KIMI_INPUT_FOOTER_RE = re.compile(
    r'↑\s*to edit\b|ctrl-s\s+to\s+(?:send|steer|add guidance)|@:\s*mention files'
    r'|!\s*to run a shell command', re.IGNORECASE)
# The live todo overlay (NOT the TodoList tool — §6): the " Todo" header, its "✓ …" done rows,
# its "○ …" PENDING rows (0.28.1 — the same pending-state glyph §4b uses; never a prose opener),
# and the "… +N more (N done) · ctrl+t to expand" elision. Repaints constantly; never conversation.
_KIMI_TODO_PANEL_RE = re.compile(r'^\s*Todo\s*$|^\s*✓\s|^\s*○\s|^\s*…\s*\+\d+\s+more\b')
# A todo-write's rendered ITEM rows: "● Test file tools" under a Using/Used TodoList header.
# They wear the SAME bullet as a reply, so the bare bullet rule would promote them to chat
# prose — and each one closes the tool region, letting the call's $ command / script body /
# progress-frame tails leak as prose behind it (live run-0002, 2026-07-25). The discriminator
# is CONTENT, mirroring the user-prompt echo rule below: collect the todo list's item texts
# from the rows that can only be panel rows (the ○/✓-led ones and the Using-args frame), then
# a ● row whose whole text is a known item is the write's body, never the reply. The reply can
# only collide by repeating a todo item verbatim as its own line — the accepted echo-rule risk.
_KIMI_TODO_ITEM_ROW_RE = re.compile(r'^\s*[○✓]\s+(.+?)\s*$')
_KIMI_TODO_USING_ARGS_RE = re.compile(
    r'^\s*[•●]\s+Using\s+(?:TaskList|TodoList|CronList)\s*\(([^)]*)\)', re.IGNORECASE)
# A tool-result elision row: "... (64 more lines, 74 total, ctrl+o to expand)".
_KIMI_ELISION_RE = re.compile(r'^\s*\.\.\.\s*\(\d+\s+more\s+\w+[^)]*ctrl\+o to expand\)\s*$', re.IGNORECASE)
# The planning status line ("… thinking 1 times, call 2 tools").
_KIMI_THINKING_STATUS_RE = re.compile(r'^\s*…\s*thinking\b', re.IGNORECASE)
# The AgentSwarm panel: its "─ Agent Swarm ─ title ──" header and item rows — "001 [⣿…] ✓ …",
# "001 Queued...", "001 README.md" (a leading-zero 3-digit index opens every item row).
_KIMI_SWARM_PANEL_RE = re.compile(r'^\s*[─—-]+\s*Agent Swarm\b|^\s*\d{3}\s+\S')
# The single-Agent live panel (shapes doc §5): the "Press Ctrl+B to run in background" hint and
# the bare "· N tools" counter (no trailing "· detail" — the shape _KIMI_AGENT_DETAIL_RE needs).
# Unconditional: prose is never one of these rows. The "● Subagent tools" TITLE wears the reply
# bullet, so it is dropped only when these panel rows are present in the capture (parse() gates
# it — the same echo-rule discipline as the todo items above).
_KIMI_AGENT_PANEL_RE = re.compile(
    r'^\s*Press Ctrl\+B to run in background\s*$|^\s*·\s*\d+\s+tools?\s*$', re.IGNORECASE)
_KIMI_AGENT_PANEL_TITLE_RE = re.compile(r'^\s*[•●]?\s*Subagent tools\s*$', re.IGNORECASE)
# Interactive-dialog rows (AskUserQuestion picker / goal approval — shapes doc §8): the picker
# footer ("↑↓ select 1-3 / ↵ choose … esc cancel"), "→ [1] …" / "[2] …" option rows, the
# "Ready to submit your answers?" confirm, a "<tab>   Submit" dialog header, the "? <question>"
# prompt row, the "▶ Approve CreateGoal?" title and its numbered options, the goal dialog's
# "Done when: …" field and its fixed option descriptions (verbatim UI copy — whole-row only).
# None of these can open a prose row. The settled "Q <question>" / "● Collected your answers"
# render is the conversation's own record of the Q&A and is KEPT (§8).
_KIMI_PICKER_RE = re.compile(
    r'^\s*↑|^\s*(?:→\s*)?\[\d+\]|^\s*Ready to submit your answers\?'
    r'|^\s*(?:\(✓\)\s*)?\S+\s{2,}Submit\s*$|^\s*\?\s+\S|^\s*▶\s'
    r'|^\s*\d+\.\s+(?:Switch to Auto|Keep YOLO|Do not start)\b|^\s*Done when:'
    r'|^\s*(?:Best if you want Kimi Code to keep working while you are away'
    r'|Kimi Code may still ask you questions'
    r'|Return to the input box with your goal command)\b.*$', re.IGNORECASE)
# A cancelled approval notice ("Tool "CreateGoal" was not run because the approval request was
# cancelled.") — a system-event row, never the reply.
_KIMI_NOT_RUN_RE = re.compile(r'^\s*Tool\s+"[^"]+"\s+was not run because\b', re.IGNORECASE)
# The live byte-counter progress line kimi repaints hundreds of times while preparing/applying a
# large Write/Edit ("Preparing changes... 88 B · 0s elapsed" … "Preparing changes... 7.1 KB · 39s
# elapsed"; 0.28.1 also names the file: "Preparing changes for tool_smoke/test.txt... 99 B · 2s
# elapsed"). Each frame paints on its own row; a strip render can also glue several frames onto
# one row. Verified live 2026-07-24: 2,826 frames stored as chat prose inside ONE assistant
# section — pure tool-progress chrome, never conversation. STRUCTURE-anchored on the
# `<size> · <N>s[ elapsed]` shape (chrome-rule discipline): the bare words "preparing changes"
# without the byte-count/timer are real prose and must be KEPT ("preparing changes to the plan").
_KIMI_PROGRESS_FRAME = (
    r'(?:Preparing|Applying) changes(?:\s+for\s+\S+)?(?:\.\.\.|…)?\s+'
    r'\d+(?:\.\d+)?\s*[KMG]?B\s*·\s*\d+s(?:\s+elapsed)?')
_KIMI_PROGRESS_RE = re.compile(r'^\s*(?:' + _KIMI_PROGRESS_FRAME + r'\s*)+$')
# The same frame glued to the row it repainted over (it ticks in place, so a strip render can
# hold "Preparing changes for x.py... 99 B · 2s elapsed import zlib, struct …"): peel the frame
# prefix, keep the tail for the region/chrome rules to judge (same discipline as the tip peel).
_KIMI_PROGRESS_GLUE_RE = re.compile(r'^\s*' + _KIMI_PROGRESS_FRAME + r'\s*')
# Streamed-prose compare normaliser for _keep: backticks/emphasis markers kimi paints mid-stream.
_STREAM_NORM_RE = re.compile(r"[`*_~]+")
# A line that is ONLY emphasis glyphs ("**", "__") — a mid-stream span marker, never prose.
# Backticks are deliberately EXCLUDED: "```" alone is a code fence, real reply content.
_EMPHASIS_ONLY_RE = re.compile(r"^[*_~]+$")
_KIMI_INLINE_INPUT_RE = re.compile(
    r'\s*[❯>]\s*.*?(?:↑\s*to edit\b|ctrl-s\s+to send\b|[—-]\s*input\s*·|input\s*·\s*\d+\s+queued\b).*$',
    re.IGNORECASE,
)
_KIMI_LIVE_PROMPT_RE = re.compile(r'^\s*[❯>]\s*(.*?)\s*$')
# Code-diff box: the "╭─ +N <path> ─" header, the "│ <n> +/- <code>" numbered body, and the
# ╰─/│ box borders. All belong to code_history, never the chat prose.
_KIMI_CODE_HEAD_RE = re.compile(r'^\s*╭─.*\+\d+\s+\S')
_KIMI_CODE_BODY_RE = re.compile(r'^\s*[│╭╰╮╯]\s*\d*\s*[+\-]?')
# A pure border row — the input/diff box (╭╮╰╯│─) OR a streamed markdown-table border
# (┌┬┐├┼┤└┴┘). Both are redrawn dozens of times while streaming and carry no prose; the table's
# │ content rows stay (they are the reply), only the rules drop.
_KIMI_BOX_BORDER_RE = re.compile(r'^\s*[╭╰╮╯│─┌┬┐├┼┤└┴┘]+\s*$')

# Leaked control bytes pyte may not fully consume (Kimi sprays \x08 backspaces; CPR/OSC artifacts).
_KIMI_BACKSPACE_RE = re.compile(r'[\x08\r]')
_ESC_ARTIFACT_RE = re.compile(r'\x1b\[[\d;?]*[A-Za-z]|\^\[\[[\d;]+[A-Za-z]')


def _user_text(line: str) -> str:
    """Extract the clean prompt from a ✦/✨ user line, undoing Kimi's "text✨ text" doubling."""
    parts = [p.strip() for p in re.split(r'[✦✨]', line) if p.strip()]
    return parts[-1] if parts else ""


def _is_chrome(stripped: str, line: str) -> bool:
    return bool(
        _KIMI_INPUT_SEP_RE.match(line)
        or _KIMI_MOON_RE.match(line)
        or _KIMI_TIP_SPINNER_RE.match(line)
        or _KIMI_BRAILLE_RE.match(line)
        or _KIMI_TOKEN_FRAGMENT_RE.match(line)
        or _KIMI_REPAINT_FRAGMENT_RE.match(line)
        or _KIMI_BANNER_RE.search(stripped)
        or _KIMI_INPUT_HELP_RE.match(stripped)
        or _KIMI_CODE_HEAD_RE.match(line)
        or _KIMI_CODE_BODY_RE.match(line)
        or _KIMI_BOX_BORDER_RE.match(line)
        or _KIMI_STATUS_BAR_RE.match(line)
        or _KIMI_STATUS_BAR_CORE_RE.match(line)
        or _KIMI_GOAL_STATUS_RE.match(line)
        or _KIMI_HINT_RE.match(line)
        or _KIMI_INPUT_FOOTER_RE.search(stripped)
        or _KIMI_TODO_PANEL_RE.match(line)
        or _KIMI_ELISION_RE.match(line)
        or _KIMI_THINKING_STATUS_RE.match(line)
        or _KIMI_SWARM_PANEL_RE.match(line)
        or _KIMI_AGENT_DETAIL_RE.match(line)
        or _KIMI_PROGRESS_RE.match(line)
        or _KIMI_AGENT_PANEL_RE.match(line)
        or _KIMI_PICKER_RE.match(line)
        or _KIMI_NOT_RUN_RE.match(line)
    )


def _strip_input_overlay(text: str, user_prompts: set[str]) -> str:
    """Remove Kimi's live input prompt/status when it is painted over reply prose."""
    text = _KIMI_INLINE_INPUT_RE.sub("", text).strip()
    if not text:
        return ""

    live_prompt = _KIMI_LIVE_PROMPT_RE.match(text)
    if live_prompt and live_prompt.group(1).strip() in user_prompts:
        return ""

    for prompt in sorted(user_prompts, key=len, reverse=True):
        if not prompt:
            continue
        prefix = re.compile(r'^\s*' + re.escape(prompt) + r'\s{2,}(?=\S)')
        text = prefix.sub("", text, count=1).strip()
    return text


def _wrap_barrier(line: str) -> bool:
    """Chrome barrier for the shared screen de-wrap: anything kimi treats as chrome, plus the ✦ user
    marker, the ❯ live input row, a ``` fence row (structural — never glued to prose), and the
    tool-region headers — never merged into a wrapped prose line, never a full prose row."""
    s = line.strip()
    return (_is_chrome(s, line) or bool(_KIMI_USER_RE.search(s)) or bool(_tool_header(line))
            or s.startswith("```") or bool(_KIMI_LIVE_PROMPT_RE.match(line)))


def _tool_header(line: str) -> bool:
    """True for a line that OPENS a tool region (shapes doc §2/§3/§5): the header itself and every
    line under it (gutter, ``$`` command, output, result body, agent tree) belong to the
    tool_calls / code_history stores, never to the chat prose."""
    return bool(
        _KIMI_TOOL_RE.match(line)
        or _KIMI_TOOL_SPINNER_RE.match(line)
        or _KIMI_RAN_RE.match(line)
        or _KIMI_RUNNING_RE.match(line)
        or _KIMI_BG_TASK_RE.match(line)
        or _KIMI_BG_QSTART_RE.match(line)
        or _KIMI_CHECKED_GOAL_RE.match(line)
        or _KIMI_AGENT_RUN_RE.match(line)
        or _KIMI_AGENT_SPINNER_RE.match(line)
    )


def trim_to_last_repaint(lines: List[str]) -> List[str]:
    """Trim a Kimi PTY capture to its LAST full repaint.

    Kimi REPRINTS the whole conversation — welcome box included — on every repaint, so the PTY
    ring holds N near-identical copies back to back (observed live: 17 copies of one session,
    served as the same turns repeated 17×). Everything before the final repaint's banner is a
    stale earlier copy; keep only the last one. No banner in the ring means a single (possibly
    partial) copy — returned as-is.
    The banner line must be the real BOX row ("│ … Welcome to Kimi Code …") — a session that
    merely TALKS about the banner (quoted in code/prose) must not trigger the trim. And the
    trim only fires when the final repaint actually re-printed the conversation (a user prompt
    follows the banner): a bare banner re-render without history would otherwise drop every
    earlier turn.
    """
    last_banner = -1
    for i, raw in enumerate(lines):
        if _KIMI_WELCOME_BOX_RE.search(str(raw)):
            last_banner = i
    if last_banner > 0 and any(
            _KIMI_USER_RE.search(str(raw)) for raw in lines[last_banner + 1:]):
        return list(lines[last_banner:])
    return lines


def parse(lines: List[str], include_tools: bool = True, emit_user: bool = True) -> List[str]:
    """Convert a Kimi PTY capture into the transcript marker-line format.

    Conversation = the ✦ user prompt + the • assistant reply prose. Tool calls
    (• Used/Using Tool(args)) and the ╭─/│ code diff are dropped here — they live in the
    tool_calls / code_history stores. ``include_tools`` surfaces tool lines as ``[tool: …]``.

    ``emit_user=False`` (SINGLE-SOURCE user turns — the obs send box is the ONLY user-turn
    writer; the archive sweep calls every pane this way): the ✦/✨ prompt line is used ONLY as
    a turn boundary (it still closes the open assistant block and any tool region, so reply
    splitting is unchanged) but NO ``❯ user`` block is emitted — the result is ASSISTANT-ONLY.
    The default ``True`` keeps the both-roles stream for any non-sweep caller.
    """
    lines = trim_to_last_repaint(lines)
    lines = _segment(lines)   # split CR-concatenated mega-lines into parseable rows (shapes doc §0)
    # Pre-clean + pre-drop chrome rows BEFORE the de-wrap: during streaming, kimi repaints a
    # spinner tip / status-bar / input-box row between EVERY pair of prose rows, and a barrier row
    # stops the de-wrap from rejoining the wrapped prose across it — the reply is then stored as
    # ~60-char fragments cut mid-word (observed live on the long-story turn, 2026-07-22). The
    # overlay/footer strip runs FIRST so a chrome TAIL glued to prose is removed and the prose
    # kept — a line is dropped only when nothing but chrome remains (the main loop re-checks
    # whatever survives, so nothing relies on this pass being perfect).
    clean = [_ESC_ARTIFACT_RE.sub("", _KIMI_BACKSPACE_RE.sub("", str(raw))).rstrip() for raw in lines]
    user_prompts = {
        _user_text(line.strip())
        for line in clean
        if _KIMI_USER_RE.search(line.strip()) and not _KIMI_BANNER_RE.search(line.strip())
    }
    user_prompts.discard("")
    # The todo-write's item texts, collected from the rows that can only be panel rows (○/✓-led
    # item rows + the args of the "Using TodoList (<first item>)" running frame). A ●-bulleted
    # row whose whole text is a known item is the write's rendered body — never the reply.
    todo_items: set = set()
    in_todo_panel = False
    for line in clean:
        stripped_line = line.strip()
        if stripped_line == "Todo":
            in_todo_panel = True
            continue
        if in_todo_panel:
            m = re.match(r'^\s*[●○✓]\s+(.+?)\s*$', line)     # panel item rows (before the footer)
            if m:
                todo_items.add(m.group(1).strip())
                continue
            if not stripped_line:
                continue                     # blank spacing inside the panel block
            in_todo_panel = False            # the "… +N more" footer or any other row ENDS
            # the panel — a ● reply bullet after the footer is never an item (the
            # "● All todos complete." class); the ● current item before the footer IS one.
        m = _KIMI_TODO_ITEM_ROW_RE.match(line)
        if m:
            todo_items.add(m.group(1).strip())
            continue
        m = _KIMI_TODO_USING_ARGS_RE.match(line)
        if m:
            todo_items.add(m.group(1).strip())
    todo_items.discard("")
    todo_items = {i for i in todo_items if len(i) <= 60}   # task titles are short
    # The same item texts painted as the ACTIVITY LABEL prefixing live thinking/bar rows
    # ("Run short tool-call smoke tests fine. I can now test TaskStop…" — the label repaints
    # over the row's start; live run-0002 pane 6). The panel scrolls out of view, so the label
    # is ALSO harvested from the full status-bar rows themselves: everything before the
    # yolo/auto mode chip in a K-model+thinking bar row. Peel a known label prefix (>= 8 chars)
    # and let the tail be re-judged — thinking prose stays, bar chips die on their own rules.
    _KIMI_BAR_LABEL_RE = re.compile(
        r'^\s*(.{8,120}?)\s+(?:yolo|auto)\b.*K[\w.]+(?:\s+\w+)*\s+thinking:?', re.IGNORECASE)
    labels = set()
    for line in clean:
        m = _KIMI_BAR_LABEL_RE.match(line)
        if m:
            labels.add(m.group(1).strip())
    _item_peel_re = None
    _long_items = sorted((i for i in (todo_items | labels) if len(i) >= 8),
                         key=len, reverse=True)
    if _long_items:
        _item_peel_re = re.compile(
            r'^\s*(?:' + '|'.join(re.escape(i) for i in _long_items) + r')\s+(?=\S)')

    def _item_peel(text: str) -> str:
        if _item_peel_re is None:
            return text
        for _ in range(2):                       # label chains: item + item + content
            peeled = _item_peel_re.sub("", text, count=1).strip()
            if peeled == text:
                break
            text = peeled
        return text
    # Evidence-gated panel/dialog rows: the "● Subagent tools" title wears the reply bullet and
    # a bare "question" row could be prose, so they drop ONLY when the capture also holds the
    # rows that can ONLY be the panel / the picker (the echo-rule discipline, again).
    agent_panel = any(_KIMI_AGENT_PANEL_RE.match(l) for l in clean)
    dialog_chrome = any(_KIMI_PICKER_RE.match(l) for l in clean)
    goal_checked = any(_KIMI_CHECKED_GOAL_RE.match(l) for l in clean)

    def _gated_panel_chrome(stripped: str) -> bool:
        return bool(
            (agent_panel and _KIMI_AGENT_PANEL_TITLE_RE.match(stripped))
            or (dialog_chrome and stripped.lower() == "question")
            or (goal_checked and stripped == "No current goal.")
        )

    def _todo_item(stripped: str) -> bool:
        if not todo_items:
            return False
        if stripped in todo_items:            # the bare activity-label row
            return True
        m = _KIMI_BULLET_RE.match(stripped)
        return bool(m) and m.group(1).strip() in todo_items

    pre: List[str] = []
    for line in clean:
        stripped = line.strip()
        if not stripped:
            pre.append("")            # a blank row survives: it RESETS a de-wrap run (paragraph gap)
            continue
        if _KIMI_USER_RE.search(stripped) and not _KIMI_BANNER_RE.search(stripped):
            pre.append(line)          # user prompts are de-wrap barriers; keep verbatim
            continue
        cleaned = _strip_input_overlay(stripped, user_prompts)
        cleaned = _KIMI_PROGRESS_GLUE_RE.sub("", cleaned).strip()   # progress frame + glued tail
        cleaned = _KIMI_STATUS_BAR_GLUE_RE.sub("", cleaned).strip()  # status bar + glued prose tail
        cleaned = _KIMI_BAR_HEAD_TAIL_RE.sub("", cleaned).strip()    # row-end torn bar fragment
        cleaned = _KIMI_BAR_HEAD_RE.sub("", cleaned).strip()         # torn bar head + glued tail
        cleaned = _item_peel(cleaned)                                 # the activity-label prefix
        cleaned = _KIMI_HINT_TAIL_RE.sub("", cleaned).rstrip()
        if cleaned and not _is_chrome(cleaned.strip(), cleaned) and not _todo_item(cleaned.strip()) \
                and not _gated_panel_chrome(cleaned.strip()):
            pre.append(cleaned)
    lines = screen_dewrap.dewrap(pre, _wrap_barrier, min_width=40)   # kimi panes run narrow
    # (split window ~60–70 cols): the default 100-col floor would leave every reply cut mid-word.
    out: List[str] = []
    role = None
    buf: List[str] = []
    tool_region = False       # inside a tool block: drop body lines until the next reply bullet

    def flush():
        nonlocal role, buf
        if role:
            while buf and not buf[-1].strip():
                buf.pop()
            if role == "assistant":
                buf = _stream_tidy(buf)
            if buf:
                out.append("❯ user" if role == "user" else "● assistant")
                out.extend(buf)
                out.append("")
        role = None
        buf = []

    def _stream_tidy(lines: List[str]) -> List[str]:
        """Assistant-only stream-fragment sweep that _keep's line-pair fold cannot reach.

        Two live-observed classes (2026-07-22):
          * a line that is ONLY emphasis/backtick glyphs ("**") — a mid-stream span marker,
            never real prose content;
          * a re-rendered FENCE block: each stream tick reprints "``` / <code-so-far> / ```",
            so the buffer holds ["```", A, "```", B, "```"] with B a growing completion of A.
            Fold the chain into one fence holding the longest completion.
        """
        out = [ln for ln in lines if not _EMPHASIS_ONLY_RE.match(ln.strip())]
        # A wrap-continuation the de-wrap missed (a stream partial consumed the packed-edge
        # evidence): a line opening with a lowercase letter or closing punctuation after a line
        # that did NOT end a sentence is the tail of that sentence ("…black-rock coast" +
        # ", with one road in"; "…twenty-two" + "minutes, on the dot…").
        joined: List[str] = []
        for ln in out:
            s = ln.strip()
            # a fence row and its content are structural, never a prose continuation — observed
            # live: "```bash" + "python3 worm_game.py" joined onto one row (2026-07-22)
            fenced = joined and (joined[-1].lstrip().startswith("```") or s.startswith("```"))
            if (joined and s and not fenced and (s[0].islower() or s[0] in ",.;:!?)]}")
                    and joined[-1].rstrip()[-1:] not in ".!?”\"…:;`"):
                joined[-1] = joined[-1].rstrip() + " " + s
            else:
                joined.append(ln)
        out = joined
        changed = True
        while changed:                       # chains fold one step per pass: A→B, then B→C
            changed = False
            i = 0
            while i + 4 < len(out):
                if (out[i].strip() == "```" and out[i + 2].strip() == "```"
                        and out[i + 4].strip() == "```"):
                    a = _STREAM_NORM_RE.sub("", out[i + 1]).rstrip()
                    b = _STREAM_NORM_RE.sub("", out[i + 3]).rstrip()
                    if a and b.startswith(a):
                        out[i:i + 5] = ["```", out[i + 3], "```"]
                        changed = True
                        continue
                i += 1
        # Non-adjacent stream partials: kimi reprints a region across ticks, so a partial row and
        # its completion can land lines apart ("Somebody has" … dialogue … "Somebody has to keep
        # the light,"; a truncated paragraph … its full reprint). _keep only folds neighbours.
        # Drop a line when a LATER line strictly extends it (markdown-insensitive). The 8-char
        # floor guards genuine short lines (a title is never a prefix of a later sentence). Runs
        # AFTER the fence fold — otherwise it eats a fence's partial content row and orphans the
        # fence itself.
        normed = [_STREAM_NORM_RE.sub("", l).rstrip() for l in out]
        out = [l for i, l in enumerate(out)
               if not (len(normed[i]) >= 8 and any(
                   len(normed[j]) > len(normed[i]) and normed[j].startswith(normed[i])
                   for j in range(i + 1, len(out))))]
        # Repaint-restart glue: a region repaint restarts at some earlier point p1, so ONE strip
        # line holds a truncated paint l[p1:k] immediately followed by its complete reprint l[k:]
        # — the reprint STARTS with the partial copy and runs longer. Two live forms (2026-07-22):
        # restart at the line start ("…burns like clockOld Marta, who ran…" — p1 = 0) and restart
        # mid-line ("…That's the arrangement" + "they follow it in, … That's the arrangement.").
        # Fingerprint: l[k:] starts with l[p1:k] (≥8 chars) and extends past it. Cut the partial.
        fixed: List[str] = []
        for l in out:
            best = None
            for k in range(8, len(l) - 8):
                p1 = l.find(l[k:k + 8])
                if 0 <= p1 < k - 7 and len(l) - k > k - p1 and l[k:].startswith(l[p1:k]):
                    if best is None or (k - p1) > (best[0] - best[1]):
                        best = (k, p1)
            if best:
                k, p1 = best
                l = l[:p1] + l[k:]
            fixed.append(l)
        out = fixed
        # After the glue fix, a stale scrollback row and its final reprint become the SAME line
        # twice in one section (the repaint keeps both in the strip — observed live: the Dren
        # paragraph stored at two positions, 2026-07-22). Keep the FIRST (story order); the
        # 40-char floor protects genuine short repeats ("Yes.", a refrain).
        seen_long: set = set()
        deduped: List[str] = []
        for l in out:
            if len(l) >= 40:
                if l in seen_long:
                    continue
                seen_long.add(l)
            deduped.append(l)
        out = deduped
        return out

    def _keep(text: str) -> None:
        """Append one assistant content line, folding a streaming PREFIX-redraw into its completion.

        A mega-line holds every redraw of a row, so a streaming bullet arrives as growing prefixes
        of itself ("● I'll enumerate…" / "● I'll enumerate my tools and…"). After chrome removal
        those are adjacent — when the new line strictly extends the previous one, it IS the same
        row further along: replace, don't repeat. The compare is markdown-insensitive (backticks /
        emphasis stripped): kimi opens an inline-code span mid-stream, so the partial carries a
        backtick the completion styles away ("Done — `" → "Done — worm_game.py …",
        "Run it with: `python3 …" → "Run it with: python3 …") — observed live 2026-07-22.
        """
        if buf:
            prev = buf[-1]
            pa = _STREAM_NORM_RE.sub("", prev).rstrip()
            ta = _STREAM_NORM_RE.sub("", text).rstrip()
            if pa and ta and (ta == pa or (len(pa) >= 3 and ta.startswith(pa))):
                if text != prev:
                    buf[-1] = text   # the later render is the completion — keep it
                return
        buf.append(text)

    for line in lines:              # the de-wrapped, pre-cleaned rows
        stripped = line.strip()
        if not stripped:
            continue

        # ── user prompt (✦/✨ …) ──────────────────────────────────────────────
        if _KIMI_USER_RE.search(stripped) and not _KIMI_BANNER_RE.search(stripped):
            text = _user_text(stripped)
            if text:
                tool_region = False
                flush()
                if emit_user:
                    role = "user"
                    buf = [text]
                    flush()
                # emit_user=False: the prompt is a turn BOUNDARY only — the assistant block it
                # closed is flushed above, and no `❯ user` block is opened (the obs send box
                # owns user turns for this pane).
            continue

        stripped = _strip_input_overlay(stripped, user_prompts)
        stripped = _KIMI_PROGRESS_GLUE_RE.sub("", stripped).strip()   # progress frame + glued tail
        stripped = _KIMI_STATUS_BAR_GLUE_RE.sub("", stripped).strip()  # status bar + glued prose tail
        stripped = _KIMI_BAR_HEAD_TAIL_RE.sub("", stripped).strip()    # row-end torn bar fragment
        stripped = _KIMI_BAR_HEAD_RE.sub("", stripped).strip()         # torn bar head + glued tail
        stripped = _item_peel(stripped)                               # the activity-label prefix
        stripped = _KIMI_HINT_TAIL_RE.sub("", stripped).rstrip()   # status-bar hint glued to prose
        line = stripped
        if not stripped:
            continue

        # ── tool calls → never chat prose ────────────────────────────────────
        if _tool_header(line):
            tool_region = True
            if include_tools:
                m = _KIMI_BULLET_RE.match(line)
                note = (m.group(1) if m else stripped).strip()
                flush()
                out.append("● assistant")
                out.append(f"[tool: {note}]")
                out.append("")
            continue

        # ── a todo-write's rendered item row ("● <item>") — panel body, never chat; it must
        # never close the tool region either (its $ command / script body would leak behind it)
        if _todo_item(stripped):
            continue

        # ── evidence-gated panel/dialog rows ("● Subagent tools" title, bare "question") ──
        if _gated_panel_chrome(stripped):
            continue

        # ── chrome / code-diff / spinners ────────────────────────────────────
        if _is_chrome(stripped, line):
            continue

        # ── tool region body: gutter / $ command / output / results / agent tree ──
        # Dropped until the next reply bullet or user marker closes the region. A "● …" line that
        # reaches here is NOT a tool header (checked above), so it is a reply bullet — the closer.
        if tool_region:
            if not _KIMI_BULLET_RE.match(line):
                continue
            tool_region = False

        # ── assistant reply: a "• <text>" bullet, or plain prose continuation ──
        m = _KIMI_BULLET_RE.match(line)
        if m:
            content = m.group(1).strip()
            if role != "assistant":
                flush()
                role = "assistant"
                buf = []
            if content:
                _keep(content)
            continue

        # Kimi's first reply chunk is usually a bullet, but long streamed replies continue as plain
        # wrapped prose after repaint/input chrome. Keep that continuation once an assistant turn is
        # open. Kimi also reprints submitted prompts as bare text, so skip exact echoes of known user
        # prompts instead of merging them into the previous reply.
        if role == "assistant":
            if stripped not in user_prompts:
                _keep(stripped)
            continue

    flush()
    return out
