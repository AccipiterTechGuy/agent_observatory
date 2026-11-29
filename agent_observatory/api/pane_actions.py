"""api.pane_actions — ACTING on a live pane: type into it, stop it, close it, open a new one.

Moved VERBATIM out of ``app.py`` (A11 / card step 17b of the architecture refactor).
This is the WRITE half of the live-pane category; its read half is ``api/pane_live.py``
(``GET /api/pane/*``, ``/api/session_log/*``, ``/api/terminals``). They split because the
combined module was ~1,210 lines — over §0's per-module ceiling — and "observe a pane" vs
"act on a pane" is the one honest category line through it. ``app.py`` re-exports nothing
from here (these handlers had no module-local helpers); mount with::

    from api.pane_actions import pane_actions_router
    app.include_router(pane_actions_router)

The routes:

  * ``POST /api/pane/{addr}/send``    — type text / keys into a live pane (the ONE PTY write)
  * ``POST /api/pane/{addr}/close``   — DESTRUCTIVE: kill a ptyd session
  * ``POST /api/pane/{addr}/stop``    — server-gated Esc/Ctrl-C (closes the client TOCTOU window)
  * ``POST /api/terminal/new``        — spawn a fixed-argv agent pane
  * ``GET  /api/local_agent/models``  — the read-only allowlist of spawnable local variants
  * ``POST /api/local_agent/new``     — spawn the wavefront soldier for an allowlisted variant
  * ``POST /api/local_agent/lab``     — …for the model the LLM Lab currently has loaded
  * ``POST /api/shell/open_paste``    — open a shell and TYPE a server-approved preset (no Enter)

READ-ONLY AST, still: every mutation is delegated to ``observatory.actions`` — the single
allowlisted write surface — and to the ``chat_history`` sibling package. Nothing here opens
a file for writing or runs a subprocess, so this module stays green inside the startup
self-check's scanned set (``api/`` is scanned since A1).
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import weakref

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

from observatory import config
from observatory import holo_terminal
from runtime import executors

log = logging.getLogger("agent_observatory")

# A send's OUTCOME (delivery verdict, provider binding clock, chat user turn) is recorded off the
# event loop — see ``_send_with``. Outcomes run one at a time, in the order the sends finished,
# exactly as when they ran inline on the loop: each is a task created the moment its write returns,
# and the tasks take this per-loop lock in creation order (asyncio.Lock is FIFO). The work itself
# runs on the SENDS lane (``runtime/executors.py``), like every pane-mutating route here.
_OUTCOME_LOCKS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_OUTCOME_TASKS: set = set()      # strong refs: a task whose requester went away must still finish


def _outcome_lock() -> "asyncio.Lock":
    import asyncio
    loop = asyncio.get_running_loop()
    lock = _OUTCOME_LOCKS.get(loop)
    if lock is None:
        lock = _OUTCOME_LOCKS[loop] = asyncio.Lock()
    return lock


async def _await_pending_outcomes() -> None:
    """Wait until every send outcome already started on this loop has been recorded.

    Before outcomes moved off the loop they ran inline, so no request — a close in particular —
    could be serviced between a send's committed PTY write and its verdict/chat writes. A close
    that overtook them finalised the archive without the turn and let the late append mint a
    chat for a pane that no longer existed (audit rework #2). The close route waits here first,
    restoring that order. ``asyncio.wait`` never cancels the outcomes, even if the closer is."""
    import asyncio
    loop = asyncio.get_running_loop()
    pending = [t for t in _OUTCOME_TASKS if not t.done() and t.get_loop() is loop]
    if pending:
        await asyncio.wait(pending)


async def _record_outcome_in_order(record, after=None) -> None:
    """Run ``record`` (blocking) on a worker thread, after every earlier send's outcome; then
    ``after`` on the loop. Runs as its own task, so it completes even if the request is
    cancelled once the PTY write has been committed."""
    import asyncio
    async with _outcome_lock():
        await executors.run_send(record)
    if after is not None:
        after()


class _BadField(ValueError):
    """A JSON field that must be a string was something else — answered as a 400, not a 500."""


def _str_field(payload, key, default=""):
    """``payload[key]`` stripped, or ``default`` when absent/null/empty; raises _BadField for a
    non-string (a number or list used to reach ``.strip()`` and crash the route with a 500)."""
    value = payload.get(key) if isinstance(payload, dict) else None
    if value is None or value == "":
        return default
    if not isinstance(value, str):
        raise _BadField(f"{key} must be a string")
    return value.strip()


def _bad_field(exc):
    return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

pane_actions_router = APIRouter()


def _submitted_when(value):
    """Return a ledger event's committed submit time, or the store's current-time fallback.

    ``OverflowError`` is caught alongside the malformed-value errors: an out-of-range or
    non-finite epoch (``1e20``, a bare ``Infinity`` in the JSON) must fall back to write
    time, never raise into the send route and silently drop the user turn.
    """
    try:
        return datetime.fromtimestamp(float(value)).astimezone()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _pane_row_for(pane_id):
    """This pane's enriched row, or ``None``. Never raises into a send.

    ``list_panes_rich`` is the shape the rest of this system means by "a pane" — the ledger
    consumer's sweep and the chat registry both key off it — so a rescue that stores anything else
    stores a different session.
    """
    try:
        from observatory import holo_terminal
        for row in holo_terminal.list_panes_rich() or []:
            if str(row.get("pane_id") or "") == str(pane_id):
                return dict(row)
    except Exception:  # noqa: BLE001
        pass
    return None


#: refusal text when a guarded send cannot SEE the Hermes pane it would type into
GUARD_UNREADABLE = "could not read the Hermes pane's screen — guarded send refused"
GUARD_NO_PANES = "could not read the pane list — guarded send refused"


def _refusal(reason):
    from observatory import hermes_pane_tag
    return {"ok": False, "sent": False, "guard_refused": True,
            "hermes_approval": reason == hermes_pane_tag.APPROVAL_NOTICE, "error": reason}


def _talk_write_guard(pane_id):
    """``(refusal, guard)`` for a ``guard_approval`` send (the /talk lane).

    Hermes' own settings decide approvals; the talk page never answers one for the operator — a
    spoken "yes" or a ⏎ typed into that panel WOULD answer it. FAIL CLOSED: a pane list that
    cannot be read refuses, and for a Hermes pane so does an unreadable or empty screen — "I
    could not see a panel" never counts as "there is none". ``guard`` is the per-write check
    ``actions.send_to_pane_by_id`` runs before EVERY byte it writes (message, Enter, verify
    retries), so a panel that appears between this precheck and a write still stops it. A
    non-Hermes pane gets no guard (its sends are unchanged); a pane that is gone is left to the
    send's own existence gate."""
    from observatory import hermes_pane_tag
    try:
        rows = holo_terminal.list_panes_rich()
    except Exception:  # noqa: BLE001
        return _refusal(GUARD_NO_PANES), None
    if not getattr(rows, "enumeration_ok", True):
        return _refusal(GUARD_NO_PANES), None
    row = next((r for r in rows or [] if str(r.get("pane_id") or "") == str(pane_id)), None)
    if row is None or (row.get("agent_kind") or "") != "hermes":
        return None, None

    def guard(target):
        try:
            screen = holo_terminal.capture(target) or ""
        except Exception:  # noqa: BLE001
            return GUARD_UNREADABLE
        if not screen.strip():
            return GUARD_UNREADABLE
        if hermes_pane_tag.is_approval(screen):
            return hermes_pane_tag.APPROVAL_NOTICE
        return None

    reason = guard(pane_id)
    return (_refusal(reason) if reason else None), guard


#: Composer markers that are never a ghost suggestion: an attached image or a collapsed paste is
#: real unsent content even when the input ledger never saw its bytes (claude reads an image from
#: the clipboard itself; the PTY only carries Ctrl-V).
_ATTACHMENT_MARKERS = ("[image #", "[pasted text", "[pasted content")


def _composer_draft(pane_id: str, composer_ack=None) -> dict:
    """Can a guarded message be placed into this pane's terminal line? (HologramChat draft guard.)

    Called with the pane's relay keystrokes HELD (``input_hold``). It never writes to the pane —
    a line it cannot prove empty is refused, never cleared.

    WHO CAN PROVE A LINE EMPTY:
      * a guard-aware ptyd (``input_log`` carries ``pending_chars``): it sees EVERY door into the
        pane, so its pending line is authoritative. Composer text with nothing pending is a
        suggestion (claude's dim ghost prompt), not a draft;
      * otherwise only the SCREEN: a readable composer that is visibly empty. This server's
        mirror (``line_mirror``) only sees the doors it owns, so it can prove a draft EXISTS but
        never that the line is empty — another writer at ptyd is invisible to it.

    Visible composer text (or an unreadable composer) on a ptyd without the guard is ambiguous:
    a ghost suggestion or a draft from another door look the same. It is refused as
    ``unconfirmed`` unless the operator explicitly confirmed exactly that text
    (``composer_ack``, re-checked here under the hold — any change refuses again).

    Returns ``{draft: bool, kind: draft|stale|unknown|unconfirmed, preview, chars, sources,
    how, composer}``.
    """
    from observatory import actions, line_mirror, ptyd_client
    out = {"draft": False, "kind": "", "preview": "", "chars": 0, "sources": [], "how": "",
           "ptyd_guard": False, "composer": None}
    try:
        led = ptyd_client.input_log(pane_id, after=2 ** 31 - 1)
    except Exception:  # noqa: BLE001
        led = None
    mirrored = line_mirror.pending(pane_id)
    guard_aware = isinstance(led, dict) and "pending_chars" in led
    composer = None
    composer_text = ""
    try:
        kind = ""
        for row in holo_terminal.list_panes() or []:
            if str(row.get("pane_id") or "") == str(pane_id):
                kind = str(row.get("command") or "").strip().lower()
                break
        screen = holo_terminal.capture(pane_id, lines=config.PANE_VIEW_LINES) or ""
        box = actions._composer_region(screen, kind) if screen else None
        if box is not None:
            lines = actions._logical_composer_lines(box, kind)
            composer = actions._flat_text("\n".join(lines))
            composer_text = " ".join(lines)[:200]
    except Exception:  # noqa: BLE001 — an unreadable screen is "unknown", never "empty"
        composer = None
    out["composer"] = composer_text if composer is not None else None
    low = (composer or "").lower()
    if any(m.replace(" ", "") in low for m in _ATTACHMENT_MARKERS):
        out.update(draft=True, kind="draft", how="screen_attachment",
                   preview="an image or pasted attachment in the composer")
        return out
    if guard_aware:
        out["ptyd_guard"] = True
        n = int(led.get("pending_chars") or 0)
        if n:
            out.update(draft=True, kind="stale" if composer == "" else "draft",
                       how="ptyd_line", chars=n,
                       sources=list(led.get("pending_sources") or []),
                       preview=(mirrored or {}).get("preview") or "")
        else:
            out["how"] = "ptyd_line_empty"
        return out
    # --- a ptyd WITHOUT the guard: the mirror can only prove a draft exists
    if mirrored and mirrored.get("pending_chars"):
        out.update(draft=True, kind="stale" if composer == "" else "draft",
                   how="relay_mirror", chars=mirrored["pending_chars"],
                   sources=mirrored.get("pending_sources") or [],
                   preview=mirrored.get("preview") or "")
        return out
    if composer == "":
        line_mirror.mark_empty(pane_id)
        out["how"] = "screen_empty"
        return out
    if isinstance(composer_ack, str) and composer is not None \
            and actions._flat_text(composer_ack) == composer:
        out["how"] = "operator_confirmed_visible_text"
        return out
    if isinstance(composer_ack, str) and composer is None and composer_ack == "":
        out["how"] = "operator_confirmed_unreadable_composer"
        return out
    out.update(draft=True, kind="unconfirmed",
               how="screen_text" if composer is not None else "screen_unreadable",
               preview=composer_text)
    return out


def _draft_refusal(draft: dict) -> JSONResponse:
    who = ", ".join("Station/sendbox" if s == "observatory_sendbox" else
                    "the terminal" if s == "direct_terminal" else "a machine command"
                    for s in draft.get("sources") or []) or "the terminal"
    preview = draft.get("preview") or ""
    kind = draft.get("kind") or "draft"
    if kind == "unconfirmed":
        seen = draft.get("composer")
        msg = ("nothing was sent: "
               + (f"the terminal's input box shows “{seen}”" if seen else
                  "this terminal's input box cannot be read")
               + ", and this terminal service cannot tell an unsent draft from a grey "
                 "suggestion. If it is your draft, submit or clear it in the terminal. If it "
                 "is only a suggestion (or the box is empty), confirm with “Send anyway”.")
    elif kind in ("hold_lost", "unguarded"):
        msg = draft.get("error") or "nothing was sent; send again"
    elif kind == "unknown":
        msg = ("nothing was sent: HologramChat cannot tell whether this terminal holds an unsent "
               "draft — the Observatory has not seen this terminal's typing since it started"
               + (f", and its composer shows “{preview}”" if preview else "")
               + ". Open the session's terminal, finish or clear any text there (if it is only "
                 "a grey suggestion, type one character and delete it), then send again.")
    elif kind == "stale":
        msg = (f"nothing was sent: the terminal line still holds {draft.get('chars')} unsent "
               f"character(s) typed by {who}, but the terminal no longer shows them (it cleared "
               "its own box). Press Ctrl-U once in the terminal, then send again — HologramChat "
               "never clears your terminal line itself.")
    else:
        msg = ("the terminal already has an unsent draft"
               + (f" (“{preview}”)" if preview else "")
               + f" typed by {who} — nothing was sent, so the two cannot be joined into one "
                 "message. Submit or clear that draft in the terminal, then send again.")
    return JSONResponse({"ok": False, "sent": False, "submitted": False,
                         "draft_conflict": True, "draft_kind": kind,
                         "composer_seen": draft.get("composer"),
                         "draft_where": draft.get("how"),
                         "draft_chars": draft.get("chars"), "draft_preview": preview,
                         "draft_sources": draft.get("sources") or [], "error": msg},
                        status_code=409)


@pane_actions_router.post("/api/pane/{addr}/send")
async def api_pane_send(addr: str, payload: dict = Body(default={})):
    """WRITE surface: type into / key a live pane (loopback only).

    Body: {pane_id?, text?, key?, enter?, keys?, guard_approval?}. The pane is identified by ``pane_id``
    (falling back to the ``addr`` path param). ``actions.send_to_pane_by_id`` applies the
    existence gate — it sends to that stable id and refuses if the pane has closed.

    ``attachment_ids`` (optional, ordered): an IMAGE TURN — ``text`` is then the caption (may be
    empty when the CLI's adapter allows an image-only turn), and the server builds the line from
    the stored images' paths (``attachment_store.prepare_turn``). Text-only callers are unchanged.

    Delegates the only PTY write in the package to ``observatory.actions``.
    Returns the action result; 200 on send, 409 when refused/failed, 400 on bad input.
    """
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "JSON object body required"}, status_code=400)
    try:
        pane_id = _str_field(payload, "pane_id") or (addr or "").strip()
    except _BadField as exc:
        return _bad_field(exc)
    text = payload.get("text")
    key = payload.get("key")
    enter = bool(payload.get("enter", False))
    keys = payload.get("keys")   # optional ordered key sequence (menu answer)
    resume_work = bool(payload.get("resume_work", False))
    if not pane_id:
        return JSONResponse(
            {"ok": False, "error": "pane_id required (identity gate)"},
            status_code=400,
        )
    # OPT-IN APPROVAL GUARD (the /talk lane sends guard_approval:true): never type into a Hermes
    # approval prompt. The Live composer and every other caller omit the flag and are unchanged.
    write_guard = None
    if payload.get("guard_approval") is True:
        import asyncio
        refusal, write_guard = await executors.run_send(_talk_write_guard, pane_id)
        if refusal is not None:
            return JSONResponse(refusal, status_code=409)
    # IMAGE TURN (screenshot paste/drop, Live composer + Station): the client names attachment
    # ids ONLY. The server resolves their paths and the pane's CLI adapter (the Phase-0 table,
    # attachment_store/image_adapters.json), builds the line itself, and always takes the
    # empty-line draft guard below. Every refusal happens here, before any PTY write; the ids are
    # claimed under a lock, so a double Enter cannot type the same images twice.
    image_turn = None
    att_ids = payload.get("attachment_ids")
    if att_ids is not None and att_ids != []:
        if key is not None or keys or (text is not None and not isinstance(text, str)):
            return JSONResponse({"ok": False, "sent": False,
                                 "error": "attachment_ids go with a text caption only "
                                          "(no key/keys)"}, status_code=400)
        import asyncio
        import attachment_store
        from api.attachments import pane_support

        def _claim():
            return attachment_store.prepare_turn(pane_id, att_ids, text or "",
                                                 pane_support(pane_id))
        image_turn, refusal = await executors.run_send(_claim)
        if refusal is not None:
            status = refusal.pop("status", 409)
            return JSONResponse({"ok": False, "sent": False, "submitted": False,
                                 "image_turn_refused": True, **refusal}, status_code=status)
        text, enter = image_turn["line"], True
    try:
        return await _send_with(addr, pane_id, payload, text, key, enter, keys, resume_work,
                                write_guard, image_turn)
    finally:
        if image_turn is not None:
            # an early return or a crash before the send settled the claim: if nothing was
            # written the images go back to the draft (a no-op once _send_with has settled it)
            import attachment_store
            attachment_store.settle_turn(image_turn, {})


