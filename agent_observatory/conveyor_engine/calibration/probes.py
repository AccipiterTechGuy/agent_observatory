"""calibration/probes.py — the PANE PROBES: drive an already-spawned CLI and read its real surface.

Split out of the single-file ``calibration.py`` (2026-07-18): this half is everything a fixture
CANNOT prove. A probe holds a conversation with a live TUI — type the CLI's own model command,
settle, capture, walk a cursor, ESC back — and the expensive bugs live exactly there (a
mis-navigation that files one model's efforts under another's name; a walk that stops early and
stores 10 of 25 models under a success stamp). The pure screen→list half lives in
:mod:`conveyor_engine.calibration.parsers`.

The redraw/settle/patience CONSTANTS live here with the code that waits on them — they are probe
tuning, never parser inputs. Tests that need a simulator to run at full speed patch them on THIS
module (``calibration.probes``); see ``tests/calibration_sims.py:no_settle``.

⚖ SEPARATION CONTRACT (mirrors :mod:`conveyor_engine.panes`): every pane touch goes through a
TRANSPORT (``panes.LiveTransport`` live, a fake in tests), so the whole probe layer is testable
without spawning an LLM. Every pane-touching def carries a ``# TRAIN-MODULE`` marker.
"""
from __future__ import annotations

import re
import time
from typing import Optional

from common import popups

from .. import panes
from .parsers import (
    _codex_model_rows,
    _dedupe,
    _strip_ansi,
    _sort_efforts,
    claude_ultracode_toggle,
    parse_antigravity_efforts,
    parse_antigravity_picker,
    parse_claude_effort_picker,
    parse_claude_model_picker,
    parse_codex_model_picker,
    parse_codex_reasoning_picker,
    parse_grok_effort_picker,
    parse_grok_model_picker,
    parse_grok_window_picker,
    parse_hermes_model_picker,
    parse_hermes_provider_picker,
    parse_kimi_model_surface,
    parse_opencode_model_dialog,
    parse_qwen_effort_picker,
    parse_qwen_model_picker,
    qwen_cursor_row,
)
from .result import CalibrationResult, _clip_evidence
from . import hermes_local


# The pane-probed CLIs need a beat after a slash command opens a picker before the screen is
# stable enough to capture. Small on purpose (calibration is a manual, one-at-a-time action).
_PICKER_SETTLE_S = 1.5
# (_EVIDENCE_MAX_CHARS lives with _clip_evidence in .result — it caps what a RESULT carries, not
#  what a probe waits for.)

# --- codex's two-stage picker (stage 1 = models, stage 2 = THAT model's reasoning levels) -------
_CODEX_MAX_PICKER_MOVES = 12     # safety bound on arrow presses (6 rows today; never loop forever)
_CODEX_MOVE_SETTLE_S = 0.3       # one arrow press → redraw

# --- qwen's SCROLLING /model picker (a 10-row window over 25 rows, which WRAPS) -----------------
#: A keypress redraw is fast — this is a scroll step, not a slash command opening a picker, so it
#: does not need ``_PICKER_SETTLE_S``. ~25 steps at 0.35s keeps a full walk around 10-15s.
_QWEN_SCROLL_SETTLE_S = 0.35
#: How many times a press that MOVED NOTHING is repeated before the walk gives up (and stores
#: nothing). A stall is a dropped keypress or a lagging redraw, NEVER an ending — so this is a
#: patience budget, not an exit condition. It is deliberately generous: the press most likely to be
#: dropped is the one at the window edge, which is the one that forces the TUI to scroll and repaint,
#: and losing a whole calibration to a hiccup there is a real cost. Five retries, each after a longer
#: settle, is ~4s of extra waiting in the one case where waiting is exactly the right thing to do.
_QWEN_STALL_RETRIES = 5
_QWEN_STALL_RETRY_SETTLE_S = 0.8      # a stalled press gets REAL time before we press again
#: How many times a BAD FRAME is re-READ before the walk gives up (and stores nothing).
#:
#: LIVE (tester, 2026-07-11): the walk was 10/10 on an idle box and 0/4 with eight CPU spinners,
#: dying around row 22 — just short of the wrap — on 'cursor-lost' / 'picker-gone'. The cause was an
#: ASYMMETRY: a stalled keypress was retried patiently, but ONE unparseable or half-painted capture
#: killed the walk instantly. Under load, ``read_tail`` catches exactly such half-drawn frames, so the
#: walk died on the very class of transient the stall-retry exists to ride out. A busy box is the
#: NORMAL condition for a tool whose whole job is to serve a machine running agent panes.
#:
#: A RE-READ CANNOT WEAKEN THE HONESTY RULE, and this is the reason it is safe where a keypress retry
#: would not be: a re-read is an OBSERVATION, not an action. It cannot move the cursor, so it cannot
#: manufacture wrap evidence or fabricate a completeness it did not see. It can only replace a frame
#: we could not read with one we can. A PERSISTENTLY bad frame still ends the walk, and still stores
#: nothing.
_QWEN_BAD_FRAME_REREADS = 6
_QWEN_REREAD_SETTLE_S = 0.5           # let a lagging TUI finish painting before looking again
#: An arbitrary revisit (the cursor "moves" onto a visited row that is NOT where the walk began) is a
#: stale or reversed FRAME, never a wrap — see :data:`_ENDED_FRAME_ANOMALY`. Tolerate a few, then
#: refuse: a picker whose frames keep lying is one we cannot read honestly.
_QWEN_MAX_FRAME_ANOMALIES = 5
#: Hard safety bound on the walk (25 rows today, plus the stall retries). Never the exit condition —
#: the picker's own wrap is; this only stops a redraw glitch from scrolling forever.
_QWEN_MAX_SCROLL_STEPS = 120


# ============================================================ pane PROBES (drive a transport)
# Each probe spawns nothing itself — it drives an ALREADY-SPAWNED, boot-ready pane through the
# transport: type the CLI's own model command, settle, capture, ESC back to a clean prompt, and
# hand the raw capture to that CLI's parser. A probe returns a CalibrationResult; a parse failure
# is caught and turned into an error result (old list kept).

def _capture_after(transport, handle, command: str, *, lines: int = 60) -> str:  # TRAIN-MODULE: open a picker + capture
    """Type ``command`` (kind='probe' — bypasses the departure setup/codex/agy specials), settle,
    and return the rendered pane tail. Leaves the picker OPEN (the caller escapes)."""
    transport.send(handle, command, kind="probe")
    time.sleep(_PICKER_SETTLE_S)
    return transport.read_tail(handle, lines=lines)


def _capture_picker_after(transport, handle, command: str, header_re: str,
                          *, lines: int = 60) -> str:  # TRAIN-MODULE: autocomplete-safe picker open
    """Open a picker even when slash-command autocomplete consumes the submitting Enter.

    Some builds execute on the first Enter; others only accept the completion and leave ``/model``
    queued. We inspect the effect and send exactly one additional Enter only when the picker header
    is absent.
    """
    screen = _capture_after(transport, handle, command, lines=lines)
    if not re.search(header_re, screen, re.I):
        transport.send_key(handle, "enter")
        time.sleep(_PICKER_SETTLE_S)
        screen = transport.read_tail(handle, lines=lines)
    return screen


#: The trust/safety menus a fresh scratch pane can boot into, by CLI — ONE HOME since 2026-11-12:
#: the pop-up catalogue (:mod:`common.popups`), whose trust entries these names delegate to.
#:   claude/antigravity: 'Quick safety check: … a project you … trust?' → 'Yes, I trust this folder'
#:   codex (LIVE 2026-07-11): 'Do you trust the contents of this directory?' → '1. Yes, continue'
#: Codex's wording matches NONE of claude's, so before the list grew the dismisser said "no menu
#: here", the first `/model` was typed INTO the menu and eaten, and the probe read a screen that was
#: not a picker.
_TRUST_PROMPT_MARKERS = popups.TRUST_MARKERS
_TRUST_DECLINE_MARKERS = popups.TRUST_DECLINE


def _press_answer(transport, handle, key: str, view) -> None:  # TRAIN-MODULE: catalogue pop-up keystroke (scratch pane)
    """One key for :func:`common.popups.answer`, DECLARED to the send funnel as answering ``view``."""
    with panes.actions.answering_popup(view.id):
        transport.send_key(handle, key)


