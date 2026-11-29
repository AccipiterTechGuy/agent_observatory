"""Parse Antigravity CLI's rendered terminal into completed conversation turns.

Antigravity 1.0.x uses a full-screen TUI and does not expose a transcript source used by
Observatory. This pure parser reads terminal text only and emits the shared marker-line format:

    ❯ user
    hi

    ● assistant
    Hello! How can I help?

The latest assistant reply is emitted only after the idle ``? for shortcuts`` footer returns.
A later submitted user turn also proves the preceding assistant reply completed. A ``> `` row
still inside the live input box (a border row follows it) is text being typed — never a turn.
"""
from __future__ import annotations

import re
from typing import List

from . import screen_dewrap, terminal_protocol

_USER_RE = re.compile(r"^>\s+(\S.*)$")
# The idle footer's "? for shortcuts" half — no trailing \b: the status-bar repaint GLUES the
# model name straight on ("? for shortcutsGemini 3.1 Pro · high") and a boundary after
# "shortcuts" then never matches (live 2026-07-23: ready stayed False, the reply was dropped).
_READY_RE = re.compile(r"^\?\s+for shortcuts", re.IGNORECASE)
# Antigravity 1.0.10's busy spinner is "Running..." (older builds said Generating/Working). The
# spinner animates char-by-char, and a strip of the repainting screen catches it MID-OVERWRITE, so
# the scrollback is littered with truncated fragments ("Run", "Runni", "ing...", "ng", a leading
# braille glyph, etc.). None of these are prose. _is_spinner_fragment below catches a standalone
# line that is a prefix OR suffix fragment of a known busy word (optionally a braille prefix + dots).
# NOTE: a bare busy-word SEARCH is NOT a chrome rule — it used to eat any reply row containing
# "running"/"working" mid-sentence (live 2026-07-23: the story paragraph "The climate models were
# running perfectly" vanished, and the hole it left made a story "> " line look like a turn).
# "esc to cancel" is handled by the glue peel in _clean, standalone spinner words by the fragment
# rule — so there is deliberately no _BUSY_RE entry in _is_chrome.
# A line that is ONLY braille spinner glyphs (+ spaces) is an animation frame, never prose.
_BRAILLE_ONLY_RE = re.compile(r"^[⠀-⣿\s]+$")
_BRAILLE_PREFIX_RE = re.compile(r"^[⠀-⣿]+\s*")
_TRAILING_DOTS_RE = re.compile(r"[.…]+$")
_BUSY_WORDS = ("running", "generating", "working", "loading", "thinking")
# Mid-paint RESIDUE rows: the spinner / thought block is painted char-by-char and the scrollback
# freezes partial rows — a dots-only row (".."), a bare thought-meta tail ("for 4s, 282 tokens" —
# the "▸ Thought" half was overwritten before the capture), and short lowercase-stub + Title-Case
# fragments of the summary title ("ng Too", "g Tool" of "Prioritizing Tool Usage").
_DOTS_ONLY_RE = re.compile(r"^[.…\s]+$")
_THOUGHT_META_RE = re.compile(
    r"^(?:▸\s*)?(?:Thought\s+)?for\s+\d+(?:\.\d+)?s,\s*[\d,]+\s*tokens\b", re.IGNORECASE)
_TITLE_STUB_RE = re.compile(r"^[a-z]{1,4}(?:\s+[A-Z][A-Za-z]+){1,2}\.?$")


def _is_spinner_fragment(text: str) -> bool:
    """A standalone line that is a (possibly truncated) busy-word spinner frame, not prose."""
    s = _BRAILLE_PREFIX_RE.sub("", text).strip()
    s = _TRAILING_DOTS_RE.sub("", s).strip().lower()
    if not s or len(s) > len("generating"):
        return False
    # Real prose ("Running the test", "Working on it") keeps more words, so `s` would not be a bare
    # fragment of a single busy word. A standalone fragment ("run", "ing", "ng") is noise. The word
    # is painted char-by-char and the scrollback freezes MID-word pieces too ("nerati" of
    # "generating", "in" of "working"), so an interior substring (2+ chars) also matches.
    if any(w.startswith(s) or w.endswith(s) for w in _BUSY_WORDS):
        return True
    return len(s) >= 2 and any(s in w for w in _BUSY_WORDS)


def _is_thought_summary_title(text: str) -> bool:
    """True for a short Title-Case thought-summary label (not a sentence of prose). The animated
    label carries growing dots ("Prioritizing Tool Usage...") — those de-dot to the label. A
    one-word interjection ("Wait...") or a question is never a label."""
    s = text.strip()
    s = re.sub(r"\s*\(\d+(?:\.\d+)?[smh]\)$", "", s)   # live repaints add a run duration: "(10s)"
    if not s or len(s) > 60:
        return False
    if re.search(r"[.!?]$", s):
        if re.search(r"[!?]$", s):
            return False
        s = _TRAILING_DOTS_RE.sub("", s).strip()
    # A label is MULTI-WORD Title Case ("Prioritizing Tool Usage"); a one-word row ("Hello",
    # "Wait") is the reply itself, never a label (live 2026-07-23: the greeting vanished when
    # a single-word match was enough).
    if len(s.split()) < 2:
        return False
    return bool(_THOUGHT_TITLE_RE.match(s))


def _strip_leading_thought_chrome(buf: List[str]) -> List[str]:
    """Drop leading thought-summary chrome from an unclosed thought buffer.

    When a ▸ Thought block is closed by a ● tool, the whole buffer is discarded. When it is NOT
    (antigravity paints the long answer directly under the thought header), the buffer becomes the
    reply — but the first row is still the summary label ("Prioritizing Tool Usage") and sometimes
    a Sources block. Strip leading Sources:/chevron rows and at most ONE MULTI-WORD Title-Case
    label; a one-word row ("Hello") is the greeting itself, never a label (live 2026-07-23: the
    greeting vanished from the stored reply). The prose after the label is the reply.
    """
    i = 0
    n = len(buf)
    title_stripped = False
    while i < n:
        t = buf[i].strip()
        if _SOURCES_RE.match(t) or _CHEVRON_META_RE.match(t):
            i += 1
            continue
        if not title_stripped and len(t.split()) > 1 and _is_thought_summary_title(t):
            title_stripped = True
            i += 1
            continue
        break
    return buf[i:]


