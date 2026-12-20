"""drive.py — the ONLY way crew types into / spawns / closes an agent pane.

Wraps observatory.actions (the single allowlisted write surface). Reproduces the proven
Ink/React submit recipe the gated surface lacks (the load-bearing sleeps live HERE, since
actions has no delay param): clear (ctrl-u) -> settle -> type body (chunked, no Enter) ->
settle -> Enter -> if the input box still holds the text, Enter again. A per-pane asyncio
lock makes one logical message atomic vs another crew or the /live_pty send box.

Reads (re-snapshot for the 2nd-Enter check) go through observatory.holo_terminal.capture — read-only,
NOT ptyd_client (the import guard forbids ptyd_client here). WHICH rows those reads cover, and
which of them are the live composer rather than the transcript above it, is answered in ONE
shared place — observatory.pane_composer — because the pane is a 300-row grid and not every
runtime pins its input box to the bottom of it.

# CREW-PAGE CODE (pre-train) — this whole module is pre-existing /crew pane-touching code,
# marked (not modified) for the TRAIN-MODULE vs CREW-PAGE CODE collision map — see
# docs/archive/CREW_TRAIN_PLAN.md "CODE MARKING convention". conveyor_engine/panes.py COPY-adapted
# this recipe into its own TRAIN-MODULE-marked functions; this file is untouched by that copy.
"""
from __future__ import annotations

import asyncio
from typing import Optional

from common import popup_log, popups
from observatory import actions, holo_terminal, pane_composer
from runtime import executors as _executors
from . import inject

_CLEAR_SETTLE = 0.2
_PRE_ENTER_SETTLE = 0.35
_POST_ENTER_SETTLE = 0.6
_CLEAR_TRIES = 3          # ctrl-u presses allowed while proving the composer is empty
_LANDED_POLLS = 8         # re-reads of the composer before calling the text swallowed
_LANDED_POLL_S = 0.25
_COMPOSER_LINES = pane_composer.COMPOSER_LINES  # bottom rows that hold an Ink composer + its footer
_VIEWPORT_LINES = pane_composer.TAIL_LINES      # bottom-anchored composer: a WRAPPED one can be this tall
#: The frame Ink paints around/inside the composer. Spliced INTO a wrapped body, so it must
#: come out of both the needle and the screen before they are compared.
_FRAME_CHARS = pane_composer.FRAME_CHARS
#: No terminal ROW is this wide. A capture whose longest "line" exceeds it is not a rendered
#: screen at all but a raw history blob (ptyd cannot grid every TUI — opencode) and may not be
#: read as one: it holds every prompt the pane ever received. See `_screen`.
_MAX_ROW_CHARS = 1000
#: Ink swallows a long body into this placeholder. The composer then HOLDS the whole prompt while
#: showing none of it — and such a composer does not submit on one Enter.
_PASTE_MARKERS = ("pastedtext", "pastedcontent")
_EXTRA_ENTERS = 2         # extra LOOKS (never keys) while proving the composer emptied
#: FINISHING ITS OWN SEND (card send-gate-finish-the-train-s-own-send): when the GATE refused the
#: one Enter of a message this driver typed — the screen could not be read, or the guard did not
#: count the box's text as the machine's — the driver looks again this many times,
#: ``actions.FINISH_EVERY_S`` apart, through the ONE shared helper every engine uses
#: (``actions.finish_own_send``: one Enter, only on a box holding exactly this message, no pop-up)
#: before it reports NOT DELIVERED. A crew engine stops its turn on a NOT DELIVERED, so the looks
#: happen here, inside the brief.
_FINISH_LOOKS = 3

# THE POP-UP LOG (card 2026-11-28): the send funnel's refusals and delivery checks are logged in
# the process that runs the Crew Deck too (``common.popup_log``; the funnel writes no file).
popup_log.install()

_pane_locks: dict = {}
#: pane_id -> the message we could NOT prove submitted. The next brief to that pane must not type
#: on top of it (that is how prompts concatenate); it flushes the leftover first.
#:
#: A HINT, never a verdict. It says "look in the composer", and the COMPOSER decides: a leftover
#: the box no longer holds did go after all, and skipping this turn's prompt on the strength of
#: that phantom drops it entirely — a hung crew, which is no better than a stacked prompt. Reading
#: the box (not the raw screen, whose transcript shows every message we ever submitted) is what
#: makes the memory safe to hold at all.
_pending: dict = {}


def _lock_for(pane_id: str) -> asyncio.Lock:
    lk = _pane_locks.get(pane_id)
    if lk is None:
        lk = asyncio.Lock()
        _pane_locks[pane_id] = lk
    return lk


async def _send(pane_id: str, **kw) -> dict:
    return await _executors.run_send(actions.send_to_pane_by_id, pane_id, **kw)


#: How long a cleared sentinel may take to leave the screen (a slow TUI repaints late).
_SENTINEL_GONE_S = 1.5


async def _sentinel_left(pane_id: str, sentinel: str, window: int) -> bool:
    """True iff the readiness probe's ``sentinel`` is still on the screen after its C-u (re-read
    for up to :data:`_SENTINEL_GONE_S`). The sentinel is never submitted, so on screen it can only
    be in the input box. An unreadable screen proves nothing either way: False."""
    import time as _t
    deadline = _t.time() + _SENTINEL_GONE_S
    while True:
        try:
            screen = await asyncio.to_thread(lambda: holo_terminal.capture(pane_id, lines=window))
        except Exception:  # noqa: BLE001
            return False
        if sentinel not in (screen or ""):
            return False
        if _t.time() >= deadline:
            return True
        await asyncio.sleep(0.25)