def _dismiss_trust_prompt(transport, handle, *, tries: int = 12,
                          first_screen: Optional[str] = None) -> str:  # TRAIN-MODULE: scratch-pane trust-menu confirm
    """Answer the catalogued pop-ups a scratch pane booted into (a trust menu, an upsell…).

    LIVE LESSON (2026-07-10, then again 2026-07-11): a CLI spawned in a TMP scratch dir shows a trust
    menu EVEN under --dangerously-skip-permissions / YOLO, and ``wait_ready`` reads that menu as
    non-IDLE — so the first ``/model`` is typed INTO the menu and eaten. Claude, antigravity and codex
    all do it, each with its OWN wording.

    Since 2026-11-12 this is the ONE answering recipe (:func:`common.popups.answer`) over the
    transport: the menu must hold still, the cursor is moved onto the affirmative BY TEXT and
    verified there before Enter (the old version pressed "up" once off a decline row and Entered
    without looking again), and every catalogued pop-up is answered, not only trust menus. A pop-up
    the catalogue does not know gets no key. Returns 'confirmed' (something was answered) |
    'already' (no pop-up) | 'unknown' (a pop-up it may not answer, or no settle). Fast: if the
    FIRST read shows no pop-up it returns at once (a no-op for CLIs without one). ``first_screen``:
    a screen the caller has just read (it counts as the first look).
    """
    res = popups.answer(lambda: transport.read_tail(handle, lines=None),
                        lambda key, view: _press_answer(transport, handle, key, view),
                        runtime=getattr(handle, "runtime", ""), tries=tries,
                        ready=lambda _s: True, sleep=lambda s: time.sleep(s),
                        settle_s=popups.SETTLE_S, move_pause=0.4, enter_pause=2.5, poll=0.6,
                        first_screen=first_screen)
    if res.answered:
        return "confirmed"
    return "already" if res.ok else "unknown"


def _esc(transport, handle) -> None:
    """ESC back to a clean prompt (always, before the next probe / close)."""
    try:
        transport.send_key(handle, "escape")
    except Exception:  # noqa: BLE001 — best-effort cleanup, never abort the calibration
        pass
    time.sleep(0.4)


def _probe_claude(transport, handle) -> CalibrationResult:  # TRAIN-MODULE: claude pane probe
    r = CalibrationResult(agent="claude")
    # Autocomplete-safe: claude's own slash-command completion can consume the submitting Enter
    # and leave the command queued rather than opening the picker — the same class of bug already
    # fixed for hermes/grok/opencode/qwen via _capture_picker_after (see its docstring).
    model_screen = _capture_picker_after(transport, handle, "/model", r"Select\s+model")
    _esc(transport, handle)
    effort_screen = _capture_picker_after(transport, handle, "/effort", r"\bEffort\b")
    _esc(transport, handle)
    r.evidence = _clip_evidence("== /model ==\n" + model_screen + "\n\n== /effort ==\n" + effort_screen)
    try:
        r.models = parse_claude_model_picker(model_screen)
    except ValueError as exc:
        r.error = f"claude /model parse failed: {exc}"
        return r
    try:
        r.efforts = parse_claude_effort_picker(effort_screen)
    except ValueError as exc:
        r.error = f"claude /effort parse failed: {exc}"
        r.models = None      # all-or-nothing: don't half-write claude
        return r
    if claude_ultracode_toggle(effort_screen):
        r.observed = {"effort_controls": {"slider": [e for e in r.efforts if e != "ultracode"],
                                          "ultracode": "separate Tab toggle"}}
        r.note = ("Ultracode is a separate Tab toggle on /effort, not a slider value. "
                  "The existing /effort {effort} launch template needs separate verification.")
    return r


_AGY_MAX_WALK = 40          # bound on Down presses while walking the picker (never loop forever)
_AGY_MOVE_SETTLE_S = 0.6
_AGY_STABLE_TRIES = 10      # reads per step while waiting for the frame to hold still
_AGY_STABLE_READS = 3       # identical reads in a row that count as "held still"
_AGY_COUNTER_RE = re.compile(r"\[\s*(\d+)\s*[–-]\s*(\d+)\s+of\s+(\d+)(?:\s+items?)?\s*\]", re.I)


def _agy_picker_part(screen: str) -> str:
    """The screen from the LAST ``Switch Model`` header down — the live picker, not the transcript
    above it (the effort parse scans lines, and a transcript can hold an effort-like row)."""
    lines = str(screen or "").splitlines()
    heads = [i for i, ln in enumerate(lines) if ln.strip().startswith("Switch Model")]
    return "\n".join(lines[heads[-1]:]) if heads else ""


def _agy_stable_read(transport, handle, prev_name=None):
    """Read until :data:`_AGY_STABLE_READS` reads in a row are IDENTICAL (and, when ``prev_name`` is given, the cursor
    has left that row). A torn frame — cursor moved, slider not yet redrawn — would file one
    model's efforts under another; a stale frame would end the walk early. ``(screen, rows)`` or
    ``(screen, None)`` when it never settled."""
    last, same = None, 0
    for _ in range(_AGY_STABLE_TRIES):
        screen = transport.read_tail(handle, lines=60)
        same = same + 1 if screen == last else 1
        if same >= _AGY_STABLE_READS:
            rows = panes.agy_picker_rows(screen)
            cur = next((n for n, c in rows if c), None)
            if cur is not None and cur != prev_name:
                return screen, rows
        last = screen
        time.sleep(_AGY_MOVE_SETTLE_S)
    return last or "", None


def _probe_antigravity(transport, handle) -> CalibrationResult:  # TRAIN-MODULE: antigravity pane probe
    """Walk antigravity's ``Switch Model`` picker ROW BY ROW and read each model's own effort slider.

    antigravity 1.5.11 (live 2026-11-18): the slider under the rows belongs to the HIGHLIGHTED model
    and differs per model (Gemini 4 Hydrogen: low…xhigh; Orchestrator / GPT-OSS: no slider at all),
    so one screen no longer tells the efforts. A short pane also SCROLLS the list (``[1–6 of 8
    items]``), so one screen does not even tell the models. The walk presses Down, waits for the
    frame to HOLD STILL with the cursor on a new row, and reads that row and its slider from the
    same frame. The list WRAPS: the walk is over when the cursor is back on the row it started on.

    FAIL CLOSED (audit 2026-11-18 #1): a refused Down, a frame that never settles, a cursor that
    does not move (a list that clamps instead of wrapping), a repeated name that is not the start
    row, or a count short of the picker's own ``of N`` (or of the rows it showed unscrolled) stores
    NOTHING — a short list under a success stamp would clamp every agy loadout to auto.

    The list's FIRST row is the one the cursor sits on while the picker shows its top: no counter
    (every row visible) or a counter starting at 1, with the cursor on the first visible row. The
    walk is rotated to start there, so the stored order is the picker's.

    A row whose footer has no ``enter Select`` cannot be picked (Gemini 4 Carbon on this account):
    it is left out of ``models`` (a loadout naming it could never be set) and named in ``observed``.
    Nothing is ever selected: no Enter, and Esc closes the picker.
    """
    r = CalibrationResult(agent="antigravity")
    transport.send(handle, "/model", kind="probe")
    time.sleep(_PICKER_SETTLE_S)
    order: list = []                 # model names in the order the cursor visited them
    sliders: dict = {}               # name -> efforts read under it ([] = no slider)
    unselectable: list = []
    first_row = ""                   # the list's top row
    total = None                     # the picker's own 'of N', when it scrolls
    visible_max = 0
    screens: list = []
    problem = ""
    screen, rows = _agy_stable_read(transport, handle)
    for _ in range(_AGY_MAX_WALK + 1):
        if rows is None:
            problem = ("the cursor did not move to a new row, or the picker never held still"
                       + (f" (after {order[-1]!r})" if order else ""))
            break
        idx = next(i for i, (_n, c) in enumerate(rows) if c)
        name = rows[idx][0]
        part = _agy_picker_part(screen)
        m = _AGY_COUNTER_RE.search(part)
        if m:
            total = int(m.group(3))
        visible_max = max(visible_max, len(rows))
        if idx == 0 and (m is None or m.group(1) == "1") and not first_row:
            first_row = name
        if name in sliders:
            if name != order[0]:
                problem = f"the walk met {name!r} twice before returning to its start row"
            break                    # full circle
        order.append(name)
        sliders[name] = parse_antigravity_efforts(part)
        if not _agy_row_selectable(part):
            unselectable.append(name)
        if len(screens) < 2 or not sliders[name]:
            screens.append(screen)
        sent = transport.send_key(handle, "down")
        if isinstance(sent, dict) and not sent.get("ok", True):
            problem = f"the Down key after {name!r} was refused: {sent.get('error') or sent}"
            break
        time.sleep(_AGY_MOVE_SETTLE_S)
        screen, rows = _agy_stable_read(transport, handle, prev_name=name)
    else:
        problem = f"the walk did not come back to its start row in {_AGY_MAX_WALK} moves"
    _esc(transport, handle)
    r.evidence = _clip_evidence("== /model (Switch Model), walked ==\n" + "\n\n".join(screens))
    expected = total if total is not None else visible_max
    if not problem and len(order) != expected:
        problem = f"walked {len(order)} rows but the picker has {expected}"
    if not problem and first_row not in order:
        problem = "the picker never showed its top row with the cursor on it"
    if problem:
        r.error = f"antigravity /model walk incomplete: {problem} — nothing stored"
        return r
    k = order.index(first_row)
    order = order[k:] + order[:k]
    try:
        names = parse_antigravity_picker([(n, False) for n in order if n not in unselectable])
    except ValueError as exc:
        r.error = f"antigravity /model parse failed: {exc}"
        return r
    r.models = names
    r.efforts_by_model = {n: sliders[n] for n in names}
    # the flat list is the UNION, in effort order (the fallback for model "auto")
    r.efforts = _sort_efforts([e for n in names for e in sliders[n]])
    r.observed = {"kind": "per_model_slider", "walked": len(order),
                  "unselectable": unselectable,
                  "no_effort_slider": [n for n in names if not sliders[n]]}
    if unselectable:
        r.note = ("left out (no 'enter Select' on its row — not available to this account): "
                  + ", ".join(unselectable))
    return r


