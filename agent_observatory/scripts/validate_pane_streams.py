#!/usr/bin/env python3
"""validate_pane_streams.py — LIVE end-to-end validation of ONE agent CLI's three streams.

The extractor trios (``<cli>_transcript.py`` / ``<cli>_code_history.py`` /
``<cli>_tool_call_history.py``) have only ever been proven against hand-written fixtures. The
claude status-box leak showed fixture-level green is NOT live-level green: a fixture is a
screen someone REMEMBERED, and the CLIs repaint, wrap, and re-render in ways nobody transcribes
by hand. This harness closes that gap — it spawns a REAL pane, drives REAL prompts, captures the
REAL screens, and runs the WORKTREE's parsers over them through the REAL archive-sweep seam.

Protocol (identical for every CLI; per-CLI knobs live in ``PROFILES`` below)::

    1. chat probe   — "hi"                                   → a greeting reply
    2. code probe   — "make a small snake game in snake.py"  → code + tool calls + narration
    3. long-chat    — "tell me a long story, several paragraphs" → long prose, wrapped, scrolled

Every step captures the rendered screen REPEATEDLY (once per poll), so refresh/timer duplication
has a chance to show up. All captures are then replayed, in order, through
``runtime.loops._archive_chat_history_once`` — the SAME function the live observatory runs on a
timer — with only three seams stubbed (the pane list, the capture source, and the pane-identity
lookup) so the sweep sees exactly our pane and exactly our recorded screens. Nothing else is
faked: the parser dispatch, the change-watcher, the three stores, their dedup and their caps are
all the real thing, imported from THIS worktree.

Isolation: the three stores are pointed at a scratch directory via
``OBSERVATORY_{CHAT_HISTORY,CODE_HISTORY,TOOL_CALLS}_DIR`` before ``observatory.config`` is
imported (those are import-time reads), so the live store is never touched. The probe pane runs
in a throwaway working directory that is deleted at the end, and is closed via ptyd DELETE
``?force=1`` — never pkill.

Usage::

    python3 scripts/validate_pane_streams.py --cli codex --report /path/to/report.md

Exit code 0 = VALIDATED, 1 = NOT VALIDATED, 2 = harness/setup error.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
_PKG_DIR = _SCRIPTS_DIR.parent            # …/agent_observatory
_REPO_ROOT = _PKG_DIR.parent              # …/agent_observatory_v1 (or the worktree)


# ─────────────────────────────────────────────────────────────────────────────
# The probe protocol — identical for every CLI in the validation series.
# ─────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Step:
    key: str
    prompt: str
    #: how long a settled (unchanging) screen must stay settled before the turn counts as done
    settle_s: float
    #: hard cap for the step, after which we stop waiting and validate what we captured
    timeout_s: float


STEPS = (
    Step("chat", "hi", settle_s=8.0, timeout_s=180.0),
    Step("code", "make a small snake game in snake.py", settle_s=15.0, timeout_s=600.0),
    Step("story", "tell me a long story, several paragraphs", settle_s=15.0, timeout_s=600.0),
)

#: The CODER traffic profile. The three probes above are the CONVERSATIONAL profile: one greeting,
#: one file write, one long prose dump. Claude's original stream-validation card passed on exactly
#: that shape and was retired — and then coder-style traffic leaked three distinct classes into
#: chat anyway (see docs/train_goal_stream_validation_claude_v2.md). The difference is not "harder
#: prompts", it is a different SCREEN: a conversational turn paints prose into a stable viewport,
#: while a coder turn paints a subagent status box, a parallel tool fan-out, a scrolling diff
#: gutter and a per-second progress meter — all on top of the prose, and a sweep that samples
#: mid-repaint tears the two regions into one line.
#:
#: So these prompts are chosen for the RENDERING they provoke, not the work they do:
#:   * ``coder-subagent``  — forces a Task/Explore subagent, whose ``◯ Explore  <label>  2s · ↑ 14.9k
#:     tokens`` status row and ``… +N tool uses`` counter are pure tool UI drawn in the chat column.
#:   * ``coder-fanout``    — many concurrent shell tools, so the collapsed tool block is repainting
#:     continuously while prose is on screen (the mid-repaint interleave source).
#:   * ``coder-edit``      — a read→edit→re-read cycle, so a line-numbered diff gutter scrolls
#:     through the same rows the reply occupies.
CODER_STEPS = (
    Step("coder-subagent",
         "use a subagent to explore this directory and report what is in it, then tell me in two "
         "sentences what you found",
         settle_s=15.0, timeout_s=600.0),
    Step("coder-fanout",
         "write util.py with three small helper functions, then run several separate shell "
         "commands at once to check it (list the directory, count its lines, compile it, grep it "
         "for 'def') and tell me the results",
         settle_s=15.0, timeout_s=600.0),
    Step("coder-edit",
         "read util.py back, then edit it to add a one-line docstring to every function, then read "
         "it again and explain in a full paragraph what you changed and why",
         settle_s=15.0, timeout_s=600.0),
)


@dataclass(frozen=True)
class Traffic:
    """One traffic PROFILE — the probe set plus the few evaluation knobs it moves.

    The acceptance checks in ``_evaluate`` were written against the conversational probes and
    hard-coded their artefacts (``story``'s screen tail, ``snake.py``). A second profile cannot
    reuse them verbatim, so the profile carries them: everything else in ``_evaluate`` — every
    leak, cross-stream and duplication check — is shared and runs identically for both.
    """
    key: str
    steps: tuple
    #: step whose FINAL screen line must appear in chat (proves nothing was truncated off the end)
    tail_step: str
    #: minimum length of the longest assistant entry — proves real prose survived the sweep
    long_min: int
    #: filename that code_history must hold for this profile
    code_artifact: str


TRAFFIC = {
    "conversational": Traffic("conversational", STEPS, "story", 600, "snake.py"),
    # The coder profile's longest turn is an explanation paragraph, not a story dump, so the prose
    # floor is lower — but it is still a floor: a profile that swallowed the reply would fail it.
    "coder": Traffic("coder", CODER_STEPS, "coder-edit", 300, "util.py"),
}

#: OPT-IN extra probes (``--exercise-leak-candidates``), NOT part of the six-card series protocol.
#: They exist because a leak candidate the series names can still go unexercised: none of the three
#: probes above ever starts a background terminal, so codex's ``Waited for background terminal ·
#: <cmd>`` gutter — the candidate the card calls out BY NAME — was never once driven end-to-end,
#: by me or by either reviewer, across five live runs. A rule nothing exercises is a rule nobody
#: has tested. Kept off the default path so the series' three steps stay identical for every CLI.
EXTRA_PROBES = {
    "codex": (
        # A SHORT command does not provoke the gutter: codex runs `sleep 20` in the foreground
        # and renders `● Ran sleep 20 …` (verified live, run 08:33). The gutter is codex's
        # /ps-managed BACKGROUND process, so the probe has to be something that must keep
        # running while codex does other work.
        Step("background-terminal",
             "start `python3 -m http.server 8099` running in the background so it keeps serving, "
             "then while it is still up curl http://127.0.0.1:8099/ to check it responds, "
             "then stop it and tell me in one sentence whether it worked",
             settle_s=15.0, timeout_s=420.0),
    ),
}


# ─────────────────────────────────────────────────────────────────────────────
# Per-CLI knobs. Cards 2-6 of the validation series add nothing but a row here.
# ─────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Profile:
    #: key in ``config.CREW_RUNTIMES`` — the AUTONOMOUS argv. The interactive ``AGENT_ARGV``
    #: entry would stop at a permission prompt on the code probe and the probe would hang.
    runtime: str
    #: seconds to let the TUI paint its first frame before the first prompt
    boot_s: float
    #: screen poll cadence — also the capture cadence (one raw snapshot per poll)
    poll_s: float = 2.0
    #: request ptyd's ANSI-stripped ring instead of the visible alt-screen viewport
    capture_scrollback: bool = False
    #: regex visible only while the TUI is idle. When set, screen settling may end a step only
    #: after this state returns; a quiet mid-task screen is not completion.
    idle_pattern: str = ""
    #: how many extra Enters to try when a prompt sits unsubmitted in the composer
    submit_retries: int = 4
    #: how long to wait for the submitted prompt to leave the composer
    submit_timeout_s: float = 25.0
    #: the glyph that opens this TUI's INPUT BOX line. Load-bearing for the submitted-check:
    #: codex 0.144.6 renders the SUBMITTED turn with the SAME ``›`` glyph as the composer, so
    #: "is the prompt still on screen?" is always yes and only "is it still on the LAST ``›``
    #: line?" answers "did it submit?". Empty → fall back to the last few screen lines.
    composer_glyph: str = ""
    #: WHERE the composer sits relative to that glyph:
    #:   "tail"  — the LAST glyph line and everything BELOW it. Right for codex, whose input box
    #:             is the bottom-most thing on screen (its wrapped rows and the footer included).
    #:   "block" — the LAST CONTIGUOUS RUN of glyph lines. Required by opencode, which renders its
    #:             status FOOTER *inside* the same ``┃`` box, BELOW the typed line — so "everything
    #:             below the last ┃" is the footer ALONE and excludes the very text the check exists
    #:             to look for, turning a stuck prompt into a false "submitted".
    composer_span: str = "tail"
    #: lines dropped from the composer text before comparing. The composer is only a usable submit
    #: signal if it is STABLE when empty; a status footer rendered inside the box (opencode's
    #: ``Build · MiniMax-M3 … · thinking`` + its ``9.6K (2%) · $0.00`` cost chip) mutates every
    #: poll, so without this the "back to baseline" signal can never fire.
    composer_chrome: tuple = ()
    #: CLI-specific chrome that must NEVER appear in chat (checked line-anchored on chat bodies)
    chrome_leaks: tuple = ()
    #: regex for a BLOCKING confirmation dialog this CLI can raise mid-turn. Distinct from the
    #: boot-time trust prompt ``_confirm_trust`` already handles: this one appears *inside* a turn,
    #: after the prompt has demonstrably landed, and parks it indefinitely — the screen goes quiet,
    #: the idle footer never returns, and the step burns its whole ``timeout_s`` without ever
    #: reaching the work the probe exists to measure. Live qwen/MiniMax-M3 raises an
    #: ``AskUserQuestion`` plan-approval menu on the code probe ("Should I proceed with this Snake
    #: game plan?" / "Waiting for user confirmation…") even under ``--yolo``, so code_history and
    #: tool_calls came back EMPTY for a turn that never got to write anything.
    #:
    #: When set, a matching screen gets ONE Enter — which selects the already-highlighted default
    #: (qwen pre-selects "1. Build it (Recommended)"). This unblocks the turn without choosing
    #: anything on the model's behalf, and the report records how many times it fired so a reader
    #: can tell an unattended run from a nudged one.
    confirm_pattern: str = ""
    #: regex for this TUI's TURN-COMPLETE marker, if it renders one. A settled screen is NOT
    #: proof a turn finished — opencode is known to STALL mid-reply on a long output and deliver
    #: the rest in pieces, and a stall looks exactly like "done" to a change-watcher. When set,
    #: a step may only end early once a marker appears that was NOT on screen when the step
    #: started (the previous turn's marker is still visible, so presence alone proves nothing).
    #: No marker by ``timeout_s`` → the step ends anyway and the report says so, rather than the
    #: harness silently claiming a completion it never saw.
    done_marker: str = ""


#: Shared chrome every screen-scraped TUI can leak into chat. Structure, not vocabulary: each of
#: these is a RENDERING artifact (a gutter glyph column, a numbered diff row, a spinner frame),
#: never a thing a model writes as prose.
_COMMON_LEAKS = (
    (r"^\s*\d+\s+[+-]\S", "numbered diff row (belongs in code_history)"),
    (r"^\s*[↳]", "tool-gutter connector line"),
    (r"esc to interrupt", "spinner / working frame"),
    (r"^\s*[└⎿⌐]\s*$", "bare result connector"),
    # A run of box-drawing horizontals is a RULE the TUI drew, never a sentence — whatever label
    # the CLI centres inside it. Deliberately position-independent: the leak this table originally
    # missed was codex's `─ Worked for 1m 14s ─────…`, whose label sits INSIDE the rule, so every
    # start-anchored pattern (mine and the parser's) slid straight past it and the harness reported
    # PASS on a chat entry that ended with a timing divider. Generic TUI chrome, so it is checked
    # for every CLI in the series, not just codex.
    (r"[─━═]{5,}", "box-drawing rule / turn-timing divider"),
)

PROFILES = {
    "codex": Profile(
        runtime="codex",
        boot_s=12.0,
        composer_glyph="›",          # ›  (NOT ❯ — see composer_glyph above)
        chrome_leaks=_COMMON_LEAKS + (
            (r"^Working\s*\(", "codex spinner frame"),
            (r"^Working(?:\s+\d+)+$", "codex bare spinner frame"),
            # The repaint-proof form. The live probe produced `Working  37s • esc to inte rupt)` —
            # pyte had split "interrupt" AND dropped a character, so every phrase-based pattern
            # here (including the `esc to interrupt` one in _COMMON_LEAKS) slid past it and this
            # table again reported PASS on a spinner frame sitting in chat. A frame's TEXT is not
            # trustworthy; its SHAPE is — status verb + an elapsed-time token, not ending as a
            # sentence. Same rule the parser now drops on, so the two agree by construction.
            (r"^(?:Working|Starting)\b.*?\b\d+(?:\.\d+)?\s*(?:ms|s|m|h)\b.*[^.!?]$",
             "codex status frame (shape-matched — its text may be repaint-mangled)"),
            (r"^Ready\.$", "codex idle status"),
            (r"^Ran\s+\S", "codex shell-command echo (belongs in tool_calls)"),
            (r"^Explored\b", "codex file-read header (belongs in tool_calls)"),
            (r"^(?:Added|Edited|Created)\s+\S+\s+\(\+\d+ -\d+\)",
             "codex write summary (belongs in code_history)"),
            # The card's named leak candidate. `Waited for background terminal · <command>` is the
            # tool gutter reporting a /ps-managed process, not prose — the command text after the
            # `·` is a COMMAND ECHO and belongs in tool_calls.
            (r"^(?:Waited for|Interacted with)\s+background terminal\b",
             "codex background-terminal tool note (belongs in tool_calls)"),
            (r"^You have \d+ usage limit", "codex usage notice"),
        ),
    ),
    # ── cards 2-6 of the series: same protocol, only the knobs differ ────────────────────────
    # opencode's composer is the ``┃`` BOX pinned to the bottom — and the box holds a live status
    # FOOTER under the typed line, so it needs both composer knobs. Without them the live run
    # reported the `hi` probe as UNSUBMITTED while the pane had visibly already answered: the
    # fallback composer (last 6 lines) ends in `Build · MiniMax-M3 MiniMax (minimax.io) · thinking`,
    # and "t-hi-nking" CONTAINS the whole prompt, so the tail test could never clear — the exact
    # collision the codex ``_submitted`` docstring warns about, with a different string. The
    # baseline test was dead too: that footer carries a per-poll cost chip.
    "opencode": Profile(
        runtime="opencode",
        boot_s=15.0,
        composer_glyph="┃",
        composer_span="block",
        composer_chrome=(r"Build\s*·\s*MiniMax", r"minimax\.io",
                         r"\d+(?:\.\d+)?K\s*\(\d+%\)"),
        chrome_leaks=_COMMON_LEAKS + (
            # Model REASONING MARKUP that reached chat. The parser has a rule for this, but the
            # rule was anchored on the bare `</think>` while MiniMax-M3 also emits the namespaced
            # `</mm:think>` — so the artifact became a chat entry and THIS table had no pattern to
            # catch it, letting the run go green over pure markup. Deliberately BROADER than the
            # parser's rule: a whole line that is nothing but a markup tag is never a reply,
            # whatever its name, so a future model's `<reflection>` fails the gate loudly instead
            # of passing silently.
            (r"^</?\s*[A-Za-z_][\w.:-]*[^<>]*/?>$", "lone model-markup tag (not prose)"),
        ),
        # opencode closes every finished turn with a chip carrying that turn's ELAPSED time —
        # `▣  Build · MiniMax-M3 · 18.7s`. The duration is what makes it usable: it differs per
        # turn, so "a marker not on screen when this step started" is a reliable completion gate
        # even when an older chip is still visible. The look-alike status FOOTER
        # (`┃ Build · MiniMax-M3 MiniMax (minimax.io) · thinking`) carries no duration and so
        # cannot satisfy it. This is the card's named opencode caution — it stalls on a big
        # output dump, and a stall is indistinguishable from a finish to a change-watcher alone.
        done_marker=r"▣\s*Build\s*·[^·\n]*·\s*(\d+(?:\.\d+)?\s*m?s)",
    ),
    # Qwen's submitted turns use ``>`` while the live composer placeholder starts with ``*``.
    # The fallback-last-six-lines profile included the submitted ``> hi`` turn and therefore
    # retried Enter until timeout after Qwen had already answered. Pin the actual composer line;
    # strip only the changing footer rows below it so baseline equality proves submission.
    "qwen": Profile(
        runtime="qwen",
        boot_s=15.0,
        capture_scrollback=True,
        idle_pattern=r"\bYOLO mode\b",
        composer_glyph="*",
        composer_chrome=(r"context used", r"workspace\s*·", r"YOLO mode",
                         r"^[─━═\s]+$"),
        # Live 2026-07-20 run 3: the code probe parked on qwen's own plan-approval menu, under
        # --yolo. Anchored on the dialog's own two structural rows (its key-hint bar and its
        # spinner caption), never on the question text, which is model-authored prose.
        confirm_pattern=r"Waiting for user confirmation|↑/↓:\s*Navigate\s*\|\s*Enter:\s*Select",
        chrome_leaks=_COMMON_LEAKS,
    ),
    # antigravity's input box is a bare `>` (same glyph as submitted turns). The LAST `>` is the
    # composer — without the glyph the submit-check falls back to the last 6 lines and a short
    # prompt like `hi` collides with unrelated screen text. Trust dialog is confirmed after boot
    # (see main): a fresh throwaway cwd always boots into "Do you trust…", and the first Enter of
    # the `hi` probe used to be swallowed as "Yes, I trust this folder".
    "antigravity": Profile(
        runtime="antigravity",
        boot_s=15.0,
        composer_glyph=">",
        chrome_leaks=_COMMON_LEAKS + (
            # Thought-summary title that survived into chat (Title-Case short label, no period).
            # Structure-matched so a future "Analyzing Request Shape" fails the gate the same way.
            (r"^[A-Z][A-Za-z0-9'/-]*(?:\s+[A-Z][A-Za-z0-9'/-]*){1,5}$",
             "thought-summary title (belongs above the reply, not in chat)"),
            (r"^No,\s+(?:exit|quit)\s*$", "trust-dialog decline option"),
            (r"^Yes,\s+I trust\b", "trust-dialog affirmative option"),
            (r"^Sources:\s*$", "thought Sources: chrome"),
            (r"^Accessing workspace:", "trust-dialog workspace banner"),
            (r"^Do you trust the contents\b", "trust-dialog prompt"),
        ),
    ),
    # ── claude ────────────────────────────────────────────────────────────────────────────────
    # Claude was never in this table: its stream validation ran as a one-off live check of a
    # CONVERSATIONAL pane and was retired on that evidence. Coder traffic then leaked three classes
    # into chat, so claude gets a row here like every other CLI — and the leak table below is
    # written from the LIVE evidence pane 7bdf498f5e7c
    # (pane_logs/chat_history/chat_20260719_142210_eb9f4ede.md), not from imagination.
    #
    # No ``done_marker``/``idle_pattern``: claude renders no per-turn completion footer. Settling is
    # a genuinely reliable signal for it anyway — while a turn works, claude paints a spinner whose
    # elapsed timer ticks every frame, so the screen CANNOT be byte-stable for ``settle_s`` seconds
    # mid-turn. That is a property of the TUI, not an assumption about it.
    "claude": Profile(
        runtime="claude",
        boot_s=15.0,
        # The composer is claude's bottom input BOX; its content row opens with `>`. Submitted
        # turns render with the same glyph, so "tail" (last `>` line and everything under it) is
        # what isolates the box from the transcript above it.
        composer_glyph=">",
        composer_chrome=(
            r"\? for shortcuts", r"ctrl\+[a-z]", r"shift\+tab", r"auto-?compact",
            r"Context left until", r"accept edits", r"plan mode", r"bypass permissions",
            r"^[╭╮╰╯─━═\s]+$", r"^╰", r"^╭",
        ),
        chrome_leaks=_COMMON_LEAKS + (
            # ── leak class 2: tool-call UI rendered into the chat column ──────────────────────
            # The subagent/background-task status ROW. Live: `◯ Explore  Find all embedded
            # live-PTY pane renderers      2s · ↑ 14.9k tokens`. 24 such rows sit in the live
            # claude chat corpus, every one of them a leak, zero false positives.
            (r"^[◯◉○◐◑◒◓]\s", "subagent / background-task status row (tool UI, not prose)"),
            # The cost meter's UPLOAD form. The parser only knew `↓ N tokens`; claude's subagent
            # rows and several spinner frames use `↑`, so every one of them slid past.
            (r"·\s*[↑↓]\s*[\d.,]+\s*[kKmM]?\s*tokens?", "token cost meter"),
            # The collapsed tool-use counter under a working block (`… +7 tool uses`). 25 in the
            # corpus, all leaks.
            (r"^…\s*\+\d+\s+tool\s+uses?\s*$", "collapsed tool-use counter"),
            # A bare spinner CODEWORD on its own line (`Running…`, `Boondoggling…`). The codeword
            # is randomised, so the shape is what identifies it: one capitalised gerund + ellipsis
            # and nothing else. 66 in the corpus, all spinner frames, zero prose.
            (r"^[A-Z][a-z]{2,}ing…\s*$", "bare spinner codeword frame"),
            # A tool-call HEADER sitting in chat (`Explore(Find all embedded live-PTY pane
            # renderers)`, `Bash(git status)`). Belongs to tool_calls.
            (r"^(?:Bash|Read|Write|Edit|Update|Glob|Grep|Search|List|LS|WebFetch|WebSearch|Fetch|"
             r"Task|Agent|Explore|Plan|Skill|Artifact|TodoWrite|NotebookEdit|MultiEdit|"
             r"mcp__\w+)\s*\(", "tool-call header rendered as prose"),
            # ── leak class 3: mid-repaint tear (two screen regions merged into one line) ──────
            # An elided tool-ARGUMENT tail closing a line (`… grep -v node_modules…)`). Claude
            # writes `…)` only when it truncates a tool's rendered arguments; 55 in the corpus,
            # every one a torn tool row, and ZERO real replies end this way.
            (r"…\)\s*$", "elided tool-argument tail (mid-repaint tear)"),
            # A code GUTTER row pasted into the middle of a prose row, leaving a 2-4 char stub of
            # the prose in front of it (`Upd 178 +    The input box is the LAST ...`). The stub is
            # alphabetic and the row number is followed by gutter spacing (2+ spaces, or a diff
            # marker) — which is what separates it from prose that merely starts with a short word
            # and a number ("Run 3 times"). 55,837 in the live claude corpus; 30/30 sampled at
            # random were real tears.
            (r"^[A-Za-z][A-Za-z]{1,3}\s{1,4}\d{1,5}(?:\s{2,}|\s[-+]\s*)\S",
             "code gutter row spliced into a prose row (mid-repaint tear)"),
            # An absolute path glued to the prose in front of it (`Backgroundncommand""cdr/home/
            # user/…`). Two LETTERS immediately before the path root is the tell — inside a real
            # path the preceding character is a `/` (`/mnt/c/Users/…`), so a quoted path in prose
            # never matches.
            (r"[A-Za-z]{2}/(?:home|Users|mnt|opt|var|etc|usr|tmp)/",
             "absolute path glued into prose (mid-repaint tear)"),
            # A bare shell `cd <abspath>` occupying a whole chat entry line — a command echo from
            # the tool column, never a sentence.
            (r"^cd\s+(?:~|/)[\w./~-]+$", "bare shell command echo (belongs in tool_calls)"),
        ),
    ),
    "hermes": Profile(runtime="hermes", boot_s=20.0, capture_scrollback=True,
                       chrome_leaks=_COMMON_LEAKS),
    # grok's LIVE composer sits inside a box-drawing frame (``│ ❯ … │``), while submitted
    # turns use a bare leading ``❯``. ``_composer_line_hit`` matches both forms so the last
    # hit is the empty framed box (not the prior turn). Live footer wording is ``Worked for``
    # (older captures said ``Turn completed in``); both are chrome.
    "grok": Profile(
        runtime="grok",
        boot_s=15.0,
        composer_glyph="❯",
        # Live footer is "Worked for 17s."; older captures used "Turn completed in 2.5s."
        # Duration makes it per-turn so a prior chip still on screen cannot falsely complete.
        done_marker=r"(?:Worked for|Turn completed in)\s+[\d.]+\s*s",
        # The live box is ONE framed line; everything below is the bottom border + a MUTATING
        # shortcut bar (`Shift+Tab:mode` ↔ `Ctrl+e:expand thinking` ↔ `Space:prompt`) and a
        # grey placeholder (`Build anything`). Without stripping those, baseline equality never
        # holds after the first turn and the short prompt `hi` collides with both `Shift` and
        # `anything` — the submit-check then reports stuck forever on a turn that already replied.
        composer_chrome=(
            r"Shift\+Tab", r"Ctrl\+[exa-z]", r"Space:prompt", r"expand thinking",
            r"always-approve", r"Grok\s+\d", r"Grok Build",
            r"Build anything",  # idle placeholder inside the empty box
            r"^[╭╰─━═\s]+$", r"^╰", r"^╭",
        ),
        chrome_leaks=_COMMON_LEAKS + (
            (r"^Turn completed in\b", "grok turn footer"),
            (r"^Worked for\b", "grok turn footer (Worked for)"),
            (r"^◆\s+", "grok hook/status marker"),
            (r"^Thought for\b", "grok thinking indicator"),
            (r"Grok Build", "grok footer branding"),
            (r"always-approve", "grok footer mode chip"),
            (r"\w[─━═│┃┤├┬┴┼╭╮╰╯]\w", "grok repaint box glyph embedded in prose"),
        ),
    ),
}


# ─────────────────────────────────────────────────────────────────────────────
# Capture record
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class Capture:
    step: str
    at: float
    screen: str


@dataclass
class Findings:
    ok: bool = True
    checks: list = field(default_factory=list)   # [(name, passed, detail)]

    def check(self, name: str, passed: bool, detail: str = "") -> None:
        self.checks.append((name, bool(passed), detail))
        if not passed:
            self.ok = False


def _log(msg: str) -> None:
    print(f"[validate] {time.strftime('%H:%M:%S')} {msg}", flush=True)


# ─────────────────────────────────────────────────────────────────────────────
# Drive
# ─────────────────────────────────────────────────────────────────────────────
def _screen(mods, pane_id: str) -> str:
    try:
        return mods.holo_terminal.capture(pane_id) or ""
    except Exception:  # noqa: BLE001 — a capture hiccup must not abort a probe
        return ""


def _archive_capture(mods, pane_id: str, prof: Profile) -> str:
    """Capture the exact source production's archive sweep uses for this runtime."""
    try:
        if prof.capture_scrollback:
            return mods.holo_terminal.capture(
                pane_id, scrollback=mods.config.LIVE_PANE_SCROLLBACK) or ""
        return mods.holo_terminal.capture(pane_id) or ""
    except Exception:  # noqa: BLE001
        return ""


def _composer_line_hit(line: str, glyph: str) -> bool:
    """True when *line* is a composer (or submitted-turn) row opened by *glyph*.

    Matches a bare leading glyph (codex ``›``, antigravity ``>``, submitted grok ``❯``)
    AND a framed live-composer form (grok paints ``│ ❯ … │``). Without the framed form
    the last bare-glyph hit is the already-submitted turn — still containing the prompt
    text — so the submit-check falsely reports "stuck" forever.
    """
    s = line.strip()
    if not glyph or not s:
        return False
    if s.startswith(glyph):
        return True
    # Framed live box: optional box-drawing edge, then the glyph (grok / similar TUIs).
    return bool(re.match(rf"^[│┃]\s*{re.escape(glyph)}", s))


def _composer_text(screen: str, prof: Profile) -> str:
    """The whitespace-free text of the pane's INPUT BOX, as it stands right now.

    The input box is the LAST ``composer_glyph`` line plus everything below it (a long prompt
    wraps onto continuation rows, and the footer status bar sits under it). Everything ABOVE that
    line is conversation — including, on codex, the already-SUBMITTED turn, which wears the very
    same glyph. Without that "last one wins" rule the submitted-check can never come back true.

    For CLIs whose LIVE box is framed (``│ ❯ … │``) while submitted turns stay bare (``❯ …``),
    the framed form is also a hit so the last match is the empty live box, not the prior turn.
    """
    lines = screen.splitlines()
    region = None
    if prof.composer_glyph:
        hits = [i for i, ln in enumerate(lines)
                if _composer_line_hit(ln, prof.composer_glyph)]
        if hits:
            if prof.composer_span == "block":
                # Walk back from the last glyph line while the rows stay contiguous — that run IS
                # the input box. (See ``composer_span``: on opencode the box's own footer is the
                # last glyph line, so "tail" would hand back the footer and nothing else.)
                start = hits[-1]
                seen = set(hits)
                while start - 1 in seen:
                    start -= 1
                region = lines[start:hits[-1] + 1]
            else:
                region = lines[hits[-1]:]
    if region is None:
        region = lines[-6:]
    for pattern in prof.composer_chrome:
        rx = re.compile(pattern)
        region = [ln for ln in region if not rx.search(ln)]
    return "".join("\n".join(region).split())


def _prompt_appears_submitted(screen: str, prompt: str, prof: Profile) -> bool:
    """True when *prompt* is visible as an already-submitted turn ABOVE the live composer.

    Used as an effect-based submit signal for CLIs (grok) whose live box carries a mutating
    footer/placeholder that defeats baseline equality and short-tail substring checks. The live
    composer is the LAST glyph hit; any earlier hit that still carries the prompt text is a
    submitted turn that has left the box.
    """
    glyph = prof.composer_glyph
    if not glyph:
        return False
    needle = "".join(prompt[-40:].split())
    if not needle:
        return True
    lines = screen.splitlines()
    hits = [i for i, ln in enumerate(lines) if _composer_line_hit(ln, glyph)]
    if len(hits) < 2:
        return False
    for i in hits[:-1]:
        if needle in "".join(lines[i].split()):
            return True
    return False


def _submitted(mods, pane_id: str, prompt: str, prof: Profile, baseline: str) -> bool:
    """True once the prompt has LEFT the composer — i.e. it was actually submitted.

    The codex quirk this exists for: ``_send_line`` verifies the text was TYPED (it echoes in the
    input box) and then sends Enter as a separate keystroke — but a busy/settling Ink TUI can
    swallow that Enter, leaving the prompt sitting in the composer forever while the harness
    happily waits for a reply that will never come. Only the composer's own state answers "did it
    submit?", and it answers three ways, any of which is sufficient:

    * the composer is back to ``baseline`` — exactly what it held BEFORE we typed (for codex, the
      greyed ``› Explain this codebase`` placeholder). This is the reliable signal for a SHORT
      prompt, where the substring test below is worthless: ``hi`` is a substring of that very
      placeholder ("Explain t-hi-s codebase"), so it would report "still in the composer" forever.
    * the prompt's tail is no longer in the composer — the general signal, for any prompt long
      enough that its tail can't collide with the placeholder.
    * the prompt is visible as a submitted turn ABOVE the live composer (``_prompt_appears_submitted``)
      — effect-based fallback for CLIs whose footer/placeholder mutates every turn (grok), so
      baseline equality never holds and short tails collide with chrome (``Shift``, ``anything``).

    A retry Enter is sent per poll until one of them is true.
    """
    tail = "".join(prompt[-28:].split())
    if not tail:
        return True
    deadline = time.time() + prof.submit_timeout_s
    retries = 0
    while time.time() < deadline:
        screen = _screen(mods, pane_id)
        composer = _composer_text(screen, prof)
        if ((baseline and composer == baseline)
                or tail not in composer
                or _prompt_appears_submitted(screen, prompt, prof)):
            return True
        if retries < prof.submit_retries:
            retries += 1
            _log(f"  prompt still in composer — retry Enter #{retries}")
            mods.actions.send_to_pane_by_id(pane_id, key="enter")
        time.sleep(prof.poll_s)
    return False


def _run_step(mods, pane_id: str, step: Step, prof: Profile, captures: list) -> dict:
    """Send one prompt, then poll+capture until the screen settles. Returns a small status dict."""
    _log(f"step {step.key}: sending {step.prompt!r}")
    # The composer BEFORE we type — the "submitted" state we expect it to return to.
    baseline = _composer_text(_screen(mods, pane_id), prof)
    send = mods.panes._send_line(pane_id, step.prompt, runtime=prof.runtime)
    if not send.get("ok"):
        return {"step": step.key, "sent": False, "error": send.get("error", "send failed")}

    landed = _submitted(mods, pane_id, step.prompt, prof, baseline)
    _log(f"  submitted={landed}")

    started = time.time()
    last_hash, stable_since, changes = None, time.time(), 0
    marker_rx = re.compile(prof.done_marker) if prof.done_marker else None
    idle_rx = re.compile(prof.idle_pattern) if prof.idle_pattern else None
    # The markers ALREADY on screen belong to earlier turns — only a NEW one ends this step.
    seen_before = set(marker_rx.findall(_screen(mods, pane_id))) if marker_rx else set()
    completed = not marker_rx
    idle_current = not idle_rx
    confirm_rx = re.compile(prof.confirm_pattern) if prof.confirm_pattern else None
    confirms, confirm_armed = 0, True
    while time.time() - started < step.timeout_s:
        screen = _screen(mods, pane_id)
        idle_current = not idle_rx or idle_rx.search(screen) is not None
        captures.append(Capture(step.key, time.time(), _archive_capture(mods, pane_id, prof)))
        # A mid-turn confirmation dialog parks the turn forever; one Enter takes its highlighted
        # default. Re-armed only after the dialog clears, so a single menu gets a single Enter
        # (spamming it would walk the NEXT menu too) and a genuinely stuck one is not hammered.
        if confirm_rx:
            if confirm_rx.search(screen):
                if confirm_armed:
                    confirms += 1
                    confirm_armed = False
                    _log(f"  confirmation dialog on screen — sending Enter (#{confirms}) "
                         f"to take its highlighted default")
                    mods.actions.send_to_pane_by_id(pane_id, key="enter")
            else:
                confirm_armed = True
        if marker_rx and not completed and set(marker_rx.findall(screen)) - seen_before:
            completed = True
            _log(f"  turn-complete marker seen after {time.time() - started:.0f}s")
        h = hash(screen)
        if h != last_hash:
            last_hash, stable_since, changes = h, time.time(), changes + 1
        elif (completed and idle_current and changes > 1
              and time.time() - stable_since >= step.settle_s):
            break
        time.sleep(prof.poll_s)
    if idle_rx and not idle_current:
        completed = False
    took = time.time() - started
    n = sum(1 for c in captures if c.step == step.key)
    if not completed:
        _log(f"  WARNING: no turn-complete marker in {step.timeout_s:.0f}s — the reply may be "
             f"PARTIAL (a stall, not a finish). Validating what was captured.")
    _log(f"  settled after {took:.0f}s — {n} captures, {changes} distinct screens"
         + (f", {confirms} confirmation dialog(s) answered" if confirms else ""))
    return {"step": step.key, "sent": True, "submitted": landed, "completed": completed,
            "seconds": round(took, 1), "captures": n, "distinct_screens": changes,
            "confirms": confirms}


# ─────────────────────────────────────────────────────────────────────────────
# Replay through the REAL archive sweep
# ─────────────────────────────────────────────────────────────────────────────
def _replay_through_sweep(mods, cli: str, pane_id: str, captures: list) -> None:
    """Feed every captured screen, in order, through ``_archive_chat_history_once``.

    Three seams are stubbed and nothing else: the pane list (so the sweep sees ONLY our probe
    pane and not whatever else is live on this box), the capture source (so it reads our recorded
    screens instead of re-reading the now-dead pane), and the pane-identity lookup (frozen to the
    identity ptyd reported while the pane was alive). The parser dispatch, the ``_archive_watch``
    change-gate, the three stores and their dedup all run for real.
    """
    holo = mods.holo_terminal
    chat_store = mods.chat_store
    loops = mods.loops

    frozen_pane = chat_store.resolve_pane(pane_id)
    rich = [{"pane_id": pane_id, "agent_kind": cli, "command": cli}]

    real_list, real_capture, real_resolve = (
        holo.list_panes_rich, holo.capture, chat_store.resolve_pane)
    try:
        holo.list_panes_rich = lambda: [dict(r) for r in rich]
        chat_store.resolve_pane = lambda _addr: dict(frozen_pane)
        for i, cap in enumerate(captures, 1):
            holo.capture = lambda *a, _s=cap.screen, **k: _s
            loops._archive_chat_history_once()
            if i % 25 == 0:
                _log(f"  replayed {i}/{len(captures)} captures")
    finally:
        holo.list_panes_rich, holo.capture, chat_store.resolve_pane = (
            real_list, real_capture, real_resolve)
    _log(f"replayed {len(captures)} captures through the archive sweep")


# ─────────────────────────────────────────────────────────────────────────────
# Read the three streams back out of the scratch stores
# ─────────────────────────────────────────────────────────────────────────────
# Mirrors ``chat_history.store._SECTION_RE``, including a user turn's optional
# ``[<ingress source>]`` provenance marker — without that group this harness would read a
# provenance-stamped chat as having no user turns at all and report a clean run.
_SECTION_RE = re.compile(
    r"^##\s+\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\s+\S.*?\s+-\s+(user|assistant)"
    r"(?:\s+\[[a-z][a-z0-9_]*(?:\#\d+)?\])?\s*$", re.M)


def _read_streams(scratch: Path) -> dict:
    """Return {chat: [(role, body)], code: str, tools: [dict], files: {...}}."""
    chat_dir, code_dir, tool_dir = (scratch / "chat_history", scratch / "code_history",
                                    scratch / "tool_calls")
    chat_files = sorted(chat_dir.glob("*.md")) if chat_dir.is_dir() else []
    code_files = sorted(code_dir.glob("*.md")) if code_dir.is_dir() else []
    tool_files = sorted(tool_dir.glob("*.jsonl")) if tool_dir.is_dir() else []

    chat: list = []
    for p in chat_files:
        text = p.read_text(encoding="utf-8", errors="replace")
        parts = _SECTION_RE.split(text)
        # split() → [preamble, role1, body1, role2, body2, …]
        for role, body in zip(parts[1::2], parts[2::2]):
            chat.append((role, body.strip()))

    code = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in code_files)

    tools: list = []
    for p in tool_files:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                tools.append(json.loads(line))
            except ValueError:
                continue

    return {"chat": chat, "code": code, "tools": tools,
            "files": {"chat": [str(p) for p in chat_files],
                      "code": [str(p) for p in code_files],
                      "tools": [str(p) for p in tool_files]}}