_VERSION_RE = re.compile(r"Antigravity CLI\s+\d", re.IGNORECASE)
_WELCOME_RE = re.compile(r"^Welcome to the Antigravity CLI\b", re.IGNORECASE)
_ACCOUNT_RE = re.compile(r"Antigravity (?:Starter )?Quota|\S+@\S+", re.IGNORECASE)
_MODEL_RE = re.compile(r"\bGemini\s+\d", re.IGNORECASE)
_CWD_RE = re.compile(r"(?:^|\s)~/\S+")
# A tool-call row. Antigravity renders the EXPANDED form with a filled ● and the COLLAPSED form with
# a hollow ○ ("○ Read(/path) (ctrl+o to expand)", "○ Bash(git diff)", "○ Create(/file)"). The early
# parser only knew ●, so collapsed ○ rows leaked into the reply prose — catch BOTH circle glyphs.
_TOOL_RE = re.compile(r"^[●○◉◌◎]\s+\S")
# Antigravity's "/" command palette leaks when "/" is typed: each row is "/<command><gap><description>"
# — the gap a 2+-space/tab run, or (a collapsed capture drops the tab) an immediate Capital letter
# ("/forkCreate a branch…"). A user-pasted PATH ("/home/user/…/x.png …") is NOT a menu row: it has
# multiple "/" segments and no command→description gap, so a single slash-word + gap/Capital is safe.
_SLASH_MENU_RE = re.compile(r"^/[a-z][\w-]{1,40}(?:\s{2,}|(?=[A-Z]))\S")
# The "/" palette paints more chrome than the leading-slash rows while it is open (live
# 2026-07-23, /effort session): the scroll hint ("↓ 55 more"), and menu rows whose slash got
# painted over mid-strip — a bare lowercase command + 2+ spaces + Capitalized description
# ("effort  Set the reasoning effort", "gcloud-auth-verification   Guidelines …"), or a
# camelCase-glued stub followed by an all-lowercase sentence ("learClear conversation and start
# a new one" — "/clear" with "/c" overwritten). Prose continuations keep single spaces, and a
# real code/prose row never glues a lowercase stub onto a Capital and then continues in plain
# lowercase words (code carries parens/operators), so both shapes are safe to drop.
_SCROLL_HINT_RE = re.compile(r"^[↓↑]\s*\d+\s+more\b")
_BARE_MENU_ROW_RE = re.compile(r"^[a-z][\w-]{1,40}\s{2,}[A-Z]\S")
_GLUED_MENU_ROW_RE = re.compile(r"^[a-z]{2,}[A-Z][a-z]+(?:\s+[a-z][\w'-]*){3,}\.?$")
# The /effort slider widget: the track row, its "low …… high" label row, the two description
# rows, and the keybind hint — interface chrome, never reply prose.
_SLIDER_RE = re.compile(r"^◂[\s●◉○━─]*▸$")
_SLIDER_LABEL_RE = re.compile(r"^low\s{3,}high$")
_EFFORT_DESC_RE = re.compile(
    r"^(?:Deepest reasoning for complex problems|Faster responses, lighter reasoning)\b")
_KEYBOARD_HINT_RE = re.compile(r"^Keyboard:\s.*\benter Select\b")
# A bare "IO" row is the status bar's notification badge, left when a repaint glued it onto the
# idle footer ("? for shortcutsIO") and the glue peel cut it loose.
_STATUS_BADGE_RE = re.compile(r"^IO$")
# A standalone single-letter row is a char-paint crumb — the status bar or the next prompt froze
# mid-overwrite ("h" of "high", "C" peeled off "? for shortcutsCAn…", "f" of the menu footer).
# The de-wrap rejoins genuine wrapped one-letter orphans, so a lone letter is never settled prose.
_SINGLE_CHAR_RE = re.compile(r"^[A-Za-z]$")
# "(ctrl+o to expand)" marks a COLLAPSED tool/preview row — never prose (the leading glyph can be
# stripped by the capture, so match the hint itself too).
_CTRL_O_RE = re.compile(r"\(ctrl\+o to expand\)")
# Reasoning block: a "▸ Thought for 2s, 993 tokens" / "▸ Thought Process" header followed by a short
# thought SUMMARY ("Locating Game Implementation", "Prioritizing Tool Usage") rendered as indented
# prose. Neither is the reply — drop the header here; summary lines (between it and the next ● tool
# / > user) are dropped via the parse loop's `thinking` state. Anchored on the word Thought so a
# Sources citation ("▸ github.com") is NOT mistaken for a new reasoning block (that used to RESET
# the thought buffer mid-summary and lose the discard).
_THINKING_RE = re.compile(r"^▸\s+Thought\b", re.IGNORECASE)
# Any other ▸ row is meta chrome (source citations under a "Sources:" block, not prose).
_CHEVRON_META_RE = re.compile(r"^▸\s+")
_SOURCES_RE = re.compile(r"^Sources:\s*$", re.IGNORECASE)
# Thought SUMMARY title: short Title-Case label with no sentence punctuation
# ("Prioritizing Tool Usage", "Locating Game Implementation"). Real prose has lowercase interior
# words ("The dusty town…", "I have created…") so it does not match.
_THOUGHT_TITLE_RE = re.compile(
    r"^[A-Z][A-Za-z0-9'/-]*(?:\s+[A-Z][A-Za-z0-9'/-]*){0,5}$"
)
_TIP_RE = re.compile(r"^(?:└\s*)?Tip:\s", re.IGNORECASE)
_BORDER_RE = re.compile(r"^[─━╌╍┄┅┈┉┊┋\s]+$")
_LOGO_RE = re.compile(r"^[▄▀\s]+$")
# The idle footer variant on newer builds (bottom-right of the input box) — chrome, and an
# idle signal alongside "? for shortcuts".
_QUEUE_HINT_RE = re.compile(r"^Press up to edit queued messages\b", re.IGNORECASE)
# Account/plan row — usually glued to the status bar, but survives alone after the peel.
_PLAN_RE = re.compile(r"^\(Google AI \w+\)\s*$")
# The status bar repaints OVER content rows and ptyd's strip joins the redraws into one
# mega-row ("esc to cancelGemini 3.1 Pro · high● ListPermissions(…)", "? for shortcutsWhat").
# Dropping the whole row loses the content (story fragments vanished mid-reply, and glued ●
# tool rows never reached the tool extractor) — PEEL the trio wherever it appears and keep
# what remains (same pattern as kimi's glued-tip peel). An emptied row is chrome anyway.
_GLUED_STATUS_RE = re.compile(
    r"esc to cancel|Gemini\s+\d+(?:\.\d+)?\s+\w+\s*·\s*\w+|\?\s*for shortcuts", re.IGNORECASE)