def _agy_row_selectable(screen: str) -> bool:
    """The picker's ``Keyboard:`` footer offers ``enter Select`` for the highlighted row."""
    foot = [ln for ln in str(screen or "").splitlines() if "Keyboard:" in ln]
    return bool(foot) and "enter select" in foot[-1].lower()


_CODEX_STAGE1_RE = re.compile(r"Select\s+Model\s+and\s+Effort", re.I)
_CODEX_STAGE2_RE = re.compile(r"Select\s+Reasoning\s+Level", re.I)


def _codex_stage1_rows(transport, handle) -> list:
    """Stage-1 rows as the pane shows them NOW (``[]`` when the picker isn't open)."""
    try:
        return _codex_model_rows(transport.read_tail(handle, lines=40))
    except ValueError:
        return []


def _codex_ensure_stage1(transport, handle, *, tries: int = 3) -> bool:  # TRAIN-MODULE: codex stage-1 re-entry
    """Get the pane back to an OPEN stage-1 picker, whatever Esc did.

    The walk Escapes out of stage 2 once per model, and codex's footer says ``esc to go back`` — one
    stage, not all the way out. We do not want the whole probe to hinge on that reading: if a build
    (or a redraw) drops us at the prompt instead, this reopens the picker rather than failing the run.

    It reopens ONLY from a clean prompt — never while a picker is on screen, where typing ``/model``
    would land as input INTO the picker. That check is what keeps the recovery from becoming the bug.
    """
    for _ in range(tries):
        screen = transport.read_tail(handle, lines=40)
        if _CODEX_STAGE1_RE.search(screen):
            return True
        if _CODEX_STAGE2_RE.search(screen):
            _esc(transport, handle)                 # one stage too deep — back out and look again
            continue
        _capture_after(transport, handle, "/model")  # at a prompt — (re)open the picker
    return bool(_codex_stage1_rows(transport, handle))


def _codex_focus(transport, handle, target: str, *, max_moves: int = _CODEX_MAX_PICKER_MOVES) -> bool:  # TRAIN-MODULE: codex stage-1 navigate
    """Step the stage-1 cursor onto ``target``'s row, re-reading the CURSOR after every press.

    By NAME, never by a move count — a miscount would open the wrong model's reasoning screen and
    file its levels under the model we THOUGHT we were on. (Stage 2 names itself, so that lie would
    still be caught downstream; this just means it never happens.)
    """
    for i in range(max_moves + 1):
        rows = _codex_stage1_rows(transport, handle)
        names = [s for s, _c in rows]
        if target not in names:
            return False
        cursor = next((s for s, c in rows if c), "")
        if cursor == target:
            return True
        if i == max_moves:
            return False
        here = names.index(cursor) if cursor in names else 0
        transport.send_key(handle, "down" if names.index(target) > here else "up")
        time.sleep(_CODEX_MOVE_SETTLE_S)
    return False


def _probe_codex(transport, handle) -> CalibrationResult:  # TRAIN-MODULE: codex pane probe
    """Codex's REAL switch surface, read off its own combined ``/model`` picker (no subprocess).

    This replaces ``codex debug models``. The JSON was authoritative but it was a CATALOG COMMAND —
    a second, parallel source of truth that a Windows box could not even run (a bare ``codex`` is a
    ``.cmd`` shim there). The picker is what the departure actually drives, the CLI resolves its own
    config wherever the OS keeps it, and we hardcode nothing.

    TWO STAGES, and the second one is not optional. Stage 1 gives the model slugs. Stage 2 —
    ``Select Reasoning Level for <slug>``, opened with Enter on a model row — gives the reasoning
    levels FOR THAT MODEL, and they DIFFER (only sol/terra offer ``ultra``). That per-model map is
    load-bearing: ``train_store`` validates a card's chosen effort against it, and the board narrows
    the selector with it. So the probe walks EVERY model's stage 2 and refuses unless it read them
    all — a flat "the current model's efforts, for everyone" would hand ``gpt-5.4-mini`` an ``ultra``
    it does not have, which is a fabricated capability under a success stamp.

    NOTHING IS COMMITTED. A model change lands only on Enter at stage 2; the probe only ever Escapes
    out of stage 2 (``esc to go back``), so the scratch pane's model is never switched.
    """
    r = CalibrationResult(agent="codex")
    stage1 = _capture_after(transport, handle, "/model")
    try:
        models = parse_codex_model_picker(stage1)
    except ValueError as exc:
        r.evidence = _clip_evidence("== /model (Select Model and Effort) ==\n" + stage1)
        _esc(transport, handle)
        r.error = f"codex /model parse failed: {exc}"
        return r

    ebm: dict = {}
    problems: list = []
    last_stage2 = ""
    for slug in models:
        if not _codex_ensure_stage1(transport, handle) or not _codex_focus(transport, handle, slug):
            problems.append(f"could not put the stage-1 cursor on {slug!r}")
            continue
        transport.send_key(handle, "enter")            # opens THIS model's reasoning stage
        time.sleep(_PICKER_SETTLE_S)
        last_stage2 = transport.read_tail(handle, lines=40)
        try:
            parsed = parse_codex_reasoning_picker(last_stage2)
        except ValueError as exc:
            problems.append(f"{slug}: {exc}")
        else:
            # The stage-2 header NAMES its model, so we file the levels under the screen's OWN
            # answer, never under the row we believe we selected. A mismatch is a real navigation
            # fault and is recorded as one — it must not be smoothed over.
            if parsed["model"] != slug:
                problems.append(f"asked for {slug!r} but the reasoning screen names {parsed['model']!r}")
            ebm[parsed["model"]] = parsed["efforts"]
        _esc(transport, handle)                        # stage 2 → stage 1, committing nothing
    _esc(transport, handle)                            # close the picker

    r.evidence = _clip_evidence(
        "== /model (Select Model and Effort) ==\n" + stage1
        + "\n\n== Select Reasoning Level (last capture) ==\n" + last_stage2
        + "\n\n== per-model reasoning levels ==\n"
        + "\n".join(f"{m}  →  {', '.join(ebm.get(m, [])) or '(not read)'}" for m in models))

    missing = [m for m in models if m not in ebm]
    extra = [m for m in ebm if m not in models]
    if problems or missing or extra:
        why = list(problems)
        if missing:
            why.append("no reasoning levels read for " + ", ".join(missing))
        if extra:
            why.append("read levels for " + ", ".join(extra) + ", which stage 1 never listed")
        r.error = ("codex reasoning walk INCOMPLETE (" + "; ".join(why) + "). Nothing is stored and "
                   "the old lists are kept: the per-model effort map is load-bearing (a card's "
                   "effort is validated against it and the board narrows the selector with it), so a "
                   "PARTIAL map would offer a model an effort it does not actually support.")
        return r

    r.models = models
    r.efforts_by_model = ebm
    r.efforts = _sort_efforts(e for m in models for e in ebm[m])   # the union, canonical order
    r.note = (f"codex read from its own /model picker — {len(models)} models, reasoning levels "
              f"walked per model (stage 2 names its own model, so each list is filed by the "
              f"screen's answer, not by where we navigated).")
    return r


