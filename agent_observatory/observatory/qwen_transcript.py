"""Parse Qwen Code's rendered terminal into clean user/assistant turns.

Qwen owns a full-screen TUI. This module deliberately reads only terminal text; it never reads
Qwen's private ``~/.qwen`` files and performs no I/O. The output is the shared marker-line format
used by the Live Conversation view and ``chat_history.store``::

    ❯ user
    hi

    ● assistant
    Hi! How can I help?

The final visible assistant turn is emitted only after Qwen's ``YOLO mode`` idle footer has
returned. ``Type your message`` is not a completion signal: Qwen repaints it while a turn is still
busy. An older assistant followed by another submitted user turn is also complete.
"""
from __future__ import annotations

import os
import re
from typing import List

from . import screen_dewrap

_USER_RE = re.compile(r"^[>❯]\s+(\S.*)$")
_ASSISTANT_RE = re.compile(r"^[✦✧◆]\s*(.*)$")
_READY_RE = re.compile(r"\bType your message(?:\s+or\s+@path/to/file)?\b", re.IGNORECASE)
_IDLE_RE = re.compile(r"^YOLO mode\b", re.IGNORECASE)
_THOUGHT_RE = re.compile(r"^(?:Thought for|Thinking for)\b", re.IGNORECASE)
_CONTEXT_RE = re.compile(r"\b\d+(?:\.\d+)?%\s+context used\b", re.IGNORECASE)
_WORKSPACE_RE = re.compile(r"^➜\s+\S+")
_VERSION_RE = re.compile(r"Qwen Code\s*\(v?\d", re.IGNORECASE)
_PROVIDER_RE = re.compile(r"^(?:Standard API Key|Coding Plan|Token Plan)\s*\|", re.IGNORECASE)
_TIP_RE = re.compile(r"^(?:Tips?:|\?\s+for shortcuts\b)", re.IGNORECASE)
_NOTICE_RE = re.compile(
    # the leading `●` is qwen's notice column (the same one the feedback widget below uses)
    r"^[●○◍]?\s*(?:You are running Qwen Code|Successfully configured|Connect a Provider|"
    r"Terms of Services and Privacy Notice|Qwen Code update available|"
    r"The update will be installed after you exit)", re.IGNORECASE)