async def _send_with(addr, pane_id, payload, text, key, enter, keys, resume_work, write_guard,
                     image_turn):
    """The body of :func:`api_pane_send` after its identity/approval/image gates."""
    from observatory import actions  # imported lazily; actions.py is the allowlisted write surface
    # OPT-IN DRAFT GUARD (HologramChat Station sends require_empty_composer:true): a message is
    # placed only into an EMPTY terminal line, and while its two writes are in flight the relay
    # holds keystrokes for this pane (actions.require_clear_line). An IMAGE TURN always takes it:
    # a CLI composer that already holds text refuses the image turn instead of joining it (a
    # mixed line would be quarantined and the images lost). Everyone else is unchanged.
    require_clear = (payload.get("require_empty_composer") is True
                     or image_turn is not None) and bool(text) and enter
    held = None
    if require_clear:
        import asyncio
        from observatory import input_hold
        # HOLD FIRST: the relay's keystrokes for this pane wait (and any already in flight are
        # mirrored and forwarded) before the precheck reads the line, and stay held until the
        # message's Enter — so nothing typed in the terminal can land in between.
        held = await executors.run_send(input_hold.hold, pane_id)
        ack = payload.get("composer_ack")
        if not held.valid:
            draft = {"draft": True, "kind": "hold_lost", "how": "input_hold",
                     "error": f"{held.reason} — nothing was sent; send again"}
        else:
            try:
                draft = await executors.run_send(_composer_draft, pane_id,
                                                ack if isinstance(ack, str) else None)
            except Exception as exc:  # noqa: BLE001 — an unknown line is refused, never guessed
                draft = {"draft": True, "kind": "unknown", "how": f"precheck failed: {exc}"}
            if not draft.get("draft") and not draft.get("ptyd_guard") \
                    and getattr(config, "TALK_REQUIRE_PTYD_LINE_GUARD", False):
                draft = {"draft": True, "kind": "unguarded", "how": "strict_mode",
                         "error": "nothing was sent: strict mode requires the terminal service "
                                  "to guard its input line itself, and the running one is an "
                                  "older build — type in the terminal, or restart the terminal "
                                  "service (ptyd) to send from Station"}
            if not draft.get("draft") and not input_hold.owns(pane_id, held):
                # the precheck outlived the hold: terminal keys may have arrived after it read
                # the line, so its answer no longer describes the line
                draft = {"draft": True, "kind": "hold_lost", "how": "input_hold",
                         "error": "checking the terminal line took too long and terminal typing "
                                  "may have arrived meanwhile — nothing was sent; send again"}
        if draft.get("draft"):
            input_hold.release(pane_id, held)
            log.info("/api/pane/%s/send refused: terminal line not clear (%s, %s, %s chars)",
                     addr, draft.get("kind"), draft.get("how"), draft.get("chars"))
            return _draft_refusal(draft)
    baseline_text = ""
    if resume_work:
        try:
            import asyncio
            baseline_text = await executors.run_send(
                holo_terminal.capture, pane_id, lines=config.PANE_VIEW_LINES) or ""
        except Exception:
            baseline_text = ""
    # THIS route is the Live Sessions composer, so it is the one caller entitled to declare a
    # human source for ptyd's input ledger. Everything else that reaches a pane through actions —
    # crew briefings, conveyor setup, /model, loop-engine commands — declares nothing and is
    # recorded nowhere.
    from chat_history import ingress
    try:
        # OFF THE EVENT LOOP: a human text+enter send now settles before its Enter and then
        # VERIFIES the submit (actions._verify_submit — bounded capture polls + retry Enters,
        # worst case a few seconds). Running that inline would stall every other request the
        # way the old inline 0.15 s sleep already quietly did.
        import asyncio
        guard_kw = {"write_guard": write_guard} if write_guard is not None else {}
        if require_clear:
            guard_kw["require_clear_line"] = True
            guard_kw["input_held"] = held
        result = await executors.run_send(
            actions.send_to_pane_by_id, pane_id, text=text, key=key, enter=enter, keys=keys,
            source=ingress.SENDBOX, **guard_kw)
    except Exception as exc:  # never crash the server on a send
        log.warning("/api/pane/%s/send crashed (%s)", addr, exc)
        if image_turn is not None:
            # the write may or may not have happened: never let these images be typed twice
            import attachment_store
            attachment_store.settle_turn(image_turn, {"delivered": True})
        return JSONResponse({"ok": False, "sent": False, "error": str(exc)}, status_code=500)
    finally:
        if held is not None:
            # normally already released right after the Enter (actions); every early return
            # inside the send (pane gone, not ready, refused) releases here
            from observatory import input_hold
            input_hold.release(pane_id, held)
    if image_turn is not None:
        import attachment_store
        attachment_store.settle_turn(image_turn, result)
    if require_clear and isinstance(result, dict) and result.get("ok"):
        # Which owner kept this line exclusive: ptyd itself (line_guard applied, every door),
        # or this server's hold (every door THROUGH this server: its terminal relay and all its
        # writes; a process writing to ptyd directly is outside it until ptyd has the guard).
        applied = result.get("line_guard_applied") or []
        result["line_ownership"] = ("ptyd_line_guard" if "empty" in applied
                                    else "observatory_doors")
    if isinstance(result, dict) and result.get("guard_refused"):
        # The per-write guard stopped a write mid-send (a panel appeared after the precheck, or
        # the screen became unreadable). Say which, so /talk can point at the approval.
        from observatory import hermes_pane_tag
        result["hermes_approval"] = result.get("guard_error") == hermes_pane_tag.APPROVAL_NOTICE
    # Chat-history (chat_history/ owns the write): the durable turn is driven by ptyd's
    # COMMITTED LEDGER EVENT, never by "the send did not error". That distinction is the whole
    # point, and gating on ok/sent got it wrong three ways at once:
    #   * a send with enter=False put text in the box and submitted NOTHING, yet a user section
    #     was written for it — the unsubmitted-draft class, recorded by the API itself;
    #   * a partially-delivered write reported ok=False but could still have submitted an earlier
    #     line, which then went unrecorded;
    #   * the turn carried no link to the delivery, so a reader had to rejoin them by text.
    # An event exists only when bytes crossed the PTY and a submit closed a message
    # (pty_terminal/ptyd/input_ledger.py), so its presence IS the proof of submission, its text is
    # what was actually sent, and its seq + the session instance are the identity the consumer and
    # the chain checker key on. Best-effort: a logging hiccup must not affect the send response.
    events = result.get("input_events") if isinstance(result, dict) else None

    def _record_send_outcome():
        # OFF THE EVENT LOOP (capacity card 2026-11-20_0001): the delivery verdict sidecar, the
        # provider registry's binding-clock rewrite (a full JSON rewrite + fsync) and the chat
        # append (store-wide lock, can wait behind archive work) used to run inline here, freezing
        # every route, timer and websocket for each send. The code below is unchanged; it runs as
        # ONE step on the single post-send thread and the response waits for it, so the verdicts,
        # the dedup outcome and ``chat_history_skipped`` are exactly what they were.
        # The ledger proves PTY delivery; the verifier decides whether the child accepted the turn.
        # Persist BOTH outcomes before returning so a swallowed-but-ledgered user turn remains visible
        # across restart.  The sidecar is keyed by the event identity, never by prompt text.
        if isinstance(result, dict) and result.get("submitted") in (True, False):
            try:
                from chat_history import delivery_status
                for event in (events or []):
                    if event.get("source") != ingress.SENDBOX or event.get("mixed") \
                            or not str(event.get("text") or "").strip():
                        continue
                    accepted = result.get("submitted") is True
                    delivery_status.record(
                        pane_id, result.get("session_started_at"), event.get("seq"),
                        source=ingress.SENDBOX,
                        state="accepted" if accepted else "failed",
                        reason=("positive_session_acceptance" if accepted
                                else "no_positive_session_acceptance"))
            except Exception as exc:  # verdict metadata must not erase the ledger-backed user turn
                log.warning("/api/pane/%s/send delivery verdict skipped (%s)", addr, exc)
        if isinstance(result, dict) and result.get("submitted") is True:
            # The binding clock consumes the verifier's verdict but does not alter its policy. A
            # committed sendbox row proves only PTY delivery; ``submitted:true`` is the existing
            # positive evidence that the CLI accepted it. Persist the event's own time + identity so
            # restart cannot move the 120-second window, and leave failed verdicts unanchored.
            try:
                from chat_history import provider_session_registry as provider_registry
                for event in (events or []):
                    if event.get("source") != ingress.SENDBOX:
                        continue
                    at, seq = event.get("at"), event.get("seq")
                    if (not isinstance(at, (int, float)) or isinstance(at, bool)
                            or not isinstance(seq, int) or isinstance(seq, bool) or seq < 1):
                        continue
                    started_at = datetime.fromtimestamp(
                        float(at), tz=timezone.utc).astimezone().isoformat()
                    provider_registry.mark_binding_started(
                        pane_id, started_at=started_at, anchor="accepted_submit", input_seq=seq)
                    break
            except Exception as exc:  # never let binding metadata break a successful send
                log.warning("/api/pane/%s/send binding clock skipped (%s)", addr, exc)
        for event in (events or []):
            if event.get("source") != ingress.SENDBOX or not str(event.get("text") or "").strip():
                continue
            if event.get("mixed"):
                # The submitted line was assembled from more than one writer — a machine had left
                # bytes in the pane's line editor and this message concatenated with them. It really
                # was submitted, so ptyd keeps it, but quoting it as something the operator said would
                # put text into their mouth. Left for the classification layer to quarantine.
                log.warning("/api/pane/%s/send: mixed-provenance submission %r not recorded as a user "
                            "turn (sources=%s)", addr, str(event.get("text"))[:80],
                            event.get("sources"))
                continue
            try:
                from chat_history import store as chat_history  # sibling write surface
                logged = chat_history.append_user_message(
                    chat_history.resolve_pane(pane_id), event["text"],
                    source=ingress.SENDBOX, input_seq=event.get("seq"),
                    session_started_at=result.get("session_started_at"),
                    now=_submitted_when(event.get("at")))
                # THE ANSWER WAS DISCARDED. `append_user_message` can refuse — `{"appended": False,
                # "skipped": "size_cap"}` when the chat file is at its hard cap — and the turn is then
                # simply not in the transcript. For an AGENT pane the ledger consumer's sidecar rescues
                # it; a pane the consumer does not serve has no such path, and the refusal went
                # nowhere at all.
                #
                # IT IS NOT FIXED BY WRITING TO THAT SIDECAR. The queue is drained by `consume_panes`,
                # which is gated to CHAT_HISTORY_ARCHIVE_KINDS — a shell pane is not in that set, so a
                # queue written for one is never reaped: the turn would still be missing AND a file
                # would leak. So the refusal is REPORTED instead, on this response and in the log.
                #
                # HOW FAR THAT VISIBILITY ACTUALLY REACHES, measured rather than assumed — the sentence
                # here used to say "the response the caller already reads", which is true of the
                # response and false of the FIELD. This line is still the only writer. The operator
                # half is now CLOSED: `static/app.js`'s `sendNotice` turns this field into the status
                # the operator reads, and all three send callers consult it (the live composer, the
                # Talk composer, `answerPrompt`). `ok` still stays True below on purpose.
                #
                # THE INVENTORY THAT USED TO BE HERE WAS WRONG, and is worth keeping as the reason the
                # test that replaced it counts callers instead of naming them: it said the branches
                # were "at 1288 and 5704", which was `answerPrompt` and the Talk composer — it had
                # missed the live page's composer, the box the operator actually types into. The first
                # attempt at the fix then landed in ONE of the three and looked complete, because the
                # test asserted a substring against the whole file. `tests/test_item3_ui_half.py` now
                # SCANS app.js for this endpoint and executes every caller it finds, so a fourth one
                # fails the suite rather than inheriting the old behaviour silently.
                if isinstance(logged, dict) and logged.get("ok") and not logged.get("appended"):
                    reason = str(logged.get("skipped") or "refused")
                    # ONLY A LOSS BELONGS ON THIS ROW, and the guard was aimed at the wrong answer.
                    # Enumerated from `append_user_message` rather than assumed: it has five returns,
                    # and exactly TWO reach this branch (`ok` true, `appended` false) — `size_cap`
                    # (store.py:961) and `replayed_seq` (:982). `routed` is not one of them; it comes
                    # only from `append_assistant_message` (:1340), which this route never calls. So
                    # the excluded reason could not arrive and the arriving reason was not excluded.
                    # It is kept anyway: it costs nothing and is correct the day the user path gains a
                    # routing outcome. `replayed_seq` means THIS store already has the turn — its own
                    # comment at the return site is "The turn is already durable." Reporting it tells
                    # the operator a turn was refused when it is in the transcript, and queuing it
                    # writes a second copy into the overflow sidecar.
                    #
                    # `replayed_seq` is not an exotic path: it is the `source#seq` gate firing, which
                    # is the SAFE outcome of a race chat_history/ledger_consumer.py documents as
                    # allowed — the consumer processes sendbox events too, so a send whose synchronous
                    # write failed still gets repaired, and a route append interleaving with a consumer
                    # repair is recorded there as a known limit. The gate is what makes it safe. Item 3
                    # added a second reader of that answer and taught it to call the safe outcome a
                    # loss.
                    #
                    # `empty` (store.py) cannot reach here because it answers `ok: False`, which the
                    # condition above already excludes — true today, and one `ok` flip from not being.
                    if reason not in ("routed", "replayed_seq"):
                        from chat_history import ledger_consumer
                        # THE REAL PANE ROW, not one assembled here. `store._identity_key` keys on
                        # `pid` and `created_at`, so a hand-built dict resolves to a DIFFERENT session
                        # identity than the one the chat was registered under, and the queued turn
                        # would be refused at drain time as belonging to a chat that does not exist.
                        pane = _pane_row_for(pane_id) or {"pane_id": pane_id, "addr": addr}
                        rescued = ledger_consumer.queue_refused_turn(
                            pane, {"seq": event.get("seq"), "source": ingress.SENDBOX,
                                   "text": event["text"], "at": event.get("at")},
                            result.get("session_started_at"))
                        log.warning("/api/pane/%s/send: chat refused the turn (%s) — seq %s, "
                                    "queued=%s", addr, reason, event.get("seq"), rescued)
                        result.setdefault("chat_history_skipped", []).append(
                            {"seq": event.get("seq"), "reason": reason, "queued": rescued})
            except Exception as exc:  # never let chat-history logging break a send
                log.warning("/api/pane/%s/send chat-history log skipped (%s)", addr, exc)

    # FIFO, one at a time, on the SENDS lane (``_record_outcome_in_order``). The task is created
    # NOW — the moment this send's write returned to the loop — so outcomes keep the order the
    # old inline blocks ran in. Shielded: once the PTY write is committed, its verdict, binding
    # clock, chat append and the resume_work latch all happen even if this request is cancelled.
    import asyncio
    notify = None
    if resume_work and isinstance(result, dict) and result.get("ok") and result.get("sent"):
        def notify():
            actions.notify_prompt_submitted(pane_id, baseline_text)
    job = asyncio.get_running_loop().create_task(
        _record_outcome_in_order(_record_send_outcome, notify))
    _OUTCOME_TASKS.add(job)
    job.add_done_callback(_OUTCOME_TASKS.discard)
    await asyncio.shield(job)
    return JSONResponse(result, status_code=200 if result.get("ok") else 409)