#: How a cursor walk ENDED. Only ``ENDED_AT_LIST_END`` is evidence of anything: the picker itself
#: refused to go further (it wrapped onto a row we had already visited, or it stopped moving at the
#: edge). Every other ending means the picker stopped answering — and a walk that was CUT SHORT tells
#: us nothing about where the list ends, so the probe must refuse rather than publish what it happens
#: to have collected. (Simulated a picker that renders rows but never scrolls: the cursor walked off
#: the rendered window, the rows collected were a contiguous 1..10 of 25, and an earlier version of
#: this gate — which only checked for GAPS — stamped that partial catalog a success. This is the
#: distinction that catches it.)
#: The cursor came back to where the walk began AND ANSWERED A CHALLENGE that only a live cursor
#: sitting there could answer (one more step must land on the row the cursor really moved to the first
#: time it stepped off ``start``). A single frame showing ``start`` proves nothing — a stale one shows
#: it too, and it can show it for as long as it likes. See :func:`_qwen_challenge_wrap`.
_ENDED_WRAPPED = "wrapped"
#: The challenge went UNANSWERED — unreadable, or the picker just repeated ``start``. The key may
#: already have been processed, so it is never resent, and nothing is stored.
_ENDED_UNANSWERED = "wrap-challenge-unanswered"
_ENDED_CURSOR_STALLED = "cursor-stalled"   # the cursor stopped moving — proves NOTHING (see below)
_ENDED_CURSOR_LOST = "cursor-lost"     # the cursor stayed unrendered across re-reads — proves nothing
_ENDED_PICKER_GONE = "picker-gone"     # the picker stayed unreadable across re-reads — proves nothing
_ENDED_FRAME_ANOMALY = "frame-anomaly"     # the frames keep contradicting the walk — proves nothing
_ENDED_BOUND = "step-bound"            # hit the safety bound — proves nothing

#: The ONLY ending that proves where the list ends. Everything else stores nothing.
#:
#: There used to be a second one — ``single-row``: a picker rendering exactly one row, whose cursor
#: would not move, was read as a one-row list ("a 25-row list cannot render one row in a 34-row
#: pane"). The auditor broke it (2026-07-11) and they were right: the capture carries NO witness of
#: the total or of the window SIZE, so one rendered row cannot PROVE a one-row list — it is an
#: INFERENCE about the picker, not something the screen states. A 25-model backend presented through a
#: one-row window with a stalled cursor stored exactly one model under a success stamp: the same
#: partial-catalog lie in the smallest possible hat.
#:
#: It is gone, and nothing replaced it, because nothing on the screen could. THE COST IS REAL AND IT
#: IS ACCEPTED: an operator with exactly ONE model configured cannot calibrate qwen by pane-probe —
#: the picker gives them no way to prove their list is complete, so they get an honest error forever
#: rather than a lucky guess. That is a far smaller harm than any operator getting a silently
#: truncated catalog, which is the trade this whole module exists to make. If qwen ever renders a
#: total ("1 of 1", a scrollbar, a count), THAT is the structural witness this exception needed, and
#: the exception can come back — resting on the screen, not on our assumptions about it.
_ENDINGS_THAT_PROVE_THE_END = frozenset({_ENDED_WRAPPED})


def _qwen_settled_frame(transport, handle, rows: dict, *, prev, start, visited):  # TRAIN-MODULE: qwen settled frame read
    """Re-READ the picker until it shows something we can BELIEVE. ``(cursor_row, screen, status)``.

    Believable means the cursor ADVANCED (onto a row this walk has not yet walked) or the ring CLOSED
    (back onto ``start``). Anything else is reported as what it is — ``cursor-stalled`` (the frames keep
    showing the row we were already on), ``frame-anomaly`` (they show some OTHER row we have already
    walked: a stale or reversed redraw), ``cursor-lost``, ``picker-gone`` — and the caller decides.
    Every readable window is merged into ``rows`` on the way past, whatever the cursor says.

    WHY RE-READING IS NEEDED. Under CPU load the pane's render lags and ``read_tail`` catches a
    half-drawn frame: unparseable, or painted before the cursor glyph lands, or one redraw behind. The
    walk retried a stalled KEYPRESS patiently but died on the FIRST bad FRAME — an asymmetry with no
    justification, since both are transients of the same kind. Live: 10/10 on an idle box, 0/4 with
    eight CPU spinners, dying around row 22, one press short of the wrap. A busy box is the NORMAL
    condition for a tool whose whole job is to serve a machine running agent panes.

    ⚠ WHAT RE-READING CANNOT DO, and it is written out because two confident, false invariants have
    already stood in this docstring, and a wrong invariant stated well is how the next person rebuilds
    the bug:

    1. "A re-read is an OBSERVATION, not an ACTION; it sends no key, so it cannot move the cursor, so it
       cannot manufacture the wrap evidence." The first half is true; THE CONCLUSION DOES NOT FOLLOW. A
       re-read never NEEDS to move the cursor, because THE EVIDENCE IS ITSELF AN OBSERVATION: the wrap is
       proved by READING a cursor value, so any frame that SHOWS that value manufactures the proof.
    2. "So confirm it across frames — a stale frame RESOLVES, a genuine wrap PERSISTS." That is a TIMING
       assumption, not a proof, and it is beaten by simply OUTLASTING it: a frame that replays the
       opening render for longer than the re-read budget was accepted as a confirmed wrap and stored 10
       of 25 rows. On a heavily loaded box — the condition this whole path exists for — that is not
       exotic, it is ordinary.

    The lesson underneath both: no amount of LOOKING can establish something a stale frame is already
    showing you. Which is why the wrap is no longer established here at all. This function's job is
    narrow and honest — get a frame we can READ, and report what it says. Proving the ring is closed
    takes an ACTION, and lives in :func:`_qwen_challenge_wrap`.
    """
    screen = ""
    seen = None                     # what the frames kept showing, if nothing believable turned up
    status = _ENDED_PICKER_GONE
    for attempt in range(_QWEN_BAD_FRAME_REREADS):
        if attempt:
            time.sleep(_QWEN_REREAD_SETTLE_S)      # let a lagging TUI finish painting
        screen = transport.read_tail(handle, lines=60)
        try:
            window = parse_qwen_model_picker(screen)
        except ValueError:
            status = _ENDED_PICKER_GONE            # not the picker (yet) — look again
            continue
        rows.update(window)
        cur = qwen_cursor_row(screen)
        if cur is None:
            status = _ENDED_CURSOR_LOST            # painted, but the cursor glyph is not there yet
            continue
        # A believable frame shows MOVEMENT — onto a row we have not walked (an advance) or back onto
        # `start` (the ring closing). `cur == prev` is NOT believable even when prev IS start: a
        # dropped press on the starting row renders identically to the ring closing on it, and reading
        # that as a wrap would resurrect the round-3 lie through the one row it still had a door into.
        if start is None or (cur != prev and (cur == start or cur not in visited)):
            return cur, screen, "ok"
        seen = cur
        status = _ENDED_CURSOR_STALLED if cur == prev else _ENDED_FRAME_ANOMALY
    return seen, screen, status