# qwen's SESSION-FEEDBACK widget, which it pops beside the reply once a session has done work:
#     ● How is Qwen doing this session? (optional)
#     1: Good 2: Bad 3: Fine 0: Dismiss
# Its `●` is qwen's NOTICE column, not its reply glyph (◆/✦/✧), so both rows fell through as
# continuation prose, glued onto whatever reply was open, and the store took the result as that
# turn GROWING — a second section holding the reply plus the survey (live pane 1572858559db,
# 01:28:23, AU rework #1 re-run). Both rules are shaped to the widget: the question is matched by
# its own words, and the option row must be ONLY `<n>: <word>` pairs, so prose that happens to
# contain a colon or a ratio is untouched.
_SURVEY_RE = re.compile(r"^[●○◍]?\s*How is Qwen doing this session\b", re.IGNORECASE)
_SURVEY_OPTIONS_RE = re.compile(r"^(?:\d{1,2}:\s*\w+\s*){3,}$")
_FOOTER_RE = re.compile(r"^YOLO mode\b|shift\s*\+\s*tab to cycle", re.IGNORECASE)
_BUSY_RE = re.compile(r"^(?:Enter to steer|Ctrl\+Q to queue)\b|esc to cancel", re.IGNORECASE)
_COMPOSER_RE = re.compile(r"^\*\s+")
_TOOL_RE = re.compile(r"^[✓✔⊶]\s+[A-Z]\w+(?:\s|$)")
# The same tool column, in its BLOCKED-on-the-user state: `?  AskUserQuestion Ask user 1 question ←`.
# Live 2026-07-20 run 5: this row was not recognised as a tool panel, so it never flushed the
# narration buffer and the whole dialog — its title, its question and its option rows ("Game style" /
# "Should I proceed with the Tkinter desktop version, or use Pygame instead?") — continued the
# assistant turn straight into chat.
#
# Kept SEPARATE from _TOOL_RE rather than folded into its glyph class, because `?` is the one glyph
# that is also ordinary punctuation. With the loose `\s+` the other (unambiguous) glyphs can afford,
# a reply line like "? Are you sure about that decision" matched and silently ate the turn — caught
# by the anti-over-reach test below, which is exactly what it is there for. qwen pads the glyph
# column to two spaces, so requiring that spacing separates the tool row from prose.
_ASK_RE = re.compile(r"^\?\s{2,}[A-Z]\w+(?:\s|$)")
# …and in its REJECTED state, where qwen swaps the glyph for an ASCII `x`, prints the raw ARGS JSON
# instead of the display form, and follows it with the reason:
#     x  WriteFile {"file_path":"/home/…/tiny_worm.py","content":"#!/usr/bin/env
#        File /home/…/tiny_worm.py has not been read in this session. Use the read_file tool first…
# Live pane f4fdee4c733e, strip row 980 (AU rework #1). Without this the 4 kB JSON blob and the
# error text are ordinary prose to the parser. Same discipline as _ASK_RE — `x` is also an ordinary
# word, so the rule demands qwen's exact glyph column AND the JSON args behind it.
_FAIL_RE = re.compile(r"^x\s{2,}[A-Z]\w+\s+\{\"")
# A leaked reasoning tag. MiniMax-M3 streams `</think>` as the first visible token of a reply, so
# qwen paints `◆ </think>` as its own frame (live pane 71d70b3a4e10, ring rows 11041+). It used to
# lose to the longest-frame rule; once a turn's blocks are CHAINED it would ride into the reply.
# A row that is nothing but the tag is never prose.
_THINK_TAG_RE = re.compile(r"^</?think(?:ing)?>$", re.IGNORECASE)
# qwen's own history-truncation notice, which it paints in the `>` USER column:
#     > The source trajectory was sliced at the final user turn and did not include a tool result
#       for this prior tool call
# Read as a user turn it SPLITS the answer that surrounds it into two pairs, so a turn's prose
# blocks land as two adjacent assistant sections (live pane 6dd04f4764bc, 03:55:29 + 03:55:39 —
# the shape AU pass 4 blocked on). Under SINGLE-SOURCE a parsed user row is only a turn boundary,
# which is exactly what makes a FALSE one damaging. Matched on its own words, so a person may
# still type a sentence about trajectories.
_TRAJECTORY_NOTICE_RE = re.compile(r"^[>❯]?\s*The source trajectory was sliced\b", re.IGNORECASE)
_BORDER_RE = re.compile(r"^[╭╮╰╯│┃├┤┬┴┼─━╌╍┄┅┈┉┊┋~\s]+$")
_LOGO_RE = re.compile(r"^[QWEN\s▄▀█╗║╚═]+$")
_ESC_RE = re.compile(r"\x1b\[[\d;?]*[A-Za-z]|\^\[\[[\d;]+[A-Za-z]")
# The pane's RIGHT EDGE, peeled off every row before anything else looks at it. qwen pads each row
# out to the terminal width and paints the box border `│` (or the block cursor `█░▒▓`) in the last
# column, so at 122x43 EVERY captured row can end in one — the prompt included. Left on, the border
# rides into the stored turn ("now delete snake_zq.py                    │") and into the tool
# target ("Read snake_zq.py                    │"), which is the whole of what qwen's live corpus
# (cli_corpus/qwen, 45 screens) got wrong: 9 polluted user blocks in 3 shapes, and every tool row
# duplicated three ways by its trailing artifact.
#
# The cursor blocks are stripped wherever they sit — nothing writes them mid-prose — while the box
# border needs TWO spaces in front of it, which is the padding that puts it at the pane edge. A
# markdown table row (`| a | b │`) has a single space and survives.
_SCROLLBAR_RE = re.compile(r"(?:\s*[█░▒▓]|\s{2,}[│┃])\s*$")
# ptyd's strip render removes the ESC byte but can leave the BODY of a terminal QUERY RESPONSE that
# Qwen's startup probes triggered: a DA reply ("[?1;2c"), private-mode/cursor reports ("[?…h/l"), and
# OSC color replies ("11;rgb:0b0b/0e0e/1414"). None are prose — strip these remnants from each line.
_ANSI_REMNANT_RE = re.compile(r"\[[\d;?]*[A-Za-z]|\d{1,3};rgb:[0-9a-fA-F/]+")
# …and the same storm can cut an SGR colour sequence so that its ESC+"[" head is gone and only the
# PARAMETER BODY survives at the head of the row: "58;74m────────…" (the row is qwen's separator,
# painted 38;2;139;58;74m). That fragment is not prose — but it is enough to stop _BORDER_RE from
# recognising the border, and the row then counts as the WIDEST PROSE LINE, which silently switches
# the shared de-wrap off (prose_w rises above the reply's own wrap column) and stores a SECOND,
# still-wrapped copy of the whole turn. Live: pane 9905c8d73f39, 23:52:49 + 23:52:58, one story
# twice (validation nro 5, run 2026-07-25_0006). Stripped BEFORE the de-wrap, indentation intact.
_SGR_REMNANT_RE = re.compile(r"^(\s*)(?:\d{1,3};)+\d{1,3}m")


def _strip_sgr_remnant(line: str) -> str:
    """Drop a decapitated SGR parameter body from the head of a row (indentation preserved)."""
    return _SGR_REMNANT_RE.sub(r"\1", str(line))