@pane_actions_router.post("/api/pane/{addr}/close")
async def api_pane_close(addr: str, payload: dict = Body(default={})):
    """DESTRUCTIVE: close (kill) a live ptyd session (loopback only). Body: {pane_id?}.

    Delegates to ``actions.close_pane`` which gates on session-id existence and calls
    ptyd_client.kill(). ``pane_id`` may be given in the body or taken from the path
    ``addr``. 200 on close, 409 when refused/failed, 500 on a crash. The UI confirms first.
    """
    from observatory import actions  # actions.py is the allowlisted write surface

    try:
        pane_id = _str_field(payload, "pane_id")
    except _BadField as exc:
        return _bad_field(exc)
    if not pane_id:
        pane_id = (addr or "").strip()
    try:
        # A send whose PTY write already committed records its outcome first — the order the
        # inline outcome used to guarantee (see _await_pending_outcomes).
        await _await_pending_outcomes()
        # The close lifecycle performs bounded ledger/provider I/O around the kill; keep it off
        # FastAPI's event loop just like the verified send door.
        import asyncio
        result = await executors.run_send(actions.close_pane, pane_id)
    except Exception as exc:  # never crash the server on a close
        log.warning("/api/pane/%s/close crashed (%s)", addr, exc)
        return JSONResponse({"ok": False, "closed": False, "error": str(exc)}, status_code=500)
    return JSONResponse(result, status_code=200 if result.get("ok") else 409)