#: A CLI MID-TURN, by its own "press Esc to stop" hint: claude 2.1.322 ends its mode line with
#: ``· esc to interrupt`` while it works, codex 0.169.0 draws ``• Working (8s • esc to interrupt)``
#: just above its box (both live 2026-11-18). Read from the bottom rows only.
_MID_TURN_HINT = "esc to interrupt"
_MID_TURN_ROWS = 10


def mid_turn(screen: str) -> bool:
    """True iff ``screen`` shows its agent WORKING (mid-turn), not waiting for input.

    Typing into a working agent cannot be checked: its screen changes under every chunk (claude's
    ``✢ Brewing… (6m 26s · …)`` row ticks right above the box), so the pop-up guard stops owning
    the text after the first chunk and refuses the rest — half a message left in the box, nothing
    submitted (operator nudge, crew 2026-11-18_0001). The operator nudge asks this first."""
    rows = [ln for ln in str(screen or "").splitlines() if ln.strip()][-_MID_TURN_ROWS:]
    return any(_MID_TURN_HINT in ln.lower() for ln in rows)


def _flat(s) -> str:
    """Text stripped of everything a TUI paints AROUND the characters: whitespace and the
    box-drawing frame Ink wraps the composer in.

    Load-bearing. A long prompt WRAPS across composer rows, so the raw capture splices a
    newline — and, in a bordered composer, a `│ … │` frame — into the middle of the fragment
    we are hunting for. Comparing raw text therefore false-negatives on every wrap, and that
    false negative is exactly what used to trigger the re-type that STACKED copies. The same
    transform is applied to both sides, so stripping is safe: it only costs discriminating
    power, never correctness."""
    return "".join(ch for ch in str(s) if not ch.isspace() and ch not in _FRAME_CHARS)


def _letters(s) -> str:
    """The letters-only signature of a screen region.

    Used to answer "is there anything in the composer?" without needing to SEE our text —
    Ink collapses a long body into a `[Pasted text #1 +N lines]` placeholder, so a composer
    can hold the whole prompt while showing none of it. Digits/glyphs are dropped so a
    footer's token counter, timer, or spinner cannot masquerade as content."""
    return "".join(ch for ch in str(s).lower() if ch.isalpha())


def _screen(txt) -> Optional[str]:
    """The capture, if it is really a RENDERED SCREEN we may reason about — else None, unreadable.

    Two ways a capture is not a screen, and taking either for one is how a prompt gets typed twice
    or dropped:

    * "" — holo_terminal.capture returns the empty string on ANY failure, and a failed read is not
      an empty composer.
    * ONE line of 150k characters. ptyd renders the PTY through a terminal emulator, but it cannot
      grid every TUI (opencode drives the terminal in a way its renderer gives up on), and what
      comes back then is the pane's whole HISTORY on a single line. No terminal row is that wide.
      Hunting for the prompt in a history blob finds every copy ever submitted and calls it live
      composer content — the same ghost as the transcript, in its worst form.

    Unreadable is a first-class answer here, not a failure: every caller already leans the safe way
    on it (never re-type, never remember a leftover), so delivery degrades to one type + one Enter,
    and the engine's 120s re-nudge net stays armed underneath."""
    if not txt:
        return None
    if max((len(ln) for ln in txt.splitlines()), default=0) > _MAX_ROW_CHARS:
        return None
    return txt


async def _capture(pane_id: str, lines: int) -> Optional[str]:
    try:
        return _screen(await asyncio.to_thread(
            lambda: holo_terminal.capture(pane_id, lines=lines)))
    except Exception:  # noqa: BLE001
        return None


def _guards(flat: str) -> list:
    """The fragments that betray a copy of THIS message sitting in the composer. Head and tail
    both, because a partial clear can leave either end behind."""
    return [g for g in (flat[:28], flat[-28:]) if g]


#: Facades over the shared, geometry-aware composer locator (observatory.pane_composer): both
#: this module and the train's conveyor read a composer, and two copies of "where is the input
#: box" is exactly how the train copy drifted out of sync with this one before.
_is_divider = pane_composer.is_divider


def _composer_region(screen: str, kind: str = "") -> str:
    """The screen narrowed to the COMPOSER for a `kind` pane — see observatory.pane_composer."""
    return pane_composer.region(screen, kind)


async def _read_composer(pane_id: str, kind: str = "",
                         rows: Optional[int] = None) -> Optional[str]:
    """The composer's text, transcript excluded. None = the screen could not be read.

    The READ WINDOW follows the pane's real geometry (`pane_composer.window_lines`): a
    bottom-anchored TUI keeps the historical 44-row tail, while a runtime that CENTRES its
    composer in a 300-row grid (opencode) is read at its own height — otherwise the box we are
    reasoning about is not in the rows we read at all. Bounded either way; never scrollback."""
    scr = await _capture(pane_id, pane_composer.window_lines(kind, rows))
    return None if scr is None else _composer_region(scr, kind)


async def _holds(pane_id: str, needle: str, kind: str = "",
                 rows: Optional[int] = None) -> Optional[bool]:
    """Is `needle` in the COMPOSER? None = the screen could not be read."""
    want = _flat(needle)
    if not want:
        return False
    box = await _read_composer(pane_id, kind, rows)
    if box is None:
        return None
    return want in _flat(box)