def has_ready_prompt(lines: List[str]) -> bool:
    """True when Qwen has finished the current turn and restored its idle footer."""
    return any(_IDLE_RE.match(str(line).strip()) for line in (lines or []))


def _is_chrome(text: str) -> bool:
    return bool(
        not text
        or _READY_RE.search(text)
        or _THOUGHT_RE.match(text)
        or _CONTEXT_RE.search(text)
        or _WORKSPACE_RE.match(text)
        or _VERSION_RE.search(text)
        or _PROVIDER_RE.match(text)
        or _TIP_RE.match(text)
        or _NOTICE_RE.match(text)
        or _SURVEY_RE.match(text)
        or _SURVEY_OPTIONS_RE.match(text)
        or _FOOTER_RE.search(text)
        or _BUSY_RE.search(text)
        or _COMPOSER_RE.match(text)
        or _THINK_TAG_RE.match(text)
        or _TRAJECTORY_NOTICE_RE.match(text)
        or _BORDER_RE.match(text)
        or _LOGO_RE.match(text)
        or text == "~"
    )


def _wrap_barrier(line: str) -> bool:
    """Chrome barrier for the shared screen de-wrap: anything qwen treats as chrome, plus the
    `> `/`❯ ` user marker — never merged into a wrapped prose line, never a full prose row."""
    s = line.strip()
    return _is_chrome(s) or bool(_USER_RE.match(s))


# A fenced code block INSIDE a reply is painted with qwen's numbered gutter, exactly like the
# inline preview under a WriteFile row:
#
#        1 python3 /home/user/agent_observatory_v1/sandbox/tiny_worm_turtle.py
#
# Live pane f4fdee4c733e stored that row as conversation prose (AU rework #1, chat line 221) — the
# goal forbids numbered code gutters in chat, and a code body belongs in code_history, not here.
#
# The rule is deliberately RUN-BASED, the discipline qwen_code_history had to learn: a row that is
# a number plus text is indistinguishable from prose ("1987 was the year the mill closed"), so a run
# may only START at 1 (with content) and continue at exactly the next number — a blank line, or any
# other row, ends it. A block whose first row scrolled away is therefore missed rather than a year
# being eaten: the safe direction.
_GUTTER_ROW_RE = re.compile(r"^\s{2,}(\d{1,4})(?:\s(.*))?$")


def _gutter_rows(lines: List[str]) -> set:
    """Indices of the rows that belong to a numbered code-gutter block."""
    out: set = set()
    expect = None
    for i, line in enumerate(lines):
        row = str(line).rstrip()
        m = _GUTTER_ROW_RE.match(row) if row.strip() else None
        if m is None:
            expect = None
            continue
        number, body = int(m.group(1)), (m.group(2) or "")
        if number == 1 and body.strip():
            out.add(i)
            expect = 2
        elif expect is not None and number == expect:
            out.add(i)                       # (a bare number is a BLANK source line in the block)
            expect = number + 1
        else:
            expect = None
    return out


#: The rolled-out recovery only speaks when the window holds a substantial body — the same
#: 200-char verbatim bar the store's overlap-merge needs to chain it onto the stored turn.
_RECOVERY_MIN = 200
#: …and it must not speak for qwen's STARTUP BANNER, the one other screen with no role marker on
#: it: its ASCII-art logo and boxed header rows mix block/box glyphs with text, so neither
#: ``_LOGO_RE`` (pure logo) nor ``_BORDER_RE`` (pure border) claims them. Live: a fresh pane
#: archived 567 chars of banner as an assistant turn the moment the recovery lane opened. Applied
#: ONLY in the marker-less recovery — a normal parse still sees every table the model draws.
_BANNER_ROW_RE = re.compile(r"[▄▀█╗║╚═┌┐└┘├┤┬┴┼│─━]")


#: Markdown markers qwen streams LITERALLY and then re-renders away once the span closes, so two
#: renders of one row/block differ by these alone. Live: `*The job is simple` -> `The job is
#: simple` (a story line) and ``Created `/home/…/sandbox`` -> `Created /home/…/sandbox/x.py`
#: (a torn worm-game reply, pane 6dd04f4764bc 03:52:13, where the stray backtick was the only
#: thing keeping the torn render out of its own chain).
_MD_MARKERS = "*`_"


def _row_key(row: str) -> str:
    """Row identity for the frame merge — emphasis/code markers are not part of the text."""
    out = row.strip()
    for ch in _MD_MARKERS:
        out = out.replace(ch, "")
    return out