@pane_actions_router.post("/api/panes/close")
async def api_panes_close(payload: dict = Body(default={})):
    """DESTRUCTIVE BULK CLOSE (capacity card 2): close every pane in ``{"pane_ids": [...]}`` at once.

    ``actions.close_panes`` gives each pane exactly the single close's lifecycle — existence gate,
    ledger drain BEFORE the kill, final provider pass, provider retirement, recorder seal — with one identity gate,
    bounded parallel kills and ONE registry retirement write for the batch, and answers only once
    every pane is archived. 200 when every pane closed, 409 when any was refused or failed (the
    per-pane ``results`` say which), 400 on a malformed body, 500 on a crash."""
    from observatory import actions  # actions.py is the allowlisted write surface

    ids = payload.get("pane_ids") if isinstance(payload, dict) else None
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        return JSONResponse({"ok": False, "error": "pane_ids must be a list of strings"},
                            status_code=400)
    try:
        # Every send whose PTY write already committed records its outcome first (see
        # _await_pending_outcomes) — the order the single close route keeps.
        await _await_pending_outcomes()
        result = await executors.run_send(actions.close_panes, ids)
    except Exception as exc:  # never crash the server on a close
        log.warning("/api/panes/close crashed (%s)", exc)
        return JSONResponse({"ok": False, "closed": 0, "error": str(exc)}, status_code=500)
    if not result.get("requested"):
        return JSONResponse(result, status_code=400)
    return JSONResponse(result, status_code=200 if result.get("ok") else 409)