# A line beginning with a braille spinner glyph (the FULL block U+2800-U+28FF — animated frames cycle
# through the low glyphs too, e.g. "⡿  Analyzing…") + space is an animation frame, not prose.
_SPINNER_RE = re.compile(r"^[⠀-⣿]\s+")
_ESC_RE = re.compile(r"\x1b\[[\d;?]*[A-Za-z]|\^\[\[[\d;]+[A-Za-z]")
_SCROLLBAR_RE = re.compile(r"(?:\s*[█░▒▓])\s*$")
# ptyd's strip render removes the ESC byte but can leave the BODY of a terminal QUERY RESPONSE that
# the CLI's startup probes triggered: a DA reply ("[?1;2c"), private-mode reports, and OSC color
# replies ("11;rgb:0b0b/0e0e/1414"). None are prose — strip these remnants (same fix as qwen).
_ANSI_REMNANT_RE = re.compile(r"\[[\d;?]*[A-Za-z]|\d{1,3};rgb:[0-9a-fA-F/]+|\d+;\d+u")
# Kitty keyboard-protocol remnants the strip leaves when the ESC byte is gone: "[>4;2m", "[=1;1u",
# and their mid-strip cut-downs ("[=", "[>4") — a bare "[=" was seen glued onto a reply row.
_KITTY_RE = re.compile(r"\[[>=][\d;]*[mu]?")
# A confirmation DIALOG (e.g. a trust/consent prompt) renders a navigation hint like
# "↑/↓ Navigate · enter Confirm". Match that hint by its STRUCTURE, not the bare "↑/↓" glyph — a real
# reply legitimately mentions arrow keys ("Use the ↑/↓ arrow keys to steer the snake"), so we anchor
# "↑/↓" to the start of a hint line and otherwise require the "Navigate · enter" / "· enter Confirm"
# shape.
_MENU_RE = re.compile(r"^↑/↓\s|Navigate\s*·\s*enter|·\s*enter\s+(?:Confirm|Select)", re.IGNORECASE)
# The ask widget's question row ("? Did the tests meet your expectations?") — its inline
# "> answer" IS a real turn, so the question row counts as a turn boundary (like chrome), not
# as the prose that would make the answer look like reply content.
_ASK_RE = re.compile(r"^\?\s+\S")
# The CLI's own error box ("⚠ Agent cannot write to …" + "Error ID: <uuid>") and the
# experience-survey widget ("How's the CLI experience so far?" / "[1] Good … [0] Skip") are
# interface chrome, not reply prose (live 2026-07-23: both leaked into the tool turn's reply).
_ERROR_BOX_RE = re.compile(r"^⚠\s|^Error ID:\s*\S")
_SURVEY_RE = re.compile(r"^How's the CLI experience\b|^\[1\].*\[0\]\s+Skip\b")
# The diff-viewer's hint bar ("In /diff, press c to add inline comments…") — viewer chrome.
_DIFF_HINT_RE = re.compile(r"^In /\w+, press \w+ to\b", re.IGNORECASE)
# Trust/consent dialog chrome (stays in antigravity's scrollback for the whole session after the
# operator confirms). Live 2026-07-19: `> Yes, I trust this folder` was parsed as a USER turn and
# the sibling option `No, exit` became a fake assistant reply — poisoning the greeting slot.
_TRUST_PROMPT_RE = re.compile(
    r"^Do you trust the contents\b|^Accessing workspace:|"
    r"^Antigravity CLI requires permission\b",
    re.IGNORECASE,
)
_TRUST_AFFIRM_RE = re.compile(r"^Yes,\s+I trust\b", re.IGNORECASE)
# Dialog DECLINE option — short fixed shape ("No, exit" / "No, quit"), never a free-form "No, …"
# sentence. The earlier comment refused to drop these for fear of eating real prose; the shape is
# tight enough that a real reply "No, exit is not an option here." still keeps its longer form.
_TRUST_DECLINE_RE = re.compile(r"^No,\s+(?:exit|quit)\s*$", re.IGNORECASE)


def _same_prompt(a: str, b: str) -> bool:
    """Same LOGICAL prompt row: equal, or width-truncated repaint variants of one wrapped
    prompt — a repaint at a new terminal width cuts the row at a new column, so the shorter
    is a strict prefix of the longer (the 40-char floor mirrors _is_truncation: a short "hi"
    must never merge with "hi again")."""
    if a == b:
        return True
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    return len(short) >= 40 and long_.startswith(short)