def _qwen_challenge_wrap(transport, handle, rows: dict, *, start: int, expect: int, key: str):  # TRAIN-MODULE: qwen wrap CHALLENGE
    """CHALLENGE the candidate wrap. ``(verdict, cursor_it_answered_with, screen)``.

    verdict: ``"wrapped"`` (proved) · ``"stale"`` (the candidate was a stale frame; the cursor is really
    on the row handed back) · ``"ambiguous"`` (we cannot tell — the caller stores NOTHING).

    WHY A CHALLENGE AND NOT MORE RE-READS. Passive re-reading rested on a TIMING assumption — "a stale
    frame resolves, a genuine wrap persists" — and a timing assumption is not a proof. It is defeated by
    simply OUTLASTING it: a frame replaying the opening render for longer than the re-read budget was
    read as a confirmed wrap and stored 10 of 25 rows. That is not exotic, it is what a heavily loaded
    box does. Every passive defense we built had the same shape, and each one made the next lie cheaper:
    the wrap is proved by READING a cursor value, so ANY frame showing that value manufactures the proof,
    and no amount of looking again changes what looking can establish.

    So we stop looking and ACT. The signature of a real cycle is a TRANSITION, not a value:

      * ``S`` — the row the walk started on.
      * ``T`` — the row the cursor actually moved to on its FIRST real step off ``S`` (recorded live, not
        assumed: we do not need to know that qwen orders rows 1,2,3 — we only need to know what it DID).
      * a candidate return to ``S`` … then ONE more step, which must answer with ``T``.

    A stale frame can SHOW ``S``. It cannot make the cursor RESPOND to a key we have just sent by moving
    to ``T``: if the candidate was stale, the real cursor is somewhere else entirely (row 11, say), so the
    step takes it to 12 and the answer is not ``T``. The evidence is no longer a value we passively read —
    it is a state CHANGE we caused, in a direction only the real cursor can take.

    WHAT THIS DOES AND DOES NOT GUARANTEE, stated plainly, because the last confident claim in this file
    was wrong and that is how bugs get rebuilt: it does not make a lying terminal impossible. A pty that
    replayed exactly the ``T`` frame at exactly this moment would still fool us, and nothing observable
    could tell us otherwise. What it does is demand that the picker DO something, on demand, that only a
    live cursor at ``S`` can do — which is the strongest evidence a screen-scraping probe can obtain, and
    it is strictly stronger than any number of passive looks at a value a stale frame already shows.

    THE CHALLENGE KEY IS NEVER RESENT. Once it is sent it may already have been processed, so a second
    one would step the cursor PAST ``T`` and destroy the very signature we are testing for. If the answer
    is unreadable, or comes back as ``S`` again (the key was eaten — or the frame is still stale, and we
    cannot tell which), the verdict is ``ambiguous`` and the probe stores nothing. Failing safely is
    cheap; a forged catalog is not.
    """
    # PEEK BEFORE SPENDING THE CHALLENGE. The challenge costs a KEYPRESS, and a keypress moves the real
    # cursor — so if the candidate was a stale frame, the challenge steps the cursor PAST a row the walk
    # never stood on, and the completeness gate (rightly) refuses the whole calibration afterwards. A
    # transient stale frame would then cost a calibration rather than a re-read, which is the loaded-box
    # failure wearing a new hat. One settled LOOK first cannot accept anything — it has no path to a
    # verdict of "wrapped" — so it is free of the forging risk; all it can do is spare us the keypress
    # when the frame was merely late. A frame that is still showing `start` gets challenged.
    time.sleep(_QWEN_REREAD_SETTLE_S)
    peek = transport.read_tail(handle, lines=60)
    try:
        rows.update(parse_qwen_model_picker(peek))
        settled = qwen_cursor_row(peek)
    except ValueError:
        settled = None
    if settled is not None and settled != start:
        return "stale", settled, peek           # it was just late; no key spent, no row stepped over

    transport.send_key(handle, key)             # the challenge — exactly ONE, and never repeated
    time.sleep(_QWEN_SCROLL_SETTLE_S)
    screen = ""
    for attempt in range(_QWEN_BAD_FRAME_REREADS):
        if attempt:
            time.sleep(_QWEN_REREAD_SETTLE_S)
        screen = transport.read_tail(handle, lines=60)
        try:
            rows.update(parse_qwen_model_picker(screen))
        except ValueError:
            continue                            # still repainting — look again (this reads, it acts not)
        answer = qwen_cursor_row(screen)
        if answer is None:
            continue
        if answer == expect:
            return "wrapped", answer, screen    # it ANSWERED the challenge: the ring is real
        if answer == start:
            # Either the challenge key was eaten, or the frame is STILL the stale one. Indistinguishable,
            # and we may not resend the key to find out (it may already have moved the cursor past T).
            return "ambiguous", answer, screen
        return "stale", answer, screen          # the candidate was a stale frame; the cursor is HERE
    return "ambiguous", None, screen


def _qwen_walk(transport, handle, rows: dict, start: Optional[int], key: str):  # TRAIN-MODULE: qwen picker cursor walk
    """Step the qwen picker's cursor with ``key``, merging every window it renders into ``rows``.

    Returns ``(visited_row_numbers, last_screen, ending)`` — see the ``_ENDED_*`` constants.
    ``rows`` is merged in place, keyed by the picker's own row numbers.

    THE ONLY EVIDENCE THIS WALK ACCEPTS IS A CLOSED RING THAT ANSWERS A CHALLENGE: the cursor comes back
    to the row the walk STARTED on, and then PROVES it is really there by taking one more step onto the
    row it stepped to the first time (:func:`_qwen_challenge_wrap`). Everything else it might observe —
    the cursor not moving, the cursor landing on some other row it has already been on, an unreadable
    frame, a frame that merely SHOWS the starting row — is a symptom of a lagging TUI, and none of them
    says anything about where the LIST ends. The distinction has been narrowed three times, by three
    different failures, and each narrowing was a real partial-catalog lie caught before it shipped:

      * A STALL IS NOT A WRAP (round 3). The walk used to end on "the cursor is on a row I have already
        visited", which also matched "the cursor did not move at all". With the cursor starting on row
        1, TWO dropped Down presses at row 10 — the window edge, the press most likely to lag because
        it is the one that forces the scroll+repaint — left visited == {1..10}, contiguous, and every
        completeness check passed: 10 of 25 models stored under a success stamp. A stall is now
        retried, patiently, and never believed.

      * A REVISIT IS NOT A WRAP EITHER (round 4, the auditor). Requiring the cursor to have MOVED was
        still not enough, because it accepted movement onto ANY visited row — and a stale or reversed
        redraw at the edge reports 10 → 9. The cursor "moved" onto a row it had been on, the walk
        called it a wrap, and the same 10-of-25 lie came back through a FRAME artifact instead of a
        dropped key. (Which is why a 120-case sweep of dropped KEYS did not find it.) A ring is closed
        when it returns to WHERE IT STARTED — not when it revisits an arbitrary row. An arbitrary
        revisit is now a frame anomaly: tolerated a few times, then refused.

      * AND A FRAME SHOWING `start` IS NOT A WRAP EITHER (round 5). Privileging one value is what made
        that value worth forging: a stale frame REPLAYING THE OPENING RENDER shows the starting row by
        definition, and served once mid-walk it forged the closed ring and stored 10 of 25. Passive
        confirmation across re-reads did not fix it — that is a TIMING assumption, and a frame that
        persists longer than the budget defeats it. No amount of LOOKING can establish something a
        stale frame is already showing you. The ring is now proved by an ACTION: one more step, which
        only a cursor really sitting on `start` can answer correctly.
    """
    visited = {start} if start else set()
    prev = start
    #: The row the cursor moved to on its FIRST real step off `start` — RECORDED, never assumed (we do
    #: not need to know how qwen orders its rows; only what it DID). This is the answer the challenge
    #: demands when the cursor claims to be back on `start`. See :func:`_qwen_challenge_wrap`.
    first_step: Optional[int] = None
    last = ""
    stalls = 0
    anomalies = 0
    ending = _ENDED_BOUND
    for _ in range(_QWEN_MAX_SCROLL_STEPS):
        transport.send_key(handle, key)
        time.sleep(_QWEN_SCROLL_SETTLE_S)
        cur, last, status = _qwen_settled_frame(transport, handle, rows,
                                                prev=prev, start=start, visited=visited)
        if status == "ok" and start is not None and cur == start:
            # A CANDIDATE wrap — never a proved one, because the "proof" is a cursor value we READ and a
            # stale frame can simply SHOW it. So we do not look harder; we ACT. One more step, which a
            # cursor genuinely sitting on `start` must answer with `first_step` — the row it moved to the
            # first time it stepped off `start`. A replayed frame cannot answer; it can only repeat.
            if first_step is None:
                ending = _ENDED_CURSOR_STALLED     # never took a real step: nothing to challenge with
                break
            verdict, answer, screen = _qwen_challenge_wrap(transport, handle, rows, start=start,
                                                           expect=first_step, key=key)
            if screen:
                last = screen
            if verdict == "wrapped":
                ending = _ENDED_WRAPPED    # THE RING CLOSED, and the picker PROVED it on demand.
                break
            if verdict == "ambiguous":
                # The challenge went unanswered (unreadable, or `start` again — the key was eaten, or the
                # frame is still stale, and those are indistinguishable). We may not resend it. Store
                # nothing: failing safely is cheap, a forged catalog is not.
                ending = _ENDED_UNANSWERED
                break
            # "stale": the candidate was a replayed frame, and the challenge told us where the cursor
            # REALLY is. Fold that row back into the walk rather than discard it — dropping it would
            # leave a row rendered-but-never-visited and the completeness gate would then refuse a
            # perfectly healthy walk, which is how a lagging pane would fail an honest calibration.
            cur = answer
            status = (_ENDED_FRAME_ANOMALY if cur in visited and cur != prev
                      else _ENDED_CURSOR_STALLED if cur == prev
                      else "ok")
        if status == "ok":
            stalls = anomalies = 0
            if start is None:
                # The first screen had no cursor at all: the ring begins where we first SEE the
                # cursor, and it must close back onto THAT row.
                start = prev = cur
                visited.add(cur)
                continue
            if first_step is None:
                first_step = cur      # the FIRST real step off `start` — the challenge's expected answer
            visited.add(cur)
            prev = cur
            continue
        if status == _ENDED_CURSOR_STALLED:
            # NO MOVEMENT, confirmed across re-reads. A dropped keypress and a picker that has run out
            # of rows look IDENTICAL here, so this may not end the walk: press again, and give a laggy
            # redraw real time. Only running out of RETRIES ends it — as a FAILURE, never as a list.
            stalls += 1
            if stalls >= _QWEN_STALL_RETRIES:
                ending = _ENDED_CURSOR_STALLED
                break
            time.sleep(_QWEN_STALL_RETRY_SETTLE_S)
            continue
        if status == _ENDED_FRAME_ANOMALY:
            # The frames insist the cursor moved BACKWARDS onto a row we have already walked. A ring
            # does not do that; a stale or reversed redraw does. Believing it is exactly how 10 → 9 at
            # the window edge stamped rows 1..10 of 25 as a complete catalog. `prev` is NOT advanced —
            # the next press is judged against the last row we actually trust — and the walk carries
            # on. Frames that keep lying end it, with nothing stored.
            anomalies += 1
            if anomalies >= _QWEN_MAX_FRAME_ANOMALIES:
                ending = _ENDED_FRAME_ANOMALY
                break
            time.sleep(_QWEN_REREAD_SETTLE_S)
            continue
        ending = status        # picker-gone / cursor-lost, and it PERSISTED across every re-read
        break
    return visited, last, ending