@pane_actions_router.post("/api/pane/{addr}/stop")
async def api_pane_stop(addr: str, payload: dict = Body(default={})):
    """SERVER-GATED stop (P2c): recompute PROCESSING server-side and send Esc/Ctrl-C atomically
    ONLY if the pane is still working — closes the client-side TOCTOU window for the DESTRUCTIVE
    Ctrl-C (the harmless Esc on the big STOP button stays fine client-gated). Body: {pane_id?,
    hard?}. Returns {ok, stopped, processing}: 200 on a clean decision (stopped or not-processing),
    409 on a refused/failed send, 500 on a crash."""
    from observatory import actions  # actions.py is the allowlisted write surface

    pane_id = (addr or "").strip()
    hard = False
    if isinstance(payload, dict):
        try:
            pane_id = _str_field(payload, "pane_id", pane_id)
        except _BadField as exc:
            return _bad_field(exc)
        hard = bool(payload.get("hard", False))
    try:
        # Off the event loop, like /send and /close: stop_pane chains up to three blocking ptyd
        # calls (list, snapshot, input), and inline they froze every other request meanwhile.
        import asyncio
        result = await executors.run_send(actions.stop_pane, pane_id, hard=hard)
    except Exception as exc:  # never crash the server on a stop
        log.warning("/api/pane/%s/stop crashed (%s)", addr, exc)
        return JSONResponse({"ok": False, "stopped": False, "error": str(exc)}, status_code=500)
    return JSONResponse(result, status_code=200 if result.get("ok") else 409)


