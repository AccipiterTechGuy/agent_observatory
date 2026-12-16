"""The ONE module allowed to drive terminals — agent_observatory's write surface.

Everything else in this package is strictly read-only; this file is the single place
the startup self-check allowlists PTY write operations. Even so it is deliberately tiny
and hard-gated:

  * **session-id existence gate, re-confirmed at send time.** Before every send we verify
    the target `pane_id` is STILL present in `holo_terminal.list_panes()`. ptyd ids are
    stable and never reused, so "this id still exists" == "this is the same session"; a
    vanished id is REFUSED — we never type into a closed terminal.
  * **no file writes.** The audit trail is emitted through Python `logging`, not a file —
    so this module performs zero filesystem mutation (the self-check still forbids that here).
  * **fixed key allowlist.** Only a small set of control keys is accepted; arbitrary key
    sequences are rejected.
  * **never touches launcher scripts or settings.** All PTY I/O goes through ptyd_client
    (loopback HTTP); spawning goes through ptyd_client.spawn.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import re
import threading
import time
from typing import Callable, Optional

from common import codex_service, popups
from common.redact import redact

from . import config
from . import holo_terminal
from . import input_hold
from . import line_mirror
from . import pane_composer
from . import ptyd_client
from . import terminal_protocol
from . import wavefront_session
from .platform import make_watch_budget_probe

log = logging.getLogger("agent_observatory.actions")

_SEND_TIMEOUT_S = 5
_prompt_submitted_hook = None
_pending_prompt_baselines: dict[str, tuple[float, str]] = {}
_antigravity_ready_panes: set[str] = set()


def set_prompt_submitted_hook(hook) -> None:
    """Register the process-lifetime PaneState hook owned by app.py."""
    global _prompt_submitted_hook
    _prompt_submitted_hook = hook


def notify_prompt_submitted(pane_id: str, baseline_text: str = "", *,
                            input_seq=None, source: str = "") -> None:
    """Notify PaneState only after a logical prompt and Enter both succeeded.

    A human send carries ptyd's committed ledger identity through to the status latch.  Older
    three-argument hooks remain supported: the optional keywords are evidence for the current
    PaneState, not a wider hook API requirement.
    """
    if _prompt_submitted_hook is None:
        return
    import time as _time
    try:
        hook = _prompt_submitted_hook
        try:
            import inspect as _inspect
            params = _inspect.signature(hook).parameters.values()
            accepts_identity = (
                any(p.kind == _inspect.Parameter.VAR_KEYWORD for p in params)
                or {"input_seq", "source"}.issubset(
                    _inspect.signature(hook).parameters.keys())
            )
        except (TypeError, ValueError):
            accepts_identity = False
        if accepts_identity:
            hook(str(pane_id), _time.time(), baseline_text or "",
                 input_seq=input_seq, source=source)
        else:
            hook(str(pane_id), _time.time(), baseline_text or "")
    except Exception as exc:  # visual state must never turn a successful send into failure
        log.warning("prompt-state hook failed for %s (%s)", pane_id, exc)


def _committed_prompt_identity(ledger: dict, source: str | None) -> tuple[int | None, str]:
    """Return the last committed event this send produced, without deriving identity from text."""
    for event in reversed((ledger or {}).get("input_events") or []):
        if not isinstance(event, dict):
            continue
        seq = event.get("seq")
        event_source = str(event.get("source") or source or "")
        if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 1:
            return seq, event_source
    return None, str(source or "")

# Control keys the UI may send. A fixed allowlist — an arbitrary key string is refused
# (no kill-server, no C-z-into-the-shell surprises). The value is a stable LABEL; the
# raw bytes written to the PTY live in _KEY_TO_BYTES below.
_ALLOWED_KEYS = {
    "enter": "Enter",
    "escape": "Escape",
    "esc": "Escape",
    "ctrl-c": "C-c",
    "ctrl-u": "C-u",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "tab": "Tab",
    "space": "Space",   # toggle a checkbox in a multi-select prompt
}

# The raw byte sequence each allowed key writes to the PTY master (ANSI/VT100).
# Exhaustive over the labels in _ALLOWED_KEYS — a missing label is a hard error.
_KEY_TO_BYTES = {
    "Enter": b"\r",
    "Escape": b"\x1b",
    "C-c": b"\x03",
    "C-u": b"\x15",
    "Up": b"\x1b[A",
    "Down": b"\x1b[B",
    "Left": b"\x1b[D",
    "Right": b"\x1b[C",
    "Tab": b"\t",
    "Space": b" ",
}

# ---- the send door's SUBMIT contract (fix 2026-08-16, run 2026-08-16_0001) -----------------
# THE DEFECT THIS CURES, measured live on pane 25e01b939308 (claude 2.1.229, 2026-08-15 23:24–
# 23:49): the browser assembled a submit from TWO HTTP calls — {text}, then {key:"enter"} fired
# 300 ms later from a setTimeout — and both composers have silent skip paths before the second
# call (`!selPaneId`, `selPaneId !== pid`, a false/failed text call). The server log shows the
# text calls arriving WITHOUT their Enter (obs_suite.log 23:24:42/23:40:47/23:41:34/23:48:57);
# the text then sat in claude's composer, the next send's Enter submitted the accumulated blob,
# and ptyd's ledger recorded the merged-prompt fingerprint ("…cursor test readytell a long
# story", seq 3). The cure has two halves:
#   * the UI now sends ONE call — {text, enter:true} — so the text→settle→Enter ordering lives
#     HERE, where nothing can drop the Enter between them (static/app.js);
#   * a send that carries a human message VERIFIES the submit (below) and answers
#     `submitted:false` when it cannot prove the message left the composer — a send that
#     silently becomes composer lint was this bug; silence is no longer possible.
#: Settle between the message write and its submitting Enter. 0.15 s was enough for the kimi
#: redraw race this split was added for, but V1's crew driver — which briefs every CLI all day —
#: settles 0.35 s (`crew/drive.py _PRE_ENTER_SETTLE`), and that is the battle-proven number.
_PRE_ENTER_SETTLE_S = 0.35
#: First composer check happens this long after the Enter (give the TUI one repaint), and each
#: retry Enter gets this settle before re-checking (V1's `_POST_ENTER_SETTLE` is 0.6).
_SUBMIT_FIRST_CHECK_S = 0.4
_SUBMIT_RETRY_SETTLE_S = 0.6
#: Extra Enters allowed while proving the composer emptied — an Ink "Pasted text" composer does
#: not always submit on one Enter (V1 drive.py measured this; same bound, 2).
_SUBMIT_EXTRA_ENTERS = 2
#: A composer that READS clear must read clear TWICE, this far apart, before it counts (AU
#: finding 2, rework #1): claude renders a stuck paste buffer with a lag, so the first check
#: after the Enter can land on a still-empty composer whose unsubmitted text paints a moment
#: later — the auditor's immediate-Ctrl-C repro false-verified exactly there. One confirming
#: read after this settle caught it in the live re-run.
_SUBMIT_CONFIRM_SETTLE_S = 0.8
#: Positive acceptance can paint after the composer clears. Poll until the overall deadline at
#: this cadence; a borderless/inconclusive composer must not terminate the evidence window early.
_SUBMIT_ECHO_POLL_S = 0.7
#: Footer markers of an actively running turn (claude's "esc to interrupt", qwen's
#: "esc to cancel") — a streaming reply can scroll the echo away, but only while one of
#: these is showing.
#: opencode's is "esc interrupt" — no "to" — so it is a distinct string that widens nothing for
#: the CLIs already listed. Measured on the live 300-row screen: while a turn streams opencode
#: paints it on the pane's LAST row, below the composer box, i.e. inside the footer region this
#: tuple is matched against.
_ACTIVITY_MARKERS = ("esc to interrupt", "esc to cancel", "ctrl+c:cancel", "[stop]",
                     "esc interrupt")
#: WHERE "the CLI took my input" can be told apart from "the CLI started a TURN" — measured per
#: CLI, on the same footer region :data:`_ACTIVITY_MARKERS` is matched against. A runtime is in
#: this set only when its busy marker is proven to be up by the time the submit verdict lands, so
#: that its ABSENCE is real evidence rather than a runtime we simply cannot read.
#: claude, measured 2026-09-08 on a fresh 300-row pane: a real prompt paints
#: ``esc to interrupt`` in the footer at t+0.4 s and holds it for the turn, while ``/model opus``
#: — a CLI-LOCAL slash command that executes and returns without any model call — never paints it
#: at any point in 25 s of polling. Nothing else is claimed: a runtime absent from this set keeps
#: the unconditional latch it has always had.
_TURN_MARKER_COMMANDS = frozenset({"claude"})
#: WHERE the missing-echo VETO applies — measured per CLI, not assumed symmetric (the
#: briefing's own rule). claude retains every submitted prompt as a ``❯`` transcript echo.
#: Antigravity also retains every accepted prompt as ``>``; live rework 2026-08-20 proved its
#: boot surface can consume a PTY/ledger event, clear the apparent composer, and create NO
#: provider turn.  For these two runtimes a clear composer is therefore only a veto, never
#: positive child-session acceptance by itself.
#: grok shows ONE turn at a time and clears it within ~2 s (measured, instrumented probe run
#: 2026-08-16 ~02:45: the echo never lands in the transcript region and its active-turn
#: markers ``[stop]``/``Ctrl+c:cancel`` flash for under a second), so requiring the echo there
#: reported NOT SUBMITTED for sends grok had verifiably answered. For every kind outside the
#: veto set the echo stays RECORDED evidence in ``submit_verify`` — it just cannot veto a send
#: that ledger and composer both cleared.
_ECHO_VETO_COMMANDS = {"claude", "antigravity", "agy"}
#: Hard ceiling on the whole verification, retries included.
_SUBMIT_DEADLINE_S = 5.0
#: A fresh Antigravity process renders a trust/sign-in/startup surface before it can accept a
#: prompt.  Its first human send waits for two stable ready captures; this is deliberately a
#: bounded implementation constant, not an operator setting.
_ANTIGRAVITY_READY_WAIT_S = 45.0
_ANTIGRAVITY_READY_CONFIRM_S = 0.2
#: One SIGWINCH pair is the programmatic equivalent of attaching a browser tile: Antigravity
#: can defer its first composer paint indefinitely until a viewer resizes the PTY.  Keep the
#: pane at its existing geometry by nudging one row and restoring it.  The 160 ms spacing is
#: the same live-proven repaint cadence used by ``static/pty_grid.js::nudgeRepaint``.
_ANTIGRAVITY_REPAINT_SETTLE_S = 0.16
#: Antigravity 1.1.15 can consume the first prompt solely to initiate account eligibility,
#: then leave a persistent "Verifying your account" callout and no user echo/provider turn.
#: Live control: a second prompt at about 75 s from spawn landed; the first verifier already
#: consumes about 5 s, so wait the remaining 70 s before the one guarded, unattributed replay.
#: This is not a readiness-setting expansion: it runs only after positive proof of the exact
#: first-send swallow and preserves one human ledger event / one served user turn.
_ANTIGRAVITY_FIRST_SWALLOW_RETRY_S = 70.0
#: Multi-line text is wrapped in a BRACKETED PASTE for agent panes: raw newlines in a chunked
#: PTY write leave the CLI's paste heuristic to guess whether "\n" is a submit or text, and the
#: guess depends on write-boundary timing. Inside \x1b[200~ … \x1b[201~ the newlines are
#: unambiguously text and the paste is unambiguously CLOSED, so the separate Enter that follows
#: is unambiguously a submit. ptyd's input ledger already strips the markers from the recorded
#: event (input_ledger.assemble, atomic path), so the durable turn text is unchanged.
#: Shell/python/vim panes are NOT wrapped — a readline without bracketed-paste mode would take
#: the markers as literal input.
_BRACKETED_PASTE_START = b"\x1b[200~"
_BRACKETED_PASTE_END = b"\x1b[201~"
_PASTE_WRAP_COMMANDS = {"claude", "codex", "opencode", "qwen", "antigravity", "agy",
                        "hermes", "grok", "kimi"}
#: The frame a TUI paints around its composer (claude/codex draw a full box, others rule a line
#: above and below). Stripped before text comparison — a wrapped body has these spliced into it —
#: and a row made ONLY of these is a composer border (see _composer_region).
_COMPOSER_FRAME_CHARS = frozenset("│┃║╎┆┊|╭╮╰╯┌┐└┘╔╗╚╝─━┄┈╌═")
#: Ink collapses a long body into "[Pasted text #1 +N lines]" — the composer then HOLDS the
#: message while showing none of it, so the placeholder itself is the "still unsubmitted" tell.
_COMPOSER_PASTE_MARKERS = ("pastedtext", "pastedcontent")
#: No rendered terminal row is this wide; a longer "line" is a raw history blob (a TUI ptyd's
#: renderer cannot grid), and reading one as a screen finds every prompt ever sent.
_MAX_SCREEN_ROW_CHARS = 1000


#: "not supplied" for a resolved read window — ``None`` is a REAL value here (it means the
#: complete visible screen), so it cannot double as the missing marker.
_UNSET = object()


def _resolve_view(pane_id, view_lines):
    """The row budget a submit verdict reads this pane through.

    ONE seam with the visual-state machine: ``holo_terminal._state_capture_lines`` already
    decides this for turn sensing, and the verifier must not answer it a second way — a pane
    whose status is read at full height and whose composer is read at 30 rows is exactly the
    split that made a delivered opencode send verify as ``submitted:false``. Callers resolve it
    ONCE per verification (the check runs in a poll loop) and pass it down."""
    if view_lines is not _UNSET:
        return view_lines
    return holo_terminal._state_capture_lines(pane_id)


def _flat_text(s) -> str:
    """Whitespace-folded text.  Every non-whitespace character remains significant."""
    return "".join(ch for ch in str(s) if not ch.isspace())


def _is_composer_border(line: str, min_border: int) -> bool:
    stripped = str(line).strip()
    return (len(stripped) >= min_border
            and all(ch in _COMPOSER_FRAME_CHARS for ch in stripped))


_PROMPT_GLYPH_RE = re.compile(r"^(?:❯|›|✨|>)\s*")
_USER_ECHO_RE = re.compile(r"^\s*(?:❯|›|✨|>)\s+(\S.*)$")
_HERMES_USER_ECHO_RE = re.compile(r"^\s*●\s+(\S.*)$")
_LONG_MATCH_TAIL = 28
_COMPOSER_SIDE_FRAME_CHARS = frozenset("│┃║╎┆┊|")
# Compatibility/test seam: both composer consumers call the ONE shared sanitizer, which the visual
# state machine also uses for its activity fingerprint.
_strip_terminal_protocol_residue = terminal_protocol.strip_keyboard_residue


def _logical_composer_lines(composer: str, kind: str = "") -> list[str]:
    """Composer body lines with structural frames and one leading prompt glyph removed.

    An opencode box is peeled by :func:`pane_composer.oc_body_lines` instead: its chrome is a
    left GUTTER bar, a right-hand sidebar and a status row, none of which the generic
    border/paired-frame rules below can see, so the generic peel leaves them in the body and the
    "is my exact message still here?" comparison can never match. Every other runtime takes the
    unchanged path."""
    if str(kind or "").strip().lower() in pane_composer.FLOATING_COMPOSER_KINDS:
        return [clean for line in pane_composer.oc_body_lines(str(composer or ""))
                if (clean := _strip_terminal_protocol_residue(line).strip())]
    raw = str(composer or "").splitlines()
    max_width = max((len(line.rstrip()) for line in raw if line.strip()), default=0)
    min_border = max(20, int(max_width * 0.9))
    out = []
    for line in raw:
        if _is_composer_border(line, min_border):
            continue
        body = line.strip()
        # A box-body row may carry one vertical frame on both sides.  Strip only that paired
        # structure; punctuation/frame characters in the submitted message remain significant.
        if (len(body) >= 2 and body[0] in _COMPOSER_SIDE_FRAME_CHARS
                and body[-1] in _COMPOSER_SIDE_FRAME_CHARS):
            body = body[1:-1].strip()
        body = _PROMPT_GLYPH_RE.sub("", body, count=1)
        body = _strip_terminal_protocol_residue(body).strip()
        if body:
            out.append(body)
    return out


def _message_matches_region(message, logical_lines, *, anchored) -> bool:
    """Whether a logical composer/echo region carries this exact submitted message.

    Short messages have no distinctive substring, so they match only a complete logical body.
    Longer messages may use the same 28-character tail the old verifier used, but only as a suffix
    ending at the logical region's end.  No punctuation or Markdown character is normalized.
    """
    wanted = _flat_text(message)
    region = _flat_text("\n".join(str(line) for line in (logical_lines or [])))
    if not wanted or not region:
        return False
    if len(wanted) < 8:
        return region == wanted
    if region == wanted:
        return True
    if not anchored:
        return False
    tail = wanted[-_LONG_MATCH_TAIL:]
    return len(tail) >= 8 and region.endswith(tail)


def _composer_region(screen: str, kind: str = ""):
    """The screen narrowed to the COMPOSER (the input box, nothing above it), or ``None``.

    The transcript directly above the composer keeps a copy of every message ALREADY submitted,
    and that copy is the same characters as a live composer copy — so the check must never read
    raw screen rows. An input box is delimited by border rows; the composer is the region from
    the second-to-last border row down (the row that OPENS the box; the last row closes it).
    A pane with no border at all (shell, vim, python) answers ``None`` — screen evidence is then
    INCONCLUSIVE, never guessed from bottom rows where a shell's echoed command would read as
    "still unsubmitted" forever. (Region rule from V1 crew/drive.py, plus one measured repair:)

    A border row must also be FULL-WIDTH — at least 90% of the widest row on screen. A
    composer divider spans the terminal width, so it is never narrower than any content row;
    codex instead paints a NARROW decorative banner box (``╰───╯``, ~55 cols) and no composer
    divider at all, and V1's any-length rule took that banner as the composer's opening edge —
    the "composer" then spanned the whole transcript (where codex keeps every submitted
    prompt with a ``›`` prefix), and the verifier reported NOT SUBMITTED for sends codex had
    answered (measured, run 2026-08-16_0001 cross-CLI probe). With the width gate codex
    honestly answers ``None`` and the ledger decides."""
    parts = _split_screen(screen, kind)
    return None if parts is None else parts[1]


def _split_screen(screen, kind: str = ""):
    """``(transcript, composer, footer)`` around the last fully-delimited composer.

    One border cannot prove where the composer ends, so it is inconclusive.  With two borders the
    closing border ends the composer; status/footer rows after it can never become submit evidence.

    A FLOATING-composer runtime (opencode) is located by its own box first — see
    :func:`pane_composer.locate_opencode`. It draws ONE border, its half-block bottom rule, and
    that rule is not a classic box-drawing row, so the two-full-width-borders scan below finds
    nothing on an opencode screen and answers ``None``: composer evidence inconclusive, forever.
    Combined with a read window that never contained the box in the first place, that is the
    whole of the measured ``submitted:false`` on sends opencode had answered."""
    lines = str(screen).splitlines()
    if str(kind or "").strip().lower() in pane_composer.FLOATING_COMPOSER_KINDS:
        found = pane_composer.locate_opencode(lines)
        if found is not None:
            top, bottom = found
            return ("\n".join(lines[:top]), "\n".join(lines[top:bottom + 1]),
                    "\n".join(lines[bottom + 1:]))
        return None
    max_width = max((len(ln.rstrip()) for ln in lines if ln.strip()), default=0)
    min_border = max(20, int(max_width * 0.9))
    edges = [i for i, ln in enumerate(lines) if _is_composer_border(ln, min_border)]
    if len(edges) >= 2:
        opening, closing = edges[-2], edges[-1]
        return ("\n".join(lines[:opening]), "\n".join(lines[opening:closing + 1]),
                "\n".join(lines[closing + 1:]))
    return None


def _composer_still_holds(pane_id, message: str, kind: str = "", view_lines=_UNSET):
    """Is the exact message still sitting in the pane's logical composer body?

    True / False, or ``None`` when nothing can be proven: unreadable capture, a history blob
    instead of a rendered screen, or a pane whose TUI draws no composer border. ``None`` is a
    first-class answer — the verifier then falls back to ledger evidence rather than guessing.

    `kind` is the pane's runtime — it decides WHERE the composer is (opencode's box is located by
    its own frame). `view_lines` is HOW MANY rows to read, and it is the answer
    ``holo_terminal._state_capture_lines`` gives for this pane: ``config.PANE_VIEW_LINES`` for a
    bottom-anchored TUI, and ``None`` — the complete visible screen — for one that centres its
    canvas in the grid, whose composer the 30-row tail of a 300-row pane never contains. Resolved
    once per verification and passed in; omitted, it is looked up."""
    try:
        screen = holo_terminal.capture(pane_id, lines=_resolve_view(pane_id, view_lines)) or ""
    except Exception:  # noqa: BLE001 — a capture hiccup must not fail a delivered send
        return None
    if not screen:
        return None
    if max((len(ln) for ln in screen.splitlines()), default=0) > _MAX_SCREEN_ROW_CHARS:
        return None
    box = _composer_region(screen, kind)
    if box is None:
        return None
    logical = _logical_composer_lines(box, kind)
    flat = _flat_text("\n".join(logical))
    if any(m in flat.lower() for m in _COMPOSER_PASTE_MARKERS):
        return True
    return _message_matches_region(message, logical, anchored=True)


def _session_shows_message(pane_id, message: str, kind: str = "", view_lines=_UNSET):
    """POSITIVE evidence the session took the message: its echo in the TRANSCRIPT (above the
    composer's opening border) or an actively running turn. Borderless screens remain readable
    through recognized user-echo rows; ``None`` is reserved for an unreadable capture.

    `view_lines` is HOW MANY rows to read, and the verifier hands this check ``None`` — the
    COMPLETE visible screen — for every runtime, which is not the window the composer check uses.
    The two pieces of evidence live at opposite ends of the grid: a CLI that pins its composer to
    the last row of a 300-row pane paints its transcript from the first one, so the accepted-prompt
    echo sits ~290 rows above the box that proves the composer emptied. Reading the composer's tail
    window here answered False on prompts already echoed on screen (see :func:`_verify_submit`).

    wavefront answers from its OWN transcript first: its prompt row (``◆ <model> › hi``) carries no
    echo glyph and it prints nothing while the model generates, so the screen cannot tell a taken
    message from a swallowed one — a new ``user`` event with exactly this text can
    (wavefront_session.took_message)."""
    if str(kind or "").strip().lower() == "wavefront" \
            and wavefront_session.took_message(pane_id, message):
        return True
    try:
        screen = holo_terminal.capture(pane_id, lines=_resolve_view(pane_id, view_lines)) or ""
    except Exception:  # noqa: BLE001
        return None
    if not screen:
        return None
    if max((len(ln) for ln in screen.splitlines()), default=0) > _MAX_SCREEN_ROW_CHARS:
        return None
    parts = _split_screen(screen, kind)
    transcript = screen if parts is None else parts[0]
    activity_region = screen if parts is None else parts[2]
    if any(m in activity_region.lower() for m in _ACTIVITY_MARKERS):
        return True      # a turn is running — a streaming reply may already have scrolled the echo
    # Borderless TUIs remain provable, but only through a recognized USER echo. Terminal-width
    # wrapping can split one logical echo over several physical rows, so compare the normalized
    # prefix as continuation rows are appended; stop on the first divergence. Assistant prose
    # containing the message is never a candidate because the first row still needs a user marker.
    return _wrapped_user_echo_matches(transcript, message, kind)


def _is_cli_local_directive(text) -> bool:
    """Is this message a SLASH DIRECTIVE to the CLI rather than prose for the model?

    Syntax only, deliberately: a leading ``/`` on the first (and only) logical line. It does not
    know, and must not pretend to know, WHICH directives are local — ``/model`` is, a skill or
    ``/code-review`` is not — because that list is per-CLI, per-version and per-user. It is the
    cheap half of a two-part gate whose other half is measured evidence that no turn started; on
    its own it decides nothing.

    Multi-line text is never a directive: a pasted document whose first line happens to start with
    a slash (a path, a diff) is prose.
    """
    body = str(text or "").strip()
    return body.startswith("/") and "\n" not in body


def _session_turn_running(pane_id, kind: str = "", view_lines=_UNSET):
    """Is a TURN running in this pane right now — the activity-marker half of the session read?

    ``True`` / ``False``, or ``None`` when the screen cannot be read. This is deliberately NOT
    part of the submit verdict: a delivered message is delivered whether or not the child spent
    it on a model call. It answers the SECOND question the send path has to ask — "did work enter
    this session?" — which is what the visual state machine is latched on.

    Split from :func:`_session_shows_message` rather than folded into it because that function
    returns the OR of the two evidences and the callers of the verdict must not start depending
    on which one carried it.
    """
    if str(kind or "").strip().lower() not in _TURN_MARKER_COMMANDS:
        return None
    try:
        screen = holo_terminal.capture(pane_id, lines=_resolve_view(pane_id, view_lines)) or ""
    except Exception:  # noqa: BLE001
        return None
    if not screen:
        return None
    if max((len(ln) for ln in screen.splitlines()), default=0) > _MAX_SCREEN_ROW_CHARS:
        return None
    parts = _split_screen(screen, kind)
    activity_region = screen if parts is None else parts[2]
    return any(m in activity_region.lower() for m in _ACTIVITY_MARKERS)


def _generic_user_echo_body(raw: str, kind: str = "") -> Optional[str]:
    """Body of one recognized generic user-echo start row, or ``None``.

    Hermes renders accepted user history with ``●``; for other runtimes that glyph means an
    assistant/tool row and remains excluded. OpenCode keeps its separate gutter grammar.
    """
    if str(kind or "").strip().lower() == "hermes":
        match = _HERMES_USER_ECHO_RE.match(str(raw or ""))
        if match:
            return match.group(1)
    match = _USER_ECHO_RE.match(str(raw or ""))
    return match.group(1) if match else None


def _wrapped_user_echo_matches(transcript: str, message: str, kind: str = "") -> bool:
    """Match an accepted prompt after terminal line wrapping, without fuzzy prose search."""
    runtime = str(kind or "").strip().lower()
    if runtime in pane_composer.FLOATING_COMPOSER_KINDS:
        return any(_message_matches_region(message, [line], anchored=True)
                   for line in _echo_rows(transcript, kind))
    wanted = _flat_text(message)
    if not wanted:
        return False
    rows = str(transcript or "").splitlines()
    for i, raw in enumerate(rows):
        first = _generic_user_echo_body(raw, kind)
        if first is None:
            continue
        if _message_matches_region(message, [first], anchored=True):
            return True
        assembled = _flat_text(first)
        if not assembled or not wanted.startswith(assembled):
            continue
        # One prompt may occupy several physical rows. Only continuation text that remains an
        # exact prefix of the wanted prompt is admitted; the first assistant/status row diverges
        # and ends this candidate. Bound the scan against malformed screens.
        for continuation in rows[i + 1:i + 17]:
            piece = _flat_text(str(continuation).strip())
            if not piece:
                break
            proposed = assembled + piece
            if not wanted.startswith(proposed):
                break
            assembled = proposed
            if assembled == wanted:
                return True
    return False


def _echo_rows(transcript: str, kind: str = ""):
    """Rows of `transcript` that are a USER echo, as candidate acceptance evidence.

    Generic rule (unchanged): a prompt glyph then the text (``❯ hi``).

    opencode does not use a prompt glyph — it keeps a submitted message in the same ``┃`` GUTTER
    it drew the composer in, with its assistant prose in an un-guttered indent beside it (the
    grammar ``opencode_screen`` parses the whole chat with). The composer itself is already gone
    from `transcript` by then (:func:`_split_screen` cut it out), so what is left wearing a gutter
    is a message the session took. Still only a COMPLETE row counts, so an assistant sentence
    containing the word can never pose as acceptance."""
    if str(kind or "").strip().lower() in pane_composer.FLOATING_COMPOSER_KINDS:
        for raw in str(transcript).splitlines():
            row = pane_composer.gutter_text(raw)
            if row:
                yield row
        return
    for raw in str(transcript).splitlines():
        body = _generic_user_echo_body(raw, kind)
        if body is not None:
            yield body


def _submit_verdict(ledger_event: bool, composer_cleared, session_echo,
                    pane_cmd: str = "") -> tuple[bool, str]:
    """The explicit submit evidence matrix: ``(submitted, stable_reason)``."""
    if not ledger_event:
        return False, "no_pty_submit_event"
    if composer_cleared is False:
        return False, "composer_still_holds_message"
    if session_echo is True:
        return True, "positive_session_acceptance"
    if composer_cleared is True and pane_cmd not in _ECHO_VETO_COMMANDS:
        return True, "composer_clear_echo_advisory"
    return False, "no_positive_session_acceptance"


def _verify_submit(pane_id, text: str, source, ledger: dict, pane_cmd: str = "") -> dict:
    """Prove the human message actually LEFT the composer, bounded; never raises.

    Three evidence sources, because each can be blind alone:

      * LEDGER — ptyd commits an input event only when a submit closed a message at the PTY
        boundary (``input_events`` in ``ledger``). Proves the Enter crossed the PTY, but NOT
        that the child treated it as a submit (a CLI wedged in paste mode, or an open menu,
        takes the ``\\r`` without submitting).
      * COMPOSER — the exact logical message is no longer in the composer region. Proves the child
        cleared it; unreadable/borderless screens make this ``None`` (inconclusive).
      * SESSION — an exact recognized user-echo row or an active-turn marker.  This is mandatory
        when composer evidence is inconclusive, closing the boot-swallow ledger-only hole.

    While the composer still holds the message, up to ``_SUBMIT_EXTRA_ENTERS`` retry Enters are
    pressed (an Ink pasted-content composer can need a second one — V1 measured), and a
    composer that reads CLEAR must read clear twice ``_SUBMIT_CONFIRM_SETTLE_S`` apart before
    it counts (render lag — AU finding 2), and a clear composer must be backed by POSITIVE
    session evidence (transcript echo or a running turn — the invisible-swallow variant).
    The verdict follows :func:`_submit_verdict`'s explicit matrix.  The ledger is necessary;
    conclusive-held always fails; conclusive-clear keeps the measured per-CLI echo policy; and
    inconclusive composer evidence requires positive session acceptance. Returns
    ``{submitted, submit_verify:{ledger_event, composer_cleared, session_echo, extra_enters},
    submit_error?}``.
    """
    import time as _time
    extra = 0
    composer_cleared = None
    session_echo = None
    confirming = False
    # Resolved ONCE (one ptyd list) and reused by every read below — this check polls, and the
    # answer cannot change mid-verification. `None` is a real answer (the complete visible
    # screen); every bottom-anchored pane gets config.PANE_VIEW_LINES, exactly as before.
    view_lines = holo_terminal._state_capture_lines(pane_id)
    # THE ECHO LIVES AT THE OTHER END OF THE GRID FROM THE COMPOSER, so it gets its own window:
    # the complete visible screen, always. This is a SECOND geometry seam, distinct from
    # opencode's (pane_composer's module docstring) and it bites every bottom-anchored runtime:
    # a pane is spawned at config.PANE_SPAWN_ROWS (300) rows and a CLI that pins its composer to
    # the LAST row paints the transcript from the FIRST one, so until a session has produced
    # ~290 rows of output the rows between are blank. Measured on a fresh claude pane
    # (2026-09-08, fixture ``claude_composer_300rows_after_model_command.txt``): the accepted
    # prompt echoes at row 6 while the composer sits at rows 296-298, so the 30-row tail the
    # composer check reads is blank + composer and _session_shows_message answered False for
    # twelve seconds on a command the CLI had already executed. The verdict then fell through to
    # "no positive session acceptance" and the operator was told a delivered /model had failed.
    # Only this read widens: the composer check keeps PANE_VIEW_LINES byte-for-byte, because the
    # composer really is at the bottom and a wider window there could pair a transcript divider
    # with the composer's closing rule (the codex banner failure mode the width gate closed).
    echo_lines = None
    deadline = _time.monotonic() + _SUBMIT_DEADLINE_S
    _time.sleep(_SUBMIT_FIRST_CHECK_S)
    while True:
        held = _composer_still_holds(pane_id, text, pane_cmd, view_lines)
        if held is None:
            composer_cleared = None
            confirming = False
        elif not held:
            # A clear composer is accepted only on a CONFIRMING second read (AU finding 2):
            # claude paints a wedged paste buffer with a render lag, so the check right after
            # the Enter can read an empty box whose unsubmitted text appears a beat later.
            if confirming:
                composer_cleared = True
            else:
                confirming = True
                if _time.monotonic() < deadline:
                    _time.sleep(_SUBMIT_CONFIRM_SETTLE_S)
                    continue
        else:
            confirming = False
            composer_cleared = False
            if extra >= _SUBMIT_EXTRA_ENTERS or _time.monotonic() >= deadline:
                break
            # This capture conclusively showed the exact same message.  Every retry returns to
            # the top and re-reads before another Enter; an inconclusive read can press none.
            _send_bytes(pane_id, _KEY_TO_BYTES["Enter"], source=source, sink=ledger)
            extra += 1
            _time.sleep(_SUBMIT_RETRY_SETTLE_S)
            continue

        session_echo = _session_shows_message(pane_id, text, pane_cmd, echo_lines)
        candidate, _reason = _submit_verdict(
            bool(ledger.get("input_events")), composer_cleared, session_echo, pane_cmd)
        if candidate:
            break
        if _time.monotonic() >= deadline:
            break
        _time.sleep(_SUBMIT_ECHO_POLL_S)
    ledger_event = bool(ledger.get("input_events"))
    # THE LEDGER EVENT IS NECESSARY; SCREEN EVIDENCE DECIDES SUFFICIENCY. For a human text+enter
    # send an in-tree ptyd ALWAYS commits an event when the submit really crossed the PTY (the
    # pending line holds this send's own atomic text), so a missing event is a failure whatever
    # the screen shows — measured live on the forced wedge (run 2026-08-16_0001): claude
    # BUFFERS an open bracketed paste without rendering it, so the composer of a wedged pane
    # looks EMPTY and screen evidence alone false-verifies exactly the state this check exists
    # to catch. The veto directions are the menu case (the ledger's line editor commits on the
    # Enter while the CLI spent it selecting a menu row and kept the text — the composer check
    # sees that) and the invisible-swallow case above (the echo check sees that).
    submitted, _reason = _submit_verdict(
        ledger_event, composer_cleared, session_echo, pane_cmd)
    # SECOND, SEPARATE QUESTION, asked off the same footer the verdict never reads: is a turn
    # RUNNING? The verdict above is unchanged by the answer — delivery is delivery — but the send
    # path latches the robot's visual state on "work entered this session", and those are not the
    # same fact. ``None`` for every runtime outside the measured set, i.e. "cannot tell".
    turn_running = _session_turn_running(pane_id, pane_cmd, view_lines)
    out = {
        "submitted": bool(submitted),
        # A SIBLING OF THE VERDICT, NOT A MEMBER OF IT. `submit_verify` is the SUBMIT evidence set
        # and the contract tests pin it whole; turn evidence answers a different question and
        # would quietly join that set if it were filed inside it.
        "turn_running": turn_running,
        "submit_verify": {"ledger_event": ledger_event,
                          "composer_cleared": composer_cleared,
                          "session_echo": session_echo,
                          "extra_enters": extra},
    }
    if not submitted:
        if composer_cleared is False:
            out["submit_error"] = (
                f"message did not submit — still in the pane's composer after "
                f"{1 + extra} Enter(s)")
        elif not ledger_event:
            out["submit_error"] = (
                "message did not submit — ptyd recorded no submit event (the pane may be "
                "wedged in an open paste or a modal; Ctrl-C clears it)")
        else:
            out["submit_error"] = (
                "message did not submit — no positive session acceptance appeared within the "
                "verification window (no exact user echo or running turn)")
        log.warning("SUBMIT VERIFICATION FAILED for %s: %s (ledger_event=%s, "
                    "composer_cleared=%s, session_echo=%s, extra_enters=%s)", pane_id,
                    out["submit_error"], ledger_event, composer_cleared, session_echo, extra)
    return out


_ANTIGRAVITY_BLOCKING_TEXT = (
    "trust this folder", "do you trust", "requires permission", "accessing workspace:",
    "navigate · enter", "enter confirm", "signing in", "sign-in", "logging in",
    "not signed in", "verifying your account", "verifying account", "esc to cancel",
)
_ANTIGRAVITY_MODEL_FOOTER_RE = re.compile(
    r"\bGemini\s+\d+(?:\.\d+)?\s+\w+\s*·\s*\w+\b", re.IGNORECASE)


def _antigravity_capture_is_unblocked(screen: str) -> bool:
    """False for a live startup modal, sign-in state, or busy spinner."""
    low = str(screen or "").lower()
    if any(marker in low for marker in _ANTIGRAVITY_BLOCKING_TEXT):
        return False
    busy_words = frozenset(("running", "running...", "generating", "generating...",
                            "working", "working...", "loading", "loading...",
                            "thinking", "thinking..."))
    for line in str(screen or "").splitlines():
        clean = line.strip().lower().strip(".…")
        if clean in busy_words or (line.strip() and "⠀" <= line.strip()[0] <= "⣿"):
            return False
    return True


def _antigravity_active_prompt_region(screen: str) -> str:
    """Return the current composer/footer, excluding dismissed startup scrollback.

    Antigravity leaves its trust dialog in the rendered scrollback after the operator
    confirms it.  Once the normal two-border composer exists, only that composer and its
    footer describe the live input state; treating the historical dialog as live makes a
    ready first send wait the full 45 seconds and fail.  Borderless startup/dialog captures
    still return whole-screen text and therefore remain fail-closed.
    """
    text = str(screen or "")
    lines = text.splitlines()
    max_width = max((len(ln.rstrip()) for ln in lines if ln.strip()), default=0)
    min_border = max(20, int(max_width * 0.9))
    edges = [i for i, line in enumerate(lines) if _is_composer_border(line, min_border)]
    if not edges:
        return text

    # Ordinarily Antigravity's current composer is between the final two rules.  The measured
    # kitty report can overflow the 300-column input row, however, and overwrite its CLOSING rule;
    # then the final surviving rule is the composer's OPENING edge.  Detect that live shape from
    # protocol residue or genuine body text below the last rule and retain only that active tail.
    last = edges[-1]
    after_last = "\n".join(lines[last + 1:])
    stripped_tail = terminal_protocol.strip_keyboard_residue(after_last)
    tail_body = []
    for line in stripped_tail.splitlines():
        low = line.strip().lower()
        if not low or "? for shortcuts" in low or re.search(r"gemini\s+\d", low):
            continue
        tail_body.append(line)
    closing_rule_was_overwritten = stripped_tail != after_last or bool(tail_body)
    opening = last if closing_rule_was_overwritten or len(edges) == 1 else edges[-2]
    return "\n".join(lines[opening:])


def _antigravity_composer_region(screen: str) -> Optional[str]:
    """Current Antigravity composer, including the overwritten-closing-rule live shape."""
    active = _antigravity_active_prompt_region(screen)
    box = _composer_region(active, "antigravity")
    if box is not None:
        return box
    lines = active.splitlines()
    max_width = max((len(ln.rstrip()) for ln in lines if ln.strip()), default=0)
    min_border = max(20, int(max_width * 0.9))
    edges = [i for i, line in enumerate(lines) if _is_composer_border(line, min_border)]
    if not edges:
        return None
    body = lines[edges[-1] + 1:]
    for i, line in enumerate(body):
        clean = terminal_protocol.strip_keyboard_residue(line)
        if ("? for shortcuts" in clean.lower()
                or _ANTIGRAVITY_MODEL_FOOTER_RE.search(clean)):
            body = body[:i]
            break
    return "\n".join(body)


def _antigravity_prior_turn_visible(screen: str) -> bool:
    """Whether a submitted user echo exists above the current composer separator.

    A sufficiently long kitty-report repaint can overwrite the ENTIRE idle footer.  On a pane
    that has already completed a turn, that prior accepted echo is the durable ready signal the
    missing footer used to provide.  Fresh startup/trust/sign-in screens have neither a composer
    separator nor such an echo and remain fail-closed.
    """
    lines = str(screen or "").splitlines()
    max_width = max((len(ln.rstrip()) for ln in lines if ln.strip()), default=0)
    min_border = max(20, int(max_width * 0.9))
    edges = [i for i, line in enumerate(lines) if _is_composer_border(line, min_border)]
    if not edges:
        return False
    transcript = terminal_protocol.strip_keyboard_residue("\n".join(lines[:edges[-1]]))
    return any(_USER_ECHO_RE.match(line) for line in transcript.splitlines())


def _trigger_antigravity_repaint(pane_id: str, pane_row: dict) -> bool:
    """Issue one geometry-neutral SIGWINCH pair so Antigravity paints without a viewer.

    The readiness gate calls this only for Antigravity and only once per bounded wait.  A
    failure is deliberately non-fatal here: the unchanged readiness loop still fails closed
    with its visible timeout response if no trustworthy empty composer appears.
    """
    import time as _time

    try:
        cols = int(pane_row.get("pane_width"))
        rows = int(pane_row.get("pane_height"))
        if cols < 1 or rows < 1:
            raise ValueError("non-positive PTY geometry")
    except (TypeError, ValueError):
        # A spawn-geometry fallback is NOT neutral: an attached browser tile may have resized
        # the live PTY to (for example) 100x30.  Without positive current dimensions, do no
        # repaint and let the readiness gate remain the fail-closed authority.
        log.warning("Antigravity repaint skipped for pane %s (live geometry unavailable)",
                    pane_id)
        return False
    nudge_rows = rows - 1 if rows > 1 else rows + 1
    try:
        first = ptyd_client.resize(str(pane_id), cols, nudge_rows)
    except Exception as exc:  # noqa: BLE001 — repaint failure must preserve visible refusal
        log.warning("Antigravity repaint nudge failed for pane %s (%s)", pane_id, exc)
        return False
    if not first.get("ok"):
        log.warning("Antigravity repaint nudge failed for pane %s (first resize)", pane_id)
        return False
    _time.sleep(_ANTIGRAVITY_REPAINT_SETTLE_S)
    try:
        second = ptyd_client.resize(str(pane_id), cols, rows)
    except Exception as exc:  # noqa: BLE001 — readiness below remains the fail-closed authority
        log.warning("Antigravity repaint restore failed for pane %s (%s)", pane_id, exc)
        return False
    if not second.get("ok"):
        log.warning("Antigravity repaint nudge failed for pane %s (restore resize)", pane_id)
        return False
    return True


def _antigravity_box_empty(logical: list) -> bool:
    """The Antigravity composer body holds no draft: blank, or only the mode hint it draws in an
    EMPTY box (``Auto mode: … (shift+tab to cycle)`` — a catalogued placeholder,
    ``common.popups.PLACEHOLDERS``). Reading that hint as text kept a fresh pane "not ready" for
    the whole readiness budget, and the first send was refused after a 45 s spinner."""
    return not _flat_text("\n".join(logical)) or _composer_region_empty(logical, "antigravity")


def _wait_until_prompt_ready(pane_id: str, pane_cmd: str, deadline: float) -> bool:
    """Paint, then wait for Antigravity's prompt to be stably ready before human bytes.

    This loop itself samples at ``_ANTIGRAVITY_READY_CONFIRM_S`` (5 Hz in production), so the
    200 ms confirmation is meaningful even though the independent archive poller is slower.
    The 45 s outer budget remains ample after a deterministic 160 ms repaint nudge; raising it
    would only hide a pane that genuinely never reaches a trustworthy empty composer.
    """
    if pane_cmd not in ("antigravity", "agy"):
        return True
    if pane_id in _antigravity_ready_panes:
        return True
    from . import antigravity_transcript
    import time as _time
    first_ready_at = None
    repaint_triggered = False
    while _time.monotonic() < deadline:
        try:
            rows = {str(row.get("pane_id") or ""): row for row in holo_terminal.list_panes()}
        except Exception:  # noqa: BLE001
            rows = {}
        row = rows.get(str(pane_id))
        if row is None or row.get("alive") is False:
            return False
        if not repaint_triggered:
            # A fresh headless Antigravity pane may not paint until its first SIGWINCH.  Nudge
            # even when a capture already exists: the pair restores the exact geometry, and
            # readiness is established only from stable post-nudge captures below.
            _trigger_antigravity_repaint(pane_id, row)
            repaint_triggered = True
        try:
            screen = holo_terminal.capture(pane_id, lines=config.PANE_VIEW_LINES) or ""
        except Exception:  # noqa: BLE001
            screen = ""
        active_region = _antigravity_active_prompt_region(screen)
        box = _antigravity_composer_region(screen)
        logical = _logical_composer_lines(box, "antigravity") if box is not None else []
        footer_ready = (
            antigravity_transcript.has_ready_prompt(active_region.splitlines())
            or bool(_ANTIGRAVITY_MODEL_FOOTER_RE.search(
                terminal_protocol.strip_keyboard_residue(active_region)))
            or _antigravity_prior_turn_visible(screen))
        ready = (bool(screen)
                 and footer_ready
                 and _antigravity_capture_is_unblocked(active_region)
                 and box is not None
                 and _antigravity_box_empty(logical))
        if ready:
            now = _time.monotonic()
            if first_ready_at is None:
                first_ready_at = now
            elif now - first_ready_at >= _ANTIGRAVITY_READY_CONFIRM_S:
                box = _antigravity_composer_region(screen)
                if box is not None and _antigravity_box_empty(
                        _logical_composer_lines(box, "antigravity")):
                    _antigravity_ready_panes.add(str(pane_id))
                    return True
                first_ready_at = None
        else:
            first_ready_at = None
        remaining = deadline - _time.monotonic()
        if remaining > 0:
            _time.sleep(min(_ANTIGRAVITY_READY_CONFIRM_S, remaining))
    return False


def _agent_env() -> dict:
    """Generous spawn env for agents. PROVEN required: codex exits 0 under a minimal
    env (claude works under either). The agent already runs as this user, so passing
    the user's env introduces no new exposure — it mirrors what the parent process inherited.

    The claude-INJECTED var family is STRIPPED so a spawned pane looks like a FRESH
    TERMINAL, never a nested claude child. When this daemon is (re)started from inside
    a Claude Code session, that session's markers ride along in os.environ
    (CLAUDECODE=1, CLAUDE_CODE_SESSION_ID/ENTRYPOINT/EXECPATH, CLAUDE_EFFORT,
    AI_AGENT). Two live-proven failure modes (2026-06-12):
      * the inherited SESSION_ID is the ANCESTOR's, never the pane's own (a TUI's
        /proc environ is frozen at exec) — transcript resolution trusted it and showed
        every claude pane a foreign session's chat;
      * the nesting markers alone made claude 2.1.175 SUPPRESS transcript persistence
        entirely (projects jsonl got only the ai-title record, no session beacon) —
        the same pane under a clean env flushed normally within seconds.
    ANTHROPIC_* is deliberately KEPT: user auth/config, and the local-LLM spawn paths
    override it on top of this env.

    The SUITE's own SERVICE env is stripped for the same reason, one class up: this
    process was started by start_suite.sh, so its os.environ names the LIVE ports
    (PTYD_PORT=8032, PTYD_BASE, OBSERVATORY_PORT=8031, VTT_PORT/STT_PORT) — and every
    pane we spawned inherited them as its defaults. A crew agent then started a
    throwaway ptyd inside its pane, which read PTYD_PORT=8032, bound PRODUCTION's port,
    and killed the real daemon on teardown (2026-07-13, run 0014). A pane is a
    WORKSPACE, not a suite service. The tooling that talks to the suite from inside a
    pane (crewctl, bin/<role>) defaults to 127.0.0.1:8031 with the var absent, so it
    still reaches us. ptyd re-applies this scrub for every caller at the spawn endpoint
    (its `scrub_service_env`); this keeps it out of the payload in the first place.
    """
    env = dict(os.environ)
    for k in list(env):
        if (k in ("CLAUDECODE", "CLAUDE_EFFORT", "AI_AGENT")
                or k.startswith("CLAUDE_CODE_")
                or config.is_pane_scrubbed_env_key(k)):
            env.pop(k, None)
    env["TERM"] = "xterm-256color"
    # A pane must look like a FRESH TERMINAL, colour included: if THIS daemon was (re)started from
    # inside an agent pane (a crew SU deploy-restart), its os.environ carries the agent tool-shell's
    # NO_COLOR=1 (kimi live 2026-07-24; codex documented at the wavefront spawn, which already
    # strips it) — and every CLI spawned here would silently render colourless in the live grid.
    # suite_control.config.service_environment scrubs the service env at the source; this is the
    # defence-in-depth for an obs instance that is ALREADY poisoned.
    for poison in ("NO_COLOR", "CLICOLOR", "CLICOLOR_FORCE", "FORCE_COLOR"):
        env.pop(poison, None)
    # The Kimi Code CLI (the ELF at ~/.kimi-code/bin/kimi) boots into a BLOCKING update gate when a
    # newer version is detected — the updater paints ~115 KB, upgrades and RE-EXECS, which kills a
    # freshly-spawned pane mid-run and feeds the briefing into the updater screen (the codex
    # update-menu class, live 2026-07-14; measured AGAIN on Kimi Code 0.40.1 → 0.41.0 at pane spawn,
    # Space Hub run 2026-09-05_0002: the pane that hit the updater never reached a composer and the
    # engine BLOCKED the run). `strings` on the 0.41.0 binary shows `isAutoUpdateDisabledByEnv`
    # reads `KIMI_CODE_NO_AUTO_UPDATE` (with `KIMI_CLI_NO_AUTO_UPDATE` kept as a legacy alias), and
    # a spawn with the var set shows no update activity — so a kimi pane always loads straight to
    # its prompt. Both switches are set: the current name for the current binary, the alias for any
    # legacy kimi-cli install. This is kimi's equivalent of codex's `check_for_update_on_startup =
    # false`. setdefault, so an operator (or a future absorb-the-update pre-flight) can still
    # re-enable it explicitly — manual updates stay possible via `kimi upgrade`; harmless to every
    # other CLI, which ignores an unknown env var.
    env.setdefault("KIMI_CODE_NO_AUTO_UPDATE", "1")
    env.setdefault("KIMI_CLI_NO_AUTO_UPDATE", "1")
    return env


def _watch_budget_preflight(cli: str) -> tuple[dict | None, str]:
    """Measure watcher capacity before a configured watcher-heavy CLI; never refuse.

    Returns the JSON-safe probe payload and an optional operator warning.  Unsupported platforms
    deliberately return ``status=unknown`` with no warning.  A scarce Linux result emits exactly
    one log WARNING here; callers attach the same text to their spawn result so the UI/crew caller
    sees it while the spawn continues under the app-layer mitigation.
    """
    cli = str(cli or "").strip().lower()
    if cli not in config.WATCHER_HEAVY_CLIS:
        return None, ""
    try:
        budget = make_watch_budget_probe().snapshot()
    except Exception:  # noqa: BLE001 — a diagnostic probe must never break a spawn
        budget = {"status": "unknown", "platform": "probe_error",
                  "used": None, "limit": None, "free": None}
    warning = ""
    if budget.get("status") == "known":
        free = budget.get("free")
        if isinstance(free, int) and free <= config.WATCH_BUDGET_WARN_FREE_INSTANCES:
            warning = (
                f"WARNING: {cli} watcher budget is scarce: {budget.get('used')}/"
                f"{budget.get('limit')} inotify instances used ({free} free); spawn proceeds "
                "with the configured polling mitigation"
            )
            log.warning("%s", warning)
    return budget, warning


def _spawn_result_with_budget(result: dict, budget: dict | None, warning: str) -> dict:
    """Attach preflight evidence to the caller-visible pane payload."""
    if budget is not None:
        result["watch_budget"] = budget
    if warning:
        result["warning"] = warning
    return result


# PER-WRITE GUARD for ONE send_to_pane_by_id call (its ``write_guard``), held thread-locally for
# the call's duration so EVERY byte that call writes passes through it — the message, its Enter,
# the verifier's retry Enters, the antigravity recovery writes — without threading a parameter
# through each helper. A guard returns None to allow the write or a refusal string to stop it;
# the refusal is remembered and the write is not made. No guard = the funnel behaves exactly as
# before (every caller but the /talk lane passes none).
_write_guard = threading.local()


def _guard_refusal(target) -> Optional[str]:
    check = getattr(_write_guard, "check", None)
    if check is None:
        return None
    if getattr(_write_guard, "refused", None):
        return _write_guard.refused            # once refused, nothing else in this call is written
    try:
        refusal = check(target)
    except Exception as exc:  # noqa: BLE001 — a guard that cannot decide refuses
        refusal = f"write guard failed ({exc}) — send refused"
    if refusal:
        _write_guard.refused = str(refusal)
    return _write_guard.refused if refusal else None


#: A callback the NEXT SUBMITTING write (bytes ending in Enter) on this thread calls immediately
#: before its bytes go to ptyd — after the pop-up gate, after any input-hold wait (card send-gate-
#: finish-the-train-s-own-send, audit rework #11). The train records there the run-log boundary
#: the answer to a standalone ruling must cross: an entry already filed when that Enter is written
#: was filed before the role could have read the ruling.
_submit_hook = threading.local()


@contextlib.contextmanager
def on_submit(callback):
    """Call ``callback()`` once, at the instant the next submitting write on this thread goes to
    ptyd (:data:`_submit_hook`); a send that never writes its Enter never calls it."""
    prev = getattr(_submit_hook, "cb", None)
    _submit_hook.cb = callback
    try:
        yield
    finally:
        _submit_hook.cb = prev


def _fire_submit_hook(data: bytes) -> None:
    cb = getattr(_submit_hook, "cb", None)
    if cb is None or not bytes(data).endswith(b"\r"):
        return
    _submit_hook.cb = None                       # ONE submit
    try:
        cb()
    except Exception:  # noqa: BLE001 — bookkeeping never stops a write
        log.warning("the submit hook failed", exc_info=True)


def _send_bytes(target, data: bytes, source: str | None = None, sink: dict | None = None,
                atomic: bool = False, line_guard: str = "", hold_token=None,
                line_expect: Optional[dict] = None) -> bool:
    """Write raw bytes to a ptyd session's PTY. True on success.

    ``source`` is passed through to ptyd's input ledger and defaults to NOTHING. This function is
    the one funnel for every write the observatory makes — the Live Sessions composer, crew
    briefings, conveyor setup, ``/model``, loop-engine commands, control keys — so a default of
    "human" would file machine traffic as things the operator typed. Only the caller that knows
    it is carrying a person's message says so.

    ``atomic`` marks the MESSAGE write (one thing a person sent, newlines and all). The Enter that
    submits it, and every control key, go without it and are treated as keystrokes.

    While a send runs under a ``write_guard`` (see ``_write_guard``), the guard is consulted
    immediately before the bytes go out; a refusal returns False and writes nothing."""
    if _guard_refusal(target):
        log.warning("guarded write to %s refused: %s", target, _write_guard.refused)
        return False
    if _popup_write_refusal(target, data):
        log.warning("POP-UP GUARD refused an automated write to %s: %s", target,
                    redact(_popup_policy.refused))
        return False
    owner = hold_token is not None and input_hold.owns(target, hold_token)
    if hold_token is not None and not owner:
        # A SUPPLIED HOLD IS REQUIRED AT THE COMMIT (card send-gate-finish-the-train-s-own-send,
        # audit rework #2): a token that expired or was taken over between the caller's check and
        # this write never degrades to the ordinary unheld path — nothing is written.
        log.warning("write to %s refused: its input hold is no longer held", target)
        if sink is not None:
            sink["hold_lost"] = True
        return False
    pol = getattr(_popup_policy, "active", None)
    automated = pol is not None and pol["pid"] == str(target)
    landed = b""
    if not owner:
        # THIS SERVER IS THE PANE'S ONE INPUT DOOR (the relay and every write here). A non-owner
        # write — a crew briefing, a conveyor/loop-engine command, another send — is ADMITTED
        # and counted in flight atomically (the same protocol as a relay keystroke): it waits
        # while a guarded Station message holds the pane, and a hold that starts later waits
        # for it to be delivered (or refuses). Checking "is it held?" and then writing would
        # leave a gap in which a hold starts and this write lands inside it (AU rework #4).
        input_hold.begin_key(target)
    try:
        _fire_submit_hook(data)                  # the instant the Enter goes (rework #11)
        if line_guard and line_expect:
            res = ptyd_client.input(str(target), data, source=source, atomic=atomic,
                                    line_guard=line_guard, expect=line_expect)
        elif line_guard:
            res = ptyd_client.input(str(target), data, source=source, atomic=atomic,
                                    line_guard=line_guard)
        else:
            res = ptyd_client.input(str(target), data, source=source, atomic=atomic)
        if isinstance(res, dict) and not res.get("refused"):
            written = res.get("written")
            landed = data[:written] if isinstance(written, int) and written >= 0 else (
                data if res.get("ok") else b"")
            line_mirror.feed(target, landed, source, atomic=atomic)
            pol_ = getattr(_popup_policy, "active", None)
            if pol_ is not None and pol_.get("pid") == str(target):
                pol_["written"] = written if isinstance(written, int) else None
    finally:
        if not owner:
            input_hold.end_key(target)
    if automated:
        # what THIS send committed (audit rework #6): a refusal later in the same call says the
        # body went in from these bytes — never guessed from how many guard reads passed
        pol["landed"] = int(pol.get("landed") or 0) + len(landed)
        # ownership from COMMITTED bytes only, with the screen this write was checked against
        _note_machine_write(str(target), data, landed, screen=pol.get("screen"))
        _note_engine_line(str(target), data, landed)       # what the engine last typed here
        answers = pol.get("answers")
        if answers and landed:
            # THE POP-UP LOG: an answer is logged when its key LANDED — never one that was refused
            view = pol.get("answer_view")
            _emit_popup_event(pane=str(target), what=getattr(view, "id", "") or "known",
                              decision=answers, reason="the key landed", dedupe=False,
                              cli=pol.get("runtime", ""))
        pol["answers"] = None
    elif landed:
        # input that is not the machine's: nothing is owned now
        forget_machine_typing(target, why="a person's input landed (a send that is not the "
                                          "machine's)", by="the send funnel")
    if sink is not None and isinstance(res, dict) and line_guard:
        # which guard ptyd actually applied (absent = an older ptyd that ignores it) and,
        # when it refused, who holds the line — the caller turns that into a draft conflict
        sink.setdefault("line_guard_applied", []).append(res.get("line_guard") or "")
        if res.get("refused"):
            sink["line_refused"] = {"guard": line_guard,
                                    "refused": res.get("refused"),
                                    "why": res.get("why"),
                                    "pending_chars": res.get("pending_chars"),
                                    "pending_sources": res.get("pending_sources") or []}
    if sink is not None and isinstance(res, dict):
        # Carry ptyd's COMMITTED identity up. The observatory otherwise has to reconnect its own
        # history record to this write by text or ordinal, which is the guessing this design
        # exists to remove. `session_started_at` pins the session INSTANCE, so a recycled pane id
        # can never be read as the same conversation.
        for key in ("input_seq", "session_started_at"):
            if res.get(key) is not None:
                sink[key] = res[key]
        if res.get("input_events"):
            sink.setdefault("input_events", []).extend(res["input_events"])
    return bool(res.get("ok"))


#: A long HUMAN message goes to ptyd in pieces of at most this many bytes. ptyd gives every write
#: PTYD_WRITE_DEADLINE (10 s) to drain into the child, and a CLI that ingests a paste slowly cannot
#: take a long message in one: Antigravity 1.5.27 took 23,552 of a 24,309-byte message in 10 s
#: (live 2026-12-13), the tail and the paste terminator were dropped, the send was refused, and the
#: operator's retry stacked a second partial copy into the box. Each piece gets its own budget, so
#: the message lands whole however slowly the child reads, as long as it keeps reading.
_MESSAGE_CHUNK_BYTES = 2048
#: Bytes a piece must not END on. In ptyd's atomic ledger a write ending in CR/LF is a submit, so
#: a piece ending there would split one message into two turns; an ESC there would be carried into
#: the next piece as an escape sequence and eat its first character.
_PIECE_BAD_TAIL = b"\r\n\x1b"


def _message_pieces(payload: bytes, size: int = _MESSAGE_CHUNK_BYTES) -> list:
    """Split one atomic message into pieces of at most ``size`` bytes (a piece may grow by the
    paste markers) that concatenate back to ``payload`` exactly.

    A cut never splits a UTF-8 character (ptyd decodes each write on its own, so half a character
    would be recorded as U+FFFD), never leaves a piece ending in CR, LF or ESC, and never splits
    the bracketed-paste markers: when ``payload`` is wrapped, the body is cut and the first piece
    keeps the start marker, the last piece the end marker."""
    start, end = b"", b""
    body = bytes(payload)
    if body.startswith(_BRACKETED_PASTE_START) and body.endswith(_BRACKETED_PASTE_END) \
            and len(body) >= len(_BRACKETED_PASTE_START) + len(_BRACKETED_PASTE_END):
        start, end = _BRACKETED_PASTE_START, _BRACKETED_PASTE_END
        body = body[len(start):len(body) - len(end)]
    size = max(16, int(size))
    pieces, i, n = [], 0, len(body)
    while i < n:
        cut = min(i + size, n)
        if cut < n:
            # back off a UTF-8 continuation byte (10xxxxxx) so the cut lands on a lead byte
            while cut > i + 1 and (body[cut] & 0xC0) == 0x80:
                cut -= 1
            while cut > i + 1 and body[cut - 1] in _PIECE_BAD_TAIL:
                cut -= 1
            if cut <= i + 1:
                # a whole piece of newlines/ESCs: grow PAST the run instead (a longer piece
                # beats a piece that submits early); the end of the body is always a safe cut
                cut = min(i + size, n)
                while cut < n and (body[cut - 1] in _PIECE_BAD_TAIL
                                   or (body[cut] & 0xC0) == 0x80):
                    cut += 1
        pieces.append(body[i:cut])
        i = cut
    if not pieces:
        pieces = [b""]
    pieces[0] = start + pieces[0]
    pieces[-1] = pieces[-1] + end
    return pieces


def _send_message_in_pieces(pid: str, payload: bytes, *, source: str, sink: dict) -> bool:
    """Write one long human message as several atomic writes (see :data:`_MESSAGE_CHUNK_BYTES`).

    ptyd's atomic ledger accumulates writes with no trailing submit, so the pieces still make ONE
    pending message and the Enter that follows commits it as one turn. Every piece after the first
    is written with the ``own`` line guard: if anyone else typed into the line between pieces, the
    rest is refused rather than interleaved. A failed piece stops the send (returns False) with
    the pieces before it already in the box, exactly as a cut single write leaves it."""
    pieces = _message_pieces(payload)
    for n, piece in enumerate(pieces):
        if not _send_bytes(pid, piece, source=source, sink=sink, atomic=True,
                           line_guard="own" if n else ""):
            log.warning("long message to %s stopped at piece %d of %d (%d of %d bytes placed)",
                        pid, n + 1, len(pieces), sum(len(p) for p in pieces[:n]), len(payload))
            return False
    return True


def _recover_antigravity_first_swallow(pane_id: str, text: str, payload: bytes,
                                       source: str, ledger: dict, verify: dict,
                                       pane_cmd: str) -> dict:
    """Replay one positively proven Antigravity account-verification swallow, safely.

    The first write is already the sole human ledger event. Recovery is restricted to the
    live-page door, input sequence 1, a clear composer, a missing session echo, zero retry
    Enters, and the measured account-verification callout. During the bounded wait an exact
    late echo wins without replay. Before replay, the current input ledger must still end at
    the original sequence and the composer must still be empty, so concurrent operator input
    aborts recovery. The replay is deliberately unattributed: ptyd therefore keeps exactly
    one human event while the child receives the prompt once after eligibility is ready.
    """
    details = verify.get("submit_verify") if isinstance(verify, dict) else None
    try:
        input_seq = int(ledger.get("input_seq"))
    except (TypeError, ValueError):
        return verify
    if (pane_cmd not in ("antigravity", "agy")
            or str(source or "") != "observatory_sendbox"
            or input_seq != 1
            or not isinstance(details, dict)
            or details != {"ledger_event": True, "composer_cleared": True,
                           "session_echo": False, "extra_enters": 0}):
        return verify

    try:
        screen = holo_terminal.capture(pane_id, lines=config.PANE_VIEW_LINES) or ""
    except Exception:  # noqa: BLE001 — no positive boot shape means no replay
        screen = ""
    low = screen.lower()
    if "verifying your account" not in low and "verifying account" not in low:
        return verify

    import time as _time
    log.warning("Antigravity first prompt on pane %s triggered account verification; "
                "waiting for one guarded replay", pane_id)
    deadline = _time.monotonic() + _ANTIGRAVITY_FIRST_SWALLOW_RETRY_S
    while _time.monotonic() < deadline:
        if _session_shows_message(pane_id, text, pane_cmd):
            return _verify_submit(pane_id, text, None, ledger, pane_cmd)
        _time.sleep(min(1.0, max(0.0, deadline - _time.monotonic())))

    # No second human event or concurrent draft may have arrived during the long eligibility
    # wait. Either condition makes a replay ambiguous, so preserve the visible failure.
    current = ptyd_client.input_log(pane_id, after=input_seq)
    if (not isinstance(current, dict) or current.get("seq") != input_seq
            or current.get("events") != []):
        log.warning("Antigravity first-prompt replay aborted for pane %s "
                    "(input ledger advanced or became unreadable)", pane_id)
        return verify
    try:
        screen = holo_terminal.capture(pane_id, lines=config.PANE_VIEW_LINES) or ""
    except Exception:  # noqa: BLE001
        return verify
    box = _antigravity_composer_region(screen)
    logical = _logical_composer_lines(box, pane_cmd) if box is not None else None
    if logical is None or _flat_text("\n".join(logical)):
        log.warning("Antigravity first-prompt replay aborted for pane %s "
                    "(composer is unreadable or no longer empty)", pane_id)
        return verify

    if not _send_bytes(pane_id, payload, source=None, atomic=True):
        return verify
    _time.sleep(_PRE_ENTER_SETTLE_S)
    if not _send_bytes(pane_id, _KEY_TO_BYTES["Enter"], source=None):
        return verify
    recovered = _verify_submit(pane_id, text, None, ledger, pane_cmd)
    if recovered.get("submitted"):
        log.info("Antigravity first prompt on pane %s landed after guarded account replay "
                 "(human input_seq=%s retained)", pane_id, input_seq)
    return recovered


def _hold_lost(pid: str, held, ledger: dict, *, delivered: bool) -> dict:
    """The send's claim on the terminal input expired or was never valid (input_hold)."""
    why = getattr(held, "reason", "") or "the check of the terminal line took too long"
    log.warning("guarded send to %s stopped: terminal input hold lost (%s, delivered=%s)",
                pid, why, delivered)
    if delivered:
        msg = (f"{why} — the message text is in the terminal line but was NOT submitted "
               "(terminal typing may have joined it); finish or clear it in the terminal")
    else:
        msg = f"{why} — nothing was sent; send again"
    return {"ok": False, "sent": delivered, "submitted": False, "draft_conflict": True,
            "draft_kind": "hold_lost", "draft_where": "input_hold", "error": msg,
            **{k: v for k, v in ledger.items() if k in ("input_seq", "session_started_at",
                                                        "input_events")}}


def _draft_conflict(pid: str, ledger: dict, *, delivered: bool) -> dict:
    """A guarded message met someone else's unsent text in the pane's line (ptyd line_guard).

    ``delivered=False``: nothing was written — the terminal draft is untouched. ``True``: the
    message text is in the line but its Enter was refused because keystrokes from another writer
    arrived meanwhile, so NOTHING was submitted; the operator resolves the line in the terminal."""
    info = dict(ledger.get("line_refused") or {})
    log.warning("guarded send to %s refused by ptyd line_guard=%s (pending %s chars from %s)",
                pid, info.get("guard"), info.get("pending_chars"), info.get("pending_sources"))
    if delivered:
        msg = ("someone typed into the terminal while the message was being placed — "
               "nothing was submitted; the terminal line now holds both, finish or clear it "
               "there")
    else:
        msg = ("the terminal already holds an unsent draft — nothing was sent; submit or "
               "clear the draft in the terminal, then send again")
    return {"ok": False, "sent": delivered, "submitted": False, "draft_conflict": True,
            "draft_where": "ptyd_line", "draft_chars": info.get("pending_chars"),
            "draft_sources": info.get("pending_sources") or [], "error": msg,
            **{k: v for k, v in ledger.items() if k in ("input_seq", "session_started_at",
                                                        "input_events")}}


def _leave_mode_if_needed(target) -> None:
    """No-op: a raw PTY has no copy-mode/view-mode to swallow keys."""
    return None


# ---- THE POP-UP GUARD (2026-11-12, run 2026-11-12_0001) ------------------------------------
# This function is the one door every AUTOMATED write goes through — conveyor setup lines,
# briefings and nudges, crew briefings, loop-engine words and keys, calibration probes. Claude
# 2.1.322 drew a modal ("Try the new fullscreen renderer?") the train did not know, and the
# train's `/model opus` + Enter went straight through this door into it: the Enter picked "Yes",
# claude rewrote the operator's ~/.claude/settings.json. So before an automated write the door
# now reads the screen against the pop-up catalogue (common.popups) and refuses anything that
# could answer a pop-up it was not meant to: nothing at all into an UNKNOWN pop-up; into a known
# one, no text, and an Enter only when the cursor sits on the catalogue's answer row (see
# popups.automated_send_refusal). A person's input (a declared `source`, or `automated=False`)
# is NEVER refused — the operator may be typing "2" into that very menu on purpose; a text send
# into a pop-up only carries a `popup_warning` back.
_declared_popup = threading.local()


@contextlib.contextmanager
def answering_popup(popup_id: str):
    """Declare, for the sends made inside this block on this thread, which catalogue pop-up they
    deliberately answer — the one way an ``update-preflight-only`` pop-up (the codex update menu)
    may be answered: by the departure pre-flight's scratch pane, never a role pane."""
    prev = getattr(_declared_popup, "id", "")
    _declared_popup.id = popup_id
    try:
        yield
    finally:
        _declared_popup.id = prev


#: The automated send in flight on this thread: re-checked before EVERY write it makes (audit,
#: rework #1 — a once-per-call check let a second Enter of `keys=[enter, enter]` land in the
#: unknown menu the first Enter opened).
_popup_policy = threading.local()
#: A short beat before re-reading the screen for a later write of the same call, so the screen
#: shows what the previous key did. If the redraw is slower, the check sees the OLD cursor and
#: refuses — never the other way round.
_POPUP_RECHECK_SETTLE_S = 0.15
_BYTES_TO_KEY = {v: k for k, v in _KEY_TO_BYTES.items()}

# OWNERSHIP OF A DRAFT (audit reworks #5–#7). An input box holding text that is not a ready input
# cannot be told from an unknown menu drawn in column 0 between two plain rules, so `popups.detect`
# reads it UNKNOWN and an automated send fails closed. The one way through is ownership: the
# machine typed exactly that text itself, and it is STILL PENDING. This is that evidence, per pane:
# ONE input generation — the automated text writes since the box was last clear, counted from what
# ptyd reports it WROTE (`_note_machine_write`). `type_line` types a body in chunks over several
# calls and presses Enter in a separate one, which is why it is the pane's, not one call's.
#
# A generation ENDS (audit rework #7: a submitted "continue" used to own a later unknown menu whose
# one row read "continue"):
#   * (it is also bound to the input box's CONTEXT when it started — the lines right above the box
#     and any question below it, `popups.input_context` — and is not owned in any other: audit
#     rework #9, a CLI that redraws the box as a confirmation around the machine's own row);
#   * when an Enter lands: the text is submitted. It stays ownable only for a swallowed-Enter
#     RETRY (`type_line`'s second Enter), and only while the screen is EXACTLY the one the funnel
#     read right before that Enter — an Enter that took changes the screen (the box empties, or a
#     new menu or confirmation is drawn, even one quoting the submitted text: audit rework #8);
#     nothing else after a submit is ever owned;
#   * when the box is SEEN ready (empty, or a catalogued placeholder) by any reader — the funnel,
#     the send/boot gates, the loop (`note_input_seen`): at once for a submitted generation, and
#     for one still being typed once the screen has had time to draw it (`_SEEN_READY_AFTER_S`);
#   * on C-u, or any other key, that landed;
#   * on ANY input that is not the machine's: a person's send through this funnel, a keystroke from
#     the terminal relay (`api/ws.py`), any write made outside the guard.
_machine_typed: dict = {}
_machine_typed_lock = threading.Lock()
#: How many writes per pane are kept (a body is a few 400-char chunks; older writes cannot matter).
_MACHINE_TYPED_KEEP = 64
#: A box seen ready this long after the machine's last write is the CLI's real state, not a screen
#: that has not drawn the write yet (the funnel reads 0.05–0.4 s after each write).
_SEEN_READY_AFTER_S = 1.5
#: DIAGNOSTICS THAT TELL THE TRUTH (card 2026-11-28). The last record DROPPED per pane — when, by
#: which reader, by which rule, and what it held — so a later refusal can say "forgotten at
#: 00:06:31 because a ready input box was seen at screen row 43 ('>')" instead of "no starting
#: box" (run 2026-11-27_0007: the record had not been made without a box, it had been deleted).
_machine_forgotten: dict = {}
#: The last "draft not owned" reason logged per pane (one line per change, never one per poll).
_not_owned_logged: dict = {}

# ---- the pop-up log's door (card 2026-11-28) --------------------------------------------------
# This module writes no file (the read-only self-check), so a refused automated write and a
# delivery check are handed to a HOOK: `common.popup_log.install()` points it at the pop-up log in
# every process that drives panes. No hook = nothing but the `log` lines below.
_popup_event_hook = None


def set_popup_event_hook(hook) -> None:
    """Install ``hook(event: dict)`` — called for every refused automated write and every
    delivery check (``pane``, ``what``, ``decision``, ``reason``, ``screen``, ``key``, ``cli``)."""
    global _popup_event_hook
    _popup_event_hook = hook


def _emit_popup_event(**event) -> None:
    hook = _popup_event_hook
    if hook is None:
        return
    try:
        hook(event)
    except Exception as exc:  # noqa: BLE001 — a log line is never worth a failed send
        log.warning("pop-up event hook failed: %s", exc)


def _clock_text(wall: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(wall))


def _drop_record(pid: str, why: str, by: str) -> None:
    """End the machine's own-typing record on ``pid`` (the caller holds ``_machine_typed_lock``):
    remember what it held, and log ONE line — the pane, which reader dropped it, and by which
    rule. Nothing to drop: nothing is logged."""
    rec = _machine_typed.pop(pid, None)
    if rec is None:
        return
    writes = list(rec.get("writes") or [])
    now = time.time()
    _machine_forgotten[pid] = {"at": now, "why": why, "by": by, "writes": writes,
                               "submitted": bool(rec.get("submitted"))}
    _not_owned_logged.pop(pid, None)
    ago = time.monotonic() - rec.get("at", time.monotonic())
    text = " ".join("".join(writes).split())
    log.info("own-typing record on %s dropped by %s: %s — the %s line (%d write%s, %d chars, the "
             "last %.1f s ago) is no longer the machine's own", pid, by or "a reader", redact(why),
             "submitted" if rec.get("submitted") else "PENDING", len(writes),
             "" if len(writes) == 1 else "s", len(text), ago)


def _note_machine_write(pid: str, data: bytes, landed: bytes,
                        screen: Optional[str] = None) -> None:
    """Record what an AUTOMATED write actually put into the pane: ``landed`` is the part of
    ``data`` ptyd says it wrote (its ``written`` count; all of it on a bare ``ok``; nothing on a
    failure, a refusal or a raise). Never what was merely allowed or attempted (audit rework #6:
    a write that ptyd refused with ``written=0`` used to count as typed). A landed C-u (or any other
    key but Enter) ends the generation; a landed Enter submits it, keeping ``screen`` — what the
    funnel read right before that Enter — as the only context a retry may own it in."""
    landed = bytes(landed or b"")
    key = _BYTES_TO_KEY.get(bytes(data))
    with _machine_typed_lock:
        rec = _machine_typed.get(pid)
        if key is not None:
            if not landed:
                return                                    # the key never reached the pane
            if key == "Enter":
                if rec and not rec["submitted"]:
                    rec["submitted"] = True               # the generation is submitted
                    rec["submit_screen"] = (popups.flat(popups.context_tail(screen))
                                            if screen is not None else None)
                    rec["submitted_wall"] = time.time()
            else:
                # C-u cleared it; any other key ends it
                _drop_record(pid, "C-u cleared the line" if key == "C-u"
                             else f"the key {key} landed (any key but Enter ends the line)",
                             "the send funnel")
            return
        text = landed.replace(_BRACKETED_PASTE_START, b"").replace(
            _BRACKETED_PASTE_END, b"").decode("utf-8", "ignore")
        if not text:
            return
        if rec is None or rec["submitted"]:
            if rec is not None:
                _drop_record(pid, f"its Enter landed at {_clock_text(rec.get('submitted_wall') or time.time())} "
                                  f"(a submit) and a new line began", "the send funnel")
            # a NEW generation, bound to the input box's CONTEXT as the funnel saw it right before
            # this first write (audit rework #9) — no screen, no context: never ownable
            rec = {"writes": [], "submitted": False,
                   "context": popups.input_context(screen) if screen is not None else None,
                   "started_read": screen is not None}
            _machine_typed[pid] = rec
        rec["writes"] = (rec["writes"] + [text])[-_MACHINE_TYPED_KEEP:]
        rec["at"] = time.monotonic()


def draft_ownership(pane_id, view, screen: Optional[str] = None) -> tuple:
    """``(owned, why_not, own_text)`` for ``view`` (read from ``screen``) on ``pane_id`` — the
    reasoned form of :func:`owns_draft` (card 2026-11-28: its log tells the cases apart).

    ``owned``: :func:`owns_draft`'s answer. ``why_not`` (``""`` when owned), in plain words:
    ``no record (forgotten at 00:06:31: <rule> — by <reader>)``, ``no record (the machine has
    typed nothing pending into this pane)``, ``the record has no starting box (...)``, ``the
    context changed (...)``, ``the record was submitted ...``, or ``the box holds text the machine
    did not type``. ``own_text``: the box's text IS the machine's own typing — of the current
    record, or of the one last dropped on this pane — so a refusal says "the suite's own text, no
    longer counted as its own", never "a pop-up the suite does not recognise". It never makes a
    draft owned: the refusal stands."""
    pid = str(pane_id)
    with _machine_typed_lock:
        rec = _machine_typed.get(pid)
        writes = list(rec["writes"]) if rec else []
        submitted = bool(rec and rec["submitted"])
        submit_screen = rec.get("submit_screen") if rec else None
        context = rec.get("context") if rec else None
        started_read = bool(rec and rec.get("started_read", True))
        gone = dict(_machine_forgotten.get(pid) or {})
    if screen is None:
        return False, "no screen was read", False
    if rec is None:
        if gone:
            mine = popups.owns_draft(view, gone.get("writes") or [])
            return (False, f"no record (forgotten at {_clock_text(gone['at'])}: {gone['why']} — "
                           f"by {gone['by'] or 'a reader'})", mine)
        return False, "no record (the machine has typed nothing pending into this pane)", False
    mine = popups.owns_draft(view, writes)
    if submitted and (submit_screen is None
                      or popups.flat(popups.context_tail(screen)) != submit_screen):
        return (False, "the record was submitted (its Enter landed) and the screen has changed "
                       "since — only an unchanged screen may take a retry Enter", mine)
    if not submitted:
        now = popups.input_context(screen)
        if context is None:
            return (False, "the record has no starting box (its first write was made "
                    + ("while no input box was drawn" if started_read else "with no screen read")
                    + ")", mine)
        if now is None:
            return False, "the context changed (no input box is drawn now)", mine
        if not popups.same_input_context(context, now):
            return False, f"the context changed ({_context_change_detail(context, now)})", mine
    if mine:
        return True, "", True
    return False, "the box holds text the machine did not type", False


def owns_draft(pane_id, view, screen: Optional[str] = None) -> bool:
    """True iff ``view`` (read from ``screen``) is unknown only because an input box holds text that
    is not a ready input, and that text is this process's own PENDING automated typing into
    ``pane_id`` (:func:`common.popups.owns_draft`): the current generation, or — after its Enter
    landed — a swallowed-Enter retry, which needs ``screen`` to be EXACTLY the screen the funnel read
    right before that Enter (audit rework #8: a new menu or confirmation drawn on the Enter, even
    one quoting the submitted text, is a changed screen). A PENDING generation is owned only while
    ``screen`` still shows the input-box context it was started in
    (:func:`common.popups.same_input_context` — audit rework #9: a CLI that turns the box into a
    confirmation around the machine's own row changes it). No screen given: nothing is owned. The
    send gate and the loop ask this too, so the train's own unsubmitted text is never reported as
    "a pop-up" — and nothing else is excused.

    A draft that is NOT owned logs ONE line saying why (:func:`draft_ownership`), once per
    change of reason per pane."""
    owned, why, _mine = draft_ownership(pane_id, view, screen)
    if not owned and screen is not None and getattr(view, "draft", ""):
        _log_not_owned(pane_id, why)
    return owned


def _log_not_owned(pane_id, why: str) -> None:
    """``draft on <pane> not owned: <why>`` — once per change of reason (a poll every few
    seconds over the same draft logs it once)."""
    pid = str(pane_id)
    with _machine_typed_lock:
        if _not_owned_logged.get(pid) == why:
            return
        _not_owned_logged[pid] = why
    if why.startswith("the context changed ("):
        log.info("draft context changed on %s (draft not owned): %s", pid,
                 redact(why[len("the context changed ("):-1]))
    else:
        log.info("draft on %s not owned: %s", pid, redact(why))


def _context_change_detail(started, now) -> str:
    """WHICH lines around the box differ when a pending draft loses its context, so a guard stop
    names its cause (run 2026-11-18_0048 could not be reconstructed afterwards) — as COUNTS and row
    positions only, never the lines' text (audit rework #4 of card send-gate-finish-the-train-s-
    own-send: this reason reaches the refusal, the hold and the pop-up log, and a row of a quoted
    value above the box must not)."""
    try:
        old_above = set(started[0])
        old_below = {norm for norm, _raw in started[1]}
        new_above = [k for k, ln in enumerate(now[0]) if ln not in old_above]
        gone_above = [ln for ln in started[0] if ln not in set(now[0])]
        new_below = [k for k, (norm, _raw) in enumerate(now[1]) if norm not in old_below]
        top = len(now[0])
        return (f"{len(new_above)} new line(s) above the box"
                + (f" (rows {', '.join(str(k - top) for k in new_above[-6:])} from it)"
                   if new_above else "")
                + f"; {len(gone_above)} gone above; {len(new_below)} new below"
                + (f" (rows +{', +'.join(str(k + 1) for k in new_below[:6])})" if new_below
                   else ""))
    except Exception:  # noqa: BLE001 — a diagnostic never breaks the guard
        return "the lines around the box differ"


#: How long after the machine's last write its own typing still counts as IN PROGRESS: longer
#: than a chunked line, its landed-check polls and retries take; shorter than any hold.
_OWN_TYPING_WINDOW_S = 30.0


def _own_typing_in_progress(pane_id, data: bytes) -> bool:
    """True iff ``data`` CONTINUES the machine's own line in ``pane_id``: a further text chunk or
    the Enter that submits it, while that line is still pending (typed, not yet submitted, last
    write under :data:`_OWN_TYPING_WINDOW_S` ago). The first write of a line is never one -- it is
    checked against the screen as before; so is any other key (a C-u starts a new line)."""
    key = _BYTES_TO_KEY.get(bytes(data))
    if key not in (None, "Enter"):
        return False
    with _machine_typed_lock:
        rec = _machine_typed.get(str(pane_id))
        return bool(rec and not rec["submitted"] and rec["writes"]
                    and time.monotonic() - rec.get("at", 0.0) <= _OWN_TYPING_WINDOW_S)


def pending_machine_text(pane_id) -> str:
    """The text the MACHINE typed into ``pane_id`` that was never submitted (its Enter never
    landed) and that no reader has since seen leave the live box — ``""`` when none. Read-only.

    An engine asks this BEFORE it types a new message (audit rework #6): a word still pending in
    the box is never typed again on top of itself — "look once, then finish" would otherwise take
    the new copy as the rest of the old line and finish it, two copies in one draft."""
    with _machine_typed_lock:
        rec = _machine_typed.get(str(pane_id))
        if not rec or rec["submitted"] or not rec["writes"]:
            return ""
        return "".join(rec["writes"])


def note_input_seen(pane_id, screen: str, *, by: str = "") -> None:
    """A reader has just seen ``screen`` on ``pane_id``: if THE LIVE input box is READY (empty, or
    a catalogued placeholder — :func:`common.popups.live_input_box`), the machine's text is no
    longer pending there, so its ownership ends (see the block above). ``by`` names the reader
    (the send funnel, the turn loop's poll, the send gate, the Crew Deck driver …) for the ONE
    line logged when this drops a record.

    The live box ONLY (card 2026-11-28): a stale empty frame higher up the screen — antigravity's
    leftover from its "Generating..." state — once ended the train's record while the real box at
    the bottom held the train's turn line, and the Enter 4.5 s later was refused."""
    box = popups.live_input_box(screen)
    if box is None or not box.ready:
        return
    pid = str(pane_id)
    with _machine_typed_lock:
        rec = _machine_typed.get(pid)
        if rec and (rec["submitted"]
                    or time.monotonic() - rec.get("at", 0.0) >= _SEEN_READY_AFTER_S):
            _drop_record(pid, f"a ready input box was seen at {box.where()}"
                              + (" after its Enter landed (a submit)" if rec["submitted"] else ""),
                         by or "a reader")


def forget_machine_typing(pane_id=None, *, why: str = "", by: str = "") -> None:
    """Drop the ownership record of one pane (or all): input that is not the machine's reached it
    (a person's send or keystroke), it closed, or a test wants a clean slate (no pane: every
    record, and every remembered drop, is cleared)."""
    with _machine_typed_lock:
        if pane_id is None:
            _machine_typed.clear()
            _machine_forgotten.clear()
            _not_owned_logged.clear()
        else:
            _drop_record(str(pane_id), why or "a person's input reached the pane (a keystroke "
                                              "from the terminal, or a send that is not the "
                                              "machine's)", by or "the terminal relay")


# ---- THE SEND GATE'S READ, RETRIED (card send-gate-finish-the-train-s-own-send) ----------------
# Run 2026-11-27_0006, 15:39–15:41, lane 2: the train typed its own turn line into the Codex
# auditor's pane, and the gate's read before the Enter failed once — the machine was busy, the
# pane is 300 x 300, and the read's limit is 5 s (the same read answered in 3.3 s on a quiet
# machine afterwards). The Enter was refused and the run held for a human, with nothing wrong in
# the pane. A read that fails is now tried again — each try waiting longer for ptyd, a short
# back-off between — before the gate refuses, and the refusal says what failed: "timed out after
# N s" apart from "unreachable" and "non-200".
#: How long each try waits for ptyd's screen (the first is the usual :data:`holo_terminal.
#: _PTYD_TIMEOUT_S`).
_GATE_READ_TIMEOUTS_S = (5.0, 8.0, 12.0)
#: The pause before the 2nd and the 3rd try.
_GATE_READ_BACKOFF_S = (0.5, 1.0)


def _read_failures_said(fails: list) -> str:
    """Several failed tries in words: ``timed out after 12 s (3 tries: 5 s, 8 s, 12 s)`` when each
    timed out, ``failed 3 times: timed out after 5 s; unreachable (ConnectError); …`` otherwise —
    "unreachable" and "non-200" said only when that is what happened."""
    if not fails:
        return "failed"
    n = len(fails)
    tries = f"{n} {'try' if n == 1 else 'tries'}"
    timed = [f[len("timed out after "):] for f in fails if f.startswith("timed out after ")]
    if len(timed) == n:
        return (f"timed out after {timed[-1]}" if n == 1
                else f"timed out after {timed[-1]} ({tries}: {', '.join(timed)})")
    if len(set(fails)) == 1:
        return fails[0] if n == 1 else f"{fails[0]} ({tries})"
    return f"failed {n} times: " + "; ".join(fails)


def gate_screen(pane_id, *, rows: Optional[int] = None) -> tuple:
    """``(screen, why)`` — THE SEND GATE'S READ of ``pane_id``'s visible screen, RETRIED: up to
    ``len(_GATE_READ_TIMEOUTS_S)`` tries, each waiting longer, with a short back-off between.
    ``rows``: read only the screen's last ``rows`` rows of text (the gate's bounded read,
    :func:`common.popups.gate_read_rows`); ``None``: the whole screen. ``screen`` is ``None`` only
    when every try failed; ``why`` then says what failed, in words (:func:`_read_failures_said`),
    else ``""``. Read-only."""
    pid = str(pane_id)
    fails: list = []
    for k, limit in enumerate(_GATE_READ_TIMEOUTS_S):
        if k:
            time.sleep(_GATE_READ_BACKOFF_S[min(k - 1, len(_GATE_READ_BACKOFF_S) - 1)])
        try:
            with holo_terminal.read_timeout(limit), holo_terminal.read_rows(rows):
                screen = holo_terminal.capture_checked(pid)
            failed = "" if screen is not None else str(
                getattr(ptyd_client, "last_read_failure", lambda: "")() or "")
        except Exception as exc:  # noqa: BLE001 — unreadable: try again, then refuse
            screen, failed = None, f"error ({type(exc).__name__})"
        if screen is not None:
            if fails:
                log.info("send gate: the screen of %s was read on try %d (before: %s)", pid, k + 1,
                         "; ".join(fails))
            return screen, ""
        fails.append(failed or "ptyd unreachable, timeout or non-200")
    return None, _read_failures_said(fails)


# ---- WHAT THE ENGINE LAST TYPED, PER PANE (card send-gate-finish-the-train-s-own-send) ----------
# The automated line the funnel last put into each pane — from the first text write after a clear
# (C-u) or after the previous line's Enter, to the Enter that submits it. Unlike the own-typing
# record above (``_machine_typed``, which a ready box, a person's key or a submit ends), it is
# kept until the engine types its next line there: it is the engine's MEMORY of its own send,
# for :func:`finish_own_send`. ``entered``: its Enter went in — then it is never pressed again.
_engine_lines: dict = {}
#: How many panes' last lines are kept (the oldest is forgotten first).
_ENGINE_LINES_KEEP = 256


def _note_engine_line(pid: str, data: bytes, landed: bytes) -> None:
    """Keep what an AUTOMATED write put into ``pid`` (``landed``: ptyd's committed bytes): text
    adds to the pane's current line (a new one after an Enter), an Enter marks it entered, a C-u
    or any other key ends it."""
    landed = bytes(landed or b"")
    if not landed:
        return
    key = _BYTES_TO_KEY.get(bytes(data))
    with _machine_typed_lock:
        rec = _engine_lines.get(pid)
        if key == "Enter":
            if rec is not None and not rec["entered"]:
                rec["entered"], rec["entered_at"] = True, time.time()
            return
        if key is not None:
            _engine_lines.pop(pid, None)                 # C-u cleared it; any other key ends it
            return
        text = landed.replace(_BRACKETED_PASTE_START, b"").replace(
            _BRACKETED_PASTE_END, b"").decode("utf-8", "ignore")
        if not text:
            return
        if rec is None or rec["entered"]:
            rec = {"text": "", "entered": False}
            _engine_lines.pop(pid, None)
            _engine_lines[pid] = rec
            while len(_engine_lines) > _ENGINE_LINES_KEEP:
                _engine_lines.pop(next(iter(_engine_lines)))
        rec["text"] += text
        rec["at"] = time.time()


def engine_line(pane_id) -> Optional[dict]:
    """``{"text", "entered", "at"}`` — the line the engine last typed into ``pane_id`` (a copy),
    or ``None``. Read-only."""
    with _machine_typed_lock:
        rec = _engine_lines.get(str(pane_id))
        return dict(rec) if rec is not None else None


#: The engine's own line whose ONE Enter :func:`finish_own_send` is pressing on THIS thread:
#: ``{"pid", "text", "screen", "runtime"}`` — ``screen`` is the FINAL look, read right before the
#: Enter; the funnel decides on it (no read of its own, no "look once, then finish" shortcut) and
#: lets that one Enter in only while it shows the box holding exactly ``text`` and no pop-up. The
#: input line itself is guarded at the commit by ptyd (``line_guard="exact"``).
_finishing = threading.local()


def _finishing_refusal(target, data: bytes, pol: dict) -> str:
    """Why the funnel refuses the declared finishing Enter (``""`` = it goes in)."""
    decl = getattr(_finishing, "decl", None) or {}
    if _BYTES_TO_KEY.get(bytes(data)) != "Enter":
        return "refused: finishing the engine's own send presses Enter and nothing else"
    screen = decl.get("screen")
    if screen is None:
        return "refused: no final look at the pane before the Enter"
    rt = decl.get("runtime") or pol.get("runtime") or ""
    view = popups.gate_detect(screen, rt)
    if view.showing and not (view.state == "unknown" and view.draft and not view.rows):
        return f"refused: the pane is showing {view.describe()}"
    rows = _own_box_rows(screen, rt)
    if rows is None:
        return "refused: no input box found on the final look"
    if not popups.box_holds_exactly(rows, decl.get("text") or ""):
        return ("refused: on the final look the box no longer holds exactly the engine's own "
                "text")
    pol["screen"] = screen
    return ""


def _own_box_rows(screen: Optional[str], runtime: str = ""):
    """The rows of ``screen``'s live input box as drawn: THE live framed box
    (:func:`common.popups.live_input_box` — an ``InputBox``), else a floating composer's lines
    (opencode, found by its border rows — the funnel's own composer reader). ``None``: no box."""
    if screen is None:
        return None
    box = popups.live_input_box(screen, runtime)
    if box is not None:
        return box
    parts = _split_screen(screen, runtime)
    if parts is None:
        return None
    return [ln for ln in _logical_composer_lines(parts[1], runtime) if ln.strip()]


def _box_ready(screen: Optional[str], runtime: str = "") -> bool:
    """THE live input box (or floating composer) is EMPTY: nothing, or one catalogued
    placeholder."""
    rows = _own_box_rows(screen, runtime)
    if rows is None:
        return False
    if isinstance(rows, popups.InputBox):
        return rows.ready
    return not rows or (len(rows) == 1 and popups.is_placeholder(rows[0], runtime))


def _popup_write_refusal(target, data: bytes) -> str:
    """Why the automated write of ``data`` to ``target`` must not happen now ('' = go).

    Reads the screen THEN (never a prediction): the cursor an Enter would confirm is the cursor
    on screen. A screen that cannot be read refuses — an automated send is never made blind. Only
    active while :func:`_send_to_pane_by_id` runs an automated send; a person's input never gets
    here."""
    pol = getattr(_popup_policy, "active", None)
    if pol is None or pol["pid"] != str(target):
        return ""
    if pol.get("refused"):
        return pol["refused"]
    pol["answers"] = None                # set below only for a key that answers a known pop-up
    decl = getattr(_finishing, "decl", None)
    if decl and decl.get("pid") == str(target):
        # FINISHING THE ENGINE'S OWN SEND (finish_own_send): decided on the FINAL snapshot taken
        # inside the input hold, and only by the recovery's own rule
        refusal = _finishing_refusal(target, data, pol)
        pol["writes"] += 1
        if refusal:
            pol["refused"], pol["view"] = refusal, None
            _popup_policy.refused = refusal
            _emit_popup_event(pane=str(target), what="own-send", decision="refused",
                              reason=refusal, screen=decl.get("screen"),
                              cli=pol.get("runtime", ""))
        return refusal
    if pol["writes"]:
        import time as _time
        _time.sleep(_POPUP_RECHECK_SETTLE_S)
    # The screen, read through the CHECKED capture: a blank screen is "", a read that failed (ptyd
    # unreachable, a timeout, a non-200, a raise) is None — and None refuses. RETRIED first, and
    # BOUNDED to what the check needs (card send-gate-finish-the-train-s-own-send): the last rows of
    # text for a CLI that draws its box and menus at the bottom, the WHOLE screen for one that may
    # draw them anywhere (audit rework #2: a fixed 40-row tail missed a menu OpenCode centres ~150
    # rows up a 300-row pane) or whose runtime is unknown.
    bounded = popups.gate_read_rows(pol["runtime"])
    screen, why = gate_screen(target, rows=bounded)
    if screen is None:
        pol["refused"] = (f"refused: the pane's screen could not be read — the read {why} — an "
                          f"automated send is never made without looking")
        pol["view"] = None
        _popup_policy.refused = pol["refused"]
        _emit_popup_event(pane=str(target), what=f"read-failed: {why}",
                          decision="refused", reason=pol["refused"], screen=None,
                          cli=pol.get("runtime", ""))
        return pol["refused"]
    note_input_seen(target, screen, by="the send funnel")
    pol["screen"] = screen               # the context a landed Enter is recorded with (rework #8)
    if _own_typing_in_progress(target, data):
        # LOOK ONCE, THEN FINISH (the operator, 2026-11-19: "after the first initial engine sending
        # text second round should always send enter"). The screen was checked before the
        # machine's first write of this line; the rest of the line and its Enter go without a
        # second look. Every second look so far was a false alarm (a tip row, a hint the CLI hid
        # while typing, a height-capped box) that froze a run as an ENGINE ERROR.
        pol["writes"] += 1
        return ""
    label = _BYTES_TO_KEY.get(bytes(data))
    # THE GATE'S WINDOW: what waits for a key is decided on the screen's last rows of text for a
    # CLI that draws its box and its menus at the bottom — the detector gets the whole RECEIVED
    # screen and redacts all of it before it looks at its window (popups.gate_detect); a draft's
    # context is bound to the same rows by every reader (popups.input_context).
    view = popups.gate_detect(screen, pol["runtime"])
    if view.draft:
        owned, why_not, mine = draft_ownership(target, view, screen)
        if owned:
            view = popups.View()     # the box holds what the machine itself typed — not a menu
        else:
            _log_not_owned(target, why_not)
            if mine:
                # STILL REFUSED (the safety rule) — but said as what it is: the machine's own
                # text whose record no longer counts it (card 2026-11-28), never "a pop-up".
                view = dataclasses.replace(view, own_text=why_not)
    refusal = popups.automated_send_refusal(
        view, text=None if label else bytes(data).decode("utf-8", "replace"),
        keys=(label,) if label else (), answering=pol["answering"])
    pol["writes"] += 1
    pol["answers"] = None
    if not refusal:
        if not view.showing:
            _emit_popup_event(pane=str(target), clear=True)   # a clear read closes a sighting
        else:
            pol["answers"] = _answer_of(view, label, data)
            pol["answer_view"] = view
    if refusal:
        evidence = screen
        if bounded:
            # EVERYTHING THAT LEAVES THE GUARD COMES FROM THE WHOLE SCREEN (audit rework #2 of
            # card send-gate-finish-the-train-s-own-send): the bounded read decided, but a value
            # that wrapped from above its margin cannot be redacted from it. One more read, whole
            # and unretried, gives the excerpt its full redaction context — the reason is rebuilt
            # from it; if that read fails, the refusal carries no excerpt at all.
            whole = _whole_screen(target)
            full = popups.gate_detect(whole, pol["runtime"]) if whole is not None else None
            same = full is not None and (full.state, full.id) == (view.state, view.id)
            hidden = popups.REDACTED
            if same and (full.public_rows is not None or not view.rows) and \
                    len(full.public_rows or []) == len(view.rows):
                view = dataclasses.replace(
                    view, excerpt=full.excerpt, public_rows=list(full.public_rows or []),
                    public_draft=(full.public_draft if full.public_draft is not None
                                  else (hidden if view.draft else None)))
            else:
                # no whole-screen context for it: nothing of the screen leaves the guard
                view = dataclasses.replace(view, excerpt="",
                                           public_rows=[hidden] * len(view.rows),
                                           public_draft=hidden if view.draft else None)
            refusal = popups.automated_send_refusal(
                view, text=None if label else bytes(data).decode("utf-8", "replace"),
                keys=(label,) if label else (), answering=pol["answering"]) or refusal
            evidence = whole
        pol["refused"], pol["view"] = refusal, view
        _popup_policy.refused = refusal
        pol["evidence"] = evidence if evidence is not None else ""
        _emit_popup_event(pane=str(target), what=view.what or pol["answering"] or "unknown",
                          decision="refused", reason=refusal, screen=evidence,
                          key=view.excerpt or refusal, cli=pol.get("runtime", ""))
    return refusal


def _whole_screen(target) -> Optional[str]:
    """The pane's WHOLE visible screen, one checked read (``None`` when it cannot be read)."""
    try:
        return holo_terminal.capture_checked(str(target))
    except Exception:  # noqa: BLE001 — evidence is best effort; the refusal stands either way
        return None


def _answer_of(view, label: Optional[str], data: bytes) -> Optional[str]:
    """The ``answered: <row or key>`` an allowed write is about to give a KNOWN pop-up — the key
    that picks (Enter on the answer row), closes (Esc on a dismiss entry) or the bracket digit.
    ``None`` for a move (an arrow), a picker the suite opened itself, or anything else."""
    p = getattr(view, "entry", None)
    if view.state != "known" or p is None or p.kind == popups.PICKER:
        return None
    if label == "Enter":
        return f"answered: {p.answer}" if p.answer else "answered: Enter"
    if label == "Escape":
        return "answered: Esc"
    if label is None and view.keys and bytes(data).decode("utf-8", "replace") in view.keys:
        return f"answered: {p.answer or bytes(data).decode('utf-8', 'replace')}"
    return None


def _committed_in_this_send(pid: str) -> bool:
    """Bytes of the automated send now running on ``pid`` were committed (ptyd's own count)."""
    pol = getattr(_popup_policy, "active", None)
    return bool(pol and pol.get("pid") == str(pid) and int(pol.get("landed") or 0) > 0)


def person_input_since(pane_id, since: float) -> bool:
    """True iff a PERSON's input (a terminal keystroke, a send that is not the machine's) reached
    ``pane_id`` at or after wall time ``since`` — it ended the machine's own-typing record there.
    Read-only: an engine that left a NOT DELIVERED message in a box asks it to know the operator
    stepped in (audit rework #7)."""
    with _machine_typed_lock:
        gone = dict(_machine_forgotten.get(str(pane_id)) or {})
    return bool(float(gone.get("at") or 0.0) >= float(since)
                and str(gone.get("why") or "").startswith("a person's input"))


def _popup_refused_result() -> Optional[dict]:
    """The result of an automated send the pop-up guard stopped (``None`` if it did not)."""
    pol = getattr(_popup_policy, "active", None)
    if not pol or not pol.get("refused"):
        return None
    view = pol.get("view")
    # ``sent``: bytes of this send were COMMITTED before the refusal (the body went in, its Enter
    # did not) — ptyd's own count, never a guess from the guard's reads (audit rework #6: a body
    # whose Enter met an unreadable screen was reported unsent, and the loop engine typed it again)
    return {"ok": False, "sent": int(pol.get("landed") or 0) > 0, "error": pol["refused"],
            "popup_guard": "refused",
            "screen_text": str(pol.get("evidence") if "evidence" in pol
                               else pol.get("screen") or ""),
            "popup": view.as_dict() if view is not None else {"state": "unreadable", "id": "",
                                                               "screen": ""}}


# ---- "WAS IT DELIVERED?" (card 2026-11-28; owner: "check whether the message got sent, and if
# not, an error") ----------------------------------------------------------------------------------
# After an engine (the train, the Crew Deck driver, the loop engine) submitted a message through
# this funnel, it asks ONE shared, READ-ONLY question: did the text leave the pane's input box?
# It never presses a key — no second Enter, no retype. Finishing an engine's OWN send whose Enter
# the gate refused is :func:`finish_own_send` below (one Enter, then this same check). A human
# send keeps `_verify_submit` above (it presses retry Enters, so no engine uses it).
#: How many reads, and how far apart, before a send whose text is still in the box is called
#: NOT DELIVERED (a CLI may take a beat to clear its box after the Enter).
_DELIVERY_POLLS = 6
_DELIVERY_POLL_S = 0.5


#: The idle hints of the CLIs whose composer the guard does not frame, matched by SHAPE for the
#: delivery gate only: opencode ``Ask anything... "Fix a TODO in the codebase"`` (fixture
#: ``opencode_composer_300rows_idle.txt``) and qwen ``Type your message or @path/to/file`` (the
#: qwen corpus, 33 of 45 screens). kimi's idle composer is blank (53 of 59).
_COMPOSER_IDLE_HINT_RES = (re.compile(r'^Ask anything(?:\.\.\.|\u2026)\s*"[^"]*"$'),
                           re.compile(r"^Type your message or @path/to/file$"))
#: A leading prompt glyph a composer region may still carry (qwen's ``*``).
_COMPOSER_GLYPH_RE = re.compile(r"^[*>❯›]\s*")


def _composer_region_empty(logical: list, runtime: str = "") -> bool:
    """The caller's composer region (no framed box) holds nothing but blank rows, a catalogued
    placeholder, or an idle hint (:data:`_COMPOSER_IDLE_HINT_RES`) — EMPTY for the delivery
    gate's OR half."""
    joined = " ".join(" ".join(str(ln) for ln in logical).split())
    joined = _COMPOSER_GLYPH_RE.sub("", joined)
    return (not joined or popups.is_placeholder(joined, runtime)
            or any(rx.match(joined) for rx in _COMPOSER_IDLE_HINT_RES))


def confirm_delivery(pane_id, text: str, *, runtime: str = "", kind: str = "message",
                     polls: Optional[int] = None, poll_s: Optional[float] = None,
                     read: Optional[Callable[[], Optional[str]]] = None,
                     before: Optional[str] = None,
                     landed: Optional[bool] = None) -> dict:
    """``{"delivered", "state", "why", "line", "proven"}`` for the message ``text`` an engine has
    just submitted into ``pane_id`` — READ-ONLY, bounded (:data:`_DELIVERY_POLLS` reads), never a
    key: no second Enter, no retype.

    ``line`` is ``DELIVERED`` or ``NOT DELIVERED: <why>`` (:func:`common.popups.delivery_verdict`,
    on THE live input box). The gate is AND, then OR (owner, 2026-11-28): for the first
    :data:`_DELIVERY_POLLS` reads DELIVERED needs POSITIVE ACCEPTANCE — the message echoed above the
    box (one copy more than on ``before``, the screen read before the send) or a turn started;
    after them ONE sign on the last screen is enough (:func:`common.popups.delivery_or_verdict`):
    a busy line, the echo, or the live box no longer holding the message.
    ``proven`` is True for what the screen shows for certain: accepted, or still in the box. The
    verdict is handed to the pop-up log (``what: delivery:<kind>``) and logged here. ``read``: the
    caller's own screen reader (``None`` = not read); default the funnel's checked capture.
    ``landed``: the sender saw the message in the input box before its Enter (its own look) —
    only then does an emptied box count as taken in the OR half."""
    pid = str(pane_id)
    n = max(1, _DELIVERY_POLLS if polls is None else int(polls))
    gap = _DELIVERY_POLL_S if poll_s is None else float(poll_s)
    state, why, screen = "unread", "screen read failed", None
    for k in range(n):
        try:
            screen = read() if read is not None else holo_terminal.capture_checked(pid)
            failed = "" if screen is not None else str(
                getattr(ptyd_client, "last_read_failure", lambda: "")() or "")
        except Exception as exc:  # noqa: BLE001 — an unread screen proves nothing either way
            screen, failed = None, f"error ({type(exc).__name__})"
        held = transcript = region_empty = None
        if screen is not None and popups.live_input_box(screen, runtime) is None:
            # No framed box (opencode's floating composer …): the funnel's own composer region,
            # located by its border rows, says whether the text is still in it and what is above.
            parts = _split_screen(screen, runtime)
            if parts is not None:
                transcript = parts[0]
                logical = _logical_composer_lines(parts[1], runtime)
                region_empty = _composer_region_empty(logical, runtime)
                held = (any(m in _flat_text("\n".join(logical)).lower()
                            for m in _COMPOSER_PASTE_MARKERS)
                        or _message_matches_region(text, logical, anchored=True))
        state, why = popups.delivery_verdict(screen, text, runtime, before=before, held=held,
                                             transcript=transcript)
        if state == "unread" and failed:
            why = f"screen read failed: {failed}"
        if state == "delivered":
            break
        if k < n - 1:
            time.sleep(gap)
    if state != "delivered" and screen is not None:
        # THE GATE TURNS FROM AND TO OR (owner, 2026-11-28): the reads above wanted positive proof
        # against the screen from before the send; after those few seconds ONE sign is enough —
        # a busy line, the echo, or the live box no longer holding the message. A recognised
        # pop-up and the text still in the box keep their own answers (popups.delivery_or_verdict).
        state, why = popups.delivery_or_verdict(screen, text, runtime, held=held,
                                                transcript=transcript, landed=landed,
                                                region_empty=region_empty, before=before)
    return report_delivery(pid, text, state=state, why=why, kind=kind, runtime=runtime,
                           screen=screen)


def delivery_before(pane_id) -> dict:
    """What a sender reads RIGHT BEFORE it types a message, for :func:`confirm_delivery`:
    ``{"screen": <the whole screen, or None if it could not be read>, "runtime": <the pane's
    CLI>}`` — read-only. Delivery counts only on NEW evidence against this screen."""
    pid = str(pane_id)
    try:
        screen = holo_terminal.capture_checked(pid)
    except Exception:  # noqa: BLE001 — an unread "before" proves nothing (no DELIVERED on it)
        screen = None
    runtime = ""
    try:
        row = next((p for p in holo_terminal.list_panes() if p.get("pane_id") == pid), None)
        runtime = popups.runtime_of(str((row or {}).get("command") or ""))
    except Exception:  # noqa: BLE001
        runtime = ""
    return {"screen": screen, "runtime": runtime}


def report_delivery(pane_id, text: str, *, state: str, why: str, kind: str = "message",
                    runtime: str = "", screen: Optional[str] = None) -> dict:
    """Say the delivery verdict of one engine message — ONE vocabulary for every engine: the
    ``DELIVERED`` / ``NOT DELIVERED: <why>`` line in ``obs.log``, the pop-up log event (with the
    screen saved when it was not delivered), and the result dict :func:`confirm_delivery` returns.
    The Crew Deck driver, whose own composer check already proved the box emptied or held, reports
    through here without reading the pane again."""
    pid = str(pane_id)
    delivered = state == "delivered"
    line = "DELIVERED" if delivered else f"NOT DELIVERED: {why}"
    out = {"delivered": delivered, "state": state, "why": why, "line": line,
           "proven": state in ("delivered", "still")}
    if not delivered and screen:
        out["screen"] = screen          # the capture a NOT DELIVERED hold saves beside its line
    # the message itself is never logged (it may hold anything a person or a ruling put in it):
    # its kind, its length and the verdict say which send it was
    n = len(" ".join(str(text).split()))
    # every copy of the reason redacted — `line` carries it too (audit rework #3)
    (log.info if delivered else log.warning)("%s — the %s message (%d chars) to %s", redact(line),
                                             kind, n, pid)
    _emit_popup_event(pane=pid, what=f"delivery:{kind}", decision=line,
                      reason=f"{why} — the {kind} message ({n} chars)",
                      screen=None if delivered else screen,
                      save=not delivered and screen is not None, dedupe=False, cli=runtime)
    return out


# ---- FINISH THE ENGINE'S OWN SEND (card send-gate-finish-the-train-s-own-send) -----------------
# The owner's rule (2026-11-27): when the box holds only the engine's own text and no pop-up shows,
# the engine presses Enter itself — ONCE. Every engine that drives panes (the train, the Crew Deck
# driver, the loop engine) asks this ONE helper; none keeps a copy.
#: How often an engine looks again at a pane whose own send it may finish (card: "every 15 to 30
#: seconds") — the train's hold, the Crew Deck driver and the loop engine alike.
FINISH_EVERY_S = 20.0


def finishable_refusal(res) -> str:
    """Why an automated send's REFUSED Enter may be finished later by :func:`finish_own_send`:
    ``unread`` — the gate could not read the screen; ``own-text`` — the guard did not count the
    box's text as the machine's own (an input box holding text it no longer recognises, no menu
    rows). ``""`` for any other refusal (a pop-up, a menu): those stay with the operator."""
    rec = res.get("popup") if isinstance(res, dict) and isinstance(res.get("popup"), dict) else {}
    if rec.get("state") == "unreadable":
        return "unread"
    if rec.get("own_text") or (rec.get("state") == "unknown" and rec.get("draft")
                               and not rec.get("rows")):
        return "own-text"
    return ""


def _no_finish(state: str, why: str) -> dict:
    return {"pressed": False, "delivered": False, "state": state, "why": why,
            "line": f"not pressed: {why}"}


def _runtime_of_pane(pid: str) -> str:
    try:
        row = next((p for p in holo_terminal.list_panes() if p.get("pane_id") == pid), None)
        return popups.runtime_of(str((row or {}).get("command") or ""))
    except Exception:  # noqa: BLE001 — unknown runtime: the guard reads the whole screen
        return ""


#: One recovery at a time per pane: two concurrent finishes never both reach the Enter.
_finish_locks: dict = {}
_finish_locks_guard = threading.Lock()
#: An ``input_log`` cursor past any event: the reply then carries the pending line only.
_NO_EVENTS = 2 ** 62
#: How many final looks one recovery takes when the pane printed between its look and the commit.
_FINISH_COMMIT_TRIES = 3


def _finish_lock(pid: str) -> threading.Lock:
    with _finish_locks_guard:
        lock = _finish_locks.get(pid)
        if lock is None:
            lock = _finish_locks[pid] = threading.Lock()
        return lock


def _line_digest(text: str) -> str:
    """SHA-256 of a line EXACTLY as typed — ptyd's ``pending_digest`` of the same line."""
    import hashlib
    return hashlib.sha256(str(text).encode("utf-8", "surrogatepass")).hexdigest()


def _pty_line(pid: str, own: str) -> tuple:
    """``(expect, state, why)`` from ptyd's OWN record of the pane's input line — the durable,
    PTY-side truth (the screen trims edge spaces, a reply can be lost, a process can restart):
    ``expect`` (the ``exact`` guard's terms) when the pending line is EXACTLY ``own`` and every
    character of it is the machine's; else ``None`` with why. A pending line that is EMPTY while
    the box still shows the text means an Enter for it already went in (its reply lost, the CLI
    swallowed it) — ``entered``: never a second."""
    log_ = ptyd_client.input_log(pid, after=_NO_EVENTS)
    if log_ is None:
        return None, "unread", "the PTY's input record could not be read"
    if "exact" not in (log_.get("line_guards") or ()) or not log_.get("pending_digest"):
        return None, "unsupported", ("ptyd does not offer the exact line guard yet (it is older "
                                     "than this code; it takes effect when ptyd restarts)")
    if log_.get("pending_digest") != _line_digest(own):
        if not int(log_.get("pending_chars") or 0):
            return None, "entered", ("the PTY's input line is empty: an Enter for this line "
                                     "already went in (its reply may have been lost) — never a "
                                     "second")
        return None, "other-text", ("the PTY's pending line is not exactly the engine's text "
                                    "(someone typed into it — a space counts)")
    if any(s for s in (log_.get("pending_sources") or ())):
        return None, "other-text", "someone else's keystrokes are in the PTY's pending line"
    return {"digest": _line_digest(own), "line": int(log_.get("line") or 0)}, "", ""


def _own_text_for(pid: str, want: str, stamp: Optional[dict], rows) -> tuple:
    """``(text, why_not)`` — the engine's own line the box may be finished on, or why there is
    none. With the funnel's memory of the engine's last line in this pane: that line (a caller's
    ``want`` must be it). With NO memory (an Observatory restart since it typed): ONE message with
    THIS pane's own turn stamp — the caller's remembered ``want`` if it carries that stamp, else
    the stamp and one of the engine's own wordings (:func:`common.turn_stamp.recognise`)."""
    rec = engine_line(pid)
    if rec is not None:
        mine = " ".join(str(rec.get("text") or "").split())
        if want and mine != want:
            return "", ("the engine's last line in this pane is not this text (it typed another "
                        "since)")
        return mine, ""
    from common import turn_stamp
    st = dict(stamp or {})
    if not st:
        return "", ("the engine remembers no text for this pane, and no turn stamp to recognise "
                    "its message by")
    own = turn_stamp.stamp(st.get("system", ""), st.get("id", ""), st.get("role", ""))
    if want:
        if not want.startswith(own) or want.count("Your turn on ") != 1:
            return "", ("the engine's memory of this pane is gone and the remembered text does not "
                        "carry this pane's own turn stamp")
        return want, ""
    if rows is None:
        return "", "no input box found"
    if not turn_stamp.recognise(rows, st.get("system", ""), st.get("id", ""), st.get("role", ""),
                                bodies=tuple(st.get("bodies") or ())):
        return "", ("the engine remembers no text for this pane, and the box does not hold one "
                    "message with this pane's own turn stamp and nothing else")
    flat = (" ".join(rows.text) if isinstance(rows, popups.InputBox) else " ".join(rows))
    body = " ".join(flat.split())
    for b in st.get("bodies") or ():
        cand = turn_stamp.stamped(st.get("system", ""), st.get("id", ""), st.get("role", ""), b)
        if popups.box_holds_exactly(rows, cand):
            return cand, ""
    return body, ""


def finish_own_send(pane_id, *, text: Optional[str] = None, runtime: str = "",
                    kind: str = "message", stamp: Optional[dict] = None,
                    by: str = "the engine", on_commit: Optional[Callable[[], None]] = None,
                    on_uncommit: Optional[Callable[[], None]] = None) -> dict:
    """Press Enter ONCE on the engine's own line left in ``pane_id``'s input box — only when:

    * its Enter never went in: the funnel's per-pane memory (:func:`engine_line`) says so, AND
      ptyd's own record of the pane's input line does (:func:`_pty_line`) — an empty PTY line
      under a box still showing the text means its Enter already went in (a lost reply, a
      restart): never a second;
    * the screen can be read (the send gate's retried read, :func:`gate_screen`);
    * the pop-up guard sees NO pop-up — a known one, an unknown one, a menu drawn like a box;
    * THE LIVE INPUT BOX (or opencode's floating composer) holds EXACTLY the engine's text, its
      rows broken only where the CLI's own wrapping is proven (:func:`common.popups.
      box_holds_exactly`) — the screen's half — and ptyd's pending line is EXACTLY that text,
      every character, blanks included, typed by the machine — the PTY's half. The text is the
      funnel's memory of the engine's last line in this pane (a caller's ``text`` must be that
      line); when that memory is gone (the Observatory restarted since), ``stamp`` — ``{"system",
      "id", "role", "bodies"}`` — lets the box hold instead ONE message with THIS pane's own turn
      stamp (:func:`common.turn_stamp.recognise`).

    One recovery at a time per pane (a lock). It looks ONCE more — the final look, the gate's own
    retried read, as slow as the pane needs — and the funnel decides the Enter on that very
    snapshot by the same rule (no shortcut). The ONE-SHOT is CLAIMED before the write (the
    funnel's memory, and ``on_commit()`` — the train persists it), and ptyd writes the Enter only
    through the ``exact`` line guard, atomically under its input lock: the pending line still
    exactly the text checked, no line submitted since. A write PROVEN to have written nothing (a
    refusal, zero bytes) gives the claim back (``on_uncommit()``); an UNKNOWN outcome (a lost
    reply) keeps it — never pressed again, the caller holds. The shared delivery check
    (:func:`confirm_delivery`) is judged against the final look. Never any other key.

    Returns ``{"pressed", "delivered", "state", "why", "line", "delivery"?}``: ``pressed`` False —
    nothing was pressed (``state``: ``busy``, ``entered``, ``unread``, ``unsupported``,
    ``popup``, ``no-box``, ``empty``, ``other-text``, ``refused``); ``pressed`` True — the Enter
    went in, or may have (``state`` ``unknown``): ``delivered`` is the delivery verdict."""
    pid = str(pane_id)
    want = " ".join(str(text or "").split())
    lock = _finish_lock(pid)
    if not lock.acquire(blocking=False):
        return _no_finish("busy", "another look at this pane is finishing its send right now")
    try:
        rec = engine_line(pid)
        if rec is not None and rec.get("entered") and (
                not want or " ".join(str(rec.get("text") or "").split()) == want):
            return _no_finish("entered", "its Enter already went in once — never a second Enter "
                                         "for one message")
        rt = runtime or _runtime_of_pane(pid)
        own, why, state = _look_for_own(pid, want, stamp, rt)
        if not own:
            return _no_finish(state, why)
        expect, state, why = _pty_line(pid, own)
        if expect is None:
            if state == "entered":
                _mark_entered(pid, own)
            return _no_finish(state, why)
        for _try in range(_FINISH_COMMIT_TRIES):
            # THE FINAL LOOK — as slow as the pane needs — and the OUTPUT REVISION it shows: the
            # Enter is committed only while the pane has printed nothing since (ptyd's ring seq,
            # checked with the input line under ptyd's lock); a pane that printed meanwhile is
            # looked at again, on a fresh revision
            with holo_terminal.read_guard():
                final, why = gate_screen(pid)
            if final is None:
                return _no_finish("unread", f"the final look: the screen read {why}")
            guard = ptyd_client.last_snapshot_guard()
            if guard is None:
                return _no_finish("unsupported", (
                    "ptyd does not keep a guard screen (it is older than this code; it takes "
                    "effect when ptyd restarts)"))
            res = _press_own_enter(pid, own, rt, final,
                                   {**expect, "screen": _screen_expectation(final, rt, guard)},
                                   on_commit, on_uncommit)
            if not res.get("output_changed"):
                break
        if res.get("outcome") == "none":
            return _no_finish("refused", str(res.get("error") or "the Enter did not go in"))
    finally:
        lock.release()
    unknown = res.get("outcome") == "unknown"
    _emit_popup_event(pane=pid, what=f"own-send:{kind}", decision="answered: Enter",
                      reason=(f"{by} pressed Enter once on its own {kind}: the box held only its "
                              f"text, no pop-up"
                              + (" — ptyd's reply was lost: whether it went in is unknown"
                                 if unknown else "")), dedupe=False, cli=rt)
    # landed=True: the final look above proved the box held exactly `own` — so an emptied box
    # after this Enter is the OR half's sign (audit 2026-11-28); a text still there stays "still"
    delivery = confirm_delivery(pid, own, runtime=rt, kind=kind, before=final, landed=True)
    log.info("%s pressed Enter once on its own %s in %s (the box held only its text, no pop-up) "
             "— %s%s", by, kind, pid, redact(delivery.get("line") or ""),
             " (the write's reply was lost)" if unknown else "")
    return {"pressed": True, "delivered": bool(delivery.get("delivered")),
            "state": (delivery.get("state") or "") if not unknown or delivery.get("delivered")
            else "unknown",
            "why": (delivery.get("why") or "") if not unknown or delivery.get("delivered")
            else (f"ptyd's reply to the Enter was lost, and {delivery.get('why') or 'nothing'} "
                  f"— it is never pressed again"),
            "line": delivery.get("line") or "", "delivery": delivery}


def _screen_expectation(final: str, rt: str, guard: dict) -> dict:
    """What ptyd must still see at the commit (the ``exact`` guard's ``expect.screen``): every row
    the gate decided on — the gate's window down to the last row of text — read EXACTLY as in the
    final look, except the CLI's own busy STATUS rows (``popups.activity_row``), named by their
    row numbers only (``volatile``): ptyd checks each with its OWN fixed grammar — it was a busy
    row at the look, and it is still THAT busy row, only its moving parts changed (the spinner
    frame, claude's rotating verb, time fields, counters — ``ptyd.session.row_skeleton``); nothing
    a caller sends is run as a pattern (audit rework #6). A ticking timer passes; a choice drawn
    over any other part of that row does not. Nothing new below the last row of text; the same
    geometry. A pop-up, a changed draft, a scrolled transcript: refused."""
    import hashlib
    rows = str(final).splitlines()
    text = [k for k, r in enumerate(rows) if r.strip()]
    last = text[-1] if text else -1
    n = popups.gate_lines(rt)
    first = text[-n] if (n and len(text) >= n) else 0
    digests, volatile = {}, []
    for k in range(first, last + 1):
        if popups.activity_row(rows[k]) and len(volatile) < 16:
            volatile.append(k)
        else:
            digests[str(k)] = hashlib.sha256(
                rows[k].rstrip().encode("utf-8", "surrogatepass")).hexdigest()
    return {"total": guard.get("total"), "cols": guard.get("cols"), "rows": guard.get("rows"),
            "max_row": last, "rows_digest": digests, "volatile": volatile}


def _look_for_own(pid: str, want: str, stamp: Optional[dict], rt: str) -> tuple:
    """``(own text, why, state)`` — the FIRST look: the screen reads, no pop-up, the box holds
    exactly the engine's own line (``own`` ``""`` with why and state when not)."""
    screen, why = gate_screen(pid)
    if screen is None:
        return "", f"the screen read {why}", "unread"
    view = popups.gate_detect(screen, rt)
    if view.showing and not (view.state == "unknown" and view.draft and not view.rows):
        return "", f"pop-up: {view.describe()}", "popup"
    rows = _own_box_rows(screen, rt)
    if rows is None:
        return "", "no input box found", "no-box"
    if _box_ready(screen, rt):
        return "", "the input box is empty", "empty"
    own, why_not = _own_text_for(pid, want, stamp, rows)
    if not own:
        return "", why_not, "other-text"
    if not popups.box_holds_exactly(rows, own):
        return "", "the input box holds other text than the engine's own (even one character)", \
            "other-text"
    return own, "", ""


def _mark_entered(pid: str, own: str) -> None:
    """Remember that ``own``'s one Enter is spent in ``pid`` (the PTY says it went in)."""
    with _machine_typed_lock:
        _engine_lines[pid] = {"text": own, "entered": True, "at": time.time()}


def _press_own_enter(pid: str, own: str, runtime: str, final: str, expect: dict,
                     on_commit, on_uncommit) -> dict:
    """``{"outcome": "written" | "none" | "unknown", "error"?}`` — the ONE finishing Enter (the
    caller holds the pane's finish lock). The one-shot is CLAIMED before the write (the funnel's
    memory and ``on_commit``); the funnel decides the Enter on ``final``; ptyd writes it only
    through the ``exact`` guard (``expect``). Only an outcome PROVEN to have written nothing gives
    the claim back."""
    with _machine_typed_lock:
        prev = _engine_lines.get(pid)
        claim = {"text": own, "entered": True, "at": time.time(), "claimed": True}
        _engine_lines[pid] = claim
    if on_commit is not None:
        try:
            on_commit()
        except Exception as exc:  # noqa: BLE001 — a claim that could not be kept: no Enter
            _restore_claim(pid, claim, prev)
            return {"outcome": "none", "error": f"the one-shot claim could not be kept ({exc!r})"}
    _finishing.decl = {"pid": pid, "text": own, "screen": final, "runtime": runtime}
    _popup_policy.active = {"pid": pid, "runtime": popups.runtime_of(runtime), "writes": 0,
                            "answering": ""}
    _popup_policy.refused = ""
    sink: dict = {}
    raised = None
    try:
        try:
            _send_bytes(pid, _KEY_TO_BYTES["Enter"], sink=sink, line_guard="exact",
                        line_expect=expect)
        except Exception as exc:  # noqa: BLE001 — the outcome is not known
            raised = exc
        refused = _popup_refused_result()
        landed = int((_popup_policy.active or {}).get("landed") or 0)
        written = (_popup_policy.active or {}).get("written")
    finally:
        _popup_policy.active = None
        _finishing.decl = None
    if refused is not None:
        out = {"outcome": "none", "error": refused.get("error")}       # the funnel: nothing sent
    elif sink.get("line_refused") and sink["line_refused"].get("refused") in (
            "output_changed", "screen_changed"):
        out = {"outcome": "none", "output_changed": True, "error": (
            "ptyd refused the Enter: the screen is not the one the Enter was decided on ("
            + str(sink["line_refused"].get("why") or "it changed after the final look") + ")")}
    elif sink.get("line_refused") and sink["line_refused"].get("refused") in (
            "would_block", "busy", "unsupported", "not_alive"):
        out = {"outcome": "none", "error": (
            "ptyd wrote nothing: it could not write the Enter at once ("
            + str(sink["line_refused"].get("why") or sink["line_refused"].get("refused"))
            + ") — it never waits after its check")}
    elif sink.get("line_refused") and sink["line_refused"].get("refused") == "malformed_spec":
        out = {"outcome": "none", "error": (
            "ptyd refused the Enter: it could not read the screen check it was sent ("
            + str(sink["line_refused"].get("why") or "a malformed screen spec") + ")")}
    elif sink.get("line_refused"):
        out = {"outcome": "none", "error": (
            "ptyd refused the Enter: the pending line changed since the check (someone typed, "
            "or a line was submitted)")}
    elif landed > 0:
        out = {"outcome": "written"}
    elif raised is None and written == 0:
        out = {"outcome": "none", "error": "ptyd wrote nothing (0 bytes)"}
    else:
        out = {"outcome": "unknown", "error": f"ptyd's reply was lost ({raised!r})"
               if raised is not None else "ptyd's reply did not say what it wrote"}
    if out["outcome"] == "none":
        _restore_claim(pid, claim, prev)
        if on_uncommit is not None:
            try:
                on_uncommit()
            except Exception:  # noqa: BLE001 — a claim kept by mistake only means no Enter
                pass
    return out


def _restore_claim(pid: str, claim: dict, prev) -> None:
    with _machine_typed_lock:
        if _engine_lines.get(pid) is claim:
            if prev is None:
                _engine_lines.pop(pid, None)
            else:
                _engine_lines[pid] = prev


def pane_ready(pane_id, runtime: str = "") -> tuple:
    """``(ready, why, view)`` — READ-ONLY: the pane's screen reads (the gate's retried read), no
    pop-up shows and its live input box (or floating composer) is EMPTY — ready for an engine to
    type its line. ``view``: the pop-up that shows (``None`` otherwise), so a caller can answer a
    CATALOGUED one through the catalogue (never by a recovery Enter)."""
    pid = str(pane_id)
    screen, why = gate_screen(pid)
    if screen is None:
        return False, f"the screen read {why}", None
    rt = runtime or _runtime_of_pane(pid)
    view = popups.gate_detect(screen, rt)
    if view.showing and not view.draft:
        return False, f"pop-up: {view.describe()}", view
    if not _box_ready(screen, rt):
        return False, "its input box is not empty (or none is drawn)", None
    return True, "", None


def send_to_pane_by_id(pane_id, *, text: Optional[str] = None,
                       key: Optional[str] = None, enter: bool = False,
                       keys: Optional[list] = None,
                       source: Optional[str] = None,
                       write_guard: Optional[Callable[[str], Optional[str]]] = None,
                       require_clear_line: bool = False,
                       input_held=None, answering: str = "",
                       automated: Optional[bool] = None) -> dict:
    """LIVE-page write path: type into the pane identified by `pane_id` (e.g. "%18").

    THE POP-UP GUARD: an AUTOMATED send (no ``source``, unless ``automated=False`` says a person
    asked for it) is refused — nothing written, ``popup`` in the result — when the pane shows a
    pop-up it could wrongly answer (see the block above :func:`answering_popup`). ``answering``
    names the catalogue pop-up a caller deliberately answers (the boot gate's arrows / Enter).

    ``write_guard`` (optional, the /talk lane's Hermes approval guard): called with the pane id
    right before EVERY write this call makes; a non-empty return refuses that write and every
    later one, and the result carries ``guard_refused`` + the reason. Omitted = unchanged.

    The identity gate is **pane-id existence**: we refuse unless `pane_id` is currently
    present in `holo_terminal.list_panes()`. ptyd session ids are stable within a server
    and are never reused, so "this id still exists" is equivalent to "this is the same session
    I was looking at" — there is no wrong-target risk; the only failure mode is "the pane was
    closed", which we reject.

    Guarantees: fixed key allowlist, zero filesystem writes, audit via logging. The write is
    targeted at the stable id (not a recyclable address). Returns `{ok, sent, error?}`; never
    raises.
    """
    if write_guard is None:
        try:
            return _send_to_pane_by_id(pane_id, text=text, key=key, enter=enter, keys=keys,
                                       source=source, require_clear_line=require_clear_line,
                                       input_held=input_held, answering=answering,
                                       automated=automated)
        finally:
            _popup_policy.active = None
    _write_guard.check, _write_guard.refused = write_guard, None
    try:
        result = _send_to_pane_by_id(pane_id, text=text, key=key, enter=enter, keys=keys,
                                     source=source, require_clear_line=require_clear_line,
                                     input_held=input_held, answering=answering,
                                     automated=automated)
        refused = _write_guard.refused
    finally:
        _write_guard.check, _write_guard.refused = None, None
        _popup_policy.active = None
    if refused and isinstance(result, dict):
        result = dict(result)
        result["guard_refused"] = True
        result.setdefault("guard_error", refused)
        if not result.get("ok"):
            result["error"] = refused
    return result


def _send_to_pane_by_id(pane_id, *, text: Optional[str] = None,
                        key: Optional[str] = None, enter: bool = False,
                        keys: Optional[list] = None,
                        source: Optional[str] = None,
                        require_clear_line: bool = False,
                        input_held=None, answering: str = "",
                        automated: Optional[bool] = None) -> dict:
    """The body of :func:`send_to_pane_by_id` (which installs its optional write guard)."""
    pid = str(pane_id or "").strip()
    if not pid:
        return {"ok": False, "sent": False, "error": "pane_id required"}
    if not text and key is None and not enter and not keys:
        return {"ok": False, "sent": False, "error": "nothing to send"}

    key_name = None
    if key is not None:
        key_name = _ALLOWED_KEYS.get(str(key).strip().lower())
        if key_name is None:
            return {"ok": False, "sent": False, "error": f"key not allowed: {key!r}"}

    # Optional ORDERED key sequence (e.g. ["down","down","enter"] to pick a menu option
    # from the dashboard). Every element is validated against the same fixed allowlist;
    # one bad key refuses the whole sequence (no partial sends).
    key_names: list = []
    if keys:
        if not isinstance(keys, (list, tuple)):
            return {"ok": False, "sent": False, "error": "keys must be a list"}
        if len(keys) > 40:
            return {"ok": False, "sent": False, "error": "too many keys"}
        for k in keys:
            kn = _ALLOWED_KEYS.get(str(k).strip().lower())
            if kn is None:
                return {"ok": False, "sent": False, "error": f"key not allowed: {k!r}"}
            key_names.append(kn)

    # --- identity gate: the pane id must still exist RIGHT NOW (load-bearing) ---
    # Fail CLOSED on an uncertain gate (degrade to a refusal, never raise).
    #
    # RETRY: ptyd's `list_sessions()` is an HTTP GET against ptyd:8032. For the first
    # ~1s after a fresh spawn, ptyd can briefly omit a just-spawned session from the list
    # (its in-memory map propagates a beat late). Without the retry, a send that arrives
    # 200-1500ms after spawn gets a false `pane no longer exists` and the engine BLOCKS
    # the crew. 2 retries × 250ms = up to 500ms total wait, which is well within the
    # `CREW_ALL_ABOARD_S` join window. The pane is real; we just give ptyd time to see it.
    import time as _time
    live_rows: dict = {}
    last_err = None
    for _ in range(3):
        try:
            live_rows = {p.get("pane_id"): p for p in holo_terminal.list_panes()}
            last_err = None
            break
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            _time.sleep(0.25)
    if last_err is not None:
        log.warning("send_to_pane_by_id(%s) gate failed (%s) — refusing", pid, last_err)
        return {"ok": False, "sent": False, "error": "could not enumerate panes — send refused"}
    if pid not in live_rows:
        # One more chance: ptyd's list was transiently stale.
        _time.sleep(0.5)
        try:
            live_rows = {p.get("pane_id"): p for p in holo_terminal.list_panes()}
        except Exception:  # noqa: BLE001
            pass
    if pid not in live_rows:
        log.warning("REFUSED send to %s: pane id is no longer present", pid)
        _antigravity_ready_panes.discard(pid)
        return {
            "ok": False, "sent": False,
            "error": f"pane {pid} no longer exists — send refused",
        }
    if (live_rows.get(pid) or {}).get("alive") is False:
        log.warning("REFUSED send to %s: pane process has exited", pid)
        _antigravity_ready_panes.discard(pid)
        return {
            "ok": False, "sent": False,
            "error": f"pane {pid} process has exited — send refused",
        }

    pane_cmd = str((live_rows.get(pid) or {}).get("command") or "").strip().lower()
    # Antigravity's boot/trust surface accepts PTY bytes before it accepts prompts.  Gate only
    # the first combined HUMAN submission, before baseline capture and before the atomic message
    # write.  Drafts, key-only/menu sends and machine traffic keep their old zero-latency path.
    if text and enter and source and pane_cmd in ("antigravity", "agy") \
            and not _wait_until_prompt_ready(
                pid, pane_cmd, _time.monotonic() + _ANTIGRAVITY_READY_WAIT_S):
        return {
            "ok": False,
            "sent": False,
            "submitted": False,
            "submit_error": "Antigravity is not ready to accept prompts",
            "submit_verify": {
                "ledger_event": False,
                "composer_cleared": None,
                "session_echo": None,
                "extra_enters": 0,
                "readiness": "timeout",
            },
        }

    _leave_mode_if_needed(pid)   # no-op under ptyd; kept for parity
    baseline = ""
    prompt_candidate = bool(text) or key_name == "Enter" or "Enter" in key_names
    if prompt_candidate:
        try:
            # SAME WINDOW the visual-state machine will read this pane through
            # (holo_terminal._state_capture_lines): this capture becomes PaneState's
            # `prompt_baseline_text`, and `_has_new_tool_call` compares the two directly. Read
            # them through different windows and the comparison is between unlike screens — for a
            # floating-composer runtime, a 30-row tail against a 300-row grid, where every tool
            # row is "new" because the baseline could never have contained one.
            baseline = holo_terminal.capture(
                pid, lines=holo_terminal._state_capture_lines(pid)) or ""
        except Exception:  # noqa: BLE001
            baseline = ""
    # THE POP-UP GUARD. An AUTOMATED send is checked before EVERY write it makes (see
    # _popup_write_refusal, called from _send_bytes): the screen is read at that moment, so the
    # cursor an Enter would confirm is the real one. A person's message is never refused — the
    # operator may be answering that very menu — and only carries a warning.
    is_automated = (source is None) if automated is None else bool(automated)
    popup_warning = ""
    _popup_policy.refused = ""
    if is_automated:
        _popup_policy.active = {"pid": pid, "runtime": popups.runtime_of(pane_cmd), "writes": 0,
                                "answering": answering or getattr(_declared_popup, "id", "")}
    else:
        _popup_policy.active = None
        if text:
            view = popups.detect(baseline, popups.runtime_of(pane_cmd))
            if view.showing:
                popup_warning = (f"the pane is showing {view.describe()} — your text went into "
                                 f"it: {view.excerpt[:200]}")
    ok = True
    ledger: dict = {}     # ptyd's committed (session instance, input_seq) for this send
    if text and enter and source and pane_cmd == "wavefront":
        # its own transcript proves acceptance (_session_shows_message): only a user event
        # written AFTER this point can be this message's
        wavefront_session.arm(pid)
    if text:
        payload = text.encode()
        if ("\n" in text or "\r" in text) and pane_cmd in _PASTE_WRAP_COMMANDS:
            # Multi-line into an agent pane: bracket-wrap it so the newlines are unambiguously
            # TEXT and the paste is unambiguously closed before the Enter (see the constants
            # block above; ptyd's ledger strips the markers from the recorded event).
            payload = _BRACKETED_PASTE_START + payload + _BRACKETED_PASTE_END
        # `source` travels with the human MESSAGE and its submitting Enter, and with nothing
        # else. This function also carries crew briefings, conveyor commands and control keys;
        # those pass no source and leave no ledger event (ptyd/input_ledger.py rule 2).
        #
        # require_clear_line (the HologramChat Station door): the message may only go into an
        # EMPTY line and its Enter may only submit that message. ptyd checks both under its input
        # lock (line_guard), and while the two writes are in flight this server's own terminal
        # relay holds keystrokes for the pane (observatory/input_hold.py) — the precheck in the
        # route alone would leave a race.
        # The route took the hold BEFORE its draft precheck (``input_held``); a caller that did
        # not is held from here. Released right after the Enter, never after verification.
        held = input_held if input_held is not None else (
            input_hold.hold(pid) if (require_clear_line and enter) else None)
        try:
            # OWNERSHIP, not just a timer: a hold that expired (a slow precheck), was never
            # valid (keys still in flight, another send placing) or was taken over lets the
            # terminal's keystrokes through — the message must then not be written at all.
            if held is not None and not input_hold.owns(pid, held):
                return _hold_lost(pid, held, ledger, delivered=False)
            if source and held is None and len(payload) > _MESSAGE_CHUNK_BYTES:
                ok = _send_message_in_pieces(pid, payload, source=source, sink=ledger)
            else:
                ok = _send_bytes(pid, payload, source=source, sink=ledger, atomic=True,
                                 line_guard="empty" if require_clear_line else "",
                                 hold_token=held)
            if not ok and ledger.get("hold_lost"):
                return _hold_lost(pid, held, ledger, delivered=False)
            if not ok and ledger.get("line_refused"):
                return _draft_conflict(pid, ledger, delivered=False)
            if ok and enter:
                # Beat the redraw race: a TUI that is mid-repaint when the bytes land can
                # consume the text but drop a same-instant Enter (observed live on kimi 0.28.1
                # — the prompt sat unsubmitted in the input box). The dashboard's reliable
                # HoloChat path already sends Enter in a SECOND call; give the combined
                # text+Enter path the same split, at V1's battle-proven settle.
                import time as _time
                _time.sleep(_PRE_ENTER_SETTLE_S)
                if held is not None and not input_hold.owns(pid, held):
                    # the message is in the line, but keystrokes may have joined it: never
                    # submit a line this send no longer owns
                    return _hold_lost(pid, held, ledger, delivered=True)
                ok = _send_bytes(pid, _KEY_TO_BYTES["Enter"], source=source, sink=ledger,
                                 line_guard="own" if require_clear_line else "",
                                 hold_token=held)
                if not ok and ledger.get("hold_lost"):
                    return _hold_lost(pid, held, ledger, delivered=True)
                if not ok and ledger.get("line_refused"):
                    return _draft_conflict(pid, ledger, delivered=True)
        finally:
            if held is not None:
                input_hold.release(pid, held)
    # The KEY writes carry the caller's declared source too — load-bearing, and its absence was a
    # silent hole. The composers now submit in ONE {text, enter:true} call (run 2026-08-16_0001:
    # the client-assembled two-call shape dropped its Enter and stranded the text in the
    # composer), but a bare {key:"enter"} still reaches here from the answer pop-up and from any
    # legacy two-call client. That Enter is the submit for the message before it: sending it
    # unattributed made ptyd assemble the line and then refuse to record it as anybody's, so the
    # composer the operator actually clicks produced no durable turn at all. A machine caller
    # still declares nothing and still records nothing.
    if ok and key_name is not None:
        ok = _send_bytes(pid, _KEY_TO_BYTES[key_name], source=source, sink=ledger)
    for kn in key_names:
        if not ok:
            break
        ok = _send_bytes(pid, _KEY_TO_BYTES[kn], source=source, sink=ledger)
    refused = _popup_refused_result()
    if refused is not None:
        return {**refused, **ledger}
    if not ok:
        log.warning("send to %s FAILED: ptyd input error", pid)
        # A failed WRITE is not the same as an unsent MESSAGE. ptyd can drop a later byte after an
        # earlier line already crossed the PTY and closed a submission — that message really was
        # said, the child has it, and its committed event is the only record of it. Returning the
        # bare failure object here discarded the ledger, so the route could never persist the
        # event: the exact loss the committed-event rule exists to stop, re-created one layer
        # down. The caller still gets `ok=False` (the send as a whole did fail).
        # ``sent``: bytes of THIS send were committed before the write that failed (the body went
        # in, its Enter did not) — the caller reports NOT DELIVERED and never types it again
        # (audit rework #7); an automated send counts them (``pol["landed"]``)
        return {"ok": False, "sent": _committed_in_this_send(pid), "error": "ptyd input failed",
                **ledger}

    # The dashboard's reliable HoloChat path sends text first and Enter in a second
    # call. Remember only the baseline for a short interval, then latch thinking when
    # that same pane confirms Enter. Combined text+Enter latches immediately.
    import time as _time
    now = _time.time()
    if key_name in ("C-c", "C-u", "Escape"):
        _pending_prompt_baselines.pop(pid, None)
    if text and not enter:
        _pending_prompt_baselines[pid] = (now, baseline)
    if text and enter:
        _pending_prompt_baselines.pop(pid, None)
        # The prompt-submitted LATCH moves behind the verification for a verified send (AU
        # finding 1, rework #1): latching here painted `thinking` / `prompt_submitted` for a
        # send whose verification then answered submitted:false — a failed submit must stay
        # idle, because no work entered the session. An UNVERIFIED machine send (no source)
        # keeps the immediate latch it has always had.
        if not source:
            notify_prompt_submitted(pid, baseline)
    elif key_name == "Enter":
        pending = _pending_prompt_baselines.pop(pid, None)
        if pending and now - pending[0] <= 15.0:
            input_seq, input_source = _committed_prompt_identity(ledger, source)
            notify_prompt_submitted(
                pid, pending[1], input_seq=input_seq, source=input_source)
    # Bound the transient split-send map alongside the pane state.
    if len(_pending_prompt_baselines) > getattr(config, "STATE_MAX_PANES", 256):
        for stale_pid, _ in sorted(_pending_prompt_baselines.items(), key=lambda item: item[1][0])[
                :len(_pending_prompt_baselines) - getattr(config, "STATE_MAX_PANES", 256)]:
            _pending_prompt_baselines.pop(stale_pid, None)

    log.info("SENT to %s (by pane-id): text=%r enter=%s key=%r keys=%r",
             pid, (text or "")[:120], enter, key, key_names)
    # SUBMIT VERIFICATION — only for a send that both CARRIES a human message and SUBMITS it in
    # this same call (text + enter, with a declared human source). Machine callers (crew,
    # conveyor, loop engine — no source) keep their own delivery recipes and their latency;
    # key-only sends (menu answers, the legacy two-call Enter) have no message to verify.
    verify: dict = {}
    if text and enter and source:
        verify = _verify_submit(pid, text, source, ledger, pane_cmd)
        if not verify.get("submitted"):
            verify = _recover_antigravity_first_swallow(
                pid, text, payload, source, ledger, verify, pane_cmd)
        if verify.get("submitted") and _is_cli_local_directive(text) \
                and verify.get("turn_running") is False:
            # DELIVERED, BUT NOT WORK. The hook's whole claim is "work entered this session",
            # and a CLI-LOCAL slash command (/model, /clear, /status …) is a message the child
            # took and finished without ever calling a model. Latching it painted the robot
            # `thinking` for the full THINKING_TIMEOUT_S on a config change — measured
            # 2026-09-08 through this route: `/model opus` held `thinking` past t+30 s, never
            # settling, because the composer's flickering `● high · /effort` hint keeps resetting
            # the stability clock the WORK_SETTLE_S branch waits on.
            #
            # BOTH conditions are required, and the pair is what makes this safe:
            #   * the message is SYNTACTICALLY a slash directive — a fact about the text, not a
            #     guess about the child. Ordinary prose can never reach this branch, so the
            #     "a proven submit latches" contract is untouched for every real prompt; and
            #   * no turn is running, on a runtime whose busy marker we MEASURED
            #     (_TURN_MARKER_COMMANDS) — so a slash command that DOES start a turn (a skill,
            #     /code-review, any user-defined command) is wearing `esc to interrupt` at verdict
            #     time and latches exactly as before.
            # If that read is ever wrong, the cost is the ~1.5 s the status sweep takes to see the
            # marker and animate anyway — the same path a message typed straight into the
            # terminal already rides today.
            log.info("SENT to %s: local directive accepted with no running turn — visual latch "
                     "skipped (text=%r)", pid, (text or "")[:60])
        elif verify.get("submitted"):
            # Only a PROVEN submit latches the prompt-submitted state (AU finding 1): the hook
            # tells the visual machine "work entered this session", and a send that could not
            # prove that must leave the pane exactly as it found it.
            input_seq, input_source = _committed_prompt_identity(ledger, source)
            notify_prompt_submitted(
                pid, baseline, input_seq=input_seq, source=input_source)
    # The COMMITTED identity, end to end. ptyd assigned it at the PTY boundary; the caller stamps
    # it into the durable turn, so the consumer and the chain checker key on the same value the
    # ledger holds instead of re-deriving it from text or position.
    out = {"ok": True, "sent": True, **ledger, **verify}
    if popup_warning:
        out["popup_warning"] = popup_warning
    return out


#: Bounded parallel closes (capacity card 2, synthesis §4: "4-8 to start"): at most this many panes
#: are being closed at once in the whole process (one ``_CLOSE_SLOTS`` slot each); ptyd reaps each
#: kill in its own request, so they overlap.
CLOSE_PARALLEL = max(1, min(8, int(os.environ.get("OBSERVATORY_CLOSE_PARALLEL", "6") or 6)))
#: The most panes one bulk close accepts (ptyd's suite cap is 96; this leaves room for it to grow).
BULK_CLOSE_MAX = 256


def close_pane(pane_id) -> dict:
    """Close (kill) the ptyd session `pane_id` — the DESTRUCTIVE "close terminal" button.

    Calls ptyd_client.kill() with force=True (SIGKILL + drop from the session table).
    Gated on session-id EXISTENCE exactly like `send_to_pane_by_id` — ptyd ids are stable
    and never reused, so the gate cannot kill the wrong session; a vanished id is simply
    refused. The sibling chat-history lifecycle owns any final archive writes and durable
    provider retirement; this action module only performs the identity-gated PTY mutation.

    Returns `{ok, closed, error?}`; never raises. The caller (UI) confirms first — this
    terminates whatever process the session is running.
    """
    pid = str(pane_id or "").strip()
    if not pid:
        return {"ok": False, "closed": False, "error": "pane_id required"}
    return _close_many([pid])[pid]


def close_panes(pane_ids) -> dict:
    """BULK close (capacity card 2): close every pane in ``pane_ids`` with ONE identity gate,
    bounded parallel kills (``CLOSE_PARALLEL``, shared with every other close) and ONE registry
    retirement write for the batch.

    Every pane gets exactly ``close_pane``'s treatment and answer — the existence gate, the
    recorder close intent and the ledger drain BEFORE its kill (ptyd drops a session's input
    ledger when it removes it, synthesis §4), then its final provider pass, retirement and the
    recorder seal — and this returns only when all of that has landed for every pane, so no pane
    is reported closed before it is archived. Returns ``{ok, requested, closed, results: {pane_id:
    close_pane-shaped answer}}``; ``ok`` is true when every requested pane closed. Never raises.
    """
    ids = []
    for raw in pane_ids or ():
        pid = str(raw or "").strip() if isinstance(raw, (str, int)) else ""
        if pid and pid not in ids:
            ids.append(pid)
    if not ids:
        return {"ok": False, "requested": 0, "closed": 0, "results": {},
                "error": "pane_ids required"}
    if len(ids) > BULK_CLOSE_MAX:
        return {"ok": False, "requested": len(ids), "closed": 0, "results": {},
                "error": f"at most {BULK_CLOSE_MAX} panes per bulk close"}
    from common import phase_timing
    clock = phase_timing.PassClock("close_bulk", always=True)
    results = _close_many(ids)
    closed = sum(1 for r in results.values() if r.get("closed"))
    clock.mark("all")
    clock.finish(requested=len(ids), closed=closed, parallel=CLOSE_PARALLEL)
    return {"ok": closed == len(ids), "requested": len(ids), "closed": closed,
            "results": {pid: results[pid] for pid in ids}}


def _close_many(ids: list) -> dict:
    """The close lifecycle for one or more pane ids (``close_pane`` passes one). Never raises.

    Phases, per pane, in this order: existence gate → enriched identity → (pane registered as
    being closed) → recorder close intent → ledger drain + provider pass (``before_close``) → ptyd
    kill → final provider pass + retirement (``after_close_many``) → recorder seal (CLOSED) →
    (registration released). The gate and identity reads are shared by the batch. The pre-kill
    steps run on one of ``CLOSE_PARALLEL`` process-wide close slots; once every kill has
    answered, the killed panes' final passes and ONE registry retirement write run together, and
    only then are their recordings sealed. While a pane waits (its own slow step or a sibling's
    kill) it stays registered, so GC cannot retire it as missing and the recorder cannot seal it.

    Per-phase timing, one INFO line per pane (capacity card 2026-11-20_0001; common/phase_timing),
    with the kill ACKNOWLEDGEMENT (``kill_ack_s``: close start → ptyd answered the kill) apart
    from ARCHIVE COMPLETION (``archive_s``: kill answered → retirement + seal landed).
    """
    from common import phase_timing
    clocks = {pid: phase_timing.PassClock("close", always=True) for pid in ids}
    started = {pid: time.perf_counter() for pid in ids}
    results: dict = {}

    # --- identity gate: the pane id must still exist RIGHT NOW (load-bearing) ---
    # Fail CLOSED: if we cannot even enumerate panes, refuse rather than raise (a
    # destructive op must never proceed — or crash — on an uncertain gate).
    try:
        live_rows = list(holo_terminal.list_panes())
        live_ids = {p.get("pane_id") for p in live_rows}
    except Exception as exc:  # noqa: BLE001 — degrade to a refusal, never raise
        log.warning("close_pane(%s) gate failed (%s) — refusing", ",".join(ids), exc)
        return {pid: {"ok": False, "closed": False,
                      "error": "could not enumerate panes — close refused"} for pid in ids}
    gated = []
    for pid in ids:
        if pid not in live_ids:
            log.warning("REFUSED close of %s: pane id is no longer present", pid)
            results[pid] = {"ok": False, "closed": False,
                            "error": f"pane {pid} no longer exists — close refused"}
            continue
        clocks[pid].mark("gate")
        gated.append(pid)
    if not gated:
        return results

    # Capture the enriched identity BEFORE the destructive call.  The fallback is the positively
    # gated basic row, used only if enrichment itself races/fails; it still names exactly this id.
    captured = {pid: next((dict(p) for p in live_rows if p.get("pane_id") == pid),
                          {"pane_id": pid, "addr": pid}) for pid in gated}
    try:
        rich: dict = {}
        for p in holo_terminal.list_panes_rich():
            rich.setdefault(str(p.get("pane_id") or ""), p)
        for pid in gated:
            if pid in rich:
                captured[pid] = dict(rich[pid])
    except Exception as exc:  # noqa: BLE001 — archive warning, never a different kill target
        for pid in gated:
            log.warning("close_pane(%s) rich-row capture failed (%s)", pid, exc)
    for pid in gated:
        clocks[pid].mark("identity")

    # --- the closes: kills in parallel, then ONE archive batch -------------------------------
    # Every gated pane belongs to this close from BEFORE its kill until it is retired and sealed
    # (pane_lifecycle.begin_close): GC will not retire it as crashed/missing, and the history pass
    # will not let the recorder seal it, however long a sibling's kill or this pane's own final
    # read takes (audit rework #2).
    try:
        from chat_history import pane_lifecycle as lifecycle
    except Exception as exc:  # noqa: BLE001 — the identity-gated close still proceeds
        log.warning("close_pane(%s) lifecycle import failed (%s)", ",".join(gated), exc)
        lifecycle = None
    owner = object()                # this close's claim on its panes (pane_lifecycle)
    if lifecycle is not None:
        owned = lifecycle.begin_close([captured[pid] for pid in gated], owner)
        for pid in [p for p in gated if p not in owned]:
            # Another close owns this pane right now, or one already closed and sealed it after
            # this request's gate saw it. Refuse BEFORE any intent, drain or kill: a second kill
            # would only fail, and its cleanup must never touch the first close's recorder intent
            # or protection (audit reworks #3 and #5).
            clocks[pid].finish(pane=pid, ok=False, kill_ack_s=0.0)
            if lifecycle.is_sealed(pid):
                log.warning("REFUSED close of %s: already closed", pid)
                results[pid] = {"ok": False, "closed": False,
                                "error": f"pane {pid} no longer exists — close refused"}
                continue
            log.warning("REFUSED close of %s: already being closed", pid)
            results[pid] = {"ok": False, "closed": False,
                            "error": f"pane {pid} is already being closed — close refused"}
        gated = [p for p in gated if p in owned]
        if not gated:
            return results
    try:
        kills = _kill_all(gated, captured, clocks, started)
        killed = []
        for pid in gated:
            st = kills[pid]
            if st["kill"].get("ok"):
                killed.append(pid)
                continue
            if st["recorder"] is not None:
                try:
                    st["recorder"].cancel_close_requested(pid)
                except Exception:  # noqa: BLE001 — preserve the original ptyd failure verdict
                    pass
            if lifecycle is not None:
                lifecycle.end_close([pid], owner)
            r, before = st["kill"], st["before"]
            log.warning("close_pane(%s) FAILED: %s", pid, r.get("error"))
            clocks[pid].finish(pane=pid, ok=False, kill_ack_s=round(st["kill_at"] - started[pid], 3))
            results[pid] = {"ok": False, "closed": False,
                            "error": f"ptyd kill failed: {r.get('error')}",
                            "archive_finalized": before.get("archive_finalized", False),
                            "provider_retired": False,
                            "archive_warning": before.get("archive_warning") or ""}
        if killed:
            _archive_killed(killed, captured, kills, clocks, started, lifecycle, results)
    finally:
        if lifecycle is not None:
            lifecycle.end_close(gated, owner)
    return results


#: ONE process-wide bound on ptyd kills in flight (``CLOSE_PARALLEL``): a bulk close's workers and
#: every single close take a slot for their pre-kill steps, so overlapping requests share the
#: bound instead of each bringing its own (audit, rework #1).
_CLOSE_SLOTS = threading.BoundedSemaphore(CLOSE_PARALLEL)

#: How long a close waits, after its kill, for history-pass reads of its panes that have not
#: offered their frame yet (``pane_lifecycle.wait_pass_reads``). A read takes milliseconds; the
#: bound only matters if a pass is stuck, and the close then seals without that frame.
_PASS_READ_WAIT_S = 2.0


def _kill_all(gated: list, captured: dict, clocks: dict, started: dict) -> dict:
    """Every gated pane's pre-kill half (recorder intent → ledger drain + provider pass → ptyd
    kill), at most ``CLOSE_PARALLEL`` at once across the whole process. ``{pid: state}``."""
    def one(pid):
        with _CLOSE_SLOTS:
            return _close_pre_kill(pid, captured[pid], clocks[pid])
    if len(gated) == 1:
        return {gated[0]: one(gated[0])}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(CLOSE_PARALLEL, len(gated)),
                            thread_name_prefix="close") as pool:
        futures = {pid: pool.submit(one, pid) for pid in gated}
        return {pid: fut.result() for pid, fut in futures.items()}