async def _sig(pane_id: str, kind: str = "", rows: Optional[int] = None) -> Optional[str]:
    """Letters-only signature of the composer. None = unreadable."""
    box = await _read_composer(pane_id, kind, rows)
    return None if box is None else _letters(box)


async def _landed(pane_id: str, tail: str, base: Optional[str], kind: str = "",
                  rows: Optional[int] = None) -> bool:
    """Did the typed body reach the composer? Two ways to say yes, because either can be
    blind on its own: the tail ECHOES in the composer (normal), or the composer region simply
    holds MORE than it did before we typed (Ink collapsed the body into a paste placeholder,
    so the text itself is invisible). An unreadable screen also counts as landed.

    The bias is deliberate. A wrong "not landed" makes us type the body a SECOND time, which
    is the disease; a wrong "landed" costs one harmless Enter, and the engine's delivery
    re-nudge still rescues a genuinely swallowed prompt."""
    for i in range(_LANDED_POLLS):
        h = await _holds(pane_id, tail, kind, rows)
        if h is None or h:
            return True
        if base is not None:
            sig = await _sig(pane_id, kind, rows)
            if sig is None or sig != base:
                return True
        if i + 1 < _LANDED_POLLS:
            await asyncio.sleep(_LANDED_POLL_S)
    return False


async def _clear_composer(pane_id: str, guards: list, base: Optional[str], kind: str = "",
                          rows: Optional[int] = None) -> Optional[bool]:
    """Empty the composer and PROVE nothing of this message survives in it.

    Returns True (proven empty — safe to type), False (something is still sitting there
    unsubmitted), or None (screen unreadable — nothing can be proven).

    Why proving matters: ctrl-u kills to the start of the CURRENT line. Once a long prompt has
    wrapped across several composer rows, the rows above the cursor survive it. Typing again
    then APPENDS a second copy — the live defect (crew 2026-07-11_0002) where three supervisor
    prompts stacked in one composer box and submitted together as one message.
    """
    for _ in range(_CLEAR_TRIES):
        r = await _send(pane_id, key="ctrl-u")
        if not r.get("ok"):
            return None
        await asyncio.sleep(_CLEAR_SETTLE)
        held = False
        for g in guards:
            # The composer region, not the viewport: it already spans every wrapped row of the
            # box (missing the head row is what would let a partial clear pass as "empty"), and
            # it excludes the transcript, whose copy of an already-submitted prompt would
            # otherwise read as a box that can never be cleared.
            h = await _holds(pane_id, g, kind, rows)
            if h is None:
                return None
            held = held or bool(h)
        if held:
            continue
        if base is None:
            return True
        sig = await _sig(pane_id, kind, rows)
        if sig is None:
            return None
        if sig == base:
            return True     # back to the composer we started from — genuinely empty
    return False


async def _still_in_composer(pane_id: str, guards: list, kind: str = "",
                             rows: Optional[int] = None) -> Optional[bool]:
    """Is the message still sitting in the composer (i.e. Enter did not submit it)?

    Two tells, because Ink hides the body either way: the text itself is visible, or a paste
    placeholder is. None = unreadable.

    Reads the COMPOSER, never the raw screen: a submitted message scrolls into the transcript and
    stays there, and mistaking that copy for a live composer is what silently ate the next
    prompt."""
    box = await _read_composer(pane_id, kind, rows)
    if box is None:
        return None
    flat = _flat(box)
    low = flat.lower()
    if any(m in low for m in _PASTE_MARKERS):
        return True
    return any(_flat(g) in flat for g in guards if g)


async def _submit(pane_id: str, guards: list, kind: str = "",
                  rows: Optional[int] = None, enter: Optional[dict] = None) -> Optional[bool]:
    """Press Enter ONCE, then look whether the composer still holds the message (bounded reads,
    for a CLI that clears its box a beat late).

    ONE ENTER (card 2026-11-28, audit rework #1): the extra Enters this used to press while the
    text stayed are gone — an engine message never gets a second Enter. A message left in the box
    is REPORTED (NOT DELIVERED) and remembered, so the next brief never types on top of it; a
    message whose Enter the GATE refused is finished by the shared helper (:func:`_finish_own`,
    ``actions.finish_own_send`` — one Enter, never two). Returns True (proven gone),
    False (still in the box) or None (unreadable, or the Enter did not go in)."""
    r = await _send(pane_id, key="enter")
    if enter is not None:
        enter["r"] = r                           # the Enter's own result (its refusal, if any)
    if not r.get("ok"):
        return None
    still = None
    for _ in range(1 + _EXTRA_ENTERS):          # looks only — no key is pressed in this loop
        await asyncio.sleep(_POST_ENTER_SETTLE)
        still = await _still_in_composer(pane_id, guards, kind, rows)
        if still is None:
            return None
        if not still:
            return True
    return False