def _merge_frame(body: List[str], frame: List[str]) -> None:
    """Merge one repaint FRAME onto the turn's body by OVERLAP (in place).

    While a long reply streams, qwen repaints only the VISIBLE TAIL, and those frames carry no
    ``◆`` marker — so appending them blindly stored the ending over and over (live pane
    a3dcfbb74fd8: one section held its last paragraphs 14x, AU rework #2). A frame is a RE-RENDER:
    whatever the body already ends with is the same text, so only the rows past the overlap are
    new. A frame with no overlap at all (the window jumped) still appends — losing text is worse
    than a seam. Rows are compared whole, so a refrain the model genuinely wrote twice INSIDE one
    frame is untouched."""
    lead = 0
    while lead < len(frame) and not frame[lead].strip():
        lead += 1                         # the chrome block leaves blanks at the frame's head
    core = frame[lead:]
    while core and not core[-1].strip():
        core.pop()
    if not core:
        return
    if not body:
        body.extend(core)
        return
    for k in range(min(len(body), len(core)), 0, -1):
        if any(_row_key(body[-k + i]) != _row_key(core[i]) for i in range(k - 1)):
            continue
        # The LAST overlapping row may still have been GROWING when the earlier frame was
        # captured: qwen streams inside a line, so the stored row is a prefix of this frame's
        # (live: `…Someone has to keep it. The town` -> `…The town will forget otherwise.`).
        # Accept that as the same row and take the longer render.
        old, new = _row_key(body[-1]), _row_key(core[k - 1])
        if old == new or (len(old) >= 8 and new.startswith(old)):
            body[-1] = core[k - 1]
            body.extend(core[k:])
            return
    # A BACKWARD re-render: qwen repainted a window that sits INSIDE what the body already holds
    # (the ring slides both ways during a long stream). Its rows are not new — appending them
    # duplicated whole passages of a 25 k-char story (live pane 9fd228e3446a, 15 repeated lines).
    # A BACKWARD re-render: qwen repaints a window that sits INSIDE what the body already holds
    # (the ring slides both ways during a long stream). Its rows are not new — appending them
    # duplicated whole passages of a 25 k-char story (live pane 9fd228e3446a, 15 repeated lines).
    # The frame must match a run the body already carries END TO END; the boundary row may still
    # have been growing in either render, which is the only tolerance allowed (a looser rule that
    # accepted ANY 2-row head match blew the same story up to 449 k chars — the safe direction is
    # to append and let a duplicate stand out, never to guess).
    body_keys = [_row_key(r) for r in body]
    core_keys = [_row_key(r) for r in core]
    n = len(core_keys)
    for start in range(len(body_keys) - n, -1, -1):
        if body_keys[start:start + n - 1] != core_keys[:n - 1]:
            continue
        held, shown = body_keys[start + n - 1], core_keys[-1]
        if held == shown or held.startswith(shown):
            return                        # the window's last row was still being painted
        if shown.startswith(held):
            body[start + n - 1] = core[-1]   # …or it grew past what the body holds
            return
    if lead and body[-1].strip():
        body.append("")                   # nothing overlapped: this is new text after a blank line
    body.extend(core)


def _ws(text: str) -> str:
    return " ".join(text.split())


def _chain_key(body: List[str]) -> str:
    """Identity for a prose block's growth chain: whitespace-folded and marker-insensitive (the
    same reason ``_row_key`` ignores them)."""
    out = _ws("\n".join(body).strip())
    for ch in _MD_MARKERS:
        out = out.replace(ch, "")
    return out


def _same_chain(stored: str, candidate: str) -> bool:
    """True when two orphan renders are the SAME turn: one extends the other, or they share a
    long verbatim head. A streaming turn's frames share thousands of chars of head; two different
    replies share a handful — 200 is the same verbatim bar the store's overlap-merge uses."""
    if not stored or not candidate:
        return False
    if stored == candidate or stored.startswith(candidate) or candidate.startswith(stored):
        return True
    return len(os.path.commonprefix([stored, candidate])) >= 200


def _collapse_chains(bodies: List[List[str]]) -> List[List[str]]:
    """Collapse renders of the SAME prose block to that block's longest one, keeping order.

    A streaming block arrives many times over (growth frames, repaints); two different blocks of
    one answer do not chain. Used by both lanes — the paired replies of a user turn and the
    orphans of a rolled-out window."""
    chains: List[List[str]] = []
    for body in bodies:
        key = _chain_key(body)
        if not key:
            continue
        for i, seen in enumerate(chains):
            seen_key = _chain_key(seen)
            if not _same_chain(seen_key, key):
                continue
            if len(key) > len(seen_key):
                chains[i] = body           # the same block further along — take the longer
            break
        else:
            chains.append(body)
    return chains