def _archive_killed(killed: list, captured: dict, kills: dict, clocks: dict, started: dict,
                    lifecycle, results: dict) -> None:
    """The archive half for every successfully killed pane: final provider pass for each, ONE
    registry retirement write for all (``after_close_many``), THEN the recorder seal (CLOSED).

    The seal comes last so a pane never reads closed in the recordings before its final provider
    read and retirement have landed."""
    after_all: dict = {}
    if lifecycle is not None:
        try:
            after_all = lifecycle.after_close_many([captured[pid] for pid in killed])
        except Exception as exc:  # noqa: BLE001 — closes succeeded; report the archival warning
            after_all = {pid: {"provider_retired": False,
                               "archive_warning": f"post-close archive raised: {exc}"}
                         for pid in killed}
    for pid in killed:
        clocks[pid].mark("after_close")
    if lifecycle is not None:
        # A history pass that read a pane before its kill may not have offered that frame yet;
        # wait for it (bounded, outside the recorder view, which the pass does not need to offer)
        # so _feed_newest_frame sees it. Reads after the kill show no new text.
        deadline = time.monotonic() + _PASS_READ_WAIT_S
        for pid in killed:
            if not lifecycle.wait_pass_reads(pid, deadline - time.monotonic()):
                log.warning("close_pane(%s) sealed while a history read was still in flight", pid)
    import contextlib
    view = lifecycle.recorder_view() if lifecycle is not None else contextlib.nullcontext()
    with view:
        # the seal and the "sealed" mark land together, between two history-pass recorder syncs:
        # a pass that captured this pane before its kill can never hand that stale row to the
        # recorder after the seal (audit rework #4)
        for pid in killed:
            st = kills[pid]
            if st["recorder"] is not None:
                _feed_newest_frame(st["recorder"], lifecycle, pid, captured[pid], st)
            if st["recorder"] is not None:
                try:
                    st["recorder"].finalize_explicit_close(pid, captured[pid], time.time())
                except Exception as exc:  # noqa: BLE001 — the pane is closed; degrades visibly
                    log.warning("close_pane(%s) recorder finalization failed (%s)", pid, exc)
            st["sealed_at"] = time.perf_counter()
        if lifecycle is not None:
            lifecycle.mark_sealed(killed)
    for pid in killed:
        st = kills[pid]
        done_at = st["sealed_at"]
        clocks[pid].mark("recorder_finalize")
        before = st["before"]
        after = after_all.get(pid) or {"provider_retired": False, "archive_warning": ""}
        warnings = [str(v) for v in (before.get("archive_warning"),
                                     after.get("archive_warning"), st.get("final_warning")) if v]
        log.info("CLOSED session %s (ptyd kill force)", pid)
        clocks[pid].finish(pane=pid, ok=True, kill_ack_s=round(st["kill_at"] - started[pid], 3),
                           archive_s=round(done_at - st["kill_at"], 3))
        results[pid] = {"ok": True, "closed": True,
                        "archive_finalized": bool(before.get("archive_finalized")),
                        "provider_retired": bool(after.get("provider_retired")),
                        "archive_warning": "; ".join(warnings) if warnings else ""}