def _probe_qwen(transport, handle) -> CalibrationResult:  # TRAIN-MODULE: qwen pane probe (scrolling picker)
    """Qwen's REAL switch surface, read off its own ``/model`` + ``/effort`` pickers (no file read).

    This replaces the ``~/.qwen/settings.json`` read. The file WAS the picker, row for row — but it
    is a path only Linux/Mac hand us, it holds the operator's live API keys (so every evidence
    payload had to be a hand-built projection to avoid leaking them), and it is qwen's private
    format, free to change under us. The pane asks qwen itself, on any OS, and shows only env var
    NAMES.

    THE SCROLLING WINDOW IS THE WHOLE PROBLEM (tester, live 2026-07-11). The picker renders 10 rows
    of 25 and WRAPS. A first-screen probe stores 10 models under a success stamp — a real but
    INCOMPLETE catalog, the same lie as a stale one, and a regression against the file it replaces.
    So we scroll and MERGE BY ROW NUMBER, then demand the merged numbers be exactly ``1..N``: seeing
    every row becomes arithmetic instead of an assumption. A gap ⇒ we refuse and keep the old list.
    """
    r = CalibrationResult(agent="qwen")
    _capture_picker_after(transport, handle, "/model", r"Select\s+Model\b")
    # The FIRST frame gets the same patience as every other one: on a loaded box the picker's opening
    # render lags, and a probe that gives up on one half-drawn capture fails for a reason that has
    # nothing to do with qwen's catalog.
    rows: dict = {}
    start, first, status = _qwen_settled_frame(transport, handle, rows,
                                               prev=None, start=None, visited=set())
    if status != "ok":
        r.evidence = _clip_evidence("== /model (Select Model) ==\n" + first)
        _esc(transport, handle)
        r.error = (f"qwen's /model picker never rendered a readable frame ({status}) — nothing is "
                   "stored and the old list is kept.")
        return r

    # WALK THE CURSOR, don't just scroll. Row NUMBERS alone cannot prove completeness — row 10 of 10
    # and row 10 of 25 render identically — so the walk is driven by the cursor and terminated by the
    # one thing that actually answers "where does the list end?": the picker bringing the cursor back
    # to WHERE THE WALK BEGAN. Every row becomes the cursor row exactly once on the way round, so a
    # closed ring has necessarily RENDERED every row.
    #
    # There is deliberately NO "walk back up" fallback for a picker that STOPS at the last row instead
    # of wrapping: a stopped cursor and a dropped keypress are the SAME OBSERVATION, and the probe
    # cannot corroborate its way out — the extra presses it would use to test the edge can be dropped
    # just as easily. Qwen's picker WRAPS (live-proved: 4 → 5..25 → 1,2,3 → back onto 4, 25 of 25 rows),
    # so the ring closes in reality; if a future qwen stops wrapping, this refuses LOUDLY and a human
    # re-derives the walk, rather than the probe quietly publishing a prefix of the list.
    visited, last, ending = _qwen_walk(transport, handle, rows, start, "down")
    _esc(transport, handle)

    numbers = sorted(rows)
    # THREE things must hold, and the FIRST is the one that matters: the picker must have PROVED where
    # the list ends, by closing the ring. Without that, the rows we collected are a prefix of unknown
    # length — and a contiguous 1..10 of a 25-row list looks exactly like a complete 10-row list. Gaps
    # and unvisited rows are the other two, cheaper, checks.
    complete = (ending in _ENDINGS_THAT_PROVE_THE_END and bool(numbers)
                and numbers == list(range(1, numbers[-1] + 1))
                and visited == set(numbers))
    if not complete:
        gaps = [n for n in range(1, numbers[-1] + 1) if n not in rows] if numbers else []
        unvisited = [n for n in numbers if n not in visited]
        why = {
            _ENDED_CURSOR_STALLED: ("; the cursor stopped moving, which means a keypress was dropped "
                                    "or the picker stopped answering — it does NOT mean the list ended "
                                    "there"),
            _ENDED_FRAME_ANOMALY: ("; the picker kept reporting the cursor BACKWARDS, onto rows already "
                                   "walked — a stale or reversed redraw, not a ring closing"),
            _ENDED_CURSOR_LOST: "; the cursor stayed unrendered even after re-reading the screen",
            _ENDED_PICKER_GONE: "; the picker stayed unreadable even after re-reading the screen",
            _ENDED_UNANSWERED: ("; the cursor LOOKED like it was back on the row the walk started on, "
                                "but it could not PROVE it — challenged with one more step, it did not "
                                "answer with the row it stepped to the first time. A frame that merely "
                                "SHOWS the starting row is not a closed ring; a stale render shows it "
                                "too"),
        }.get(ending, "")
        r.evidence = _clip_evidence("== /model (first window) ==\n" + first
                                    + "\n\n== /model (last window) ==\n" + last)
        r.error = (
            "qwen's /model picker did not PROVE a complete list, so nothing is stored and the old "
            "list is kept. It renders a 10-row WINDOW over a longer list — a screen is not a catalog "
            "— so completeness is proved by walking the cursor all the way round, until it comes back "
            f"to the row the walk STARTED on. That did not happen: the walk ended '{ending}'" + why
            + (f"; rows rendered {numbers}" if numbers else "; no rows rendered at all")
            + (f"; gaps at {gaps}" if gaps else "")
            + (f"; the cursor never reached {unvisited}" if unvisited else "")
            + ". A real-but-INCOMPLETE catalog under a success stamp is the same lie as a stale one. "
              "Calibrate again.")
        return r

    models = _dedupe(rows[n] for n in numbers)
    effort_screen = _capture_picker_after(transport, handle, "/effort", r"Reasoning\s+Effort")
    _esc(transport, handle)
    r.evidence = _clip_evidence(
        "== /model (Select Model, " + str(len(numbers)) + " rows, scroll-merged) ==\n"
        + "\n".join(f"{n:>3}. {rows[n]}" for n in numbers)
        + "\n\n== /model (first window, raw) ==\n" + first
        + "\n\n== /effort ==\n" + effort_screen)
    try:
        efforts = parse_qwen_effort_picker(effort_screen)
    except ValueError as exc:
        # All-or-nothing: qwen HAS an effort axis (live-proved), so failing to read it is a real
        # failure, not "efforts=[]". Storing [] here would DELETE a real capability.
        r.error = (f"qwen /effort parse failed: {exc}. Nothing is stored — qwen HAS an effort axis "
                   "(low…max, live-proved 2026-07-11), so an empty list would not be an honest "
                   "'no effort axis', it would be a real capability quietly deleted.")
        return r

    r.models = models
    r.efforts = efforts
    dupes = _dedupe(s for n, s in ((n, rows[n]) for n in numbers)
                    if [rows[m] for m in numbers].count(s) > 1)
    r.observed = {"kind": "model_picker", "rows": {str(n): rows[n] for n in numbers},
                  "duplicate_ids": dupes}
    r.note = (f"qwen read from its own /model picker — {len(numbers)} rows scroll-merged to "
              f"{len(models)} unique ids"
              + (f" ({len(dupes)} id(s) listed under more than one provider; `/model <id>` takes the "
                 f"first, so the switch list is deduped)" if dupes else "")
              + f"; efforts {', '.join(efforts)} read from /effort.")
    return r