def _reply_chain(replies: List[List[str]]) -> List[str]:
    """ONE user invocation, ONE reply. qwen answers a turn in several prose blocks — it narrates,
    runs its tools, then summarises — and the dedicated tool panel between them ends each block.
    Persisting them separately produced TWO ADJACENT assistant sections for one user turn (live
    pane 71d70b3a4e10, 03:23:09 + 03:23:18: 6 user vs 7 assistant), which is not the linear
    conversation the card requires. The blocks of one turn are joined, in order, blank-line
    separated; the tool rows themselves never enter chat (the tool store owns them)."""
    out: List[str] = []
    for body in _collapse_chains(replies):
        while body and not body[-1].strip():
            body = body[:-1]
        if not body:
            continue
        if out:
            out.append("")
        out.extend(body)
    return out


def _same_turn(stored: List[str], candidate: List[str]) -> bool:
    """True when ``candidate`` is another RENDER of the turn ``stored`` already holds.

    Qwen repaints a streaming reply many times, so the later frame GROWS the earlier one — a
    prefix relation (either way; a torn frame can arrive short). A body that is neither empty nor
    prefix-compatible is a different reply and therefore a different turn, even when the user text
    is byte-identical (`hi` sent twice)."""
    a = "\n".join(stored).strip()
    b = "\n".join(candidate).strip()
    if not a or not b:
        return True
    if a.startswith(b) or b.startswith(a):
        return True
    # A TORN render diverges from the completed one mid-line (the frame was captured while the
    # row was being painted), so no strict prefix relation survives — but a long shared head at
    # the same position can only be that turn (claude's `_text_compatible` shape, proportional
    # here because a qwen frame can be short). Genuinely different replies to the same prompt —
    # the `hi` x2 pin's "you today?" vs "you working on?" — share a handful of chars at most.
    common = len(os.path.commonprefix([a, b]))
    return common >= 12 and common >= 0.4 * min(len(a), len(b))


#: Whether this parser can EMIT tool rows at all — part of the common parser contract.
#: `include_tools=False` is satisfied by construction here: no tool row is ever produced,
#: in either mode. Declaring it is the difference between "excluded because you asked" and
#: "excluded because this parser cannot produce them", which a silent `del include_tools`
#: could not express — a caller passing False got the right answer for a reason it could
#: not see, and a caller passing True got a wrong one with no signal at all.
EMITS_TOOL_ROWS = False