async def brief(pane_id: str, text: str) -> dict:
    """Type a single logical message and SUBMIT it, Ink-safe. Returns {ok, sent, landed, error?}.

    ONE message in = at most ONE message submitted. The body is flattened to one line (multi-line
    never submits on Ink) and chunked so no single PTY write trips Pasted-Content grouping.

    Two rules keep prompts from concatenating, and the live defect (crew 2026-07-11_0002, three
    supervisor prompts stacked in one composer box and submitted together) needed both:

    * A re-type is GATED on a composer proven empty (`_clear_composer`). ctrl-u kills only the
      composer's last WRAPPED row, and the old landed-check could not see its own text through
      the box frame — so every "swallowed" verdict was wrong and every retry appended a full copy.
    * Submission is VERIFIED (`_submit`), and anything we cannot prove submitted is REMEMBERED
      (`_pending`). A pasted-content composer ignores the first Enter; the message it kept was
      what the next turn's prompt got typed on top of.

    For opencode panes the per-chunk sleep is widened to 0.1s and the retry count from 3 to
    5 — opencode's TUI batches input renders more aggressively than Ink (claude/codex), so
    immediate `text` + `enter` can race and concatenate the text in the input box (observed
    live, 1.16.2). The wider settle + more retries cure the race without changing behaviour
    for claude/codex (which still use the original 0.05s / 3 retries).

    Both rules are only as good as the rows they read, which is why the pane's GEOMETRY is
    resolved here and threaded into every composer check. opencode CENTRES its composer in the
    grid, so on a freshly spawned 300-row pane the box sits ~150 rows above the bottom and the
    historical 44-row tail contains none of it (measured on the production spawn path). Read
    the wrong rows and both rules inverted: "did my body land?" was a false NO — five re-types
    into a box we could not see — and "did Enter submit it?" a false YES, so an unsubmitted
    bootstrap was recorded as delivered and the crew waited out its all-aboard window. See
    observatory.pane_composer.
    """
    flat = " ".join(str(text).split())
    chunks = inject.chunk(flat)
    if not chunks:
        return {"ok": False, "sent": False, "error": "empty text"}
    flat_tail = flat[-28:]
    guards = _guards(flat)
    # Per-runtime timing — opencode's TUI renders slower than Ink, so type slower + retry more.
    # `_rows` is the pane's CURRENT height: it decides how much of the screen every composer
    # check below reads, so it is resolved ONCE here (one ptyd list) and threaded down rather
    # than re-queried per poll.
    _kind, _rows = _pane_profile(pane_id)
    _chunk_sleep = 0.1 if _kind == "opencode" else 0.05
    async def _type_body():
        typed = False                    # any chunk of THIS message committed (audit rework #7)
        for ch in chunks:
            ok = await _send(pane_id, text=ch, enter=False)
            if not ok.get("ok"):
                # the message's evidence, not the last chunk's: a body whose first chunk went in
                # and whose next was refused WAS typed (``sent``) — never retyped by a caller
                return dict(ok, sent=bool(typed or ok.get("sent")))
            typed = True
            await asyncio.sleep(_chunk_sleep)
        await asyncio.sleep(_PRE_ENTER_SETTLE)
        return {"ok": True}

    async with _lock_for(pane_id):
        # A message we could not prove submitted may still be sitting in the box. Never type on
        # top of one that is — but never trust the memory alone either: a leftover the screen no
        # longer shows in the composer DID go (or was never there), and skipping a real prompt on
        # the strength of a phantom is a silent drop, which hangs the crew as surely as a stacked
        # prompt corrupts it. Memory says "look here"; the composer decides.
        left = _pending.get(pane_id)
        if left and pane_id in _finishable:
            # the gate refused that message's Enter earlier: one more look, through the shared
            # helper — DELIVERED clears it, and this brief goes on as a fresh one
            done = await _finish_own(pane_id, left, _kind, looks=1, first_wait=False)
            if done is not None and done.get("delivered"):
                _pending.pop(pane_id, None)
                left = None
        if left:
            still = await _still_in_composer(pane_id, _guards(left), _kind, _rows)
            if still:
                # A message this driver typed is STILL in the box (NOT DELIVERED). It is never
                # resubmitted (no second Enter — card 2026-11-28) and never typed on top of: the
                # pane waits for a person to submit or clear it. Said as NOT DELIVERED again.
                held = _report_delivery(pane_id, left, _kind, False)
                return {"ok": False, "sent": False, "landed": False, "submitted": False,
                        "held": True, "delivery": held,
                        "error": ("NOT DELIVERED: an earlier message is still in the composer — "
                                  "not resubmitted, not typed on top of; submit or clear it in "
                                  "the pane")}
            # gone, or unreadable (nothing is proven there): this brief goes on as a fresh one
            _pending.pop(pane_id, None)

        # Clear the input line FIRST, then read the empty composer — that reading is the
        # baseline every later "is the box empty again?" check is measured against.
        ok = await _send(pane_id, key="ctrl-u")
        if not ok.get("ok"):
            # The guard refused even the clear because the box holds a draft. When this driver no
            # longer remembers it (an Observatory restart) and it is THIS very stamped turn message,
            # it is finished through the shared helper — one Enter, never a retype (card
            # send-gate-finish-the-train-s-own-send); anything else is refused as before.
            done = await _finish_stamped(pane_id, flat, _kind, ok)
            return done if done is not None else ok
        await asyncio.sleep(_CLEAR_SETTLE)
        base = await _sig(pane_id, _kind, _rows)

        # The WHOLE visible screen BEFORE the message: a delivery counts only on NEW evidence
        # against it (an echo, a busy line — card 2026-11-28). Acceptance is judged on the full
        # grid, as the human verifier does (`_verify_submit`): on a 300-row pane a CLI echoes at
        # the TOP while its composer sits at the bottom (audit rework #4) — the composer reads
        # above keep their own geometry.
        before = await _capture_full(pane_id)

        # Type ONCE, then LOOK whether it landed. TYPED ONCE (audit rework #2): the retype of a
        # body the landed-check could not see is gone — it wrote the same message up to three
        # times. A body that did not land is simply not taken, and the verdict below says so.
        r = await _type_body()
        if not r.get("ok"):
            if not r.get("sent"):
                return r                                  # nothing of the message went in
            # PART OF THE MESSAGE IS IN THE BOX and the rest was refused: NOT DELIVERED with the
            # actual reason (obs.log + the pop-up log), remembered so no later brief types on top
            # of it, and `sent` + `delivery` so no caller retries a partly typed message (rework #7)
            delivery = _report_partial(pane_id, flat, _kind, r)
            _remember(pane_id, flat, False)
            return {"ok": False, "sent": True, "landed": False, "submitted": False,
                    "held": False, "delivery": delivery,
                    "error": str(delivery.get("line") or "NOT DELIVERED")}
        landed = await _landed(pane_id, flat_tail, base, _kind, _rows)
        # the OR half counts an emptied box only on a REAL look: `landed` leans True on purpose
        # (an unreadable screen, any composer change), so the box is asked again (audit 2026-11-28)
        held_now = (await _holds(pane_id, flat_tail, _kind, _rows)) if landed else False
        seen = None if held_now is None else held_now is True     # unreadable: no look
        enter: dict = {}
        await _submit(pane_id, guards, _kind, _rows, enter=enter)   # ONE Enter, then looks only
        # The GATE refused that Enter (a screen read that failed, its own text no longer counted
        # as its own): finish its own send by itself — the shared helper, at most one Enter
        delivery = None
        r_enter = enter.get("r") or {}
        if not r_enter.get("ok") and getattr(actions, "finishable_refusal", lambda _r: "")(r_enter):
            delivery = await _finish_own(pane_id, flat, _kind)
        # WAS IT DELIVERED? The ONE verdict every engine uses (observatory.actions.
        # confirm_delivery): positive acceptance against `before`, the live box, the funnel's
        # composer region — read at this pane's geometry. A different, non-empty draft in the box
        # is no proof the message went (audit rework #2): only the CLI's own new evidence is.
        if delivery is None:
            # `seen` only for an Enter that WENT in: after a refused one, a box a person cleared
            # meanwhile is no sign the message was taken (audit 2026-11-28)
            delivery = await _verdict(pane_id, flat, _kind, _rows, before,
                                      seen if r_enter.get("ok") else None)
        held = delivery.get("state") == "still"
        _remember(pane_id, flat, False if held else (True if delivery.get("delivered") else None))
    #: `held`: the message is PROVEN still in the box — remembered, so no later brief types on top
    #: of it (and none resubmits it). `submitted`: the shared verdict's DELIVERED. Anything else
    #: (not shown taken, unreadable) is neither — and is NOT DELIVERED all the same.
    #: `ok` is the DELIVERY (audit rework #3): a NOT DELIVERED message is a failed send to every
    #: caller (`sent` still says its bytes were typed — and nobody may type them again).
    out = {"ok": bool(delivery.get("delivered")), "sent": True, "landed": landed,
           "submitted": bool(delivery.get("delivered")), "held": held, "delivery": delivery}
    if not out["ok"]:
        out["error"] = str(delivery.get("line") or "NOT DELIVERED")
    return out


