"""The ONE gated write — the only place the engine types into a terminal. Isolated in a tiny module so
the single dangerous capability is trivially auditable.

Two hard guarantees enforced HERE, regardless of what a decision says:
  * the word MUST be in ``allowed_words`` (the allowlist boundary) — else refuse;
  * ``dry_run`` NEVER types (observe-only mode) — it logs and returns sent=False.
The submit always uses ``enter=True`` (sends ``\\r`` + fires the prompt hook); a trailing ``\\n`` in
text is LF and would NOT submit, so the word is passed clean.

``press_key`` is the second, narrower write: ONE key, no text. It exists because Claude Code parks a
blocking choice panel over its own session-limit banner and nothing but a keystroke clears it (see
``cli_quirks``). It carries its own one-entry allowlist — an engine keypress can only ever be Enter —
and honours ``dry_run`` identically.

THE POP-UP GUARD (2026-11-12): both writes go through ``observatory.actions.send_to_pane_by_id`` as
AUTOMATED input, and that funnel reads the screen against the pop-up catalogue (``common.popups``)
first. A word is never typed into a pop-up; Enter goes into one only when the catalogue knows it and
its cursor already sits on the catalogue's safe answer (Claude's "Stop and wait for limit to reset",
Kimi's "Compact and continue") — which is exactly what ``cli_quirks.dismiss_key`` asks for. A refusal
comes back as ``reason="popup_guard"`` with the screen in ``popup``; nothing was written.

WAS IT DELIVERED? (card 2026-11-28) After a word is sent, the SAME read-only check the train and the
Crew Deck driver use (``observatory.actions.confirm_delivery``) says ``DELIVERED`` or ``NOT
DELIVERED: <why>`` — in ``obs.log`` and the pop-up log (system ``loop``), and in the result as
``delivery``. It presses nothing: no second Enter, no retype.

TYPED ONCE (audit reworks #6, #7). A word whose body went in and was not shown taken — its Enter
refused (a pop-up, a screen that could not be read), its Enter failed in ptyd, or its Enter went
in and the CLI left the text in its box — is NOT DELIVERED with that reason (never "nothing was
sent"), and the pane is UNRESOLVED: no later tick types a word into it until a screen read shows
its live input box READY (the CLI took it, a person cleared or submitted it) or a person's input
reaches the pane. A pane whose box holds any machine text still pending
(``actions.pending_machine_text`` — another engine's turn line too) gets nothing typed either. The
copy in the box is never doubled.

NO RAW SCREEN LEAVES HERE: the result rides into ``incidents.jsonl``, so it carries the verdict
line and the pop-up's redacted excerpt only — the capture itself is saved, redacted, by the pop-up
log.

FINISHING ITS OWN WORD (card send-gate-finish-the-train-s-own-send). A word whose Enter the GATE
refused — the screen could not be read, or the guard did not count the box's text as the
machine's — is finished on a later tick by the ONE shared helper every engine uses
(``observatory.actions.finish_own_send``): at most every ``actions.FINISH_EVERY_S``, and only when
the screen reads, no pop-up shows and the box holds exactly that word, it presses Enter ONCE and
checks the CLI took it. A word whose Enter went in is never pressed again; nothing else is typed.
"""
from __future__ import annotations

import logging
import time
from typing import Optional, Sequence

log = logging.getLogger(__name__)

# The complete set of keys the ENGINE may press. Not the observatory's key allowlist (which serves a
# human clicking in the UI and includes Escape/arrows/ctrl-c) — the engine's own, deliberately one
# entry wide. Widening this is a decision about what the engine may do unattended, so it must be made
# here and justified, never inherited from the UI's list.
ENGINE_KEYS = ("enter",)