def _parse_capture(lines: List[str], include_tools: bool = True) -> List[str]:
    """Return completed Qwen terminal turns in the common marker-line format.

    Qwen's thinking/status lines are terminal chrome, not tool results, so they stay hidden in
    both modes. ``include_tools`` is accepted for the common parser contract and leaves room for
    stable Qwen tool rendering once captured fixtures prove its exact format.
    """
    # include_tools is accepted for the common contract and deliberately not branched on:
    # see EMITS_TOOL_ROWS. False is honoured by construction; True cannot be honoured, and
    # tests/test_include_tools_contract.py holds both halves of that to the declaration.
    del include_tools
    lines = [_strip_sgr_remnant(line) for line in (lines or [])]   # a headless colour code is chrome
    lines = screen_dewrap.dewrap(lines, _wrap_barrier)   # rejoin pyte char-wraps before chrome filtering
    def _clean(line: str) -> str:
        s = _SCROLLBAR_RE.sub("", _ANSI_REMNANT_RE.sub("", _ESC_RE.sub("", str(line).rstrip()))).strip()
        # A terminal query-response storm ("[?1;2c11;rgb:…" repeated) can leave a bare numeric tail
        # after the known remnants are stripped (the last color code was cut off at the capture
        # width). If the ORIGINAL line carried those markers and only a tiny numeric residue (or the
        # input marker) survives, it is not prose — drop it. A genuine "> 11" with no remnant markers
        # in the source is untouched.
        if ("rgb:" in line or "[?" in line) and re.fullmatch(r"[>❯]?\s*\d{0,3}", s or ""):
            return ""
        return s

    raw = [_clean(line) for line in (lines or [])]
    gutters = _gutter_rows(lines)     # index-aligned with `raw`: a code block is never chat prose
    turns: List[tuple[str, List[str], bool]] = []
    # ROLLED-OUT RECOVERY (AU rework #3): once a streamed reply has pushed 2 MB through the ring,
    # its own `◆` marker is gone and the window holds nothing but repaint frames of the reply's
    # tail. With no marker there is nothing to attribute prose to, so the rest of the turn was
    # lost. When the window holds NO role marker AT ALL, the prose it holds can only be the open
    # reply: start an implicit assistant block so the store's overlap-merge can chain the tail
    # onto the body it already has. Guarded twice — the no-marker-anywhere condition (a normal
    # window always has one), and the ``_RECOVERY_MIN`` floor below, which is also the verbatim
    # chain the merge needs.
    saw_marker = any(_USER_RE.match(t) or _ASSISTANT_RE.match(t) for t in raw if t)
    role = None if saw_marker else "assistant"
    buf: List[str] = []
    # The rows of the CURRENT screen frame. qwen repaints the visible tail of a streaming reply
    # without re-drawing its `◆` marker, so those rows are a RE-RENDER of the open turn, not new
    # text — they are merged onto the body by overlap when the frame ends (`_merge_frame`).
    frame: List[str] = []
    last_user_text = ""
    # True while the rows being read belong to an open tool panel (set by a tool/ask row,
    # cleared by the next real role marker or the idle footer).
    in_tool_panel = False

    def seal() -> None:
        """End the current screen frame: merge its rows onto the open turn's body."""
        nonlocal frame
        if frame:
            _merge_frame(buf, frame)
            frame = []

    def flush(*, complete: bool = True) -> None:
        nonlocal role, buf
        seal()
        while buf and not buf[-1].strip():
            buf.pop()
        if role and buf:
            turns.append((role, list(buf), complete))
        role = None
        buf = []

    for idx, text in enumerate(raw):
        if not saw_marker and text and _BANNER_ROW_RE.search(text):
            continue                      # startup banner: never the recovery lane's prose
        if not text or idx in gutters:
            # A dropped gutter row leaves the blank rows that framed it, so a blank only ever
            # separates paragraphs once — the block's removal must not show as a widening gap.
            if role and (frame or buf) and (frame[-1].strip() if frame else buf[-1].strip()):
                frame.append("")
            continue
        # The composer row ENDS a screen frame — everything painted after it is the next render.
        if _READY_RE.search(text) or _COMPOSER_RE.match(text):
            seal()
            continue
        # The input placeholder is repainted during a busy turn. Only the idle footer proves the
        # assistant frame immediately before it is complete.
        if _IDLE_RE.match(text):
            if role == "assistant":
                flush(complete=True)
            in_tool_panel = False
            continue
        if _TOOL_RE.match(text) or _ASK_RE.match(text) or _FAIL_RE.match(text):
            # Everything until the next explicit role marker belongs to the tool panel (including
            # unnumbered file bodies); never let it continue an earlier narration block.
            flush(complete=False)
            in_tool_panel = True
            continue
        if _is_chrome(text):
            continue

        user = _USER_RE.match(text)
        if user:
            submitted = user.group(1).strip()
            # The live empty prompt can carry a cursor or placeholder; never make it a turn.
            if _READY_RE.search(submitted):
                continue
            # An AskUserQuestion menu draws its options with the SAME `❯` glyph a submitted user
            # turn wears, so the highlighted option became a chat entry attributed to the user —
            # chat_history claiming they typed "1. Tkinter desktop (Recommended)" when they never
            # typed anything (live 2026-07-20 run 5, archived as a real user turn).
            #
            # Requires BOTH signals: we are inside a tool panel AND the text has the numbered
            # option shape. Either alone would be an over-reach — a user may legitimately type
            # "1. do the thing", and a real reply to a question is a genuine turn — but a numbered
            # option sitting inside an open dialog block is the menu, not a person.
            if in_tool_panel and re.match(r"^\d+\.\s+\S", submitted):
                continue
            # The strip ring repeats the same submitted user line on every repaint. Only a
            # different later submission proves the preceding assistant completed.
            later_turn = bool(last_user_text and submitted != last_user_text)
            flush(complete=(role != "assistant" or later_turn))
            last_user_text = submitted
            role, buf = "user", [submitted]
            in_tool_panel = False
            continue

        assistant = _ASSISTANT_RE.match(text)
        if assistant:
            # Qwen starts every streamed repaint with another assistant glyph. The new marker
            # supersedes the incomplete frame; it does not prove that frame completed.
            flush(complete=False)
            in_tool_panel = False
            role = "assistant"
            first = assistant.group(1).strip()
            buf = [first] if first and not _THINK_TAG_RE.match(first) else []
            continue

        # Only collect plain continuation prose after a proven role marker. Unknown preamble,
        # model metadata, and tool panels before the first marker are ignored. Prose lands in the
        # FRAME; `seal()` merges it onto the body when the frame ends.
        if role:
            frame.append(text)

    # A user submission is useful immediately. An assistant still open at the end of the strip is
    # streaming and must not reach persistent history.
    flush(complete=(role != "assistant"))

    # Qwen redraws the WHOLE conversation on every frame, so the scrollback holds each turn many times
    # (here one message appeared ~60x). Pair each user turn with the assistant reply that follows, then
    # collapse the repaints exactly like the Antigravity reader: dedupe by user text keeping the LONGEST
    # reply (the completed render), drop width-truncations (a user text that is a strict prefix of a
    # longer kept one — only the first wrapped line carries the marker), and drop reply-less typed
    # prefixes except the final (in-progress) one. Best-effort; chat-history is the durable record.
    pairs: List[tuple[str, List[List[str]]]] = []
    orphan_replies: List[List[str]] = []
    cur_user = None
    cur_replies: List[List[str]] = []
    for turn_role, body, complete in turns:
        if turn_role == "user":
            if cur_user is not None:
                pairs.append((cur_user, cur_replies))
            cur_user = (body[0] if body else "").strip()
            cur_replies = []
        elif turn_role == "assistant" and cur_user is not None:
            # STREAMING TURNS REACH THE STORE (validation nro 5, AU rework #3). Waiting for the
            # idle footer meant a long reply was only ever offered to chat_history at the END —
            # and by then ptyd's 2 MB ring had rolled past the reply's own `◆` marker, so the
            # turn was NEVER stored (live: three consecutive panes, ~20 k-char stories, strips
            # holding 22-32 k repaint rows and zero role markers). qwen's store is the
            # replace-on-grow + overlap-merge lane now (chat_history/cli/qwen_store.py), the same
            # flip validation nro 1 made for claude and nro 4 for codex: every sweep offers the
            # turn further along, the store grows ONE section, and the completion is simply the
            # last growth. `complete` stays on the turn record — the pairing below still prefers
            # the longest render.
            cur_replies.append(body)
        elif turn_role == "assistant":
            # On a repaint-heavy long turn the bounded strip can roll the submitted user marker
            # out before the reply is captured. User messages are logged by the send path;
            # preserve the reply instead of losing the turn.
            orphan_replies.append(body)
    if cur_user is not None:
        pairs.append((cur_user, cur_replies))

    # Collapse the repaints POSITIONALLY, never by user text alone. The same text sent TWICE is two
    # genuine turns with two different replies (the card's `hi` x2 pin) — keying a dict on the user
    # text made the second submission overwrite the first and DROPPED its reply (live: pane
    # 9905c8d73f39, 23:47 "you today?" / 23:49 "you working on?" — the .md held 2 user sections and
    # ONE assistant section). A REPAINT of one turn is the adjacent pair whose reply is TEXT-
    # COMPATIBLE with what we already have (equal, a growing prefix, or not rendered yet); anything
    # else starts a new turn. Same rule the store's 3b guard uses: longer is not newer.
    groups: List[List] = []          # [user_text, reply_body]
    for user_text, replies in pairs:
        if not user_text:
            continue
        # The stripped PTY ring contains every Qwen repaint, so a streamed block appears as many
        # growing frames — each block collapses to its longest render, and the turn's blocks are
        # then CHAINED into the one reply that user invocation got.
        reply = _reply_chain(replies)
        if groups and groups[-1][0] == user_text and _same_turn(groups[-1][1], reply):
            if len("\n".join(reply)) > len("\n".join(groups[-1][1])):
                groups[-1][1] = reply       # the completed render of the turn already open
        else:
            groups.append([user_text, reply])

    keys = [user_text for user_text, _ in groups]

    def _is_truncation(x: str) -> bool:
        # Only a WRAPPED message's first line gets truncated, and that line is long (~terminal width).
        # A short message ("hi") is never a wrap-truncation — it must not be absorbed just because a
        # longer message ("hi again") happens to start with it. Require a wrap-width-ish length.
        if len(x) < 40:
            return False
        return any(k != x and k.startswith(x) for k in keys)

    kept = [(u, reply) for u, reply in groups if not _is_truncation(u)]
    out: List[str] = []
    for i, (user_text, reply) in enumerate(kept):
        if not reply and i != len(kept) - 1:
            continue
        out.extend(["❯ user", user_text, ""])
        if reply:
            out.append("● assistant")
            out.extend(reply)
            out.append("")
    emitted_replies = ["\n".join(reply).strip() for _, reply in kept if reply]
    # Orphans arrive as the SAME turn many times over — a streaming reply's growth frames all
    # land here once its user marker has rolled out (live pane 77d42e570dbc: 194 frames from
    # 10 k to 28 k chars). Collapse each containment chain to its LONGEST member: keeping the
    # first would freeze the turn at the fragment that happened to be captured first (the live
    # failure: a 31-char head stored while the finished 28 k story was skipped as "contained").
    orphan_replies = _collapse_chains(orphan_replies)
    for reply in orphan_replies:
        body = "\n".join(reply).strip()
        if not saw_marker and len(body) < _RECOVERY_MIN:
            continue          # a marker-less window with only a scrap of prose proves nothing
        # An orphan is a completed reply whose user marker rolled out of the window — worth
        # keeping. But it is often ANOTHER RENDER of a turn already emitted (a re-wrap, a torn
        # earlier frame, a tail that grew), and exact-matching missed every one of those: the
        # corrupt 23,812-char re-render of the story came out as an extra block beside the clean
        # one (AU rework #2, live pane a3dcfbb74fd8). Containment either way — whitespace-folded —
        # is the same turn; genuinely different text still lands.
        if not body:
            continue
        folded = _ws(body)
        if any(folded in _ws(seen) or _ws(seen) in folded for seen in emitted_replies):
            continue
        out.append("● assistant")
        out.extend(reply)
        out.append("")
        emitted_replies.append(body)
    return out