def _feed_newest_frame(pane_recorder, lifecycle, pid: str, row: dict, st: dict) -> None:
    """Before the seal, feed the recorder the NEWEST frame read before the kill — the close's own
    or one a history pass captured but has not fed yet — unless a frame at least as new was fed
    already (audit rework #6: an older frame after a newer one would be appended as a repaint).
    "Newest" is by read number: ptyd's serve order for this pane (holo_terminal, rework #7), not
    request time. "Fed" means the recorder ingested it (``holds_frame``), not merely that a pass
    ran. Runs inside ``pane_lifecycle.recorder_view()``."""
    frames = []
    if st.get("final_capture") and st.get("final_at") is not None:
        frames.append((pane_recorder.frame_tail(st["final_capture"]), st["final_at"]))
    if lifecycle is not None:
        offered = lifecycle.newest_offered(pid)
        if offered is not None:
            frames.append(offered)
    if not frames:
        return
    frame, at = max(frames, key=lambda f: f[1])
    fed = lifecycle.last_fed(pid) if lifecycle is not None else None
    if fed is not None and at <= fed:
        return
    if _record_final_capture(pane_recorder, pid, row, frame) and pane_recorder.holds_frame(pid):
        if lifecycle is not None:
            lifecycle.frame_fed(pid, at)
        return
    # the recorder ran but did not take this pane's last frame (a write error): the close still
    # seals, and says so instead of reporting a complete archive
    st["final_warning"] = "recorder did not record the final frame"