async def _capture_full(pane_id: str) -> Optional[str]:
    """The WHOLE visible screen (the delivery verdict's read), or None when unreadable."""
    try:
        return _screen(await asyncio.to_thread(lambda: holo_terminal.capture(pane_id, lines=None)))
    except Exception:  # noqa: BLE001
        return None


async def _verdict(pane_id: str, text: str, kind: str, rows: Optional[int],
                   before: Optional[str], landed: Optional[bool] = None) -> dict:
    """:func:`observatory.actions.confirm_delivery` on the WHOLE visible grid (an echo sits at the
    top of a 300-row pane, the composer at its bottom — audit rework #4), off the event loop."""
    check = getattr(actions, "confirm_delivery", None)
    if check is None:
        return _report_delivery(pane_id, text, kind, None)
    try:
        return await asyncio.to_thread(
            check, pane_id, text, runtime=kind, kind="message",
            read=lambda: _screen(holo_terminal.capture(pane_id, lines=None)), before=before,
            landed=landed)
    except Exception as exc:  # noqa: BLE001 — a check that cannot run proves nothing
        return {"delivered": False, "state": "unread", "why": f"screen read failed: {exc!r}",
                "line": f"NOT DELIVERED: screen read failed: {exc!r}", "proven": False}


def _report_delivery(pane_id: str, text: str, kind: str, done: Optional[bool]) -> dict:
    """`_submit`'s tri-state as the shared delivery verdict
    (:func:`observatory.actions.report_delivery`): True — the box emptied; False — the text is
    still in it; None — the composer could not be read (or the Enter did not go in)."""
    state, why = {True: ("delivered", "the input box emptied"),
                  False: ("still", "text still in the box")}.get(
        done, ("unread", "screen read failed: the composer could not be read, or its Enter did "
                         "not go in"))
    report = getattr(actions, "report_delivery", None)
    if report is None:
        return {"delivered": state == "delivered", "state": state, "why": why,
                "line": "DELIVERED" if state == "delivered" else f"NOT DELIVERED: {why}",
                "proven": state != "unread"}
    try:
        return report(pane_id, text, state=state, why=why, kind="message", runtime=kind)
    except Exception as exc:  # noqa: BLE001 — a report is never worth a failed brief
        return {"delivered": state == "delivered", "state": state, "why": f"{why} ({exc!r})",
                "line": "DELIVERED" if state == "delivered" else f"NOT DELIVERED: {why}",
                "proven": state != "unread"}