def _probe_hermes(transport, handle) -> CalibrationResult:  # TRAIN-MODULE: hermes two-level pane probe
    r = CalibrationResult(agent="hermes")
    provider_screen = _capture_picker_after(transport, handle, "/model", r"Select\s+Provider", lines=300)
    try:
        observed = parse_hermes_provider_picker(provider_screen)
    except ValueError as exc:
        _esc(transport, handle)
        r.evidence = _clip_evidence("== /model (Select Provider) ==\n" + provider_screen)
        r.error = f"hermes /model parse failed: {exc}"
        return r

    catalog_rows = []
    details = {}
    problems = []
    for wanted in observed["providers"]:
        # Hermes versions differ on whether Esc from level 2 returns one level or closes the whole
        # picker. Reopen only when the provider header is absent.
        try:
            parse_hermes_provider_picker(transport.read_tail(handle, lines=300))
        except ValueError:
            _capture_picker_after(transport, handle, "/model", r"Select\s+Provider", lines=300)
        reached = False
        for _ in range(len(observed["providers"]) + 2):
            try:
                now = parse_hermes_provider_picker(transport.read_tail(handle, lines=300))
            except ValueError:
                break
            cursor = next((p["name"] for p in now["providers"] if p.get("cursor")), "")
            if cursor == wanted["name"]:
                reached = True
                break
            # Current Hermes clamps at Cancel instead of wrapping. Moving only
            # down can never reach a provider ABOVE the opening selection.
            names = [p["name"] for p in now["providers"]]
            key = "up" if not cursor or names.index(cursor) > names.index(wanted["name"]) else "down"
            transport.send_key(handle, key)
            time.sleep(_CODEX_MOVE_SETTLE_S)
        if not reached:
            problems.append(f"could not focus provider {wanted['name']!r}")
            continue
        transport.send_key(handle, "enter")
        time.sleep(_PICKER_SETTLE_S)
        model_screen = transport.read_tail(handle, lines=300)
        try:
            parsed = parse_hermes_model_picker(model_screen)
        except ValueError as exc:
            problems.append(f"{wanted['name']}: {exc}")
        else:
            if parsed["provider"] != wanted["name"]:
                problems.append(f"asked for {wanted['name']!r}, model picker named {parsed['provider']!r}")
            elif len(parsed["models"]) != wanted["count"]:
                problems.append(f"{wanted['name']} count changed {wanted['count']} -> {len(parsed['models'])}")
            else:
                details[wanted["name"]] = parsed["models"]
                # Hermes's real inline switch FORM is the BARE model name. Provider/name composites
                # are rejected (live: "Model names cannot contain spaces."). The bare-name form is
                # what the CLI parses — it is NOT a promise the switch succeeds: a name outside the
                # providers this operator holds credentials for errors at switch time with the
                # status bar unchanged (live 2026-07-12: /model MiniMax-M2.7 switches; /model
                # gpt-4o-mini -> OpenRouter/openai credential error). Keep provider provenance
                # in `details` so the operator can see which providers back which names.
                catalog_rows.extend(parsed["models"])
        _esc(transport, handle)  # model level -> provider level; commits no model
    _esc(transport, handle)      # close provider picker

    r.evidence = _clip_evidence(
        "== /model (Select Provider) ==\n" + provider_screen + "\n\n== bare-name catalog ==\n"
        + "\n".join(catalog_rows))
    if problems or len(details) != len(observed["providers"]):
        r.error = ("hermes provider walk INCOMPLETE (" + "; ".join(problems or ["missing provider"])
                   + "). Nothing is stored; the old list is kept.")
        return r
    catalog = _dedupe(catalog_rows)
    dupes = _dedupe(model for model in catalog_rows if catalog_rows.count(model) > 1)
    # The operator's local-router aliases (e.g. local-small) are /model-switchable but not picker
    # rows: keep them FIRST so a recalibration never drops them (calibration/hermes_local.py).
    local = hermes_local.local_aliases()
    catalog = _dedupe([*local, *catalog])
    r.observed = {**observed, "kind": "provider_model_picker", "models_by_provider": details,
                  "duplicate_ids": dupes, "local_aliases": local}
    r.models = catalog
    # /reasoning takes Hermes' own levels for every provider; a local router alias is narrowed to what
    # the engine behind its route accepts (calibration/hermes_local.py).
    r.efforts = list(hermes_local.EFFORTS)
    r.efforts_by_model = hermes_local.local_efforts_by_model()
    r.setup_template = list(hermes_local.SETUP_TEMPLATE)
    r.note = (f"hermes read every provider/model picker: {len(details)} providers, "
              f"{len(catalog_rows)} rows -> {len(catalog)} unique bare names (the accepted /model "
              "FORM; a switch succeeds only for providers with credentials — names outside them "
              "error at switch time, status bar unchanged)"
              + (f" ({len(dupes)} id(s) listed under more than one provider; the bare-name list "
                 "is deduped and provider ambiguity remains in observed)"
                 if dupes else "")
              + (f"; {len(local)} local router alias(es) first: {', '.join(local)}" if local else "")
              + ". Departure switches with `/model {model}` then `/reasoning {effort}`.")
    return r


def _probe_grok(transport, handle) -> CalibrationResult:  # TRAIN-MODULE: grok completion pane probe
    """Read grok's switch surface: models from stage 1, efforts from stage 2 of ``/model``.

    WHAT GROK ACTUALLY ACCEPTS — measured in a live scratch pane 2026-09-15, each step chosen to
    force a VISIBLE transition so a no-op could not be mistaken for a success:

    =========================== ==========================================================
    ``/m grok-4.5``             WORKS. ``Grok 4.6 (xhigh)`` -> ``Grok 4.5 (high)``.
    ``/m grok-4.6``             WORKS. ``Grok 4.5 (high)``  -> ``Grok 4.6 (xhigh)``.
    ``/m <slug> <effort>``      NO-OP. Appending the effort kills the whole command — not even
                                the model switches, though the same ``/m <slug>`` alone does.
    ``/effort low`` (at high)   NO-OP when SENT AS A LINE.
    ``/model Grok 4.6 xhigh``   NO-OP. The ``[effort]`` in grok's own argument hint advertises a
                                form the CLI does not take.
    picker driven by keys       NO-OP. ``/model`` -> Enter -> Down -> Enter walks the two stages
                                correctly on screen, but the final Enter applies nothing.
    =========================== ==========================================================

    Two consequences worth knowing before touching ``setup_template``:

    * The switch argument is the SLUG (``grok-4.6``), not the display name the picker paints
      (``Grok 4.6``). ``models`` stores display names, so a setup line built from them is
      unproven — that is a real open question, not a settled design.
    * EFFORT IS STICKY PER MODEL. 4.5 came back as ``high`` and 4.6 as ``xhigh`` without either
      being asked for, so each model carries its own last setting. If that holds, the departure
      may never need to send an effort at all.

    A level this probe can READ is therefore not yet a level the board can APPLY, which is why
    ``setup_template`` still carries no ``{effort}`` step. See
    ``test_committed_config_grok_has_an_effort_axis_that_is_not_applied_yet``.
    """
    r = CalibrationResult(agent="grok")
    screen = _capture_picker_after(transport, handle, "/model",
                                   r"/model\s+<model>\s+(?:\[window\]\s+)?\[effort\]")
    try:
        parsed = parse_grok_model_picker(screen)
    except ValueError as exc:
        _esc(transport, handle)
        r.evidence = _clip_evidence("== /model completion ==\n" + screen)
        r.error = f"grok /model completion parse failed: {exc}"
        return r
    r.models = parsed["models"]
    r.observed = {"kind": "model_completion", "descriptions": parsed["descriptions"],
                  "argument_hint": "/model <model> [window] [effort]" if "[window]" in screen
                                   else "/model <model> [effort]"}

    # STAGE 2 — the effort list. `[effort]` in the hint is the second argument, and grok only
    # offers its vocabulary once a model has been picked: Enter on the highlighted model row
    # completes `/model <name> ` in the input line and paints Extra High / High / Medium / Low.
    # An earlier probe read stage 1 only and recorded `efforts: []` under a note saying grok
    # exposed none. It does — the first screen simply never showed it, and [] is only honest
    # when the surface was actually looked at.
    #
    # NOTHING IS COMMITTED: the model switch lands on Enter at the EFFORT row, and this only ever
    # Escapes out, exactly as the codex probe does with its reasoning stage.
    transport.send_key(handle, "enter")
    time.sleep(_PICKER_SETTLE_S)
    effort_screen = transport.read_tail(handle, lines=40)
    window_screen = ""
    if "[window]" in screen:
        window_screen = effort_screen
        try:
            r.observed["context_windows"] = parse_grok_window_picker(window_screen)
        except ValueError as exc:
            _esc(transport, handle)
            r.error = f"grok context window parse failed: {exc}"
            r.evidence = _clip_evidence(screen + "\n\n== context window ==\n" + window_screen)
            return r
        transport.send_key(handle, "enter")
        time.sleep(_PICKER_SETTLE_S)
        effort_screen = transport.read_tail(handle, lines=40)
    _esc(transport, handle)
    r.evidence = _clip_evidence("== /model completion ==\n" + screen
                                + ("\n\n== context window ==\n" + window_screen if window_screen else "")
                                + "\n\n== effort stage ==\n" + effort_screen)
    try:
        r.efforts = parse_grok_effort_picker(effort_screen)
    except ValueError as exc:
        # Lenient on this axis, like antigravity's slider: a readable model list is still worth
        # writing. The agent keeps "auto only" for effort and the reason is recorded, rather than
        # the whole calibration failing over a second, optional surface.
        r.efforts = []
        r.note = (f"grok read {len(r.models)} switch arguments from its own /model completion; "
                  f"displayed names are accepted verbatim. Effort stage not parsed: {exc}")
        return r
    r.observed["efforts_source"] = ("stage 3 of /model, after the context window completion"
                                    if window_screen else "stage 2 of /model, opened with Enter on the model row")
    r.note = (f"grok read {len(r.models)} switch arguments and {len(r.efforts)} effort levels "
              "from its own /model picker; displayed names are accepted verbatim.")
    return r


