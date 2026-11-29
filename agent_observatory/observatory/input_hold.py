"""input_hold — hold terminal keystrokes for one pane while a guarded message is checked and placed.

A guarded Station/talk send is a draft precheck, then two PTY writes: the message, a short settle,
then the Enter that submits it. A key typed into the same pane's live terminal anywhere inside
that window lands in the SAME line editor, and the submitted line is then half the operator's
keystrokes and half the message — recorded by ptyd as ``mixed`` and, correctly, never quoted as
anyone's turn (the HologramChat incident of 2026-10-24: ``it says error idk whyHello?``).

ptyd is the true shared owner (``line_guard`` on its input route checks the line under the lock
every writer takes), but an older running ptyd ignores that field. This module closes the same
window for the door this server owns, the ``/ws/{sid}`` terminal relay:

  * a relay keystroke AND every other write this server makes to the pane (actions) are
    bracketed by ``begin_key`` / ``end_key`` from admission until delivery: they wait while a
    hold is active, and a hold that starts later drains them first (or is invalid);
  * ``hold`` is taken BEFORE the route's draft precheck and returns a ``Hold`` TOKEN. It waits
    for keystrokes already in flight and for another send's hold; if either does not clear in
    time the token is NOT valid and the send must not proceed.

Holds are bounded (``MAX_HOLD_S``) so a stuck send can never freeze a terminal — and a bounded
hold is only safe because ownership is CHECKED: once a hold expires, waiting keystrokes go
through, and ``owns`` turns false, so the send that held it must refuse (before writing) or
withhold its Enter. Nothing typed is dropped: held keystrokes are forwarded in order.
"""
from __future__ import annotations

import threading
import time

#: The longest a keystroke is held (precheck + message write + settle + Enter fit well inside).
MAX_HOLD_S = 3.0
#: How long ``hold`` waits for keystrokes already being forwarded.
INFLIGHT_WAIT_S = 1.0

_cond = threading.Condition()
_holds: dict = {}          # pane -> Hold currently owning the pane
_inflight: dict = {}       # pane -> keystrokes between begin_key and end_key


class Hold:
    """One guarded send's claim on a pane's terminal input."""

    __slots__ = ("pane", "started", "valid", "reason", "released")

    def __init__(self, pane: str):
        self.pane = pane
        self.started = time.monotonic()
        self.valid = True
        self.reason = ""
        self.released = False

    def expired(self) -> bool:
        return time.monotonic() - self.started > MAX_HOLD_S


def _active(pane: str):
    cur = _holds.get(pane)
    if cur is None:
        return None
    if cur.released or cur.expired():
        _holds.pop(pane, None)
        _cond.notify_all()
        return None
    return cur


def hold(pane_id: str) -> Hold:
    """Claim ``pane_id``'s terminal input. The returned token may be INVALID (``valid`` False,
    ``reason`` says why) when another send still holds the pane or keystrokes already in flight
    did not finish in time — the caller must then refuse without writing."""
    pane = str(pane_id)
    h = Hold(pane)
    deadline = time.monotonic() + MAX_HOLD_S
    with _cond:
        while _active(pane) is not None and time.monotonic() < deadline:
            _cond.wait(0.05)
        if _active(pane) is not None:
            h.valid, h.reason = False, "another message is being placed in this terminal"
            return h
        h.started = time.monotonic()
        _holds[pane] = h
        end = time.monotonic() + INFLIGHT_WAIT_S
        while _inflight.get(pane, 0) > 0 and time.monotonic() < end:
            _cond.wait(0.02)
        if _inflight.get(pane, 0) > 0:
            h.valid, h.reason = False, ("other input (terminal typing or another command) was "
                                        "still being written to this terminal")
            h.released = True
            _holds.pop(pane, None)
            _cond.notify_all()
    return h


def owns(pane_id: str, h) -> bool:
    """True only while ``h`` is a valid, unexpired, unreleased hold that still owns the pane."""
    if h is None or not getattr(h, "valid", False):
        return False
    with _cond:
        return _active(str(pane_id)) is h


def release(pane_id: str, h) -> None:
    if h is None:
        return
    pane = str(pane_id)
    with _cond:
        h.released = True
        if _holds.get(pane) is h:
            _holds.pop(pane, None)
        _cond.notify_all()


def is_held(pane_id: str) -> bool:
    with _cond:
        return _active(str(pane_id)) is not None


def begin_key(pane_id: str, timeout: float = MAX_HOLD_S) -> bool:
    """A relay keystroke is about to be mirrored and forwarded: wait while held (bounded), then
    count it in flight. Always pair with ``end_key``. True if it waited for no hold."""
    pane = str(pane_id)
    deadline = time.monotonic() + max(0.0, timeout)
    waited = False
    with _cond:
        while _active(pane) is not None and time.monotonic() < deadline:
            waited = True
            _cond.wait(0.02)
        _inflight[pane] = _inflight.get(pane, 0) + 1
    return not waited


def end_key(pane_id: str) -> None:
    pane = str(pane_id)
    with _cond:
        n = _inflight.get(pane, 0) - 1
        if n > 0:
            _inflight[pane] = n
        else:
            _inflight.pop(pane, None)
        _cond.notify_all()


def wait_released(pane_id: str, timeout: float = MAX_HOLD_S) -> bool:
    """Block until the pane's hold is released (or ``timeout``); True if released."""
    pane = str(pane_id)
    deadline = time.monotonic() + max(0.0, timeout)
    with _cond:
        while _active(pane) is not None:
            if time.monotonic() >= deadline:
                return False
            _cond.wait(0.02)
    return True