def _report_partial(pane_id: str, text: str, kind: str, r: dict) -> dict:
    """The NOT DELIVERED of a message typed in part — its first chunk(s) committed, a later one
    refused (a pop-up, a screen that could not be read, a failed write) — with that reason."""
    popup = r.get("popup") if isinstance(r.get("popup"), dict) else {}
    state = ("unread" if popup.get("state") == "unreadable"
             else "popup" if popup else "refused")
    why = (f"part of the message was typed, then the rest was refused — "
           f"{r.get('error') or 'the write failed'}")
    report = getattr(actions, "report_delivery", None)
    if report is not None:
        try:
            return report(pane_id, text, state=state, why=why, kind="message", runtime=kind)
        except Exception:  # noqa: BLE001 — a report is never worth a failed brief
            pass
    return {"delivered": False, "state": state, "why": why, "line": f"NOT DELIVERED: {why}",
            "proven": False}


def _remember(pane_id: str, flat: str, submitted: Optional[bool]) -> None:
    """Record a message we could not prove left the composer, so the next brief flushes it
    instead of typing on top of it. `None` (unreadable screen) is NOT a leftover — we have no
    reason to think Enter failed, and a false leftover would swallow the next real prompt."""
    if submitted is False:
        _pending[pane_id] = flat
    else:
        _pending.pop(pane_id, None)
        _finishable.discard(pane_id)


async def _finish_stamped(pane_id: str, flat: str, kind: str, refused: dict) -> Optional[dict]:
    """A refused first write over a box holding a draft the driver does not remember: when the
    message it is sending carries the suite's turn stamp, the shared helper may press Enter ONCE on
    a box holding exactly that stamped message (``actions.finish_own_send``) — the result of the
    brief, or ``None`` (nothing pressed)."""
    from common import turn_stamp
    finish = getattr(actions, "finish_own_send", None)
    st = turn_stamp.parse(flat)
    if finish is None or st is None or st.system != "crew" or \
            getattr(actions, "finishable_refusal", lambda _r: "")(refused) != "own-text":
        return None
    body = flat[len(st.text()):].strip()
    try:
        res = await asyncio.to_thread(
            finish, pane_id, text=flat, runtime=kind, kind="message", by="the Crew Deck driver",
            stamp={"system": st.system, "id": st.id, "role": st.role, "bodies": (body,)})
    except Exception:  # noqa: BLE001 — a failed look presses nothing
        return None
    if not res.get("pressed"):
        return None
    delivery = dict(res.get("delivery") or {})
    held = delivery.get("state") == "still"
    _remember(pane_id, flat, False if held else (True if res.get("delivered") else None))
    out = {"ok": bool(res.get("delivered")), "sent": True, "landed": True,
           "submitted": bool(res.get("delivered")), "held": held, "delivery": delivery}
    if not out["ok"]:
        out["error"] = str(delivery.get("line") or "NOT DELIVERED")
    return out


#: Panes whose pending message's Enter the GATE refused and was never pressed — the only ones
#: :func:`_finish_own` may still finish (one whose Enter went in is never pressed again).
_finishable: set = set()


async def _finish_own(pane_id: str, text: str, kind: str, *, looks: Optional[int] = None,
                      first_wait: bool = True) -> Optional[dict]:
    """Look again (``looks`` times, ``actions.FINISH_EVERY_S`` apart) at a message whose Enter the
    gate refused, and FINISH it through the shared helper (``actions.finish_own_send``): one
    Enter, only on a screen that reads, shows no pop-up and holds exactly this message. Returns
    the delivery verdict once the Enter went in (DELIVERED or NOT — never pressed again), else
    ``None`` (nothing pressed; the caller reports as before)."""
    finish = getattr(actions, "finish_own_send", None)
    if finish is None:
        return None
    every = float(getattr(actions, "FINISH_EVERY_S", 20.0))
    _finishable.add(pane_id)
    for k in range(_FINISH_LOOKS if looks is None else looks):
        if first_wait or k:
            await asyncio.sleep(every)
        try:
            res = await asyncio.to_thread(finish, pane_id, text=text, runtime=kind,
                                          kind="message", by="the Crew Deck driver")
        except Exception:  # noqa: BLE001 — a failed look presses nothing
            continue
        if res.get("pressed"):
            _finishable.discard(pane_id)        # pressed once: never again for this message
            return dict(res.get("delivery") or {"delivered": bool(res.get("delivered")),
                                                 "state": res.get("state") or "",
                                                 "why": res.get("why") or "",
                                                 "line": res.get("line") or ""})
        if res.get("state") in ("entered", "empty"):
            _finishable.discard(pane_id)        # gone from the box, or already entered: stop
            return None
    return None


async def nudge(pane_id: str, text: str) -> dict:
    """A short follow-up turn-prompt (same Ink-safe recipe as brief)."""
    return await brief(pane_id, text)


def _runtime_kind_for(pane_id: str) -> str:
    """The runtime KIND for a pane, by inspecting ptyd's
    session record. Cheap read — used by `brief` to pick per-runtime timing. Returns ""
    if the pane isn't found (caller falls back to defaults)."""
    return _pane_profile(pane_id)[0]