def _prompt_fragment(row: str, prompt: str) -> bool:
    """True when ``row`` is a typed-echo FRAGMENT of ``prompt`` — the input box is painted
    per keystroke and the scrollback freezes partial rows ("te", " Gll a long story" for
    "tell a long story"): a short row that is a prefix of the prompt, or shares a long
    suffix with it. A row equal to the prompt itself is not a fragment."""
    r = row.strip()
    if not r or r == prompt or len(prompt) < 3:
        return False
    if len(r) > 40:
        # A FULL-WIDTH frozen echo of the prompt as submitted: the box width cuts the tail and
        # mid-paint overwrites eat spaces/head glyphs ("G thesandbox dir, create and edita
        # smallfile, runa safe echo command — no destructive actio" for the "list the sandbox
        # dir, create and edit a small file, …" prompt — live 2026-07-23). With whitespace
        # removed, the row is one long substring of the prompt bar a short garbled head. One
        # INTERIOR garble breaks that proof ("Anyousafelytesttoolcallsonthesandboc xsotheywork"
        # for "CAn you safely test tool calls on the sandbox so they work" — the "bocx" hiccup
        # made the real prompt look buried in prose and its whole turn vanished, live
        # 2026-07-23), so a surviving 24-char window of the de-spaced row is proof enough.
        sq_r = re.sub(r"\s+", "", r)
        sq_p = re.sub(r"\s+", "", prompt)
        for cut in range(4):
            cand = sq_r[cut:]
            if len(cand) < 24:
                break
            if cand in sq_p:
                return True
            if any(cand[w:w + 24] in sq_p for w in range(len(cand) - 23)):
                return True
        return False
    # A paint crumb that is the WHOLE prompt plus a short garbled head ("or/effort" for
    # "/effort" — the head overwrote the leading glyphs mid-paint).
    if len(prompt) >= 3 and 0 < len(r) - len(prompt) <= 4 and r.endswith(prompt):
        return True
    if prompt.startswith(r) and len(r) >= 2:
        return True
    # A mid-paint echo garble shares the prompt's SUFFIX (" Gll a long story" ends with
    # "ll a long story" — the head was overwritten between paints).
    for n in range(1, len(prompt) - 7):
        if r.endswith(prompt[n:]):
            return True
    # A SPACE-STARVED mid-paint garble: the per-keystroke freeze drops the row's spaces, so
    # the exact/prefix/suffix checks above all miss it (live 2026-07-25, validation nro 3:
    # "thatstoryfun towrite? oneshortlineonly" for "was that story fun to write? one short
    # line only" — stored as the story's tail row). De-spaced containment in the prompt is
    # the same proof the >40-char branch uses; the 16-char floor keeps a short genuine reply
    # row (which never de-spaces INTO the next prompt's text) safe.
    sq_r = re.sub(r"\s+", "", r)
    sq_p = re.sub(r"\s+", "", prompt)
    if 16 <= len(sq_r) < len(sq_p) and sq_r in sq_p:
        return True
    return False


def has_ready_prompt(lines: List[str]) -> bool:
    """True once Antigravity has restored its idle input footer."""
    return any(_READY_RE.search(str(line).strip()) or _QUEUE_HINT_RE.match(str(line).strip())
               for line in (lines or []))


def _is_chrome(text: str) -> bool:
    return bool(
        not text
        or text == ">"
        or _READY_RE.search(text)
        or _VERSION_RE.search(text)
        or _WELCOME_RE.match(text)
        or _ACCOUNT_RE.search(text)
        or _MODEL_RE.search(text)
        or _CWD_RE.search(text)
        or _TOOL_RE.match(text)
        or _SLASH_MENU_RE.match(text)
        or _SCROLL_HINT_RE.match(text)
        or _BARE_MENU_ROW_RE.match(text)
        or _GLUED_MENU_ROW_RE.match(text)
        or _SLIDER_RE.match(text)
        or _SLIDER_LABEL_RE.match(text)
        or _EFFORT_DESC_RE.match(text)
        or _KEYBOARD_HINT_RE.match(text)
        or _STATUS_BADGE_RE.match(text)
        or _SINGLE_CHAR_RE.match(text)
        or _CTRL_O_RE.search(text)
        or _MENU_RE.search(text)
        or _TRUST_PROMPT_RE.match(text)
        or _TRUST_AFFIRM_RE.match(text)
        or _TRUST_DECLINE_RE.match(text)
        or _SOURCES_RE.match(text)
        or _CHEVRON_META_RE.match(text)
        or _TIP_RE.match(text)
        or _QUEUE_HINT_RE.match(text)
        or _PLAN_RE.match(text)
        or _BORDER_RE.match(text)
        or _LOGO_RE.match(text)
        or _SPINNER_RE.match(text)
        or _BRAILLE_ONLY_RE.match(text)
        or _DOTS_ONLY_RE.match(text)
        or _THOUGHT_META_RE.match(text)
        or _ERROR_BOX_RE.match(text)
        or _SURVEY_RE.match(text)
        or _DIFF_HINT_RE.match(text)
        or (len(text) <= 20 and _TITLE_STUB_RE.match(text))
        or _is_spinner_fragment(text)
    )


def _wrap_barrier(line: str) -> bool:
    """Chrome barrier for the shared screen de-wrap: anything antigravity treats as chrome, plus the
    `> user` marker — never merged into a wrapped prose line, never counted as a full prose row."""
    s = line.strip()
    return _is_chrome(s) or bool(_USER_RE.match(s))


#: Whether this parser can EMIT tool rows at all — part of the common parser contract.
#: `include_tools=False` is satisfied by construction here: no tool row is ever produced,
#: in either mode. Declaring it is the difference between "excluded because you asked" and
#: "excluded because this parser cannot produce them", which a silent `del include_tools`
#: could not express — a caller passing False got the right answer for a reason it could
#: not see, and a caller passing True got a wrong one with no signal at all.
EMITS_TOOL_ROWS = False