def _repaint_frames(lines: List[str]) -> List[List[str]]:
    """Split a stripped ring into Qwen's successively painted screen snapshots.

    Qwen redraws the complete visible canvas for every spinner tick.  A ``strip`` capture therefore
    contains screen history, not conversation history.  The idle footer and the busy-only
    interrupt/steer footer are the measured ends of those snapshots.
    """
    frames: List[List[str]] = []
    current: List[str] = []
    for raw in lines or []:
        current.append(raw)
        text = _ESC_RE.sub("", _strip_sgr_remnant(str(raw))).strip()
        if _IDLE_RE.match(text) or _BUSY_RE.search(text):
            frames.append(current)
            current = []
    if current:
        frames.append(current)
    return frames


def _repaint_snapshots(lines: List[str]) -> List[List[str]]:
    """Group footer-delimited paints into whole-canvas snapshots.

    A long answer also repaints marker-less tail windows.  Those are incremental pieces of the
    current snapshot and must stay together for ``_merge_frame``.  Only a newly repainted role
    glyph proves Qwen has started drawing the whole conversation again.
    """
    snapshots: List[List[str]] = []
    current: List[str] = []
    for frame in _repaint_frames(lines):
        has_role = False
        for raw in frame:
            text = _ESC_RE.sub("", _strip_sgr_remnant(str(raw))).strip()
            if _USER_RE.match(text) or _ASSISTANT_RE.match(text):
                has_role = True
                break
        if has_role and current:
            snapshots.append(current)
            current = []
        current.extend(frame)
    if current:
        snapshots.append(current)
    return snapshots