# ─────────────────────────────────────────────────────────────────────────────
# The PASS criteria
# ─────────────────────────────────────────────────────────────────────────────
def _last_prose_line(screen: str) -> str:
    """The last substantial prose line on a screen — the tail of the final reply.

    Used to prove the story was captured COMPLETE: if the last thing the CLI printed is in chat,
    nothing was truncated off the end.
    """
    # Skip the COMPOSER's own row. Claude frames its input box with horizontal rules and draws the
    # prompt inside it with the SAME `❯` glyph a submitted turn uses — and newer builds PRE-FILL
    # that box with a suggested follow-up. On the coder probe the last such row was
    # `❯ add type hints and Args/Returns to each docstring`: 50 characters of clean prose that
    # cleared every test below, so this function returned the COMPOSER as the reply tail and the
    # check then demanded that never-sent text be present in chat — i.e. it demanded a leak, and
    # failed a run whose reply had in fact been captured complete. A rule-delimited prompt row is
    # the box, never the transcript (the same structural test the claude parser now uses).
    rows = screen.splitlines()
    nonempty = [i for i, r in enumerate(rows) if r.strip()]
    rule_at = {i for i in nonempty if re.match(r"^\s*[─━═]{5,}\s*$", rows[i])}
    # A CHOICE MENU row — two or more `<n>: <Label>` pairs — is a dialog the TUI drew, and the
    # nonempty row above it is that dialog's QUESTION, not the tail of a reply. Live qwen run 5
    # ended its pane with a session survey drawn BELOW the idle footer:
    #     ● How is Qwen doing this session? (optional)
    #     1: Good 2: Bad 3: Fine 0: Dismiss
    # The question is 41 chars of clean prose and cleared every other test here, so this function
    # returned the SURVEY as the story's tail and the completeness check then demanded that text be
    # in chat — i.e. it demanded a leak, and failed a run whose story was in fact captured whole
    # (the parser had correctly kept the survey out). Same failure mode the claude pre-filled
    # composer and the opencode cwd footer caused; structural, so any TUI's question+menu dialog is
    # skipped rather than just this one's wording.
    menu_at = {i for i in nonempty
               if re.match(r"^\s*(?:\d+\s*:\s*[^\s:]+\s*){2,}$", rows[i])}
    dialog = set(menu_at)
    for pos, i in enumerate(nonempty):
        if i in menu_at and pos > 0:
            dialog.add(nonempty[pos - 1])
    composer = {
        i for pos, i in enumerate(nonempty)
        if re.match(r"^[❯＞>]", rows[i].strip())
        and (nonempty[pos - 1] if pos > 0 else None) in rule_at
        and (nonempty[pos + 1] if pos + 1 < len(nonempty) else None) in rule_at
    }
    for i in reversed(range(len(rows))):
        if i in composer or i in dialog:
            continue
        raw = rows[i]
        s = raw.strip().lstrip("●•").strip()
        # A wide terminal paints a right-hand STATUS SIDEBAR on the same rows as the conversation,
        # separated by a big whitespace gap. Keep only the left (conversation) column, exactly as
        # ``opencode_screen._strip_right_sidebar`` already does for the parser — otherwise the two
        # disagree about what is on a row, and the harness demands of chat something the parser
        # deliberately dropped. Live case: opencode wraps its cwd across three rows with the
        # sidebar interleaved, giving `…/.pane_probe/<36 spaces>commands` — long enough and wordy
        # enough to clear every other test here, so a COMPLETE story was reported as truncated.
        m = re.search(r"(?<=\S)\s{8,}\S", s)
        if m:
            s = s[:m.start()].rstrip()
        if len(s) < 40:
            continue
        # The anchor must read like a SENTENCE. opencode footers its pane with the bare cwd,
        # which clears the length test and every chrome test above. "No interior space" was the
        # obvious rule and it was WRONG: the next run captured that same footer REPAINT-MANGLED
        # as `/home/user/agent_te minal_suite/…` — pyte had dropped a character and left a space
        # in its place, so the path suddenly "had spaces". Text-shape rules lose to a repainting
        # TUI (the same lesson as codex's mangled `esc to inte rupt` status frame).
        #
        # Counting WORDS survives it: mangling adds a space or two, it does not turn a path into
        # a sentence. A path yields ~0 purely-alphabetic tokens however it is mangled; a line of
        # real prose 40+ chars long always yields several.
        if len([t for t in s.split() if t.isalpha()]) < 5:
            continue
        if re.search(r"esc to interrupt|^Working|^Ready\.|^›|^↳|\s·\s", s):
            continue
        if re.match(r"^\s*\d+\s+[+-]", s):
            continue
        # A line that OPENS with a box-drawing glyph is a frame edge the TUI drew, not a sentence.
        # Needed beyond the glyph-only test below because a wide terminal merges the frame and the
        # far-right status column onto ONE row: opencode's final screen ends with
        # `┃<250 spaces>/home/user/…/workspace`, which is 293 chars of mostly-path and so passed
        # every length, phrase and glyph-only test — the harness then asked for that row in chat.
        if re.match(r"^[│┃┆┇┊┋╽╿╹╿└┘├┤┬┴┼─━═║╔╗╚╝⎿⌐]", s):
            continue
        # A line made ONLY of box/block-drawing glyphs is a RULE the TUI drew, never a sentence.
        # opencode's progress meter (`╹▀▀▀▀▀▀▀▀…`) is 100+ glyphs wide, so it cleared the length
        # test and none of the phrase tests above matched it — the harness then demanded that the
        # RULE appear in chat and reported the story as truncated when it was in fact complete.
        # Generic TUI chrome, so it is skipped for every CLI (_COMMON_LEAKS already treats a
        # box-drawing run as chrome; this keeps the two in agreement).
        if not re.search(r"[0-9A-Za-z]", s):
            continue
        return s
    return ""