def parse(lines: List[str], include_tools: bool = True, extra_lines: List[str] | None = None,
          emit_user: bool = True) -> List[str]:
    """Return completed Antigravity turns in Observatory's marker-line format.

    extra_lines: an OPTIONAL second, independently scanned stream — the archive sweep passes
    the live pyte SCREEN here. The ring strip keeps only the streaming-era char-paint freezes
    of the latest turn; its settled form lives solely on the visible screen until later output
    scrolls it into history (live 2026-07-23: "say hi" was stored as the cut "Hi! How can").
    A SEPARATE scan, never a concatenation: a seam leaks the previous turn's rows into the
    open turn's windows and scrambles turn order. The screen's turns merge as per-turn
    window candidates; the containment + bleed-aware ranking below prefers the settled one.

    ``emit_user=False`` (SINGLE-SOURCE user turns — the obs send box is the ONLY user-turn
    writer; the archive sweep calls every pane this way): the ``> `` prompt rows still do
    their STRUCTURAL work internally (they key the per-turn accumulation windows, so replies
    still split one-per-turn), but no ``❯ user`` marker is emitted and reply-less turns (text
    being typed) vanish — the result is ASSISTANT-ONLY, so the input-box echo bug class is
    structurally impossible. The default ``True`` keeps the both-roles stream for any
    non-sweep caller.
    """
    # include_tools is accepted for the common contract and deliberately not branched on:
    # see EMITS_TOOL_ROWS. False is honoured by construction; True cannot be honoured, and
    # tests/test_include_tools_contract.py holds both halves of that to the declaration.
    del include_tools

    # The composer reader and visual-state reader already remove Antigravity 1.1.14's kitty
    # keyboard reports.  Apply the SAME sanitizer at this parser's two raw screen seams before
    # de-wrapping: a report split at a grid boundary (``1;\n1u``) otherwise survives the older
    # per-line ANSI peel as apparent assistant prose.  This is parse-only; provider/screen
    # ownership and every other runtime remain unchanged.
    def _without_terminal_protocol(rows: List[str] | None) -> List[str]:
        joined = "\n".join(str(row) for row in (rows or []))
        return terminal_protocol.strip_keyboard_residue(
            joined, preserve_newlines=True).splitlines()

    lines = _without_terminal_protocol(lines)
    extra_lines = _without_terminal_protocol(extra_lines)

    def _drop_growth_fragments(body: List[str]) -> List[str]:
        """A row that is a strict SUBSTRING of a LONGER sibling row of the same reply carries
        nothing of its own, so it goes. Two shapes: a char-paint GROWTH fragment sitting next
        to the full row it grew into ("The hum of t" ⊂ "The hum of the servers …"), and a
        stale WRAP-STATE slice — the ring can hold the same paragraphs rendered at two widths
        back to back, and the narrower state's physical rows (prefix or interior slices of the
        wide paragraph, e.g. a 120-char cut) land AFTER the full rows in the same window
        (live 2026-07-23: the story tail duplicated as width-slices). Direction-agnostic for
        that reason; capped at 200 (a slice is bounded by screen width, a real paragraph is
        not) and never against an equal-length row (exact repeats are dict.fromkeys-deduped,
        and equal-length prose must not eat itself). A row ending in animated dots or a
        UTF-8-cut replacement char ("sage..", "ssor cycles�") is checked de-dotted too
        ("sage" ⊂ "Prioritizing Tool Usage")."""
        out_body: List[str] = []
        for idx, r in enumerate(body):
            siblings = body[:idx] + body[idx + 1:]
            if len(r) <= 200 and any(r != s and r in s for s in siblings):
                continue
            if 0 < idx < len(body) - 1 and len(r) <= 40 and (
                    r in body[idx - 1] + body[idx + 1]
                    or r in body[idx - 1] + " " + body[idx + 1]):
                continue   # mid-wrap paint seam: a slice spanning its two neighbours' join
                           # ("ts of /home" between "…contents of" and "/home/user/…")
            if len(r) <= 40 and any(
                    j != idx - 1 and j != idx
                    and (r in body[j] + body[j + 1] or r in body[j] + " " + body[j + 1])
                    for j in range(len(body) - 1)):
                continue   # …and the same seam painted OUT of order (the slice floated away
                           # from its pair while the wrap settled)
            if r.endswith((".", "…", "�")):
                dedot = re.sub(r"[.…�\s]+$", "", r).strip()
                if 3 <= len(dedot) <= 60 and any(dedot in s for s in siblings):
                    continue
            out_body.append(r)
        return out_body

    def _scan(scan_lines: List[str]) -> List[tuple[str, List[str], bool]]:
        scan_lines = screen_dewrap.dewrap(scan_lines, _wrap_barrier)   # rejoin pyte char-wraps before chrome filtering

        def _pre_peel(line: str) -> str:
            return _SCROLLBAR_RE.sub("", _KITTY_RE.sub("", _ANSI_REMNANT_RE.sub("", _ESC_RE.sub("", str(line).rstrip())))).strip()

        def _clean(line: str) -> str:
            s = _pre_peel(line)
            # Peel the status-bar trio glued onto the row by a mid-capture repaint — repeatedly,
            # the strip can hold a chain of them before the content ("esc to cancelGemini 3.1 Pro
            # · high● List…"). What survives is content (or nothing → chrome downstream).
            prev = None
            while prev != s:
                prev = s
                s = _GLUED_STATUS_RE.sub("", s).strip()
            # The ⎿ glyph prefixes slash-command confirmation rows ("⎿  Effort set to low") —
            # peel the glyph, keep the confirmation text as the turn's reply content.
            s = re.sub(r"^⎿\s*", "", s).strip()
            # A terminal query-response storm ("[?1;2c11;rgb:…" repeated) can leave a bare numeric tail
            # after the known remnants are stripped (the last color code cut off at the capture width). If
            # the ORIGINAL line carried those markers and only a tiny numeric residue (or the input marker)
            # survives, it is not prose — drop it. A genuine "> 11" with no remnant markers is untouched.
            if ("rgb:" in line or "[?" in line) and re.fullmatch(r"[>❯]?\s*\d{0,3}", s or ""):
                return ""
            return s

        pre = [_pre_peel(line) for line in (scan_lines or [])]
        raw = [_clean(line) for line in (scan_lines or [])]
        # Index of the next NON-BLANK cleaned row after i — the input-box echo guard below. The live
        # input box renders as border / "> typed text" / border, so a `> ` row immediately followed
        # (through blanks) by a border is text being TYPED, not a submitted turn; a submitted prompt is
        # followed by ▸ Thought / ● tool / prose rows, never immediately by a border.
        next_nonblank: List[int | None] = [None] * len(raw)
        nxt = None
        for i in range(len(raw) - 1, -1, -1):
            next_nonblank[i] = nxt
            if raw[i]:
                nxt = i
        # Index of the previous non-blank row — the buried-in-prose guard below. A ready/queue footer
        # row the glue peel empties to "" STILL counts as a row here: it was a chrome boundary on
        # screen, and losing it would make a real prompt right after it look buried in prose.
        prev_nonblank: List[int | None] = [None] * len(raw)
        prv = None
        for i in range(len(raw)):
            prev_nonblank[i] = prv
            if raw[i] or _READY_RE.search(pre[i]) or _QUEUE_HINT_RE.match(pre[i]):
                prv = i
        ready = has_ready_prompt(scan_lines)
        # The submitted prompt texts seen anywhere in this capture: a repaint can freeze the
        # prompt row with its "> " head overwritten, leaving the bare prompt text under the
        # ──── cut line (used by the bare-prompt rescue in the scan loop below).
        known_prompts = set()
        for t in raw:
            m = _USER_RE.match(t)
            if m:
                known_prompts.add(m.group(1).strip())
        turns: List[tuple[str, List[str], bool]] = []
        user_text = ""
        assistant: List[str] = []
        in_orphan = False              # between an input-box frame and the next prompt row
        pending: List[str] = []        # frame-crossing rows whose owning turn is unresolved
        thinking = False
        thinking_buf: List[str] = []   # lines after a "▸ Thought" header, resolved at the next tool/flush
        chrome_count = 0               # non-blank chrome rows crossed (repaint FRAME markers)
        row_mark: dict = {}            # reply row -> chrome_count when first taken (repaint dedup)

        def _reply_append(row: str) -> None:
            """Append a reply row, dropping REPAINT duplicates: antigravity repaints the visible tail
            of the conversation on every spinner frame, so the scrollback holds each reply row dozens
            of times (live 2026-07-23: an 813-row story reply with only 352 unique rows). A row taken
            before and now re-presented AFTER a non-blank chrome row (the frame boundary) is a
            repaint, not new content. A repeat with NO chrome between — a code block's duplicate
            lines from ONE paint — is genuine content and stays."""
            mark = row_mark.get(row)
            if mark is not None and chrome_count > mark:
                return
            row_mark[row] = chrome_count
            if thinking:
                thinking_buf.append(row)
            else:
                assistant.append(row)

        def _resolve_thought_buffer(buf: List[str]) -> List[str]:
            """An UNCLOSED thought block's reply rows. Fragments FIRST — a char-paint piece
            ("sage..") is only recognizable against the summary label ("Prioritizing Tool
            Usage...") that follows it, so the label must still be present for that pass; THEN
            leading Sources/label chrome; THEN any remaining summary-title rows anywhere (a live
            repaint re-paints the label mid-reply with a run duration — "…(10s)")."""
            return [r for r in _strip_leading_thought_chrome(_drop_growth_fragments(buf))
                    if not _is_thought_summary_title(r)]

        def flush(*, complete: bool) -> None:
            nonlocal user_text, assistant, thinking, thinking_buf, row_mark
            # An UNCLOSED thought block (no ● tool / > user after the "▸ Thought") is NOT a discardable
            # summary — antigravity renders a long answer directly after a ▸ Thought, then the idle footer.
            # Treat the buffer as the reply so the whole turn isn't lost — but strip the LEADING thought
            # summary title / Sources chrome first (live 2026-07-19: "Prioritizing Tool Usage" was the
            # first line of every unclosed thought reply).
            if thinking_buf:
                assistant.extend(_resolve_thought_buffer(thinking_buf))
                thinking_buf = []
            thinking = False
            if user_text:
                turns.append((user_text, [r for r in assistant if r.strip()], complete))
            user_text = ""
            assistant = []
            row_mark = {}                # the repaint dedup is per turn

        for i, text in enumerate(raw):
            user = _USER_RE.match(text)
            bare = None
            if not user and len(text) >= 8 and text in known_prompts:
                # The submitted prompt row with its "> " head painted over: bare prompt text
                # directly under the ──── cut line (live 2026-07-23: "CAn you safely test tool
                # calls on the sandbox so they work" sat bare under the border, so its whole
                # reply folded into the /effort turn above and the turn vanished). An exact
                # match to a prompt seen elsewhere in the capture + the border above is the
                # CLI's own repaint — treat it as the prompt. (>=8 chars: a bare "hi" row is
                # not distinctive enough.)
                k = prev_nonblank[i]
                if k is not None and _BORDER_RE.match(raw[k]):
                    bare = text
            if user or bare is not None:
                submitted = user.group(1).strip() if user else bare
                # Trust-dialog affirmative (`> Yes, I trust this folder`) is NOT a user turn — it is a
                # menu row that stays in scrollback for the whole session. Starting a turn on it made
                # the sibling "No, exit" option look like an assistant reply.
                if _TRUST_AFFIRM_RE.match(submitted):
                    continue
                # The "/" palette paints its HIGHLIGHTED item into the input row itself —
                # "> /add-dir  Add a directory to the workspace" is the menu's selection echo
                # (the menu rows follow it, not a freshly redrawn box), never a submission
                # (live 2026-07-23: it was stored as a user turn). A real submitted command is
                # bare ("> /effort") or "/cmd args" with single spaces.
                if _SLASH_MENU_RE.match(submitted) or _BARE_MENU_ROW_RE.match(submitted):
                    continue
                # Input-box echo: text still being TYPED sits INSIDE the box — a border row on BOTH
                # sides. A submitted prompt is only followed by a border (the freshly redrawn box
                # below it); above it is conversation/footer, so it survives (live 2026-07-23: the
                # one-sided rule ate the submitted "tell a long story" and dumped the story's first
                # fragments into the PREVIOUS turn's reply).
                j = next_nonblank[i]
                k = prev_nonblank[i]
                if j is not None and _BORDER_RE.match(raw[j]) \
                        and k is not None and _BORDER_RE.match(raw[k]):
                    # Text inside the input box (border on BOTH sides) is a typed echo, not a turn —
                    # and the box is a GENERATION FRAME boundary: each full-conversation repaint is
                    # separated in the ring by the redrawn box. Rows after it belong to an UNKNOWN
                    # turn until the next prompt row resolves them (below) — buffer, don't append.
                    in_orphan = True
                    continue
                # A "> " row buried in PROSE is the reply's own content, not a turn — a story that
                # prints a prompt-styled line (live 2026-07-23: "> End of execution. Did you like
                # it?" — the story's machine message — became a phantom user turn and split the
                # reply). A REAL turn follows chrome (the idle footer, the input box, spinner or
                # thought rows), another turn's prompt, or a typed-echo FRAGMENT of itself (the
                # box's per-keystroke paint right above it — "Gll a long story" over "> tell a long
                # story") — never a reply-prose row. ONE more exception: a slash command whose
                # very next row is its ⎿ confirmation ("> /effort" → "⎿  Effort set to low") is a
                # real submission even when a repaint seats it directly under the previous reply's
                # tail row (live 2026-07-23: /effort glued onto the tools-overview tail). And a
                # row repeating the CURRENT turn's own prompt is its repaint, not buried prose.
                k = prev_nonblank[i]
                j = next_nonblank[i]
                slash_confirmed = bool(
                    submitted.startswith("/") and j is not None and pre[j].startswith("⎿"))
                if not slash_confirmed and submitted != user_text \
                        and k is not None and not _is_chrome(raw[k]) and not _USER_RE.match(raw[k]) \
                        and not _ASK_RE.match(raw[k]) and not _prompt_fragment(raw[k], submitted):
                    if user_text and not _is_thought_summary_title(text):
                        if in_orphan:
                            pending.append(text)   # prompt-shaped row inside bleed (the story's own
                        else:                      # "> End of execution…" line crossing a frame)
                            _reply_append(text)
                    continue
                if in_orphan:
                    # The frame-crossing rows resolve HERE: a repaint of the SAME logical prompt
                    # proves they were the PREVIOUS turn's reply tail painted above that prompt
                    # (bleed — live 2026-07-23: the story bled into the tool turn's window and was
                    # STORED as its reply); a DIFFERENT prompt (or end of capture, below) proves
                    # they were THIS turn's own continuation across the box (the long-reply stitch
                    # — see _reply_append's overlap dedup).
                    in_orphan = False
                    if _same_prompt(submitted, user_text):
                        pending = []
                    else:
                        for prow in pending:
                            _reply_append(prow)
                        pending = []
                if not _same_prompt(submitted, user_text):
                    flush(complete=True)  # a DIFFERENT prompt proves the previous reply completed
                    user_text = submitted
                elif len(submitted) > len(user_text):
                    user_text = submitted   # same prompt at a WIDER repaint — keep the widest key
                # else: a repaint re-presenting the SAME prompt row — keep accumulating this turn
                continue
            if _THINKING_RE.match(text):   # "▸ Thought for …" header → open a reasoning block, buffer it
                chrome_count += 1          # a frame boundary for the repaint dedup
                # A header arriving while a block is still OPEN means the previous block went
                # UNCLOSED (no ● tool after it) — its buffer is REPLY content, not a summary
                # (same rule as flush's unclosed-thought path). Wiping it here loses reply rows
                # for good: the repaint dedup then blocks their re-paint in the NEXT generation
                # (live 2026-07-23: summary items 1-2 of the tool turn vanished exactly so).
                if thinking and thinking_buf:
                    assistant.extend(_resolve_thought_buffer(thinking_buf))
                thinking = True
                thinking_buf = []
                continue
            if _TOOL_RE.match(text):       # a ● tool line CLOSES the reasoning block → its summary is chrome
                chrome_count += 1
                thinking = False
                thinking_buf = []          # discard the (short) thought summary
                continue
            # The EMPTY input box's prompt row: chrome in itself, but the border-`>`-border frame
            # is a GENERATION boundary — rows after it belong to an unknown turn until the next
            # prompt row resolves them (the `> text` echo guard above handles the typed variant).
            if text == ">":
                j = next_nonblank[i]
                k = prev_nonblank[i]
                if j is not None and _BORDER_RE.match(raw[j]) \
                        and k is not None and _BORDER_RE.match(raw[k]):
                    in_orphan = True
                continue
            if _is_chrome(text):
                if text:                   # non-blank chrome = a repaint frame boundary
                    chrome_count += 1
                continue
            if thinking:                   # buffer the thought block; resolved at the next ● tool (discard
                _reply_append(text)        # as summary) or at flush (kept as the reply if nothing closed it)
                continue
            # Antigravity assistant prose has no role glyph. Once a submitted user marker exists,
            # every non-chrome/non-tool row belongs to its response. Drop a stray thought-summary title
            # that lands outside a ▸ Thought block (status frames sometimes repaint without the header).
            if user_text and not _is_thought_summary_title(text):
                if in_orphan:
                    pending.append(text)
                else:
                    _reply_append(text)

        for prow in pending:           # capture ended mid-orphan: no later prompt can prove them
            _reply_append(prow)        # bleed, so they are the current turn's own tail
        flush(complete=ready)
        return turns

    turns = _scan(lines or [])
    if extra_lines:
        turns = turns + _scan(extra_lines)

    # Antigravity repaints the WHOLE conversation on every spinner frame, so one turn's rows
    # appear in many per-cycle accumulation windows. Key windows by user-text content (so all
    # repaints of one message merge regardless of position) and keep the LONGEST window — the
    # most complete contiguous slice. (Unioning windows would interleave rows from different
    # wrap/paint states out of order; cross-sweep reply growth is assembled by the chat store
    # via overlap-merge.) Then drop GROWTH FRAGMENTS (below, in _drop_growth_fragments):
    # char-by-char paints leave tail pieces ("Hello", "! How can I") next to the FULL row
    # they grew into.
    # Finally collapse WIDTH-TRUNCATIONS of a wrapped message: only the first physical line
    # carries "> ", truncated at the repaint width, so "…do" and "…do you have a ideas" are the
    # same turn — drop any user text that is a strict prefix of another kept one (keeps the
    # widest rendering). Finally drop reply-less turns (a message being typed, repainted per
    # keystroke: "/h", "/home", …) except the final one (the in-progress submission).
    # Best-effort over a repaint-only source; the durable record is the chat-history archive.
    # Typed-echo tail fragments: while the NEXT prompt is being typed, its per-keystroke paints
    # land as bare rows at the END of the current reply's region ("te", " Gll a long story" for
    # "tell a long story"). Strip them from the reply tail.
    for ti in range(len(turns) - 1):
        reply = turns[ti][1]
        prompt = turns[ti + 1][0]
        while reply and _prompt_fragment(reply[-1], prompt):
            reply.pop()

    wins: dict[str, List[List[str]]] = {}
    comp: dict[str, bool] = {}
    order: List[str] = []
    for submitted, reply, complete in turns:
        if submitted not in wins:
            order.append(submitted)
            wins[submitted] = []
        deduped = list(dict.fromkeys(reply))
        if deduped not in wins[submitted]:
            wins[submitted].append(deduped)
        comp[submitted] = comp.get(submitted, False) or complete

    def _window_score(rows: List[str]) -> tuple:
        # Rank the surviving (non-contained) windows: PRIMARY average row length — the
        # settled rendering is joined/dewrapped (long rows); streaming-era states are
        # narrow physical cuts and char-paint pieces (short rows). TIEBREAK non-space
        # content (completeness).
        nonspace = sum(len(re.sub(r"\s+", "", r)) for r in rows)
        avg = nonspace / len(rows) if rows else 0
        return (avg, nonspace)

    def _is_truncation(x: str) -> bool:
        # x is a strict prefix of a longer kept message -> a narrower repaint of that same turn. But
        # only a WRAPPED message's first line is truncated, and it is long (~terminal width). A short
        # message ("hi") must not be absorbed just because a longer one ("hi again") starts with it.
        if len(x) < 40:
            return False
        return any(k != x and k.startswith(x) for k in order)

    kept = [u for u in order if not _is_truncation(u)]

    def _bleed_filter(rows: List[str], prev_reply: List[str]) -> List[str]:
        # BLEED drop: a mid-repaint generation can lack the input-box frame entirely, so the
        # PREVIOUS turn's repaint tail lands in this turn's window despite the orphan machinery
        # (live 2026-07-23: story slices prefixed the tool turn's summary). A row that is a
        # strict SUBSTRING of a previous-turn row (>=8 chars: a wrap slice like "numbers.") is
        # bleed; so is a >=24-char VERBATIM repeat. Short verbatim echoes ("Thanks!") stay —
        # they are conversation, not repaint. Applied to EVERY candidate before ranking: a
        # polluted window (previous turn's long rows + this turn's cut) would otherwise win
        # the avg-row-length score and only then be filtered (live 2026-07-23: the say-hi
        # reply lost to the tool turn's summary painted under its prompt).
        if not prev_reply:
            return rows
        return [r for r in rows if not (
            (8 <= len(r) and any(r != p and r in p for p in prev_reply))
            or (24 <= len(r) and r in prev_reply))]

    best: dict[str, tuple[List[str], bool]] = {}
    prev_reply: List[str] = []
    earlier_sq: List[str] = []   # de-spaced rows of ALL earlier chosen replies (phantom guard)
    kept_out: List[str] = []
    for submitted in kept:
        # PHANTOM-PROMPT drop: a reply line the agent styled as a prompt (the story's machine
        # message "> End of execution. Did you like it?") can escape the buried-prompt guard in
        # a later narrow repaint generation (chrome directly above it) and surface as a turn of
        # its own, carrying the narrow-cut reply tail as ITS reply (live 2026-07-23). A real
        # prompt never repeats a line already shown as assistant content: drop any turn whose
        # de-spaced prompt (>=16 chars, so "yes" / "Thanks!" stay) is a piece of an earlier
        # reply row — width-cut variants included (substring, not equality). Dropped HERE, in
        # the selection loop: a phantom must never enter the prev_reply chain — its narrow-cut
        # "reply" would replace the real previous turn as the bleed filter's reference and let
        # the NEXT turn's polluted window through (live: the summary then beat "say hi"'s
        # settled row).
        sq_sub = re.sub(r"\s+", "", submitted)
        if len(sq_sub) >= 16 and any(sq_sub in p for p in earlier_sq):
            continue
        cand = wins[submitted]
        texts = ["\n".join(c) for c in cand]
        # A window whose whole text is a contiguous piece of a LONGER window (the head
        # paragraph of a mid-repaint generation, a mid-stream slice) is redundant — the
        # longer one carries it. Dropping these FIRST lets the avg-row-length rank prefer
        # the canonical (joined) rendering without ever trading away completeness.
        survivors = [c for ci, c in enumerate(cand)
                     if not any(ci != cj and texts[ci] and texts[ci] in texts[cj]
                                for cj in range(len(cand)))]
        pool = [_drop_growth_fragments(c) for c in (survivors or cand)]
        chosen = _bleed_filter(max(pool, key=lambda rows: _window_score(_bleed_filter(rows, prev_reply))),
                               prev_reply)
        best[submitted] = (chosen, comp[submitted])
        prev_reply = chosen
        earlier_sq.extend(re.sub(r"\s+", "", r) for r in chosen)
        kept_out.append(submitted)

    # KEYSTROKE-FREEZE drop — the sub-floor half of _is_truncation's conviction. agy's
    # scrollback freezes a composer MID-PAINT as if it were a submitted row ("> PASTE_ONE"
    # beside the "> PASTE_ONE_4417" it grew into): a strict prefix of the real prompt, under
    # the 40-char floor where _is_truncation refuses to look because a short "hi" could be
    # genuine. What convicts the freeze here is the second conjunct: the LONGER prompt is
    # also present in this parse, settled, and carrying its own reply — a freeze is always
    # found beside the paint it froze of, while two genuine consecutive prompts in a
    # strict-prefix relationship, both answered, are the rare case. THE 8-CHAR FLOOR IS THE
    # FILE'S OWN: below it a fragment identifies nothing (the bleed filter's bound, and the
    # pinned "hi"/"hi again" contract at test_width_truncated_prompt_variants_are_one_turn),
    # above it a genuine prefix pair ("review this" / "review this too", both answered) loses
    # the shorter one — the accepted loss, and it is the pane VIEW only: the durable record
    # is the ledger-backed chat archive (module docstring), where the kept phantom surfaced
    # as a FABRICATED seq-less turn — measured live 2026-08-11, run 2026-08-10_0002:
    # 'PASTE_ONE' written once per file step. Fabrication ranks worse than a view miss.
    freeze = set()
    for x in kept_out:
        if not 8 <= len(x) < 40:
            continue
        for k in kept_out:
            if k == x or not k.startswith(x):
                continue
            rows_k, complete_k = best.get(k, ([], False))
            if rows_k and complete_k:
                freeze.add(x)
                break
    if freeze:
        kept_out = [u for u in kept_out if u not in freeze]

    out: List[str] = []
    for i, submitted in enumerate(kept_out):
        reply, complete = best[submitted]
        has_reply = bool(reply and complete)
        if not has_reply and i != len(kept_out) - 1:
            continue
        if not emit_user:
            # Obs-driven pane: the send box owns user turns. Emit ONLY settled assistant
            # blocks — a reply-less turn (a submission still in flight) carries nothing the
            # send box did not already record, so it emits nothing at all.
            if has_reply:
                out.append("● assistant")
                out.extend(reply)
                out.append("")
            continue
        out.extend(["❯ user", submitted, ""])
        if has_reply:
            out.append("● assistant")
            out.extend(reply)
            out.append("")
    return out