def _pane_profile(pane_id: str):
    """``(kind, rows)`` for a pane from ONE ptyd session-list read.

    `rows` is the pane's CURRENT PTY height (ptyd's ``pane_height``), or None when it cannot be
    read. It is load-bearing, not decoration: a runtime that centres its composer in the grid
    (opencode at the 300-row spawn geometry) has its input box ~150 rows above the bottom, so
    "how tall is this pane" is what decides whether a composer check reads the composer at all.
    Unknown/absent -> ("", None), and every caller falls back to the bottom-anchored defaults."""
    try:
        for s in holo_terminal.list_panes_rich():
            if str(s.get("pane_id") or s.get("id") or "") != str(pane_id):
                continue
            try:
                rows = int(s.get("pane_height") or s.get("rows") or 0) or None
            except (TypeError, ValueError):
                rows = None
            lab = (s.get("label") or "").strip().lower()
            if lab in ("claude", "codex", "opencode", "qwen", "antigravity", "hermes"):
                return (lab, rows)
            # ptyd reports agent_kind for some; fall through to the argv probe.
            command = (s.get("command") or "").strip().lower()
            if command in ("claude", "codex", "opencode", "qwen", "hermes"):
                return (command, rows)
            if command == "agy":
                return ("antigravity", rows)
            return ("", rows)
    except Exception:  # noqa: BLE001
        return ("", None)
    return ("", None)


async def prepare_pane(pane_id: str, *, is_ai: bool = True, timeout: float = 45.0) -> dict:
    """Clear an AI agent's STARTUP gates so its input box is ready before we brief it.

    A freshly spawned `claude` (esp. with --dangerously-skip-permissions) shows a
    consent/trust MENU that swallows typed input until answered. This waits for claude to
    render and answers the known menus (Bypass-Permissions consent, trust-this-folder) by
    selecting the affirmative option, then returns once the input box appears. Shell panes
    need no preparation. Best-effort: returns {ok, ready} and never raises.

    Runtime-aware: claude/codex go through the consent/trust dismissal loop; runtimes with
    no startup consent dialog skip straight to the sentinel probe with a shorter
    minimum-boot wait. The handler is selected by `_runtime_kind_for(pane_id)`; unknown
    runtimes default to the claude-style flow (most permissive — won't dismiss a dialog the
    agent doesn't have, just won't find one and proceed to the sentinel probe).
    """
    if not is_ai:
        return {"ok": True, "ready": True, "reason": "not_ai", "waited_s": 0.0}
    _kind, _rows = _pane_profile(pane_id)
    # These runtimes boot directly to an input prompt; skip the 4s minimum boot and the
    # Claude-specific bypass/trust dismissal loops.
    # Antigravity is intentionally absent: --dangerously-skip-permissions skips tool
    # approvals, but a fresh Crew worktree still shows a one-time trust-this-folder menu.
    _no_consent = _kind in ("opencode", "qwen", "hermes")
    _min_boot = 1.0 if _no_consent else 4.0
    return await _prepare_with_consent(pane_id, timeout=timeout, min_boot=_min_boot,
                                         skip_consent_dialogs=_no_consent,
                                         kind=_kind, rows=_rows)


def _answer_popups_sync(pane_id: str, kind: str, screen: str) -> "popups.Answered":
    """The catalogue's ONE answering recipe over this pane (sync — run it in a thread)."""
    def _read() -> str:
        screen = holo_terminal.capture(pane_id)
        actions.note_input_seen(pane_id, screen or "",      # a ready box ends ownership (#7)
                                by="the Crew Deck driver")
        popup_log.sighting(pane_id, _with_ownership(pane_id, popups.detect(screen or "", kind),
                                                    screen or ""),
                           screen or "", read_ok=bool(str(screen or "").strip()))
        return screen

    res = popups.answer(
        _read,
        lambda key, view: actions.send_to_pane_by_id(
            pane_id, **({"text": key} if key.isdigit() else {"key": key}), answering=view.id),
        runtime=kind, ready=lambda _s: True, first_screen=screen,
        owned=lambda view, screen: actions.owns_draft(pane_id, view, screen))
    if res.blocked is not None:      # the reason ownership was lost travels with the refusal
        res.blocked = _with_ownership(pane_id, res.blocked, res.screen)
    popup_log.log_answered(pane_id, res)
    return res


def _with_ownership(pane_id: str, view, screen: str):
    """``view`` carrying WHY a box holding the machine's own text is no longer its own
    (``own_text`` — card 2026-11-28), or no pop-up when it is; any other view as is."""
    if view is None or not getattr(view, "draft", ""):
        return view
    owned, why, mine = actions.draft_ownership(pane_id, view, screen)
    if owned:
        return popups.View()
    if mine:
        import dataclasses
        return dataclasses.replace(view, own_text=why)
    return view