def _record_final_capture(pane_recorder, pid: str, row: dict, capture: str) -> bool:
    """Hand the recorder this pane's pre-kill capture, through its ordinary ``sync``.

    The pass is marked as an UNTRUSTED enumeration: the recorder then ingests the capture (only
    what is new since its last frame is appended, so nothing is written twice) and makes no
    terminal-state decision for any pane — it seals nothing and counts no absence. ``sync`` skips
    when another recorder call holds its lock, so it is retried briefly. Runs inside
    ``pane_lifecycle.recorder_view()``, so no history pass is syncing meanwhile."""
    rows = holo_terminal._PaneRows([dict(row, pane_id=pid, dead=False)], enumeration_ok=False)
    tail = pane_recorder.frame_tail(capture)
    deadline = time.monotonic() + 2.0
    while True:
        try:
            if pane_recorder.sync(rows, {pid: tail}, time.time()):
                return True
        except Exception as exc:  # noqa: BLE001 — the seal must still land
            log.warning("close_pane(%s) final capture not recorded (%s)", pid, exc)
            return False
        if time.monotonic() > deadline:
            log.warning("close_pane(%s) final capture not recorded (recorder busy)", pid)
            return False
        time.sleep(0.01)


def _close_pre_kill(pid: str, captured: dict, clock) -> dict:
    """One pane's pre-kill half: recorder intent → ledger drain + provider pass → ptyd kill.

    The drain MUST precede the kill: the input ledger lives in ptyd's session object and is
    dropped with it (synthesis §4), so a turn typed just before the close would be lost."""
    # Recorder classification fence.  The poller and this close worker are independent threads;
    # stamp operator intent BEFORE the kill so a poll which observes the intervening absence still
    # seals this session as cleanly closed.  All filesystem mutation stays in the sibling recorder
    # package, preserving this module's no-file-write contract.
    pane_recorder = None
    was_recording = False
    try:
        from recorder import store as pane_recorder
        # asked BEFORE the intent, which itself creates an open row for an unrecorded pane
        was_recording = bool(pane_recorder.holds_frame(pid))
        pane_recorder.mark_close_requested(pid, captured, time.time())
    except Exception as exc:  # noqa: BLE001 — recorder trouble must not block the gated close
        log.warning("close_pane(%s) recorder intent failed (%s)", pid, exc)
    clock.mark("recorder_intent")

    lifecycle_before = {"archive_finalized": False, "archive_warning": ""}
    pane_lifecycle = None
    try:
        from chat_history import pane_lifecycle
        lifecycle_before = pane_lifecycle.before_close(captured)
    except Exception as exc:  # noqa: BLE001 — the identity-gated close still proceeds
        lifecycle_before["archive_warning"] = f"pre-close archive raised: {exc}"
    clock.mark("before_close")

    # The pane's last screen, read fresh just before the kill: the close hands it to the recorder
    # right before sealing, so the CLOSED recording holds everything the pane printed — even text
    # that only a history pass caught, whose stale row is then dropped (audit rework #5).
    # Only for a pane the recorder was recording (an open frame in this process, before the
    # intent above): that recording is what the capture completes.
    final_capture, final_at = None, None
    if pane_recorder is not None and getattr(config, "RECORDER_ENABLED", False):
        try:
            if was_recording:
                text, final_at = holo_terminal.capture_fresh_seq(pid)
                final_capture = text or None
        except Exception as exc:  # noqa: BLE001 — the history passes' captures still stand
            log.warning("close_pane(%s) final capture failed (%s)", pid, exc)
    clock.mark("final_capture")

    try:
        r = ptyd_client.kill(pid, force=True)   # SIGKILL + drop from the table
    except Exception as exc:  # noqa: BLE001 — never raise out of a close worker
        r = {"ok": False, "error": str(exc)}
    kill_at = time.perf_counter()
    clock.mark("kill")
    return {"recorder": pane_recorder, "lifecycle": pane_lifecycle, "before": lifecycle_before,
            "kill": r if isinstance(r, dict) else {"ok": False, "error": "bad kill answer"},
            "kill_at": kill_at, "final_capture": final_capture, "final_at": final_at}