def _evaluate(prof: Profile, traffic: Traffic, streams: dict, captures: list,
              steps: list) -> Findings:
    f = Findings()
    chat = streams["chat"]
    assistant = [b for role, b in chat if role == "assistant"]
    chat_blob = "\n".join(assistant)
    chat_lines = [ln.strip() for b in assistant for ln in b.splitlines() if ln.strip()]
    code, tools = streams["code"], streams["tools"]

    # ── every prompt actually landed ────────────────────────────────────────
    unsent = [s["step"] for s in steps if not s.get("sent") or not s.get("submitted")]
    f.check("all prompts submitted", not unsent,
            "unsubmitted: " + ", ".join(unsent) if unsent
            else f"{len(steps)}/{len(steps)} landed by effect")

    # Only meaningful when the CLI renders a completion marker; without one `completed` is True by
    # construction and this check simply says so rather than pretending to have proven anything.
    incomplete = [s["step"] for s in steps if not s.get("completed")]
    f.check("every turn ran to COMPLETION (not a stall read as done)", not incomplete,
            "no turn-complete marker for: " + ", ".join(incomplete) if incomplete
            else (f"{len(steps)}/{len(steps)} turns showed a completion signal"
                  if prof.done_marker
                  else (f"{len(steps)}/{len(steps)} turns settled in the idle state"
                        if prof.idle_pattern
                        else "this CLI renders no completion marker — "
                             "settling is the only available signal")))

    # ── nothing real swallowed ──────────────────────────────────────────────
    f.check("chat has assistant replies", len(assistant) >= 3,
            f"{len(assistant)} assistant entries (need >= 3, one per probe)")

    tail_caps = [c for c in captures if c.step == traffic.tail_step]
    tail = _last_prose_line(tail_caps[-1].screen) if tail_caps else ""
    f.check(f"{traffic.tail_step} captured COMPLETE (final screen line is in chat)",
            bool(tail) and "".join(tail.split()) in "".join(chat_blob.split()),
            f"tail={tail[:90]!r}" if tail
            else f"no prose tail found on the final {traffic.tail_step} screen")

    longest = max((len(b) for b in assistant), default=0)
    f.check("longest reply is real prose (nothing swallowed)", longest >= traffic.long_min,
            f"longest assistant entry = {longest} chars (need >= {traffic.long_min})")

    # ── code + tools landed in THEIR streams ────────────────────────────────
    # A Write/Edit heading that names snake.py is enough when the CLI collapses the body
    # (antigravity's honest limit: Create is `(ctrl+o to expand)` with no inline diff). The old
    # `len > 200` threshold silently failed a correct path-only Write whose heading was 172 chars
    # on a long worktree path — a threshold artifact, not a missing write.
    artifact = traffic.code_artifact
    has_write = (
        artifact in code
        and (re.search(r"\b(?:Write|Edit|Create|Update)\b", code) is not None or len(code) > 200)
    )
    f.check(f"code_history holds the written file ({artifact})", bool(has_write),
            f"code_history = {len(code)} chars, mentions {artifact} = {artifact in code}")

    # …and it holds ALL of it. The check above asks only whether the file is NAMED; a parser that
    # captured 3 lines of an 85-line write passes it just as happily as one that captured all 85
    # (live run 4: qwen's preview stopped at the file's first blank line and code_history held 187
    # chars — the same weakened-assertion failure the whitespace-blind chat checks had).
    #
    # The raw captures already say how many rows the CLI actually RENDERED, so the bar is derived,
    # not guessed: find the longest run of consecutive gutter-numbered rows following a code-tool
    # line, and require code_history to hold at least that many numbered lines. A CLI that collapses
    # the body renders no preview at all (max 0) and the check says so instead of inventing a floor.
    preview_max = 0
    for cap in captures:
        rows = [r.rstrip() for r in cap.screen.splitlines()]
        for i, row in enumerate(rows):
            if not re.search(r"\b(?:WriteFile|Create|Edit|Replace|MultiEdit|Write|Update)\b", row):
                continue
            run = 0
            for j in range(i + 1, len(rows)):
                # A gutter row is "<number> <code>" — or, when the source line is BLANK, just the
                # number. Counted the same way the parser must read it.
                if re.match(r"^\s*\d+(?:\s|$)", rows[j]):
                    run += 1
                else:
                    break
            preview_max = max(preview_max, run)
    code_numbered = sum(1 for ln in code.splitlines() if re.match(r"^\s*\d+(?:\s|$)", ln.strip()))
    f.check("code_history holds the WHOLE rendered body (not a truncated head)",
            code_numbered >= preview_max,
            f"screen rendered {preview_max} gutter rows, code_history holds {code_numbered}"
            + (" — this CLI collapsed the body, nothing to compare" if preview_max == 0 else ""))
    f.check("tool_calls holds the tool activity", len(tools) >= 1,
            f"{len(tools)} tool calls: " + ", ".join(
                sorted({str(t.get('tool')) for t in tools})[:8]))

    # ── ZERO leaks INTO chat ────────────────────────────────────────────────
    leaks: list = []
    for pattern, why in prof.chrome_leaks:
        rx = re.compile(pattern, re.I if "esc to interrupt" in pattern else 0)
        for ln in chat_lines:
            if rx.search(ln):
                leaks.append(f"{why}: {ln[:110]!r}")
    f.check("chat holds ZERO chrome / command-echo / spinner frames", not leaks,
            "; ".join(leaks[:6]) if leaks else "no chrome pattern matched any chat line")

    # A raw TOOL-PANEL ROW must never survive inside a chat body. The per-CLI ``chrome_leaks`` table
    # above is a VOCABULARY — it only catches shapes somebody already thought to list — and qwen's
    # blocked-on-user row (`?  AskUserQuestion Ask user 1 question ←`) sat in an assistant body
    # through a VALIDATED run because no entry described it. The shape is the same for every TUI in
    # this series and the trios already parse it: a status glyph, the tool column's padding, then a
    # tool NAME. Requiring the padding (2+ spaces) rather than the trios' looser `\s+` is what keeps
    # it off ordinary prose — a model writing "✓ Done" uses one space, the renderer uses the column.
    tool_rows = [ln for ln in chat_lines
                 if re.match(r"^[✓✔⊶?◯◉●○]\s{2,}[A-Z][A-Za-z0-9_]+(?:\s|$)", ln)]
    f.check("chat holds ZERO raw tool-panel rows", not tool_rows,
            "; ".join(x[:90] for x in tool_rows[:5]) if tool_rows else
            f"no glyph+ToolName row in {len(chat_lines)} chat lines")

    # ── the USER side of chat, which nothing checked at all ─────────────────
    # Every leak check above reads only ASSISTANT entries, so a fabricated USER turn was invisible:
    # qwen's AskUserQuestion menu draws its options with the same glyph a submitted turn wears, and
    # `1. Tkinter desktop (Recommended)` was archived as something the user said. Nobody typed it.
    #
    # The harness does not have to guess what is legitimate here — it KNOWS, because it sent the
    # prompts itself. Anything else in a user entry is fabricated. Zero heuristics, and it holds for
    # every CLI in the series. A strict PREFIX of a sent prompt is allowed: a long prompt can be
    # width-truncated on the screen the parser read, and that is a rendering artifact of a real
    # turn, not an invented one.
    by_key = {s.key: s for t in TRAFFIC.values() for s in t.steps}
    for _extra in EXTRA_PROBES.values():
        by_key.update({s.key: s for s in _extra})
    sent = {"".join(by_key[s["step"]].prompt.split()) for s in steps if s.get("step") in by_key}
    fabricated = []
    for role, body in chat:
        if role != "user":
            continue
        flat = "".join(body.split())
        if not flat:
            continue
        if not any(flat == p or p.startswith(flat) for p in sent):
            fabricated.append(body[:90])
    f.check("chat holds ZERO user turns the probe never typed", not fabricated,
            "; ".join(fabricated[:4]) if fabricated else
            f"every user entry is one of the {len(sent)} prompts the harness sent")

    # Cross-stream: no diff body that code_history captured may also sit in chat. Structural —
    # it compares what the OTHER stream actually holds, so it needs no vocabulary list.
    # What counts as a "code body" must match how the CLI RENDERS a write. Anchoring only on
    # `+`/`-` diff rows silently made this check VACUOUS for opencode, which echoes a written file
    # as NUMBERED lines (`1 import pygame`) and produces no diff rows at all: it reported "checked
    # 0 diff lines" — i.e. it proved nothing — through four live runs, including the one where the
    # entire snake game really was sitting in chat. Numbered echoes are now bodies too.
    code_bodies = []
    for raw in code.splitlines():
        ln = raw.strip()
        if len(ln) <= 25:
            continue
        if ln.startswith(("+", "-")):
            code_bodies.append(ln.lstrip("+-").strip())
        else:
            m = re.match(r"^\d+\s+(\S.*)$", ln)
            if m:
                code_bodies.append(m.group(1).strip())
    # SUBSTRING, not equality. opencode's parser space-joins a turn's wrapped rows, so a leaked
    # code block arrives as ONE chat line holding many code lines
    # (`1 import pygame 2 import random 3 import sys …`). Comparing whole line to whole line, no
    # code body ever equals it and the check passes on a chat that is visibly full of code. The
    # >25-char floor above is what keeps a substring test from firing on incidental prose.
    chat_flat = "\n".join("".join(ln.split()) for ln in chat_lines)
    bled = [b for b in code_bodies if "".join(b.split()) in chat_flat]
    f.check("chat holds ZERO code bodies that code_history captured", not bled,
            "; ".join(x[:80] for x in bled[:5]) if bled else
            f"checked {len(code_bodies)} code bodies against {len(chat_lines)} chat lines")

    # Cross-stream: no tool-command ECHO. Deliberately NOT "this command string appears in chat":
    # the live codex probe ended its turn with the genuinely-authored summary
    #
    #     Created snake.py. It's a small terminal curses Snake game with …
    #     Verified with:
    #     python3 -m py_compile snake.py
    #
    # — the model QUOTING the command it ran, inside its own prose. That is real narration and the
    # card requires it to stay in chat, so a bare substring test is an over-reach that would demand
    # eating it. A tool-gutter echo has a different SHAPE: the entry is commands and nothing else.
    # So the leak signal is an entry MOSTLY made of tool commands, not an entry that mentions one.
    targets = {"".join(str(t.get("target", "")).split())
               for t in tools if len(str(t.get("target", ""))) > 20}
    echo_entries = []
    for b in assistant:
        rows = [ln.strip() for ln in b.splitlines() if ln.strip()]
        if not rows:
            continue
        hits = sum(1 for ln in rows if "".join(ln.split()) in targets)
        # EVERY row must be a command, not merely most of them. The "most" threshold was still an
        # over-reach: codex's real closing summary is
        #     Created snake.py:1: a small terminal curses Snake game with arrow/WASD controls…
        #     Verified with:
        #     python3 -m py_compile snake.py
        #     printf 'q' | timeout 5 script -qec 'TERM=xterm python3 snake.py' /dev/null
        # — two prose rows and two quoted commands, so half its rows are commands and it tripped a
        # majority rule, even though it is exactly the narration the card requires to stay in chat.
        # A leaked tool block has no prose in it at all; a reply that QUOTES the commands it ran
        # always does. So "no prose whatsoever" is the line, and it is the honest one.
        if hits and hits == len(rows):
            echo_entries.append(b[:90])
    f.check("chat holds ZERO tool-command echoes", not echo_entries,
            "; ".join(echo_entries[:4]) if echo_entries else
            f"checked {len(targets)} tool targets against {len(assistant)} entries "
            f"(a command quoted inside the model's own prose is NOT an echo)")

    # Cross-stream: a chat entry may not BE a tool's recorded output. When a `$ <cmd>` header
    # scrolls off the top of the viewport, its output row is left alone in the same `┃` gutter a
    # user message uses, and nothing on the screen distinguishes the two — so command output
    # ("OK" from `… && echo OK`) can become a chat turn. The parser cannot always tell; the
    # STORES can, because the same text is sitting in tool_calls as that command's status.
    # Whole-entry equality only: a model that QUOTES its command's output inside real prose is
    # narration and must stay, exactly as with the tool-command echo check above.
    statuses = {"".join(str(t.get("status", "")).split())
                for t in tools if str(t.get("status", "")).strip()}
    status_entries = [b for b in assistant if "".join(b.split()) in statuses]
    f.check("chat holds ZERO tool OUTPUT entries", not status_entries,
            "; ".join(x[:70] for x in status_entries[:4]) if status_entries else
            f"checked {len(statuses)} recorded tool statuses against {len(assistant)} entries")

    # ── the reply is the text the model WROTE, not a re-wrapped approximation of it ──────────
    # Every text check above compares whitespace-STRIPPED strings ("".join(x.split())), which makes
    # all of them blind to the one corruption a screen-scraper is most likely to introduce: two
    # words FUSED at a wrap boundary. The live qwen story probe fused five pairs in a single reply
    # ("…her first apprenticejob in 1987") and reported VALIDATED on all twelve checks.
    #
    # The signature is exact, so this needs no vocabulary: a row packed to the literal grid edge
    # whose continuation row is indented MORE than it broke on a SPACE — pyte pushed the separator
    # onto the next row. The two words either side of that break must NOT appear glued in chat.
    fused: list = []
    for cap in captures:
        rows = [r.rstrip("\r") for r in cap.screen.splitlines()]
        if len(rows) < 2:
            continue
        grid = max(len(r) for r in rows)
        if grid < 100:
            continue
        for a, b in zip(rows, rows[1:]):
            if len(a) != grid or not a.strip() or not b.strip():
                continue
            if len(b) - len(b.lstrip(" ")) <= len(a) - len(a.lstrip(" ")):
                continue                      # not extra-indented → a genuine mid-word split
            left, right = a.split()[-1], b.split()[0]
            if len(left) < 3 or len(right) < 3 or not left.isalpha() or not right.isalpha():
                continue
            if left + right in chat_blob:
                fused.append(f"{left}+{right} -> {left + right!r}")
    f.check("chat preserves word separators eaten by a wrap (no fused words)", not fused,
            "; ".join(sorted(set(fused))[:6]) if fused else
            "no grid-edge space-break produced a glued word pair in chat")

    # ── repeated captures of one screen → ONE entry, not one per capture ────
    dupes = {b[:70] for b in assistant if assistant.count(b) > 1}
    # Growing prefixes are distinct hashes but still duplicate one model turn. Grok has an
    # explicit completion footer, so its parser must suppress every unfinished prefix.
    prefixes = sum(1 for i, b in enumerate(assistant)
                   if any(other != b and other.startswith(b) for other in assistant[i + 1:]))
    if prof.runtime == "grok":
        ok_one = not dupes and prefixes == 0 and len(assistant) == len(steps)
        detail = (f"dupes={sorted(dupes)[:2]!r}; prefixes={prefixes}; "
                  f"{len(assistant)} entries for {len(steps)} completed probes")
        f.check("repeated captures produce ONE chat entry (no duplicates)", ok_one, detail)
    else:
        f.check("repeated captures produce ONE chat entry (no duplicates)", not dupes,
                "; ".join(sorted(dupes)[:4]) if dupes else
                f"{len(assistant)} entries from {len(captures)} captures, all distinct "
                f"({prefixes} are growing prefixes of a later entry — streaming, not duplication)")

    return f