def _marker_turns(lines: List[str]) -> List[tuple[str, List[str]]]:
    """Return marker/body turns from this module's own normalized output."""
    turns: List[tuple[str, List[str]]] = []
    marker: str | None = None
    body: List[str] = []
    for line in lines:
        if line in ("❯ user", "● assistant"):
            if marker is not None:
                turns.append((marker, body))
            marker, body = line, []
        elif marker is not None and line:
            body.append(line)
    if marker is not None:
        turns.append((marker, body))
    return turns


def _snapshot_prefix_compatible(
        older: List[tuple[str, List[str]]], newer: List[tuple[str, List[str]]]) -> bool:
    """True when ``older`` is the same snapshot, possibly before newer turns appeared."""
    if len(older) > len(newer):
        return False
    for (old_role, old_body), (new_role, new_body) in zip(older, newer):
        if old_role != new_role:
            return False
        if old_role == "❯ user":
            if old_body != new_body:
                return False
        elif not _same_turn(old_body, new_body):
            return False
    return True


def parse(lines: List[str], include_tools: bool = True) -> List[str]:
    """Return the latest Qwen canvas without archiving its repaint history.

    The fallback deliberately reads ptyd's stripped ring so a long reply can still be recovered
    after its role glyph rolls off the visible screen.  That ring also holds every whole-canvas
    repaint.  Parsing the complete ring made each repaint look like a fresh invocation (live: two
    turns became 158 user and 158 assistant candidates).  Reduce compatible snapshots first, then
    run the established turn parser over only the representatives.  Incompatible same-prompt
    replies remain separate, preserving the parser's refusal to guess that two genuinely different
    answers were one invocation.
    """
    source = list(lines or [])
    frames = _repaint_snapshots(source)
    if len(frames) <= 1:
        return _parse_capture(source, include_tools=include_tools)

    representatives: List[tuple[List[str], List[str], List[tuple[str, List[str]]]]] = []
    for frame in frames:
        parsed = _parse_capture(frame, include_tools=include_tools)
        if not parsed:
            continue
        turns = _marker_turns(parsed)
        if not turns:
            continue
        if representatives:
            old_frame, old_parsed, old_turns = representatives[-1]
            if _snapshot_prefix_compatible(old_turns, turns):
                # A later snapshot either grew a reply or gained another real turn.  Keep one
                # screen, choosing the richer compatible rendering so a torn/shrunk repaint cannot
                # regress a durable assistant section.
                if len(turns) > len(old_turns) or sum(map(len, parsed)) >= sum(map(len, old_parsed)):
                    representatives[-1] = (frame, parsed, turns)
                continue
            if _snapshot_prefix_compatible(turns, old_turns):
                # Same snapshot, temporarily painted shorter: the prior complete rendering wins.
                continue
        representatives.append((frame, parsed, turns))

    if not representatives:
        return []
    reduced: List[str] = []
    for frame, _parsed, _turns in representatives:
        reduced.extend(frame)
    return _parse_capture(reduced, include_tools=include_tools)