def note_owner_closed_pane(pane_id) -> bool:
    """A pane's owner (the train engine, which spawned it) has just force-killed it: tell the
    recorder, so the recording seals as closed instead of reading as a crash. All filesystem
    mutation stays in the sibling recorder package. Never raises."""
    try:
        import time as _time
        from recorder import store as pane_recorder
        return pane_recorder.finalize_owner_close(str(pane_id or "").strip(), _time.time())
    except Exception as exc:  # noqa: BLE001 — the pane is closed; metadata degrades visibly
        log.warning("note_owner_closed_pane(%s) failed (%s)", pane_id, exc)
        return False


def stop_pane(pane_id, *, hard: bool = False) -> dict:
    """SERVER-GATED interrupt: recompute PROCESSING right now and send Esc (soft) or Ctrl-C
    (hard, DESTRUCTIVE) ONLY if the pane is STILL actively working.

    The recompute + send happen here in one call, so there is no client-side TOCTOU window — a
    stale client poll must never Ctrl-C a just-idled CLI (Ctrl-C can kill it). This is the
    server ``/stop`` the plan reserved for the destructive hard-stop + voice stop-words. Gated on
    session-id existence like ``send_to_pane_by_id``; reads via holo_terminal.capture +
    sends via ptyd input; zero filesystem writes; audits via logging. Returns ``{ok, stopped, processing,
    error?}``; never raises."""
    pid = str(pane_id or "").strip()
    if not pid:
        return {"ok": False, "stopped": False, "error": "pane_id required"}
    try:
        live_ids = {p.get("pane_id") for p in holo_terminal.list_panes()}
    except Exception as exc:  # noqa: BLE001 — fail closed (never interrupt on an uncertain gate)
        log.warning("stop_pane(%s) gate failed (%s) — refusing", pid, exc)
        return {"ok": False, "stopped": False, "error": "could not enumerate panes — stop refused"}
    if pid not in live_ids:
        return {"ok": False, "stopped": False, "error": f"pane {pid} no longer exists — stop refused"}
    # Recompute PROCESSING fresh, server-side, immediately before sending — the canonical
    # "esc to interrupt" heuristic. Only interrupt a pane that is genuinely working.
    try:
        text = holo_terminal.capture(pid, lines=config.PANE_VIEW_LINES) or ""
    except Exception:
        text = ""
    if not holo_terminal._processing_re_for(pid).search(text):
        return {"ok": True, "stopped": False, "processing": False}   # nothing to interrupt
    _leave_mode_if_needed(pid)
    key_name = "C-c" if hard else "Escape"
    if not _send_bytes(pid, _KEY_TO_BYTES[key_name]):
        log.warning("stop_pane(%s) send FAILED: ptyd input error", pid)
        return {"ok": False, "stopped": False, "processing": True, "error": "ptyd input failed"}
    log.info("STOPPED session %s via %s (server-gated PROCESSING)", pid, "Ctrl-C" if hard else "Esc")
    return {"ok": True, "stopped": True, "processing": True, "hard": bool(hard)}