async def _prepare_with_consent(pane_id: str, *, timeout: float, min_boot: float,
                                 skip_consent_dialogs: bool, kind: str = "",
                                 rows: Optional[int] = None) -> dict:
    """The original prepare_pane body, factored to take consent-dialog-skip + min_boot params
    so per-runtime callers (claude/codex vs opencode) can opt out of the dialog dismissal loop
    without duplicating the sentinel probe.

    Returns ``{ok, ready, reason, waited_s, kind, rows}``. ``reason`` is the BOUNDED failure
    signal: a pane that never proves its input box takes keystrokes says WHY (the process never
    painted a screen / it painted one but never echoed / a consent dialog never cleared) inside
    ``timeout`` seconds, instead of leaving the caller to brief a wedged pane and then wait out
    the crew's 24h all-aboard window with nothing to report."""
    import time as _t
    sentinel = "zq7xk"   # distinctive probe string
    started = _t.time()
    deadline = started + timeout
    # The READ WINDOW follows the pane's real geometry: opencode centres its composer ~150 rows
    # above the bottom of a 300-row pane, so a fixed 44-row tail cannot see the sentinel it just
    # typed and this probe could NEVER succeed (measured: ready=False after the full 45s, on the
    # production spawn path). Bottom-anchored runtimes keep the historical 44-row tail exactly.
    window = pane_composer.window_lines(kind, rows)
    reason = "no_screen"
    while _t.time() < deadline:
        try:
            screen = await asyncio.to_thread(lambda: holo_terminal.capture(pane_id, lines=window))
        except Exception:  # noqa: BLE001
            screen = ""
        # THE POP-UP CATALOGUE (common.popups, 2026-11-12) decides what this screen is. The two
        # wording lists that used to live here answered with a BLIND Enter / down+Enter, assuming the
        # cursor sat on "Yes" — claude 2.1.306+ starts its trust menu on "No, exit". A catalogued
        # pop-up (trust / consent / upsell) is now answered BY TEXT with the cursor verified; one the
        # catalogue does not know is never typed into (not even the sentinel probe below).
        view = popups.detect(screen, kind)
        if view.blocks:            # only a RECOGNISED pop-up (owner rule 2026-12-15)
            if not skip_consent_dialogs and view.state == "known" \
                    and view.entry.kind in popups.ANSWERABLE:
                reason = "consent_dialog_unanswered"
                res = await _executors.run_send(_answer_popups_sync, pane_id, kind, screen)
                if res.blocked is not None:
                    reason = "popup_not_recognised"
                    await asyncio.sleep(1.0)
                continue
            reason = "popup_not_recognised"
            await asyncio.sleep(1.0)
            continue
        # ACTIVELY confirm the input box accepts keystrokes: type a sentinel, verify it
        # echoes, then clear it. This is the only reliable "ready" signal — a welcome /
        # release-notes panel can show ready-looking text while still eating input.
        #
        # IMPORTANT: the probe must cover the WHOLE visible screen (not just the bottom
        # `lines=8`) because opencode's TUI puts the input box on a row that's well above
        # the bottom 8 lines (the footer + 6 empty rows sit below it). `lines=44` matches
        # the outer capture's `lines=44` so we see the same viewport the outer loop does.
        # "Has the TUI PAINTED anything yet?" counts real characters, not the grid. A wedged
        # opencode leaves a 300-row pane of blank rows behind, whose raw length is comfortably
        # over any byte threshold — so a byte count would send the sentinel probe at a process
        # that has drawn nothing, and the caller would get "no echo" instead of "nothing is
        # there". Every runtime's ready screen clears this with margin (the thinnest measured,
        # opencode's centred idle composer, carries 421 non-whitespace characters).
        if sum(1 for ch in screen if not ch.isspace()) > 120:
            reason = "echo_not_observed"
            await _send(pane_id, key="ctrl-u")
            await asyncio.sleep(0.2)
            await _send(pane_id, text=sentinel, enter=False)
            # opencode's TUI renders slower than Ink — give the input box a beat to
            # re-render with the typed sentinel in place.
            await asyncio.sleep(0.7 if not skip_consent_dialogs else 1.5)
            try:
                probe = await asyncio.to_thread(
                    lambda: holo_terminal.capture(pane_id, lines=window))
            except Exception:  # noqa: BLE001
                probe = ""
            cleared = await _send(pane_id, key="ctrl-u")  # clear the sentinel
            await asyncio.sleep(0.2)
            if sentinel in probe:
                # PROVE the probe left nothing behind before calling the pane ready. Its C-u goes
                # through the pop-up guard like every automated key, and a refused C-u used to be
                # ignored: the sentinel stayed in the box, this returned READY, and the briefing
                # then met a box holding text nobody owned — "a pop-up the suite does not
                # recognise", the role never joined (crew 2026-11-18_0001, codex 0.169.0, its
                # weekly-limit notice landing between the sentinel and its C-u). Not ready, with
                # the reason, is the honest answer — the crew log says what is wrong.
                if not (isinstance(cleared, dict) and cleared.get("ok")) \
                        or await _sentinel_left(pane_id, sentinel, window):
                    return {"ok": True, "ready": False, "reason": "sentinel_not_cleared",
                            "error": (cleared or {}).get("error", "") if isinstance(cleared, dict)
                            else "", "waited_s": round(_t.time() - started, 1), "kind": kind,
                            "rows": rows}
                return {"ok": True, "ready": True, "reason": "composer_echo_confirmed",
                        "waited_s": round(_t.time() - started, 1), "kind": kind, "rows": rows}
        await asyncio.sleep(2.0)
    return {"ok": True, "ready": False, "reason": reason,
            "waited_s": round(_t.time() - started, 1), "kind": kind, "rows": rows}


async def close(pane_id: str) -> dict:
    return await _executors.run_send(actions.close_pane, pane_id)


def pane_exists(pane_id: str) -> bool:
    """Read-only existence check (used before a send to fail fast).

    Tolerates the same ptyd-side transient race as `actions.send_to_pane_by_id`: a
    pane that's been alive for <1s can briefly drop out of ptyd's `/sessions` list.
    One quick retry covers the typical window; if the pane is still missing, the
    caller gets a clean False.
    """
    import time as _t
    for _ in range(2):
        try:
            if any(p.get("pane_id") == pane_id for p in holo_terminal.list_panes()):
                return True
        except Exception:  # noqa: BLE001
            pass
        _t.sleep(0.3)
    try:
        return any(p.get("pane_id") == pane_id for p in holo_terminal.list_panes())
    except Exception:  # noqa: BLE001
        return False