#: opencode's modal paints in stages (the boot logo is still on screen behind it), so a frame is
#: only trusted once it stops CHANGING — see _opencode_settled_dialog.
_OPENCODE_SETTLE_TRIES = 10      # ~6s of patience at the pause below
_OPENCODE_SETTLE_PAUSE_S = 0.6


def _opencode_settled_dialog(transport, handle, *, lines: int = 300,
                             tries: int = _OPENCODE_SETTLE_TRIES,
                             pause: float = _OPENCODE_SETTLE_PAUSE_S):
    """Read the modal until TWO CONSECUTIVE captures are byte-identical. Returns ``(screen, status)``.

    THE HALF-DRAWN FRAME IS THE BUG THIS EXISTS FOR (live 2026-07-28). One capture, taken while the
    modal was still painting over opencode's boot logo, parsed "successfully" into FIVE models whose
    provider names carried the logo's block glyphs (``OpenCode Zen ▀▀▀▀▀▀▀▀``) — and because it did
    not RAISE, the stale-list guard (which only protects against a parse error) let a 97-model
    catalog be overwritten by a 5-model one. A partially-correct parse is the hole in that guard, so
    the fix is upstream of the parser: do not hand it a frame that is still moving.
    """
    prev = None
    for _ in range(max(1, tries)):
        screen = transport.read_tail(handle, lines=lines)
        if prev is not None and screen == prev and _opencode_frame_is_usable(screen):
            return screen, "ok"
        prev = screen
        time.sleep(pause)
    return (prev or ""), "unsettled"


def _opencode_frame_is_usable(screen: str) -> bool:
    """A settled frame must also be a frame the parser can READ — header, footer, and at least one
    model row. Stability alone is not enough: a paint that STALLS half-drawn repeats byte-for-byte,
    so "twice the same" would happily settle on the logo-over-modal frame this whole guard exists to
    reject. Cheap to check, and it is the only definition of "settled" that means anything here.
    """
    if not re.search(r"Select\s+model", str(screen or ""), re.I):
        return False
    try:
        return bool(parse_opencode_model_dialog(screen).get("rows"))
    except ValueError:
        return False


# WHY THERE IS NO ↓ WALK HERE, THOUGH EVERY OTHER SCROLLING PICKER GETS ONE (diagnosed live,
# 2026-07-28). The obvious design is qwen's: press ↓ a row at a time and stop when the cursor comes
# back where it started. Driven against the real CLI it does not work, and the reason matters:
#
#   * opencode's modal is NOT a viewport. In the 300-row scratch pane the settled frame carries the
#     ENTIRE catalog — 121 rows in the diagnostic — so there is nothing to scroll into view;
#   * the ↓ presses CLOSED the dialog (six presses later the pane was empty), so a walk does not
#     just fail to help, it destroys the thing it is reading;
#   * and a ● scan over a 300-line pty tail answers with a stale frame's highlight ANYWAY.
#
# So completeness is proved from the frame instead of from a walk, and the proof is already in the
# parser: it requires BOTH the "Select model" header and the "Connect provider ctrl+a" FOOTER, so a
# capture that is cut off short raises rather than returning a prefix. Header + footer + settled =
# the whole modal was on screen. What actually broke on 2026-07-28 was never scrolling — it was a
# frame read mid-paint, which is what _opencode_settled_dialog now refuses.


def _opencode_row_is_free(row: dict) -> bool:
    """Is this dialog row a FREE model? Price column says so, or the name ends in " Free"."""
    price = str(row.get("price") or "").strip().lower()
    name = str(row.get("name") or "").strip().lower()
    return price.startswith("free") or name.endswith(" free")


def _probe_opencode(transport, handle) -> CalibrationResult:  # TRAIN-MODULE: opencode dialog pane probe
    r = CalibrationResult(agent="opencode")
    # OpenCode centers its modal in the 300-row scratch terminal. A 60-line tail sees only the
    # bottom status bar; capture the whole pane so the dialog is actually present.
    screen = _capture_picker_after(transport, handle, "/models", r"Select\s+model", lines=300)
    screen, status = _opencode_settled_dialog(transport, handle)
    if status != "ok":
        r.evidence = _clip_evidence("== /models (never settled) ==\n" + screen)
        _esc(transport, handle)
        r.error = ("opencode's /models dialog never stopped repainting — nothing is stored and the "
                   "old list is kept (a still-painting frame parses into a PREFIX of the catalog).")
        return r
    _esc(transport, handle)
    r.evidence = _clip_evidence("== /models (Select model, settled) ==\n" + screen)
    try:
        parsed = parse_opencode_model_dialog(screen)     # raises if the footer is missing = truncated
    except ValueError as exc:
        r.error = f"opencode /models parse failed: {exc}"
        return r
    rows = parsed["rows"]
    providers = parsed["providers"]
    if not rows:
        r.error = "opencode /models parse failed: the settled dialog held no model rows"
        return r
    r.models = _dedupe(row["name"] for row in rows)
    # FREE ROWS ARE THE USABLE ONES. Every other provider in this dialog is behind "Connect provider
    # ctrl+a" — an API key the operator has to add before those models answer at all — so a catalog
    # that does not say which rows are free hands the board 100+ ids of which a handful actually run.
    # Two signals, both straight off the row: opencode prints "Free" in the PRICE column, and the
    # OpenCode Zen names end in " Free". No inference beyond what the dialog itself shows.
    for row in rows:
        row["free"] = _opencode_row_is_free(row)
    free = _dedupe(row["name"] for row in rows if row.get("free"))
    r.efforts = []
    r.observed = {"kind": "model_dialog", "providers": providers, "rows": rows, "free": free}
    r.note = (f"opencode read {len(r.models)} model names ({len(free)} free — the rest need their "
              f"provider connected with ctrl+a) from one SETTLED /models frame carrying the whole "
              "modal (header + the ctrl+a footer, so nothing was cut off).")
    return r


def _probe_kimi(transport, handle) -> CalibrationResult:  # TRAIN-MODULE: kimi pane probe (evidence)
    r = CalibrationResult(agent="kimi")
    screen = _capture_after(transport, handle, "/model")
    _esc(transport, handle)
    r.evidence = _clip_evidence("== /model ==\n" + screen)
    observed = parse_kimi_model_surface(screen)     # never raises — empty lists on an unknown screen
    r.observed = {**observed, "kind": "model_surface"}
    r.models = observed.get("models") or []
    r.efforts = observed.get("efforts") or []
    r.note = observed.get("note", "")
    return r


#: Every calibratable CLI is asked through the switch surface it actually renders.
_PANE_PROBES = {
    "claude": _probe_claude,
    "codex": _probe_codex,
    "qwen": _probe_qwen,
    "antigravity": _probe_antigravity,
    "hermes": _probe_hermes,
    "grok": _probe_grok,
    "opencode": _probe_opencode,
    "kimi": _probe_kimi,
}