CODEX_BOOT_WATCH_S = 30.0
CODEX_BOOT_POLL_S = 1.0


def _watch_codex_boot(sid: str, split: str, cwd: Optional[str], codex_bin: str) -> Optional[str]:
    """Watch a freshly spawned dashboard Codex pane through its boot (added 2026-11-11).

    If it dies within :data:`CODEX_BOOT_WATCH_S` showing the stuck-service crash
    (``common.codex_service.is_service_crash``), restart the Codex service ONCE, open a fresh
    Codex pane in its place and close the dead one. Any other exit is left exactly as it was —
    not ours to judge. Returns the replacement pane id, or None."""
    import time
    deadline = time.monotonic() + CODEX_BOOT_WATCH_S
    while time.monotonic() < deadline:
        time.sleep(CODEX_BOOT_POLL_S)
        try:
            session = ptyd_client.get_session(sid)
        except Exception:  # noqa: BLE001 - ptyd away: nothing to repair
            return None
        if session is None:
            return None                      # closed by someone else
        if session.get("alive", True):
            continue
        if not codex_service.is_service_crash(ptyd_client.snapshot(sid, render="strip")):
            return None
        healed = codex_service.restart_service(codex_bin, reason=f"Codex pane {sid} died at boot")
        if not healed.get("ok"):
            log.warning("Codex pane %s died: stuck Codex service; automatic restart failed (%s). "
                        "Run: %s", sid, healed.get("detail"), codex_service.REMEDY)
            return None
        replacement = spawn_agent_pane("codex", split, cwd=cwd, _after_heal=True)
        new_sid = replacement.get("pane_id") if replacement.get("ok") else None
        if new_sid:
            try:
                ptyd_client.kill(sid, force=True)
            except Exception:  # noqa: BLE001 - the dead pane is cosmetic; the new one matters
                log.debug("could not close dead Codex pane %s", sid, exc_info=True)
        log.warning("Codex pane %s died because the Codex service was stuck; %s; reopened as %s",
                    sid, healed.get("detail"), new_sid or "FAILED")
        return new_sid
    return None