# ─────────────────────────────────────────────────────────────────────────────
# Report
# ─────────────────────────────────────────────────────────────────────────────
def _write_report(path: Path, cli: str, verdict: str, f: Findings, steps: list,
                  captures: list, streams: dict, scratch: Path, pane_id: str,
                  geometry: str = "") -> None:
    now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    lines = [
        f"# Live 3-stream validation — {cli}",
        "",
        f"**Verdict: {verdict}**",
        "",
        f"- when: {now}",
        f"- pane: `{pane_id}` (closed via ptyd DELETE ?force=1)",
        f"- captures replayed through `runtime.loops._archive_chat_history_once`: "
        f"**{len(captures)}**",
        f"- scratch stores: `{scratch}` (live store untouched)",
        # Recorded because a short pane silently empties code_history/tool_calls — see the
        # geometry pin in main(). A reader must be able to tell that apart from a parser defect.
        f"- pane geometry: {geometry or 'not recorded'}",
        "",
        "## Probe steps",
        "",
        "| step | prompt | submitted | completed | seconds | captures | distinct screens "
        "| confirm dialogs answered |",
        "|---|---|---|---|---|---|---|---|",
    ]
    by_key = {s.key: s for t in TRAFFIC.values() for s in t.steps}
    for _extra in EXTRA_PROBES.values():
        by_key.update({s.key: s for s in _extra})
    for s in steps:
        p = by_key[s["step"]].prompt
        lines.append(f"| {s['step']} | `{p}` | {s.get('submitted')} | {s.get('completed')} "
                     f"| {s.get('seconds')} | {s.get('captures')} "
                     f"| {s.get('distinct_screens')} | {s.get('confirms', 0)} |")

    lines += ["", "## Checks", "", "| check | result | detail |", "|---|---|---|"]
    for name, passed, detail in f.checks:
        safe = detail.replace("|", "\\|")
        lines.append(f"| {name} | {'PASS' if passed else 'FAIL'} | {safe} |")

    assistant = [b for role, b in streams["chat"] if role == "assistant"]
    lines += [
        "", "## Stream contents", "",
        f"- chat_history: {len(assistant)} assistant entries "
        f"({sum(len(b) for b in assistant)} chars)",
        f"- code_history: {len(streams['code'])} chars",
        f"- tool_calls: {len(streams['tools'])} calls — "
        + ", ".join(f"`{t.get('tool')}`" for t in streams["tools"][:12]),
        "",
        "### chat_history (verbatim)", "",
    ]
    for i, b in enumerate(assistant, 1):
        lines += [f"**entry {i}** ({len(b)} chars)", "", "```", b, "```", ""]

    lines += ["### code_history (verbatim)", "", "```", streams["code"][:8000], "```", "",
              "### tool_calls (verbatim)", "", "```"]
    lines += [json.dumps(t, ensure_ascii=False) for t in streams["tools"]]
    lines += ["```", ""]

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    _log(f"report written: {path}")