def send_word(pane_id: str, word: str, allowed_words: Sequence[str], *, dry_run: bool = False) -> dict:
    """Type ``word`` into a pane via the gated observatory action. Returns ``{ok, sent, reason}``.

    ``ok`` = the request was well-formed/allowed; ``sent`` = bytes were actually delivered (False in
    dry_run or on a delivery failure).
    """
    if word not in set(allowed_words):
        log.warning("loop_engine: REFUSED non-allowlisted word %r for %s", word, pane_id)
        return {"ok": False, "sent": False, "reason": "not_allowlisted"}
    if dry_run:
        log.info("loop_engine[dry_run]: would send %r to %s", word, pane_id)
        return {"ok": True, "sent": False, "reason": "dry_run"}
    try:
        from observatory import actions  # lazy: pure core must not import observatory
        _bind(pane_id)
        # the screen BEFORE the word (and the pane's CLI): a delivery counts only on NEW evidence
        before = (actions.delivery_before(pane_id)
                  if getattr(actions, "delivery_before", None) else None)
        held = (_unresolved_hold(actions, pane_id, before or {})
                or _pending(actions, pane_id, (before or {}).get("screen")))
        if held:
            return held                  # the earlier word is still in the box: never typed again
        t0 = time.time()
        res = actions.send_to_pane_by_id(pane_id, text=word, enter=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("loop_engine: send failed for %s (%s)", pane_id, exc)
        return {"ok": False, "sent": False, "reason": f"error:{exc}"}
    if isinstance(res, dict) and res.get("popup"):
        log.warning("loop_engine: POP-UP GUARD refused %r for %s: %s", word, pane_id,
                    _redact(res.get("error")))
        popup = res.get("popup")
        if not res.get("sent"):
            return {"ok": False, "sent": False, "reason": "popup_guard", "popup": popup}
        # the word WENT IN and its Enter was refused: NOT DELIVERED, with the actual reason
        unread = (popup or {}).get("state") == "unreadable"
        delivery = _report(actions, pane_id, word,
                           state="unread" if unread else "popup",
                           why=(f"the word was typed but its Enter was refused — "
                                f"{res.get('error') or 'the pop-up guard stopped it'}"),
                           runtime=(before or {}).get("runtime") or "")
        finishable = getattr(actions, "finishable_refusal", lambda _r: "")(res)
        _unresolved[pane_id] = {"at": t0, "word": word, "finish": bool(finishable),
                                "runtime": (before or {}).get("runtime") or "", "looked": t0}
        return {"ok": False, "sent": True, "reason": "not_delivered", "popup": popup,
                "delivery": delivery}
    ok = bool(res) if not isinstance(res, dict) else bool(res.get("ok", True))
    if not ok and isinstance(res, dict) and res.get("sent"):
        # the body went in and a later write of the send failed in ptyd (its Enter): NOT
        # DELIVERED with the actual reason, in obs.log and the pop-up log (audit rework #7)
        delivery = _report(actions, pane_id, word, state="refused",
                           why=(f"the word was typed but the rest of the send failed — "
                                f"{res.get('error') or 'the write failed'}"),
                           runtime=(before or {}).get("runtime") or "")
        _unresolved[pane_id] = {"at": t0}
        return {"ok": False, "sent": True, "reason": "not_delivered", "delivery": delivery}
    out = {"ok": ok, "sent": ok, "reason": "sent" if ok else "send_rejected"}
    if ok and isinstance(res, dict) and res.get("sent"):     # the funnel says the word went in
        delivery = _delivery(actions, pane_id, word, before)
        if delivery is not None:
            out["delivery"] = _without_screen(delivery)
            if not delivery.get("delivered"):
                # NOT DELIVERED is a failed send (audit rework #1): the runner does NOT advance on
                # it — and the pane is UNRESOLVED: nothing is typed into it again until its box is
                # seen clear or a person steps in (rework #7: an Enter that crossed the PTY but
                # left the text in the box was typed over on the next tick)
                out.update(ok=False, reason="not_delivered")
                _unresolved[pane_id] = {"at": t0}
    return out


#: pane -> the pending text already said for it (one line per pending word, never per tick)
_said_pending: dict = {}
#: pane -> ``{"at": wall time of the send, "said": bool}`` — a word this engine typed there that
#: was NOT DELIVERED (audit rework #7). Nothing more is typed into the pane until a screen read
#: shows its live input box READY or a person's input reaches it after ``at``.
_unresolved: dict = {}


def _unresolved_hold(actions, pane_id: str, before: dict) -> Optional[dict]:
    """The refusal for a pane this engine left UNRESOLVED (``None`` = type away — and the mark is
    gone once its box is seen clear or a person stepped in)."""
    rec = _unresolved.get(pane_id)
    if rec is None:
        return None
    finished = _finish(actions, pane_id, rec)
    if finished is not None:
        return finished
    screen = before.get("screen")
    box = None
    if screen is not None:
        try:
            from common import popups
            box = popups.live_input_box(screen, before.get("runtime") or "")
        except Exception:  # noqa: BLE001 — a box nobody can read is not a clear one
            box = None
    person = getattr(actions, "person_input_since", None)
    if (box is not None and box.ready) or (person is not None and person(pane_id, rec["at"])):
        _unresolved.pop(pane_id, None)
        return None
    why = ("the word typed earlier was NOT DELIVERED and the pane has not cleared since (its "
           "input box still holds text, or could not be read) — not typed again until the box "
           "is clear or a person steps in")
    if not rec.get("said"):
        rec["said"] = True
        log.warning("loop_engine: NOT DELIVERED: %s (%s)", why, pane_id)
    return {"ok": False, "sent": False, "reason": "not_delivered", "pending": True,
            "delivery": {"delivered": False, "state": "pending", "why": why,
                         "line": f"NOT DELIVERED: {why}", "proven": False}}


def _finish(actions, pane_id: str, rec: dict) -> Optional[dict]:
    """FINISH the engine's own word left in the box (the shared ``actions.finish_own_send``) when
    its Enter was refused by the gate and is due another look: ``None`` — nothing pressed (the
    pane stays unresolved); a result — the Enter went in ONCE: DELIVERED resolves the pane (the
    tick's own word is not typed on top of it), NOT DELIVERED keeps it unresolved for good."""
    finish = getattr(actions, "finish_own_send", None)
    if finish is None or not rec.get("finish") or rec.get("spent"):
        return None
    every = float(getattr(actions, "FINISH_EVERY_S", 20.0))
    now = time.time()
    if now - float(rec.get("looked") or 0.0) < every:
        return None
    rec["looked"] = now
    try:
        res = finish(pane_id, text=rec.get("word") or None, runtime=rec.get("runtime") or "",
                     kind="message", by="the loop engine")
    except Exception as exc:  # noqa: BLE001 — a failed look presses nothing
        log.warning("loop_engine: finishing its own word in %s failed (%s)", pane_id, exc)
        return None
    if not res.get("pressed"):
        return None
    rec["spent"] = True                       # pressed once: never again for this word
    delivery = _without_screen(res.get("delivery") or {})
    if not res.get("delivered"):
        log.warning("loop_engine: pressed Enter once on its own word in %s — %s; not pressed "
                    "again", pane_id, _redact(res.get("line")))
        return {"ok": False, "sent": False, "reason": "not_delivered", "pending": True,
                "delivery": delivery}
    _unresolved.pop(pane_id, None)
    log.info("loop_engine: pressed Enter for its own word in %s: the box held only that word, no "
             "pop-up — DELIVERED", pane_id)
    return {"ok": True, "sent": True, "reason": "finished", "delivery": delivery}


def _pending(actions, pane_id: str, screen) -> Optional[dict]:
    """The refusal for a pane whose box still holds a word the machine typed and never submitted
    (``None`` = type away). The screen just read first ends the record if the live box is ready
    again (the CLI took it, a person cleared it) — a word is withheld only while it is there."""
    pending_of = getattr(actions, "pending_machine_text", None)
    if pending_of is None:
        return None
    if screen is not None and getattr(actions, "note_input_seen", None):
        actions.note_input_seen(pane_id, screen, by="the loop engine")
    text = pending_of(pane_id)
    if not text:
        _said_pending.pop(pane_id, None)
        return None
    why = ("the word typed earlier is still in the input box (its Enter never landed) — "
           "not typed again")
    if _said_pending.get(pane_id) != text:
        _said_pending[pane_id] = text
        log.warning("loop_engine: NOT DELIVERED: %s (%s)", why, pane_id)
    return {"ok": False, "sent": False, "reason": "not_delivered", "pending": True,
            "delivery": {"delivered": False, "state": "pending", "why": why,
                         "line": f"NOT DELIVERED: {why}", "proven": False}}


def _report(actions, pane_id: str, word: str, *, state: str, why: str, runtime: str) -> dict:
    """The NOT DELIVERED of a word whose Enter was refused — through the funnel's one vocabulary
    (``obs.log`` + the pop-up log) when it has one; the result never carries a screen."""
    report = getattr(actions, "report_delivery", None)
    if report is None:
        return {"delivered": False, "state": state, "why": _redact(why),
                "line": f"NOT DELIVERED: {_redact(why)}", "proven": False}
    try:
        return _without_screen(report(pane_id, word, state=state, why=_redact(why),
                                      kind="message", runtime=runtime))
    except Exception as exc:  # noqa: BLE001 — saying it is never worth a failed tick
        log.warning("loop_engine: delivery report failed for %s (%s)", pane_id, exc)
        return {"delivered": False, "state": state, "why": _redact(why),
                "line": f"NOT DELIVERED: {_redact(why)}", "proven": False}


def _without_screen(delivery: dict) -> dict:
    """A delivery verdict as the result carries it: no capture (it goes to ``incidents.jsonl``;
    the pop-up log already saved the screen, redacted)."""
    return {k: v for k, v in dict(delivery or {}).items() if k != "screen"}


def _redact(text) -> str:
    try:
        from common.redact import redact
        return redact(str(text or ""))
    except Exception:  # noqa: BLE001
        return ""


def _bind(pane_id: str) -> None:
    """The pop-up log's context for a pane the loop engine writes to (a pane another engine
    already bound keeps its own)."""
    try:
        from common import popup_log
        popup_log.install()
        if not popup_log.context(pane_id):
            popup_log.bind(pane_id, system="loop", role="loop engine")
    except Exception:  # noqa: BLE001 — a log binding is never worth a failed write
        pass


def _delivery(actions, pane_id: str, word: str, before=None):
    """The shared, read-only delivery check (``None`` where the funnel has none), judged against
    the screen read before the word (``before`` — ``{"screen", "runtime"}``)."""
    check = getattr(actions, "confirm_delivery", None)
    if check is None:
        return None
    before = before or {}
    try:
        return check(pane_id, word, kind="message", runtime=before.get("runtime") or "",
                     before=before.get("screen"))
    except Exception as exc:  # noqa: BLE001 — a check that cannot run proves nothing
        log.warning("loop_engine: delivery check failed for %s (%s)", pane_id, exc)
        return None


def press_key(pane_id: str, key: str, *, dry_run: bool = False) -> dict:
    """Press ONE key in a pane via the gated observatory action. Returns ``{ok, sent, reason}``.

    No text is typed and no word is involved, so the continue-word allowlist does not apply here —
    :data:`ENGINE_KEYS` is this write's own boundary.
    """
    k = str(key or "").strip().lower()
    if k not in ENGINE_KEYS:
        log.warning("loop_engine: REFUSED non-allowlisted key %r for %s", key, pane_id)
        return {"ok": False, "sent": False, "reason": "key_not_allowlisted"}
    if dry_run:
        log.info("loop_engine[dry_run]: would press %r in %s", k, pane_id)
        return {"ok": True, "sent": False, "reason": "dry_run"}
    try:
        from observatory import actions  # lazy: pure core must not import observatory
        _bind(pane_id)
        res = actions.send_to_pane_by_id(pane_id, key=k)
    except Exception as exc:  # noqa: BLE001
        log.warning("loop_engine: keypress failed for %s (%s)", pane_id, exc)
        return {"ok": False, "sent": False, "reason": f"error:{exc}"}
    if isinstance(res, dict) and res.get("popup"):
        log.warning("loop_engine: POP-UP GUARD refused key %r for %s: %s", k, pane_id, res.get("error"))
        return {"ok": False, "sent": False, "reason": "popup_guard", "popup": res.get("popup")}
    ok = bool(res) if not isinstance(res, dict) else bool(res.get("ok", True))
    return {"ok": ok, "sent": ok, "reason": "pressed" if ok else "key_rejected"}