def spawn_agent_pane(agent: str = "claude", split: str = "vertical",
                     cwd: Optional[str] = None, *, _after_heal: bool = False) -> dict:
    """Spawn a NEW agent (claude|codex) as a ptyd PTY session.

    The UI sends only the agent KIND (fixed allowlist); the argv comes from config, never
    the client. Spawned in `cwd` (default config.AGENT_SPAWN_CWD) with a generous env
    (PROVEN required — codex exits under a minimal env). A caller may pass `cwd` to start
    the agent inside a specific workspace (e.g. a crew worktree); only the cwd path varies,
    the argv stays the fixed allowlist. ptyd has no window layout, so `split` is accepted
    for API compatibility but ignored (the grid UI multiplexes). Returns {ok, agent,
    pane_id, output:<session id>}.
    """
    agent = str(agent or "").strip().lower()
    if agent not in config.AGENT_ARGV:
        allowed = "|".join(sorted(config.AGENT_ARGV))
        return {"ok": False, "error": f"agent must be one of {allowed}, got {agent!r}"}
    # split kept for compatibility; validated but unused (ptyd has no layouts).
    split = str(split or "vertical").strip().lower()
    if split not in ("vertical", "horizontal", "window"):
        return {"ok": False, "error": f"split must be vertical|horizontal|window, got {split!r}"}
    spawn_cwd = str(cwd) if cwd else config.AGENT_SPAWN_CWD
    budget, budget_warning = _watch_budget_preflight(agent)
    # the fixed allowlist argv, with argv[0] resolved for THIS OS (a bare `codex` is not
    # spawnable on Windows, where the CLI is a .cmd shim; a hardcoded ~/.local/bin path is
    # not spawnable anywhere else). Same seam the crew spawn uses — one answer, both places.
    argv = config.agent_argv(agent)
    # Provider transcript source (claude, codex, kimi, qwen, grok, opencode, hermes,
    # antigravity): when the
    # operator
    # setting
    # says
    # "provider"
    # AT THIS MOMENT, the plan pins the pane's Conversation to the vendor session store — minted
    # session
    # uuid for claude, a pending post-spawn fd-discovery binding for codex, kimi, qwen, grok,
    # opencode, hermes and
    # antigravity
    # (none has
    # a mint flag; grok has one and its gated card prescribes discovery anyway;
    # antigravity's fd evidence names the conversation directly — its held presence lock).
    # None = spawn
    # exactly as today. The decision and
    # the durable record both live in chat_history (a writer package — this module may not
    # write files); reading the setting happens ONCE, in the plan, which is the no-mid-session-
    # switching rule in mechanical form.
    plan = _provider_spawn_plan(agent, argv, spawn_cwd)
    if plan and plan.get("extra_argv"):
        argv = [*argv, *plan["extra_argv"]]
    if agent == "codex":
        # Added 2026-11-11: a Codex service stuck after an unattended update refuses every TUI;
        # restart it BEFORE spawning when its own log says so (common/codex_service.py).
        codex_service.heal_if_stuck(argv[0], reason="dashboard Codex spawn")
    env = _agent_env()
    # `env=env` is what lets a declaration DEPEND on the environment the pane is about to get:
    # opencode's is a merge into any `OPENCODE_CONFIG_CONTENT` the operator already exports, and
    # its plain keys only ever fill a blank. Every other CLI's declaration is a fixed mapping and
    # ignores the argument entirely (see config.spawn_env / SPAWN_ENV).
    env.update(config.spawn_env("interactive", agent, env=env))
    if plan and plan.get("extra_env"):
        # The plan's per-pane environment (antigravity's AGY_HOOK_LEDGER — the SessionStart
        # hook's per-pane ledger path, a name both scrub layers deliberately pass).
        env.update(plan["extra_env"])
    try:
        info = ptyd_client.spawn(
            argv, spawn_cwd,
            env=env, label=agent, cols=config.PANE_SPAWN_COLS, rows=config.PANE_SPAWN_ROWS,
        )
    except ptyd_client.PtydUnavailable as exc:
        log.warning("spawn_agent_pane(%s) FAILED: %s", agent, exc)
        return _spawn_result_with_budget(
            {"ok": False, "error": f"ptyd spawn failed: {exc}"}, budget, budget_warning)
    sid = info.get("id", "")
    if plan:
        _record_provider_spawn(sid, plan.get("record"), session_started_at=info.get("created_at"))
    log.info("SPAWNED %s session %s (ptyd)", agent, sid)
    if agent == "codex" and sid and not _after_heal and codex_service.enabled():
        threading.Thread(target=_watch_codex_boot, args=(sid, split, cwd, argv[0]),
                         daemon=True, name=f"codex-boot-{sid}").start()
    return _spawn_result_with_budget(
        {"ok": True, "agent": agent, "pane_id": sid, "output": sid},
        budget, budget_warning)


def _provider_spawn_plan(agent: str, argv: list, cwd: str):
    """`chat_history.provider_session_registry.plan_spawn`, fail-safe: any hiccup means "spawn
    exactly as today" — a provider-source defect must never break the + button."""
    try:
        from chat_history import provider_session_registry as _psr
        return _psr.plan_spawn(agent, argv, cwd)
    except Exception:  # noqa: BLE001
        log.exception("provider spawn plan failed — spawning on the screen path")
        return None


def _record_provider_spawn(sid: str, record, *, session_started_at=None) -> None:
    """Persist pane→session after a successful spawn (the registry write lives in chat_history;
    record_spawn itself never raises, this guard covers the import)."""
    try:
        from chat_history import provider_session_registry as _psr
        _psr.record_spawn(sid, record, session_started_at=session_started_at)
    except Exception:  # noqa: BLE001
        log.exception("provider spawn record failed — pane %s stays on the screen path", sid)