# ─────────────────────────────────────────────────────────────────────────────
def _import_seams():
    """Import the worktree's own modules AFTER the scratch env is set."""
    sys.path.insert(0, str(_PKG_DIR))

    class Mods:
        pass

    m = Mods()
    from observatory import config, holo_terminal, actions, ptyd_client   # noqa: E402
    from conveyor_engine import panes                                     # noqa: E402
    from chat_history import store as chat_store                          # noqa: E402
    from runtime import loops                                             # noqa: E402
    m.config, m.holo_terminal, m.actions = config, holo_terminal, actions
    m.ptyd_client, m.panes, m.chat_store, m.loops = ptyd_client, panes, chat_store, loops
    return m


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cli", required=True, choices=sorted(PROFILES),
                    help="which CLI's trio to validate")
    ap.add_argument("--report", default="",
                    help="path for the validation report (default: ./validation_<cli>_<ts>.md)")
    ap.add_argument("--scratch", default="",
                    help="scratch root for the three stores (default: a fresh temp dir)")
    ap.add_argument("--keep", action="store_true",
                    help="keep the probe pane + throwaway dir (debugging)")
    ap.add_argument("--save-captures", action="store_true",
                    help="always write the raw screens next to the report, even when the run "
                         "PASSES. A passing run discards them, which is exactly backwards during "
                         "a rework loop: a reviewer who finds a leak the CHECKS missed then has "
                         "no screens to diagnose it from.")
    ap.add_argument("--traffic", default="conversational", choices=sorted(TRAFFIC),
                    help="which TRAFFIC PROFILE to drive. 'conversational' is the original series "
                         "protocol (greeting / one file write / long story). 'coder' drives "
                         "tool-heavy work — a subagent, a parallel tool fan-out and a "
                         "read-edit-read cycle — which paints subagent status rows, a tool-use "
                         "counter and a scrolling diff gutter INTO the chat column. Claude passed "
                         "the conversational profile and still leaked three classes on coder "
                         "traffic; the acceptance profile is the harsh one.")
    ap.add_argument("--replay", default="",
                    help="skip the live drive and re-evaluate a saved capture set "
                         "(the `captures_<cli>_<ts>.json` a previous run wrote). The screens are "
                         "replayed through the SAME real archive sweep and the SAME checks — only "
                         "the pane drive is skipped. This exists because iterating a parser fix "
                         "otherwise costs a fresh 20-minute live pane per attempt AND never "
                         "reproduces the same screens, so a fix could never be shown to address "
                         "the exact rendering that leaked. Live runs remain the acceptance "
                         "evidence; replay is the debugging seam between them.")
    ap.add_argument("--exercise-leak-candidates", action="store_true",
                    help="also drive this CLI's EXTRA_PROBES — the prompts that provoke a named "
                         "leak candidate the three series probes never reach (for codex: a "
                         "background terminal). Not part of the six-card series protocol.")
    args = ap.parse_args(argv)

    cli = args.cli
    prof = PROFILES[cli]
    traffic = TRAFFIC[args.traffic]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    scratch = Path(args.scratch) if args.scratch else (
        _REPO_ROOT / ".pane_probe" / f"{cli}_{args.traffic}_{stamp}" / "stores")
    scratch.mkdir(parents=True, exist_ok=True)
    workdir = scratch.parent / "workspace"     # the THROWAWAY game dir
    workdir.mkdir(parents=True, exist_ok=True)

    # Point the three stores at scratch BEFORE observatory.config is imported (import-time reads).
    os.environ["OBSERVATORY_CHAT_HISTORY_DIR"] = str(scratch / "chat_history")
    os.environ["OBSERVATORY_CODE_HISTORY_DIR"] = str(scratch / "code_history")
    os.environ["OBSERVATORY_TOOL_CALLS_DIR"] = str(scratch / "tool_calls")

    mods = _import_seams()
    if str(mods.config.CHAT_HISTORY_DIR) != str(scratch / "chat_history"):
        _log(f"FATAL: config did not pick up the scratch dir "
             f"(got {mods.config.CHAT_HISTORY_DIR}) — refusing to touch the live store")
        return 2
    # ── REPLAY: re-evaluate a saved capture set, no live pane ────────────────────────────────
    # Same sweep, same stores, same checks — only the pane DRIVE is skipped, and the report says
    # so, so a replay can never be mistaken for live acceptance evidence.
    if args.replay:
        src = Path(args.replay)
        try:
            saved = json.loads(src.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            _log(f"FATAL: cannot read --replay file {src}: {exc!r}")
            return 2
        captures = [Capture(c["step"], float(c.get("at", 0.0)), c["screen"])
                    for c in saved.get("captures", [])]
        steps = list(saved.get("steps", []))
        pane_id = str(saved.get("pane_id") or "replay")
        traffic = TRAFFIC.get(saved.get("traffic") or args.traffic, traffic)
        _log(f"REPLAY {src} — {len(captures)} captures, traffic={traffic.key}, pane={pane_id}")
        _replay_through_sweep(mods, cli, pane_id, captures)
        streams = _read_streams(scratch)
        f = _evaluate(prof, traffic, streams, captures, steps)
        verdict = "VALIDATED" if f.ok else "NOT VALIDATED"
        report = Path(args.report) if args.report else (
            Path.cwd() / f"replay_{cli}_{traffic.key}_{stamp}.md")
        _write_report(report, cli, verdict, f, steps, captures, streams, scratch, pane_id,
                      f"REPLAY of {src} — no live pane was driven")
        print()
        for name, passed, detail in f.checks:
            print(f"  [{'PASS' if passed else 'FAIL'}] {name} — {detail}")
        print(f"\n=== {cli} [{traffic.key}, REPLAY]: {verdict} ===")
        return 0 if f.ok else 1

    if not mods.ptyd_client.health().get("ok"):
        _log("FATAL: ptyd is not reachable — cannot spawn a live pane")
        return 2

    _log(f"cli={cli} traffic={traffic.key} runtime={prof.runtime} workspace={workdir}")
    _log(f"stores → {scratch}")

    spawn = mods.actions.spawn_crew_agent(runtime=prof.runtime, cwd=str(workdir))
    if not spawn.get("ok"):
        _log(f"FATAL: spawn failed: {spawn.get('error')}")
        return 2
    pane_id = spawn["pane_id"]
    _log(f"spawned pane {pane_id} — booting for {prof.boot_s}s")

    captures: list = []
    steps: list = []
    geometry = ""
    try:
        time.sleep(prof.boot_s)
        # PIN THE PANE GEOMETRY before probing. The spawn asks for PANE_SPAWN_ROWS x
        # PANE_SPAWN_COLS, but the TUI reads its size at startup and can win that race: two of the
        # live runs came up laid out for 43x120 while ptyd reported the pane as 300x300. On a
        # 43-row screen a write block does not fit, so its `# Wrote <file>` header scrolls off
        # between polls and NO capture contains it — code_history and tool_calls then come back
        # EMPTY for a turn that really did write the file. Retry the SIGWINCH until the captured
        # screen is tall enough (or we exhaust retries); a single post-boot resize is not always
        # enough for grok's alt-screen TUI (live 2026-07-19_0011 run3: 43 rows after one resize).
        target_rows = mods.config.PANE_SPAWN_ROWS
        target_cols = mods.config.PANE_SPAWN_COLS
        rows_seen = 0
        for attempt in range(1, 6):
            r = mods.ptyd_client.resize(pane_id, target_cols, target_rows)
            time.sleep(2.0 if attempt == 1 else 1.5)
            rows_seen = len(_screen(mods, pane_id).splitlines())
            _log(f"resize attempt {attempt}: ok={r.get('ok')} → {rows_seen} rows "
                 f"(requested {target_rows})")
            if rows_seen >= target_rows // 2:
                break
        # Dismiss a fresh-cwd trust dialog BEFORE the first probe. A throwaway workspace always
        # boots antigravity (and other CLIs) into "Do you trust the contents of this project?";
        # without this, the first Enter of the `hi` probe is swallowed as "Yes, I trust this
        # folder" and the greeting never lands (live 2026-07-19_0010 run 1). Harmless no-op when
        # the CLI is already at its ready prompt. Uses the train's shared dismisser so the trust
        # wordings have one home.
        try:
            trusted = mods.panes._confirm_trust(pane_id)
            _log(f"trust confirm: {trusted}")
        except Exception as exc:  # noqa: BLE001 — a dismiss hiccup must not abort the probe
            _log(f"trust confirm raised ({exc!r}) — continuing")
        time.sleep(1.0)
        rows_seen = len(_screen(mods, pane_id).splitlines())
        geometry = f"{rows_seen} rows (requested {target_rows})"
        _log(f"pane geometry: {geometry}")
        if rows_seen < target_rows // 2:
            _log("  WARNING: the pane is laid out far shorter than requested — a write block may "
                 "scroll off between polls and leave code_history/tool_calls empty. Reported so "
                 "an empty code stream is not mistaken for a parser defect.")
        probes = list(traffic.steps)
        if args.exercise_leak_candidates:
            extra = EXTRA_PROBES.get(cli, ())
            probes += list(extra)
            _log(f"--exercise-leak-candidates: +{len(extra)} extra probe(s) for {cli}")
        for step in probes:
            steps.append(_run_step(mods, pane_id, step, prof, captures))

        _log(f"captured {len(captures)} raw screens — replaying through the archive sweep")
        _replay_through_sweep(mods, cli, pane_id, captures)
    finally:
        if args.keep:
            _log(f"--keep: leaving pane {pane_id} and {workdir}")
        else:
            r = mods.ptyd_client.kill(pane_id, force=True)
            _log(f"pane {pane_id} closed via ptyd DELETE ?force=1 → {r}")

    streams = _read_streams(scratch)
    f = _evaluate(prof, traffic, streams, captures, steps)
    verdict = "VALIDATED" if f.ok else "NOT VALIDATED"

    report = Path(args.report) if args.report else (
        Path.cwd() / f"validation_{cli}_{traffic.key}_{stamp}.md")
    _write_report(report, cli, verdict, f, steps, captures, streams, scratch, pane_id,
                  geometry)

    # Captures are kept when the run FAILED (they become the fixture for the fix) and ALSO
    # whenever the opt-in leak-candidate probes ran — there the captures ARE the deliverable:
    # they are the only way to state whether the CLI actually RENDERED the candidate shape, as
    # opposed to the harness merely having asked it to.
    if (not f.ok or args.exercise_leak_candidates or args.save_captures) and not args.keep:
        fixture = report.with_name(f"captures_{cli}_{traffic.key}_{stamp}.txt")
        fixture.write_text(
            "\n".join(f"### capture {i} (step={c.step})\n{c.screen}"
                      for i, c in enumerate(captures, 1)), encoding="utf-8")
        _log(f"captures saved: {fixture}")
        # …and the machine-readable twin, which `--replay` reads back. The .txt above is for a
        # human diagnosing a leak; the .json is what makes the exact screens that leaked
        # re-runnable against a candidate fix.
        replayable = report.with_name(f"captures_{cli}_{traffic.key}_{stamp}.json")
        replayable.write_text(json.dumps({
            "cli": cli, "traffic": traffic.key, "pane_id": pane_id, "geometry": geometry,
            "steps": steps,
            "captures": [{"step": c.step, "at": c.at, "screen": c.screen} for c in captures],
        }), encoding="utf-8")
        _log(f"replayable captures saved: {replayable}")

    if not args.keep:
        shutil.rmtree(workdir, ignore_errors=True)
        _log(f"throwaway workspace removed: {workdir}")

    print()
    for name, passed, detail in f.checks:
        print(f"  [{'PASS' if passed else 'FAIL'}] {name} — {detail}")
    print(f"\n=== {cli} [{traffic.key}]: {verdict} ===")
    return 0 if f.ok else 1


if __name__ == "__main__":
    sys.exit(main())