@pane_actions_router.post("/api/terminal/new")
async def api_terminal_new(payload: dict = Body(default={})):
    """Phase-2 step 5: open a NEW agent pane (claude/codex) via the configured
    ptyd (loopback only). Body: {agent: "claude"|"codex"}. The new
    pane shows up on the board on the next poll. Runs ONLY that one tool — no
    arbitrary command — and never registers it into a pair session.
    """
    from observatory import actions  # actions.py is the allowlisted action surface

    agent = "claude"
    split = "window"   # default: open a NEW window (own number, e.g. shared:2) — not a
                       # split of the active window (which yields shared:1.2, 1.3, …)
    if isinstance(payload, dict):
        try:
            agent = _str_field(payload, "agent", "claude").lower()
            split = _str_field(payload, "split", "window").lower()
        except _BadField as exc:
            return _bad_field(exc)
    try:
        import asyncio
        result = await executors.run_send(actions.spawn_agent_pane, agent, split=split)   # blocking ptyd spawn
    except Exception as exc:  # never crash the server on a spawn
        log.warning("/api/terminal/new crashed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


@pane_actions_router.get("/api/local_agent/models")
async def api_local_agent_models():
    """List the LOCAL-LLM claude variants the operator can spawn (HoloChat).

    Returns ``{ok, models:[{model, label}]}`` from ``config.LOCAL_AGENT_VARIANTS`` — the
    label is the LOCAL MODEL NAME shown in the UI. Read-only; no spawn.
    """
    models = [
        {"model": k, "label": str(v.get("label", k))}
        for k, v in config.LOCAL_AGENT_VARIANTS.items()
    ]
    return JSONResponse({"ok": True, "models": models}, status_code=200)


@pane_actions_router.post("/api/local_agent/new")
async def api_local_agent_new(payload: dict = Body(default={})):
    """Spawn the LOCAL-LLM agent for a preset model variant (HoloChat / experimental).

    Body: ``{model: "gemma4-12b-it"}`` — a KEY from ``config.LOCAL_AGENT_VARIANTS`` only (the UI
    still sends only an allowlisted key, never argv/env). The local-LLM agent path is now the
    clean-provenance **wavefront** soldier (``actions.spawn_wavefront_pane``): OUR OWN agent loop talking
    DIRECTLY to llama-server (config.WAVEFRONT_MODEL_BASE_URL, :8090) — NO ANTHROPIC_* env, no LiteLLM
    hop, no ``claude`` binary. The pane is labelled by the variant's MODEL NAME (never "claude").
    The local server must already be running. OPT-IN only — NOT a crew runtime, never a crew
    default. 200 on spawn, 400 on a bad model key, 500 on a crash.

    (``spawn_local_agent`` remains defined in actions.py for reversibility; not called here.)
    """
    from observatory import config  # the allowlist of spawnable local model variants
    from observatory import actions  # actions.py is the allowlisted action surface

    model = ""
    if isinstance(payload, dict):
        try:
            model = _str_field(payload, "model").lower()
        except _BadField as exc:
            return _bad_field(exc)
    # Keep the SAME allowlist gate the legacy claude path enforced: only a known variant key may
    # spawn, and the pane label is that variant's model NAME (resolved server-side, never client).
    variant = config.LOCAL_AGENT_VARIANTS.get(model)
    if not variant:
        allowed = "|".join(sorted(config.LOCAL_AGENT_VARIANTS)) or "(none)"
        return JSONResponse(
            {"ok": False, "error": f"local model must be one of {allowed}, got {model!r}"},
            status_code=400,
        )
    try:
        # REWIRED (Holo Army Swap): wavefront soldier labelled by the variant's model name.
        result = actions.spawn_wavefront_pane(str(variant.get("label", model)))
    except Exception as exc:  # never crash the server on a spawn
        log.warning("/api/local_agent/new crashed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


@pane_actions_router.post("/api/local_agent/lab")
async def api_local_agent_lab():
    """Spawn the LOCAL-LLM agent bound to the model the LLM Lab currently has LOADED.

    This is the route the "+ Local LLM" spawn button hits. The local-LLM agent path is now
    the clean-provenance **wavefront** soldier (``actions.spawn_wavefront_pane``): OUR OWN agent loop
    talking DIRECTLY to llama-server's OpenAI-compatible endpoint (config.WAVEFRONT_MODEL_BASE_URL,
    :8090) — NO ANTHROPIC_* env, no LiteLLM :4000 hop, no ``claude`` binary. The pane is
    labelled by the loaded MODEL NAME (never "wavefront"/"claude").

    No request body: the model is resolved SERVER-SIDE from the lab (the browser never sends a
    model name or env), so this stays inside the fixed-argv / no-client-command security model.
    409 if the lab has no model loaded/ready; 200 on spawn; 400 if the spawn itself fails (e.g.
    ptyd unavailable); 500 on a crash. The local server (llama-server :8090) must be up.

    (The legacy claude-harness spawners ``spawn_local_agent`` / ``spawn_local_lab_agent`` remain
    defined in actions.py for reversibility; this caller no longer invokes them.)
    """
    from observatory import actions  # actions.py is the allowlisted action surface

    model_id = None
    try:
        from llm_lab import server_ctl as _lab_ctl
        from llm_lab.router import _cfg as _lab_cfg
        model_id = _lab_ctl.loaded_model_id(_lab_cfg)
    except Exception as exc:  # lab not mounted / import issue -> treat as no model
        log.warning("/api/local_agent/lab: lab status unavailable (%s)", exc)
    if not model_id:
        return JSONResponse(
            {"ok": False, "error": "No model is loaded in the Lab — start one on the LAB page first."},
            status_code=409,
        )
    try:
        # REWIRED (Holo Army Swap): the local-LLM path is now the wavefront soldier, labelled by the
        # loaded model name, talking straight to :8090 (no ANTHROPIC_*, no LiteLLM, no claude).
        result = actions.spawn_wavefront_pane(model_id)
    except Exception as exc:  # never crash the server on a spawn
        log.warning("/api/local_agent/lab crashed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)


@pane_actions_router.post("/api/shell/open_paste")
async def api_shell_open_paste(payload: dict = Body(default={})):
    """P1c: open a terminal and type a server-approved preset command into it (loopback only).

    Body: ``{preset: "install_ffmpeg_apt"}``. The browser sends ONLY a preset KEY — never command
    text. ``actions.open_paste`` resolves the key to a FIXED server-side command, re-checks it
    against a blocked-token list, opens a shell pane, and types the command WITHOUT Enter
    (the human reviews + runs it). 200 on open, 400 on a bad/unknown preset, 500 on a crash.
    """
    from observatory import actions  # actions.py is the allowlisted write surface

    preset = ""
    if isinstance(payload, dict):
        preset = (payload.get("preset") or "").strip()
    try:
        result = actions.open_paste(preset)
    except Exception as exc:  # never crash the server on a spawn
        log.warning("/api/shell/open_paste crashed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)