def spawn_crew_agent(runtime: str = "claude", cwd: Optional[str] = None,
                     box: Optional[str] = None, crew_id: str = "",
                     transcripts_dir: Optional[str] = None,
                     crew_bin_dir: Optional[str] = None,
                     crew_state_dir: Optional[str] = None,
                     model_sock: Optional[str] = None,
                     slot: str = "",
                     extra_args: Optional[list] = None,
                     extra_env: Optional[dict] = None) -> dict:
    """Spawn a crew agent as a ptyd PTY session using an AUTONOMOUS runtime.

    Distinct from `spawn_agent_pane`: that drives the UI's interactive spawn buttons
    (`config.AGENT_ARGV`, which keep prompting for permission); a crew runs unattended,
    so its agents come from `config.CREW_RUNTIMES` (auto-accept argv, e.g. claude
    `--dangerously-skip-permissions`). The caller sends only the runtime NAME (a fixed
    allowlist key), never argv. Any placeholder runtime (a not-yet-wired CLI listed in
    config.CREW_RUNTIME_PLACEHOLDERS — empty today) is refused with a clear message so the
    CLI/skill can report it.

    The LOCAL-ONLY sandbox decision lives in ONE place: `config.CREW_RUNTIME_POLICY`. Only a
    `sandbox:True` runtime (today: `local`) takes the jailed branch — its whole wavefront process
    is wrapped in a bwrap jail rooted at `box` (`/workspace`), on its own netns, with a clean
    ANTHROPIC-stripped env (SANDBOX_PLAN §A/§F). claude/codex (sandbox:False, or any runtime
    absent from the table) run the EXACT three statements they run today — a non-empty `box=`
    is simply IGNORED for them. The HA-T-S-B pinning test proves that path is byte-identical.

    `extra_args` appends PANE-LOCAL flags after the runtime's allowlisted argv — the caller still
    sends only a runtime NAME, never argv[0]. It exists for a pane that must run under a config the
    OPERATOR's own config deliberately turns off, without touching that config: the conveyor's codex
    pre-flight spawns its scratch pane with `-c check_for_update_on_startup=true` so exactly ONE pane
    can see the update menu, while `~/.codex/config.toml` keeps the check OFF for every live role
    pane (a codex update menu at boot ate a train run's auditor — run 2026-07-14_0004). Omitted
    (the default) the argv is byte-identical to before, which is what HA-T-S-B pins.
    Returns {ok, runtime, pane_id, output:<session id>}; never raises.
    """
    runtime = str(runtime or "").strip().lower()
    if runtime not in config.CREW_RUNTIMES:
        allowed = "|".join(sorted(config.CREW_RUNTIMES))
        return {"ok": False, "error": f"runtime must be one of {allowed}, got {runtime!r}"}
    if runtime in config.CREW_RUNTIME_PLACEHOLDERS:
        return {"ok": False, "error": f"runtime {runtime!r} is a placeholder — not configured yet"}
    if runtime == "codex":
        # Added 2026-11-11: restart a stuck Codex service BEFORE a crew/train role spawns into it
        # (common/codex_service.py). Pre-spawn only: argv/cwd/env/label stay as HA-T-S-B pins them,
        # and a crew pane is never swapped for another id after the fact.
        codex_service.heal_if_stuck(config.crew_runtime_argv("codex")[0],
                                    reason="crew/train Codex role spawn")

    budget, budget_warning = _watch_budget_preflight(runtime)

    sandbox = config.CREW_RUNTIME_POLICY.get(runtime, {"sandbox": False})["sandbox"]
    plan = None   # provider transcript plan — set only on the unjailed branch below
    if sandbox:
        # Jailed local soldier: $BOX → /workspace, clean env, bwrap+netns argv. No fs I/O here
        # (AST gate) — the resolved box/transcripts/crew dirs are prepared in crew/ and passed in.
        from crew import arena
        env = arena.wavefront_jail_env()
        spawn_cwd = str(box)
        # Synthetic /etc files (passwd/group/hosts) — prepared in crew/ (I/O lives there, §0.4.3).
        etc = arena.prepare_jail_etc(crew_id) if crew_id else {}
        # Provision dirs (wheelhouse, toolbox, scripts) — None if not yet provisioned.
        prov = arena.jail_provision_paths()
        # Wrap the jail in a named systemd-run --user --scope cgroup (HA-S-C): MemoryMax/CPUQuota/
        # TasksMax bound the jailed soldier's blast radius host-side. The scope name is derived from
        # the crew id AND the per-soldier slot so the limit is auditable host-side; cgroup is OUTSIDE
        # the jail (layers cleanly). The slot is LOAD-BEARING: every soldier in a crew spawns its own
        # scope, and `systemd-run --scope --unit X` FAILS if unit X already exists — so a crew-wide
        # scope name made the 2nd soldier's spawn collide on the 1st's unit and die before wavefront even
        # started (no transcript). Defense-in-depth only — if config.ARENA_CGROUP is off (no user
        # systemd) the spawn fails-open to the unwrapped jail (the bwrap+netns walls are unaffected).
        _scope_suffix = f"-{slot}" if slot else ""
        scope_name = (f"arena-{crew_id}{_scope_suffix}.scope"
                      if (config.ARENA_CGROUP and crew_id) else None)
        argv = arena.bwrap_argv(
            config.crew_runtime_argv(runtime), box, env=env,
            transcripts_dir=transcripts_dir,
            crew_bin_dir=crew_bin_dir, crew_state_dir=crew_state_dir,
            model_sock=model_sock,
            cgroup_scope=config.ARENA_CGROUP, scope_name=scope_name,
            etc_passwd=etc.get("passwd"),
            etc_group=etc.get("group"),
            etc_hosts=etc.get("hosts"),
            wheelhouse_dir=prov.get("wheelhouse_dir"),
            toolbox_dir=prov.get("toolbox_dir"),
            scripts_dir=prov.get("scripts_dir"),
        )
        # The OUTER process is `systemd-run --user --scope … bwrap …`; systemd-run --user needs the
        # per-user bus handle (XDG_RUNTIME_DIR / DBUS_SESSION_BUS_ADDRESS) to reach the user manager
        # — without it the scope create FAILS and the soldier dies before wavefront starts. These belong
        # ONLY to the spawn (outer) env: bwrap_argv already captured the clean jail allowlist above
        # for --clearenv/--setenv, so adding them here does NOT put a host-runtime path inside the
        # jail. Only relevant when the cgroup scope is actually on.
        if config.ARENA_CGROUP:
            env = dict(env)
            for _k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
                _v = os.environ.get(_k)
                if _v:
                    env[_k] = _v
    else:
        # The UNCHANGED claude/codex path — the exact three statements, pinned by HA-T-S-B.
        # `crew_runtime_argv` is CREW_RUNTIMES[runtime] with argv[0] resolved for this OS (a bare
        # `codex` is not spawnable on Windows, where the CLI is a `.cmd` shim) — the flags, the cwd
        # and the env are untouched, so the pinned contract is the same one, portably resolved.
        spawn_cwd = str(cwd) if cwd else config.AGENT_SPAWN_CWD
        argv = config.crew_runtime_argv(runtime)
        if extra_args:
            # PANE-LOCAL flags only (the codex pre-flight's `-c check_for_update_on_startup=true`).
            # Appended AFTER the allowlisted argv, so the runtime's own flags are never displaced —
            # with no extra_args this is the same list object contents as before (HA-T-S-B).
            argv = [*argv, *(str(a) for a in extra_args)]
        # Provider transcript source — the SAME plan the `+` button runs (see spawn_agent_pane).
        # Until 2026-10-02 only the interactive seam asked for it, so every crew/train pane
        # stayed on the screen parser whatever the operator setting said (live: both train panes
        # of run 2026-10-01_0003 absent from provider_sessions.json, their chat full of numbered
        # code rows and ticking timers). Read once, here, at spawn — the no-switching rule holds.
        # Under the default "screen" setting the plan is None and the argv/env are byte-identical
        # to before, which is what HA-T-S-B still pins.
        plan = _provider_spawn_plan(runtime, argv, spawn_cwd)
        if plan and plan.get("extra_argv"):
            argv = [*argv, *plan["extra_argv"]]
        if plan and isinstance(plan.get("record"), dict):
            # A crew/train pane is prompted by the ORCHESTRATOR (briefings, "your turn" nudges),
            # and those sends name no human source, so ptyd's input ledger never records them.
            # The provider coordinator requires a ledger-owned user turn before it publishes a
            # reply — on this seam that parked the whole session (live 2026-10-02, run
            # 2026-10-02_0002: 0 turns stored). Declared here, at spawn, once: the coordinator
            # then takes the provider transcript's own prompt record as the turn's authority
            # (provider_coordinator.ORCHESTRATOR). The `+` button never sets it.
            plan["record"]["prompt_authority"] = "orchestrator"
        env = _agent_env()
        # Same seam, AUTONOMOUS lane — and the lane is what decides how much opencode gets: this
        # one also carries the repository-safe snapshot scoping, while the interactive `+ opencode`
        # button above keeps opencode's undo/revert exactly as the operator configured it.
        env.update(config.spawn_env("autonomous", runtime, env=env))
        if plan and plan.get("extra_env"):
            env.update(plan["extra_env"])
        if extra_env:
            # PANE-LOCAL env, like `extra_args`: the machine-driven panes' input-state switch
            # (`config.automated_pane_env`). Without it the env is exactly what HA-T-S-B pins.
            env = {**env, **{str(k): str(v) for k, v in extra_env.items()}}

    try:
        info = ptyd_client.spawn(
            argv, spawn_cwd,
            env=env, label=runtime, cols=config.PANE_SPAWN_COLS, rows=config.PANE_SPAWN_ROWS,
        )
    except ptyd_client.PtydUnavailable as exc:
        log.warning("spawn_crew_agent(%s) FAILED: %s", runtime, exc)
        return _spawn_result_with_budget(
            {"ok": False, "error": f"ptyd spawn failed: {exc}"}, budget, budget_warning)
    sid = info.get("id", "")
    if not sandbox and plan:
        _record_provider_spawn(sid, plan.get("record"), session_started_at=info.get("created_at"))
    log.info("SPAWNED crew agent %s session %s (ptyd, autonomous%s)",
             runtime, sid, ", JAILED" if sandbox else "")
    return _spawn_result_with_budget(
        {"ok": True, "runtime": runtime, "pane_id": sid, "output": sid},
        budget, budget_warning)


def spawn_local_agent(model: str = "", cwd: Optional[str] = None) -> dict:
    """Spawn the claude HARNESS driven by a LOCAL LLM (HoloChat / experimental).

    Same `claude` CLI as `spawn_agent_pane`, but with `ANTHROPIC_BASE_URL` /
    `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_MODEL` pointed at the local stack (LiteLLM ->
    llama.cpp), and the pane LABEL set to the LOCAL MODEL NAME (never "claude") so the
    UI shows which brain is actually running. The client sends only the model KEY (a
    fixed allowlist in `config.LOCAL_AGENT_VARIANTS`), never argv or env. The local stack
    must already be up (it runs OUTSIDE this read-only package); if it's down the pane
    still spawns but the harness can't reach a model. OPT-IN only — not a crew runtime.
    Returns {ok, model, label, pane_id, output:<session id>}; never raises.
    """
    model = str(model or "").strip().lower()
    variant = config.LOCAL_AGENT_VARIANTS.get(model)
    if not variant:
        allowed = "|".join(sorted(config.LOCAL_AGENT_VARIANTS)) or "(none)"
        return {"ok": False, "error": f"local model must be one of {allowed}, got {model!r}"}
    spawn_cwd = str(cwd) if cwd else config.AGENT_SPAWN_CWD
    # Build env literally (no .update) so the AST self-check sees only dict construction.
    env = {
        **_agent_env(),
        "ANTHROPIC_BASE_URL": config.LOCAL_LLM_BASE_URL,
        "ANTHROPIC_AUTH_TOKEN": config.LOCAL_LLM_AUTH_TOKEN,
        "ANTHROPIC_MODEL": str(variant["model"]),
    }
    try:
        info = ptyd_client.spawn(
            list(variant["argv"]), spawn_cwd,
            env=env, label=str(variant["label"]), cols=config.PANE_SPAWN_COLS, rows=config.PANE_SPAWN_ROWS,
        )
    except ptyd_client.PtydUnavailable as exc:
        log.warning("spawn_local_agent(%s) FAILED: %s", model, exc)
        return {"ok": False, "error": f"ptyd spawn failed: {exc}"}
    sid = info.get("id", "")
    log.info("SPAWNED local-LLM agent %s (claude harness, label=%s) session %s",
             model, variant["label"], sid)
    return {"ok": True, "model": model, "label": str(variant["label"]),
            "pane_id": sid, "output": sid}


def spawn_local_lab_agent(model_id: str = "", cwd: Optional[str] = None) -> dict:
    """Spawn the claude HARNESS bound to the model the LLM Lab currently has LOADED.

    Like `spawn_local_agent`, but the model is NOT a fixed allowlist key — it is the id
    the LLM Lab reports as loaded (resolved SERVER-SIDE by the caller from the lab, never
    sent by the browser). Env points at the local stack (LiteLLM :4000 -> llama.cpp,
    wildcard-routed so any model name reaches the loaded server) and the pane LABEL is the
    MODEL NAME (never "claude") so the UI shows which brain is running. argv is the fixed
    `claude` harness. Returns {ok, model, label, pane_id, output:<session id>}; never raises.
    """
    model_id = str(model_id or "").strip()
    if not model_id:
        return {"ok": False, "error": "no model loaded in the Lab — start one first"}
    # Everything that could raise lives inside the try so the "never raises" contract holds.
    try:
        spawn_cwd = str(cwd) if cwd else config.AGENT_SPAWN_CWD
        # Drop a .gguf suffix for the label, but never let it become empty (e.g. id == ".gguf").
        label = (model_id[:-5] if model_id.endswith(".gguf") else model_id) or model_id
        # Build env literally (no .update) so the AST self-check sees only dict construction.
        env = {
            **_agent_env(),
            "ANTHROPIC_BASE_URL": config.LOCAL_LLM_BASE_URL,
            "ANTHROPIC_AUTH_TOKEN": config.LOCAL_LLM_AUTH_TOKEN,
            "ANTHROPIC_MODEL": model_id,
        }
        info = ptyd_client.spawn(
            ["claude"], spawn_cwd,
            env=env, label=label, cols=config.PANE_SPAWN_COLS, rows=config.PANE_SPAWN_ROWS,
        )
    except ptyd_client.PtydUnavailable as exc:
        log.warning("spawn_local_lab_agent(%s) FAILED: %s", model_id, exc)
        return {"ok": False, "error": f"ptyd spawn failed: {exc}"}
    except Exception as exc:  # honour the "never raises" contract (caller also guards)
        log.warning("spawn_local_lab_agent(%s) crashed: %s", model_id, exc)
        return {"ok": False, "error": f"spawn failed: {exc}"}
    sid = info.get("id", "")
    log.info("SPAWNED local-Lab agent (claude harness, model=%s, label=%s) session %s",
             model_id, label, sid)
    return {"ok": True, "model": model_id, "label": label, "pane_id": sid, "output": sid}


def _wavefront_workspace_cwd() -> str:
    """The workspace a NEW wavefront pane spawns in (item 12): the operator's Settings choice,
    resolved by the settings store (env AGENT_SPAWN_CWD > saved value > config.AGENT_SPAWN_CWD).
    READ-ONLY (the store reads YAML + does os.path checks; this module never writes). Falls back to
    the config default on any error, so a settings hiccup never blocks a spawn."""
    try:
        from operator_settings import store as _settings
        info = _settings.effective_wavefront_workspace()
        path = info.get("path")
        if path:
            return str(path)
    except Exception as exc:  # noqa: BLE001 — never let a settings read break the spawn
        log.warning("wavefront workspace resolve failed (%s); using config default", exc)
    return config.AGENT_SPAWN_CWD


def _wavefront_custom_commands_json() -> str:
    """The operator custom commands (item 12) as a compact JSON array, for the WAVEFRONT_CUSTOM_COMMANDS
    env var. Empty string when none are configured (== today's behavior). READ-ONLY; never raises."""
    try:
        from operator_settings import store as _settings
        cmds = _settings.effective_wavefront_custom_commands()
        if cmds:
            return json.dumps(cmds, separators=(",", ":"))
    except Exception as exc:  # noqa: BLE001
        log.warning("wavefront custom commands resolve failed (%s); delivering none", exc)
    return ""


def _wavefront_release_from_jail() -> bool:
    """The operator's Settings choice (release-jail card): True releases the NEXT spawn's exec gate.
    Default/on-error is False (== today's jailed behavior). READ-ONLY; never raises."""
    try:
        from operator_settings import store as _settings
        return _settings.effective_wavefront_release_from_jail()
    except Exception as exc:  # noqa: BLE001
        log.warning("wavefront release-from-jail resolve failed (%s); staying jailed", exc)
    return False


def _wavefront_exec_allowlist_json() -> str:
    """The operator exec allowlist (release-jail card) as a compact JSON array, for the
    WAVEFRONT_EXEC_ALLOWLIST env var. Empty string when none are configured (== today's behavior,
    everything stays approval-gated). READ-ONLY; never raises."""
    try:
        from operator_settings import store as _settings
        allow = _settings.effective_wavefront_exec_allowlist()
        if allow:
            return json.dumps(allow, separators=(",", ":"))
    except Exception as exc:  # noqa: BLE001
        log.warning("wavefront exec allowlist resolve failed (%s); delivering none", exc)
    return ""


def _wavefront_exec_allowlist_released_json() -> str:
    """The OUT-OF-JAIL allowlist (two-allowlists card) as a compact JSON array, for the
    WAVEFRONT_EXEC_ALLOWLIST_RELEASED env var. Empty string when none are configured — which means a
    released soldier keeps today's blanket auto-approve exactly. READ-ONLY; never raises."""
    try:
        from operator_settings import store as _settings
        allow = _settings.effective_wavefront_exec_allowlist_released()
        if allow:
            return json.dumps(allow, separators=(",", ":"))
    except Exception as exc:  # noqa: BLE001
        log.warning("wavefront released allowlist resolve failed (%s); delivering none", exc)
    return ""


def _wavefront_confine_exec_args() -> bool:
    """Whether an allowlisted command's ARGUMENTS must stay inside the workspace (two-allowlists
    card). Default/on-error is True — the CONTAINED side, since this gate is fail-closed."""
    try:
        from operator_settings import store as _settings
        return _settings.effective_wavefront_confine_exec_args()
    except Exception as exc:  # noqa: BLE001
        log.warning("wavefront exec containment resolve failed (%s); staying contained", exc)
    return True


def spawn_wavefront_pane(model_label: str = "wavefront", cwd: Optional[str] = None) -> dict:
    """Spawn a Holo Army "wavefront" SOLDIER — our clean-provenance LOCAL-LLM coding harness.

    The clean spawn variant (sibling of ``spawn_local_agent``): the soldier is OUR OWN agent
    loop (``wavefront``) driven by a local model on the OpenAI-compatible endpoint via the raw
    ``openai`` client. The spawn env points ONLY at that local endpoint — **no ``ANTHROPIC_*``,
    no LiteLLM hop, no ``claude`` binary**. The pane LABEL is the MODEL NAME (never "wavefront"
    generically and never "claude") so the UI shows which brain is running (operator rule). argv
    is the fixed ``config.WAVEFRONT_ARGV`` allowlist; the UI sends only a spawn key, never argv/env.
    Returns ``{ok, model, label, pane_id, output:<session id>}``; never raises.
    """
    label = str(model_label or "").strip() or "wavefront"
    # The spawn workspace is now an operator Settings choice (item 12): an explicit `cwd` arg still
    # wins, else the settings store resolves env AGENT_SPAWN_CWD > saved value > config default. Running
    # panes are untouched — only THIS new spawn reads it.
    spawn_cwd = str(cwd) if cwd else _wavefront_workspace_cwd()
    # Build env literally (no .update) so the AST self-check sees only dict construction. The
    # WAVEFRONT_MODEL_BASE_URL points the soldier's openai client at the local server; WAVEFRONT_MODEL is
    # the display/label name. WAVEFRONT_CUSTOM_COMMANDS carries the operator's custom commands (item 12)
    # as a JSON array — a fixed-key seam that keeps WAVEFRONT_ARGV a frozen allowlist ("" == none).
    # WAVEFRONT_RELEASE_JAIL / WAVEFRONT_EXEC_ALLOWLIST are the release-jail card's two controls, same
    # fixed-key seam: "1"/"" releases exec entirely (default OFF = today's jailed behavior); the
    # allowlist is a JSON array of commands the soldier's OWN bash may run without approval while still
    # jailed ("" == none, everything gated). Both apply to THIS spawn only. There
    # is deliberately NO ANTHROPIC_* key here — and we STRIP any that the inherited env happened to carry
    # (e.g. if the operator's shell had ANTHROPIC_* exported), so a wavefront pane can never reach an
    # Anthropic endpoint. The bare `wavefront` argv only resolves when its venv bin
    # (config.WAVEFRONT_BIN_DIR) is on PATH, so we PREPEND it — keeping argv a fixed, absolute-path-free
    # allowlist while still launching the sibling-package binary.
    # NO_COLOR is stripped for the same "a pane must look like a FRESH TERMINAL" reason _agent_env()
    # strips the claude markers, one class over: a wavefront pane is a COLOUR surface rendered by the
    # observatory grid, not someone's plain-text stdout. When this daemon is started from a shell that
    # exports NO_COLOR=1 (a codex pane does), the marker rides along in os.environ into every spawned
    # soldier, and rich then drops EVERY SGR but bold — silently de-branding the pane (BRAND v3: the
    # banner wordmark, the GOLD prompt glyph, the green/red diff). The env that reaches the pane is
    # ours to curate; a human running `wavefront` in their OWN terminal still has NO_COLOR honoured.
    base = {k: v for k, v in _agent_env().items()
            if not k.startswith("ANTHROPIC_") and k != "NO_COLOR"}
    path = config.WAVEFRONT_BIN_DIR + os.pathsep + str(base.get("PATH", ""))
    # The pane's own transcript goes to a fresh root the Observatory owns (not `sessions/` in the
    # operator's workspace), and ptyd keeps that root as the session's transcript hint: the submit
    # check, the status state and latest_reply read the turn from it (wavefront_session.py).
    # Without a root the pane still spawns, unbound, and keeps the screen path ("" = wavefront's
    # own default).
    try:
        sessions_root = wavefront_session.spawn_root()
    except OSError as exc:
        log.warning("spawn_wavefront_pane(%s): no sessions root (%s)", label, exc)
        sessions_root = ""
    env = {
        **base,
        "PATH": path,
        "WAVEFRONT_MODEL_BASE_URL": config.WAVEFRONT_MODEL_BASE_URL,
        "WAVEFRONT_MODEL": label,
        "WAVEFRONT_CUSTOM_COMMANDS": _wavefront_custom_commands_json(),
        "WAVEFRONT_RELEASE_JAIL": "1" if _wavefront_release_from_jail() else "",
        "WAVEFRONT_EXEC_ALLOWLIST": _wavefront_exec_allowlist_json(),
        "WAVEFRONT_EXEC_ALLOWLIST_RELEASED": _wavefront_exec_allowlist_released_json(),
        "WAVEFRONT_CONFINE_EXEC_ARGS": "1" if _wavefront_confine_exec_args() else "0",
        "WAVEFRONT_SESSIONS_ROOT": sessions_root,
    }
    try:
        info = ptyd_client.spawn(
            list(config.WAVEFRONT_ARGV), spawn_cwd,
            env=env, label=label, cols=config.PANE_SPAWN_COLS, rows=config.PANE_SPAWN_ROWS,
            transcript_path=sessions_root or None,
        )
    except ptyd_client.PtydUnavailable as exc:
        log.warning("spawn_wavefront_pane(%s) FAILED: %s", label, exc)
        return {"ok": False, "error": f"ptyd spawn failed: {exc}"}
    sid = info.get("id", "")
    log.info("SPAWNED wavefront soldier (local-LLM harness, label=%s) session %s", label, sid)
    return {"ok": True, "model": label, "label": label, "pane_id": sid, "output": sid}


# ---------------------------------------------------------------------------
# Paste-to-terminal presets. The browser sends a KEY, never command text — the command
# is fixed here, server-side, and typed into a terminal WITHOUT pressing Enter (the human
# reviews + runs it).
# ---------------------------------------------------------------------------
# Resolve the voice dir from THIS package's location (never a hardcoded absolute
# path) so the isolated suite copy installs its OWN sidecar, never the live one.
_VOICE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "voice"
)

_PASTE_PRESETS = {
    # --- P2 voice-in installer presets (apt-first; the human reviews + runs them) ---
    "install_ffmpeg_apt":    "sudo apt install -y ffmpeg",
    "install_ffmpeg_dnf":    "sudo dnf install -y ffmpeg",
    "install_ffmpeg_pacman": "sudo pacman -S --noconfirm ffmpeg",
    "install_ffmpeg_brew":   "brew install ffmpeg",
    # the Parakeet/VTT service: start the systemd --user unit, else launch it directly.
    # Resolve the VTT dir from config.SUITE_ROOT (never a hardcoded ~/... path) so the
    # isolated suite copy launches ITS own server, mirroring _VOICE_DIR below.
    # Paths are joined with the OS separator, exactly as voice_status renders the same command
    # for the badge. (POSIX presets: Windows shows suitectl's copy-only pair, never pastes these.)
    "start_vtt_service": (
        "systemctl --user enable --now vtt-transcript-v2.service 2>/dev/null || "
        f"(cd {os.path.join(config.SUITE_ROOT, 'video_transformation_to_text')} && "
        f".venv/bin/python -m vtt.server --host 127.0.0.1 --port {os.environ.get('VTT_PORT', '8177')})"
    ),
    # the STT sidecar (its own process/port — OUTSIDE the read-only observer; V2 default :8178)
    "make_sidecar_venv": (
        f"python3 -m venv {os.path.join(_VOICE_DIR, '.venv')} && "
        f"{os.path.join(_VOICE_DIR, '.venv', 'bin', 'pip')} install -r "
        f"{os.path.join(_VOICE_DIR, 'requirements.txt')} && "
        f"bash {os.path.join(_VOICE_DIR, 'run_sidecar.sh')}"
    ),
}
# Defense-in-depth: even though presets are server-defined, refuse to paste one that
# carries a privileged/destructive token. Assembled from fragments so this file holds no
# contiguous forbidden literal (belt-and-suspenders alongside the AST self-check).
_PASTE_BLOCKED = (
    "kill" + "-server", "kill" + "-session", "kill" + "-pane",
    "rm " + "-rf",
)


def spawn_shell_pane(paste_text: Optional[str] = None) -> dict:
    """Spawn a NEW shell as a ptyd PTY session and optionally PASTE ``paste_text`` into it
    WITHOUT Enter (the human reviews + runs it).

    Returns the new session's stable id as ``pane_id``. Zero filesystem writes; audits via
    logging. Returns ``{ok, pane_id, pasted, error?}``; never raises.
    """
    try:
        info = ptyd_client.spawn(
            ["/bin/bash", "-l"], config.AGENT_SPAWN_CWD,
            env=_agent_env(), label="shell", cols=config.PANE_SPAWN_COLS, rows=config.PANE_SPAWN_ROWS,
        )
    except ptyd_client.PtydUnavailable as exc:
        log.warning("spawn_shell_pane FAILED: %s", exc)
        return {"ok": False, "error": f"ptyd spawn failed: {exc}"}
    pane_id = info.get("id", "")
    if not pane_id:
        return {"ok": False, "error": "could not resolve new session id"}
    if paste_text:
        if not _send_bytes(pane_id, str(paste_text).encode()):   # no Enter — human runs it
            log.warning("spawn_shell_pane paste to %s FAILED", pane_id)
            return {"ok": True, "pane_id": pane_id, "pasted": False,
                    "error": "opened but paste failed"}
    log.info("SPAWNED shell session %s (pasted=%s)", pane_id, bool(paste_text))
    return {"ok": True, "pane_id": pane_id, "pasted": bool(paste_text)}


def open_paste(preset: str) -> dict:
    """Open a shell pane and paste a SERVER-APPROVED preset command into it (enter=False).

    ``preset`` is a KEY into ``_PASTE_PRESETS`` — the browser never supplies command text. An
    unknown key is refused. The resolved command is re-checked against ``_PASTE_BLOCKED`` at
    runtime (defense-in-depth) before any paste. Returns ``{ok, pane_id, preset, command, …}``;
    ``command`` is echoed back so the UI can show/copy it.
    """
    key = str(preset or "").strip()
    cmd = _PASTE_PRESETS.get(key)
    if cmd is None:
        return {"ok": False, "error": f"unknown preset: {key!r}"}
    low = cmd.lower()
    for tok in _PASTE_BLOCKED:
        if tok in low:
            log.warning("REFUSED open_paste(%s): preset carries blocked token %r", key, tok)
            return {"ok": False, "error": "preset rejected (blocked token)", "command": cmd}
    result = spawn_shell_pane(paste_text=cmd)
    result["preset"] = key
    result["command"] = cmd
    return result
