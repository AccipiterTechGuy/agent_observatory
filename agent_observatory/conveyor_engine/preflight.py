"""preflight.py — the PANEL CHECK a departure runs BEFORE it spawns a single role pane.

WHY (live incident, train run 2026-07-14_0004). Codex 0.144.3 booted a freshly spawned train
AUDITOR pane straight into a full-screen update menu::

    ✨ Update available!  0.144.3 -> 0.144.4
    › 1. Update now (runs `npm install -g @openai/codex`)
      2. Skip
      3. Skip until next version
    Press enter to continue

The boot driver's Enter accepted it (the cursor already sat on "Update now"): codex ran
``npm install -g @openai/codex``, printed "Please restart Codex", and EXITED. The pane died
mid-run, the briefing was typed into the updater screen, and the run was lost. Codex is the only
CLI we spawn that BLOCKS boot on such a menu (claude/opencode update in the background).

The operator's ``~/.codex/config.toml`` now carries ``check_for_update_on_startup = false``, so a
LIVE role pane can never see that menu again — that is the safety belt, and this module never
touches it. But an off-switch alone lets codex go stale forever. We WANT the updates; we want them
absorbed at a SAFE MOMENT — which is exactly what this is: before a departure spawns any role pane,
ONE scratch codex pane is spawned with the update check re-enabled FOR THAT PANE ONLY
(``codex -c check_for_update_on_startup=true``), and whatever it shows is dealt with there, where
nothing is at stake.

THE THREE OUTCOMES (positive detection only — see the rule below):

* **update menu detected** → Enter (accept "Update now") → wait, bounded, for codex's own
  ``🎉 Update ran successfully!`` → close the pane → spawn ONE fresh scratch codex and require a
  clean input prompt. Codex asks for a restart after updating, so THE RE-SPAWN IS THE RESTART
  PROOF: a clean prompt on the new binary is what "the update was absorbed" means. PASS.
* **clean input prompt** → close. PASS in seconds. The common case, and the one a train sees on
  virtually every departure.
* **anything else** (an unrecognized menu, a crash, no prompt, a timeout) → the departure is
  REFUSED, loudly, naming what the screen actually showed. The card stays 🚉 ON RAILS and NOTHING
  is written to the board.

⚠ THE RULE THIS MODULE EXISTS TO ENFORCE — **NEVER SEND A KEYSTROKE TO A SCREEN WE DID NOT
POSITIVELY RECOGNIZE.** A blind Enter into an unknown screen is precisely what killed run 0004.
Every Enter here is gated on a positive match, and the accept path additionally verifies the
CURSOR IS ON the "1. Update now" row before it presses anything. An unknown screen is never
answered — it is reported and the departure is refused. A FALSE NEGATIVE (we fail to recognize a
real menu) costs a refused departure the operator can re-run; a FALSE POSITIVE (we Enter on a
screen we misread) costs a run. The detectors are therefore deliberately STRICT.

✈ THE PTYD CHECK (every card, before any runtime check): every role pane is a ptyd session, so a
departure with ptyd down or full cannot spawn one — see :func:`ptyd_check`. It reads ptyd's own
``/health`` and spawns nothing.

⚖ SEPARATION CONTRACT: no new pane machinery. The scratch pane is spawned / read / closed through
the SAME :class:`conveyor_engine.panes.LiveTransport` the departure itself uses, in the same
scratch-pane shape :mod:`conveyor_engine.calibration` already probes CLIs with (its stable tmp cwd,
its trust-menu dismisser — reused, not re-typed, so the trust wordings have ONE home). The
per-runtime seam is :data:`_PREFLIGHTS`: another CLI's pre-flight is a new entry in that table and
NOTHING else — the departure path never learns a second runtime's name.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Mapping, Optional

from common import popup_log, popups

from . import calibration, panes

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- bounds
# Every wait is BOUNDED: a pre-flight that hangs is a train that never departs, so a timeout is
# always a FAILED pre-flight (a loud refusal the operator can act on), never a hang.
_SCREEN_LINES = 320            # tail we read: the WHOLE pane. Train panes are spawned 300x300, and
                               # codex 0.159.3 draws its banner card at the TOP and the input row +
                               # footer at the BOTTOM (row ~299) with blank rows between — a 60-line
                               # tail held only the footer and every departure was refused
                               # (run 2026-10-01_0003). awaiting_choice() scans everything read, so
                               # reading more can only find MORE reasons to refuse, never fewer.
_POLL_S = 1.5                  # between screen reads
_BOOT_MAX_S = 90.0             # menu or prompt must render within this of the spawn
_UPDATE_MAX_S = 300.0          # `npm install -g @openai/codex` — generous; a slow registry is normal
_RESPAWN_MAX_S = 90.0          # the post-update restart proof must come up clean within this
#: A clean prompt must HOLD for this many consecutive polls before it counts. Codex renders its
#: update menu BEFORE its main UI (the run-0004 capture starts with the menu at byte 0), so a boot
#: card on screen already means no menu is coming — the hold is cheap insurance against calling a
#: half-painted boot screen "clean" and departing into a menu that was one frame away.
_CLEAN_HOLD_POLLS = 2
_MAX_TRUST_DISMISSALS = 2      # a trust menu answered twice and still there is not a trust menu

#: The pane-local override. The ONLY place the update check is re-enabled — the operator's global
#: ``check_for_update_on_startup = false`` is never read, written, or relied upon by this module.
CODEX_UPDATE_CHECK_ARGS = ["-c", "check_for_update_on_startup=true"]


# --------------------------------------------------------------------- screen detectors
def _flat(screen: str) -> str:
    """Whitespace-STRIPPED, lower-cased screen text — the form the detectors match on.

    Load-bearing, not a convenience. The same codex menu reaches us in two different shapes:

    * live, via ``holo_terminal.capture`` → ptyd's pyte render → a laid-out screen with the rows on
      their own lines (``  2. Skip``);
    * in the golden fixture (``pane_logs/closed/c606afaf9776.log``, the REAL run-0004 pane) → an
      ANSI-STRIPPED history, where the escape sequences that DID the layout are gone and the words
      have collapsed together (``2.Skip3.Skipuntilnextversion``).

    Flattening away ALL whitespace makes one set of markers match BOTH, so the detector the unit
    test pins against the real captured pane is byte-for-byte the detector that runs live. (The
    same trick the departure's own echo-check uses — ``panes._send_line._landed``.) The function
    itself now lives in the pop-up catalogue, :func:`common.popups.flat` — the catalogue's phrases
    are matched in exactly this form.
    """
    return popups.flat(screen)


#: The menu's STRUCTURE, as it appeared in the run-0004 capture: the banner, the numbered rows, and
#: the affirmative's exact wording. ALL must be present — one stray "update available" in an agent's
#: own output must never be mistaken for the boot menu.
#: ONE HOME since 2026-11-12: the catalogue entry ``codex-update-menu`` (:mod:`common.popups`).
_CODEX_UPDATE_ENTRY = popups.entry("codex-update-menu")
_CODEX_MENU_MARKERS = tuple(popups.flat(m) for m in _CODEX_UPDATE_ENTRY.match)
#: The cursor glyph SITTING ON the "1. Update now" row — codex renders ``› 1. Update now``. Checked
#: separately, and required before we press Enter: the whole accept path is "the cursor is already
#: where we want it, so Enter is safe". If it is anywhere else, we do not press — we refuse.
#: (``›`` is U+203A; ``>``/``❯`` accepted too — the same glyph set ``panes._CODEX_CURSOR`` uses.)
_CODEX_UPDATE_NOW_CURSOR = tuple(f"{g}1.{popups.flat(_CODEX_UPDATE_ENTRY.answer)}" for g in "›>❯")
#: Codex's OWN confirmation that the install finished: "🎉 Update ran successfully! Please restart
#: Codex." We wait for THIS, never for a timer — an npm install has no predictable duration.
_CODEX_UPDATE_OK = "updateransuccessfully"
#: A booted codex at its input prompt, from its own banner card (pinned live on 0.142.5 AND 0.144.4,
#: so these three survive a version bump; the input row's ghost placeholder rotates and is NOT used):
#:     ╭──────────────────────────────────────────╮
#:     │ >_ OpenAI Codex (v0.144.4)               │
#:     │ model:       gpt-5.6-sol high   /model to change │
#:     │ permissions: YOLO mode                   │
#:     ╰──────────────────────────────────────────╯
_CODEX_PROMPT_MARKERS = ("openaicodex", "/modeltochange", "permissions:")
#: codex 0.159.2 (2026-10-01) dropped the banner's "/model to change" hint: the model now sits in a
#: footer status line ("GPT-6-Sol xhigh · ? for shortcuts · ⚠ 1 warning · f2 to view"). The banner
#: card ("OpenAI Codex", "permissions:") is unchanged, so the marker set is the same minus that hint,
#: plus the footer's own "?forshortcuts" as the proof the input row rendered. awaiting_choice() still
#: governs "clean" — this only widens what counts as the booted banner, never what counts as idle.
_CODEX_PROMPT_MARKERS_V159 = ("openaicodex", "permissions:", "?forshortcuts")


def codex_update_menu(screen: str) -> bool:
    """True iff ``screen`` IS codex's boot update menu (all structural markers present)."""
    flat = _flat(screen)
    return all(m in flat for m in _CODEX_MENU_MARKERS)


def codex_cursor_on_update_now(screen: str) -> bool:
    """True iff the menu's cursor sits on the ``1. Update now`` row — the ONLY state we Enter on."""
    flat = _flat(screen)
    return any(c in flat for c in _CODEX_UPDATE_NOW_CURSOR)


def codex_update_succeeded(screen: str) -> bool:
    """True iff codex printed its own 'Update ran successfully' confirmation."""
    return _CODEX_UPDATE_OK in _flat(screen)


def codex_service_crash(screen: str) -> bool:
    """True iff the pane shows codex's stuck-service crash (common/codex_service.py, 2026-11-11)."""
    from common import codex_service
    return codex_service.is_service_crash(screen)


def codex_clean_prompt(screen: str) -> bool:
    """True iff ``screen`` is a booted codex at a clean input prompt — with NOTHING awaiting a choice.

    The banner markers alone are NOT sufficient, and assuming they were was a real defect (caught in
    audit): codex's banner card is PERSISTENT — every overlay (the ``/model`` picker, the trust menu,
    any future dialog) renders BELOW it, so a screen with an open picker still carries all three
    markers. "Clean" then matched an open menu, the pre-flight PASSed on it, and a screen we should
    have refused would have been departed on.

    So "clean" means the banner is up AND the screen is not asking us anything —
    :func:`awaiting_choice`. That inversion is the safety property: **clean can never be true of a
    screen we would otherwise have to answer.**"""
    flat = _flat(screen)
    banner = (all(m in flat for m in _CODEX_PROMPT_MARKERS)
              or all(m in flat for m in _CODEX_PROMPT_MARKERS_V159))
    if not banner:
        return False
    return not awaiting_choice(screen)


def trust_menu(screen: str) -> bool:
    """True iff a fresh scratch pane booted into a 'do you trust this directory?' safety menu.

    The wordings are the pop-up catalogue's (:data:`common.popups.TRUST_MARKERS`, derived from its
    trust entries) — the same list calibration's scratch panes and the boot gate read: one shared
    list is the point, a third copy would be a third thing to forget when a CLI changes its phrasing."""
    low = str(screen or "").lower()
    return any(m in low for m in popups.TRUST_MARKERS)


#: A row of a numbered chooser: ``› 1. Update now`` / ``  2. Skip`` / ``4. gpt-5.5  Frontier…``.
#: (The cursor glyph is optional; the number is not.)
_OPTION_ROW_RE = re.compile(r"^\s*[›>❯]?\s*\d{1,2}\.\s+\S", re.MULTILINE)
#: The footers a codex chooser puts under its rows — each says "this screen wants a keypress".
#: Since 2026-11-12 also claude's "Enter to confirm · Esc to cancel" (no "Press" — the fullscreen
#: upsell's footer, run 2026-11-12_0001) and kimi's "Enter select" footer; and any screen the
#: pop-up catalogue reads as a pop-up (:func:`common.popups.detect`) is awaiting a choice too.
#: The list itself lives in the catalogue module (one home for pop-up wording).
_CHOOSER_FOOTERS = popups.CHOOSER_FOOTERS_FLAT


def awaiting_choice(screen: str) -> bool:
    """True iff ``screen`` is waiting on a CHOICE — a chooser of any kind is open.

    Two independent tells, either is enough: a chooser FOOTER ("Press enter to continue/confirm",
    "esc to go back"), or two-or-more numbered option rows. Deliberately broad, because of what it
    is for: it is the veto inside :func:`codex_clean_prompt` (so an open menu can never be called
    clean) and the thing that tells a refusal line "codex is sitting on a menu we do not know" apart
    from "codex never came up at all".

    It NEVER authorizes a keystroke — the opposite. A screen that only *looks like* a menu is
    exactly the screen we refuse to touch; only the two POSITIVELY identified menus (the update
    menu, the trust menu) are ever answered."""
    flat = _flat(screen)
    if any(f in flat for f in _CHOOSER_FOOTERS):
        return True
    if len(_OPTION_ROW_RE.findall(str(screen or ""))) >= 2:
        return True
    return popups.detect(screen).showing


#: Back-compat alias — the refusal line's question is "is it sitting on something?", same predicate.
looks_like_a_menu = awaiting_choice


# ------------------------------------------------------------------------- the result
#: Terminal states. ``clean``/``updated`` PASS; every other state REFUSES the departure.
#: (``ptyd_up`` is the ptyd check's pass — :func:`check_departure` goes on to the runtime checks.)
PASS_STATES = ("clean", "updated", "not_applicable", "ptyd_up")


@dataclass
class PreflightResult:
    """The outcome of one departure's pre-flight — and the line the operator reads on /train."""
    runtime: str = ""
    state: str = "not_applicable"
    detail: str = ""
    #: What the pane actually showed when we refused — the evidence in the skip line.
    screen: str = ""
    checks: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.state in PASS_STATES

    def line(self) -> str:
        """The ONE line that goes to the run/engine log (and, on a refusal, names the screen)."""
        if self.state == "not_applicable":
            return "pre-flight: no runtime in this loadout needs one — departing"
        if self.state == "clean":
            if self.runtime == "codex":
                return f"pre-flight {self.runtime}: ✓ clean prompt, no update pending — departing"
            extra = f" ({self.detail})" if self.detail else ""
            return f"pre-flight {self.runtime}: ✓ clean prompt{extra} — departing"
        if self.state == "updated":
            return (f"pre-flight {self.runtime}: ✓ update ABSORBED before departure "
                    f"({self.detail}) — re-spawn came up clean, departing")
        if self.state == "ptyd_up":
            return f"pre-flight ptyd: ✓ {self.detail}"
        if self.runtime == "ptyd":           # no pane was spawned, so there is no screen to quote
            return f"pre-flight ptyd: ✗ REFUSING to depart — {self.detail}"
        return (f"pre-flight {self.runtime}: ✗ REFUSING to depart — {self.detail}"
                f"{_screen_note(self.screen)}")


def _screen_note(screen: str, *, limit: int = 400) -> str:
    """The observed screen, squeezed onto the end of a refusal line (bounded, never a transcript).

    REDACTED with the screen's multiline context BEFORE it is folded and cut (card 2026-11-28,
    audit rework #5): the line goes to the run log and the engine log, both persisted, and a
    wrapped value's continuation is only recognisable while its rows are still rows."""
    from common.redact import redact
    text = " ⏎ ".join(l.strip() for l in redact(str(screen or "")).splitlines() if l.strip())
    if not text:
        return " · the pane showed NOTHING (no output at all)"
    if len(text) > limit:
        text = text[:limit] + "…"
    return f" · the pane showed: {text}"


# ------------------------------------------------------------- ptyd: the pane-daemon check
def _ptyd_health() -> dict:
    """ptyd's own ``/health`` answer (``{"ok": true, "live": n, "max": cap}``); ``{"ok": False}``
    when it is unreachable. A module seam so a test can stand in for the daemon."""
    from observatory import ptyd_client
    return ptyd_client.health()


def ptyd_check() -> PreflightResult:  # TRAIN-MODULE: ptyd pre-flight — see /train + docs/archive/CREW_TRAIN_PLAN.md
    """Refuse the departure unless ptyd can take a new session — whatever runtimes the card uses.

    WHY (train run 2026-10-18_0001). After a reboot only the observatory was restarted
    (``restart_observatory.sh`` restarted nothing else then; it now also brings ptyd up) and ptyd
    stayed down. The card was
    claude-only, so no runtime pre-flight ran and it departed: worktree cut, card moved to 🚂, then
    the coder spawn hit ``Connection refused`` and the card went ⛔ "failed to spawn coder pane"
    after 0s. Asked here, the same outage refuses while the card is still 🚉 ON RAILS with nothing
    written, and autofeed departs it by itself once ptyd answers again.

    A daemon at its session cap refuses a spawn the same way, so a full ptyd refuses too."""
    from observatory import config
    r = PreflightResult(runtime="ptyd")
    try:
        health = _ptyd_health() or {}
    except Exception:  # noqa: BLE001 — a probe that crashes says nothing about ptyd being up
        health = {}
    if not health.get("ok"):
        r.state = "ptyd_down"
        r.detail = (f"ptyd (the pane daemon, {config.PTYD_BASE}) is not reachable, so no role pane "
                    f"can spawn — start it: `python3 suitectl.py start ptyd` in {config.SUITE_ROOT}")
        return r
    live, cap = health.get("live"), health.get("max")
    if isinstance(live, int) and isinstance(cap, int) and live >= cap:
        r.state = "ptyd_full"
        r.detail = (f"ptyd is at its session cap ({live}/{cap} live), so no role pane can spawn — "
                    f"close finished panes first")
        return r
    r.state = "ptyd_up"
    r.detail = (f"ptyd up ({live}/{cap} sessions)" if isinstance(live, int) and isinstance(cap, int)
                else "ptyd up")
    return r


# --------------------------------------------------------------- codex: the pre-flight
def _read(transport, handle) -> str:
    """One read of a scratch pane — and its SIGHTING in the pop-up log (a pop-up showing, a clear
    screen, or a read that failed; audit rework #1)."""
    screen = transport.read_tail(handle, lines=_SCREEN_LINES)
    if handle is not None and getattr(handle, "session_id", ""):
        popup_log.sighting(handle.session_id,
                           popups.detect(screen or "", getattr(handle, "runtime", "") or ""),
                           screen or "", read_ok=bool(str(screen or "").strip()),
                           system="preflight")
    return screen


def _await_boot(transport, handle, *, timeout: Optional[float] = None,
                poll: Optional[float] = None) -> tuple:
    """Poll a freshly spawned codex pane until it reaches a state we RECOGNIZE.

    Returns ``(state, screen)`` where state is ``menu`` (the update menu is up), ``clean`` (a booted
    codex at its input prompt, held :data:`_CLEAN_HOLD_POLLS` polls), or ``timeout`` (we never
    recognized it — the caller refuses, quoting ``screen``). A trust menu met on the way is
    dismissed through the transport and the poll continues; it is not an outcome.

    The bounds are resolved AT CALL TIME from the module constants (not bound as defaults), so a
    test can shrink them without waiting out a real 90-second boot budget.
    """
    timeout = _BOOT_MAX_S if timeout is None else timeout
    poll = _POLL_S if poll is None else poll
    deadline = time.time() + timeout
    trust_dismissals = 0
    clean_holds = 0
    screen = ""
    while time.time() < deadline:
        screen = _read(transport, handle)
        if codex_service_crash(screen):
            # Added 2026-11-11: the pane already died of a stuck Codex service — no point waiting
            # out the boot budget for a prompt that cannot come.
            return ("service_crash", screen)
        if codex_update_menu(screen):
            return ("menu", screen)                 # the run-0004 screen — the caller accepts it
        if codex_clean_prompt(screen):
            clean_holds += 1
            if clean_holds >= _CLEAN_HOLD_POLLS:
                return ("clean", screen)
        else:
            clean_holds = 0                          # a hold must be CONSECUTIVE
            if trust_menu(screen) and trust_dismissals < _MAX_TRUST_DISMISSALS:
                # A scratch pane in a tmp cwd can boot into 'do you trust this directory?' BEFORE it
                # would show anything else. Answering it is safe (positively recognized, and the
                # dismisser guards the cursor off the 'No, quit' row); then we keep looking.
                trust_dismissals += 1
                calibration._dismiss_trust_prompt(transport, handle, first_screen=screen)
                continue
        time.sleep(poll)
    return ("timeout", screen)


def _await_update(transport, handle, *, timeout: Optional[float] = None,
                  poll: Optional[float] = None) -> tuple:
    """Wait, bounded, for codex's own 'Update ran successfully' after we accepted the menu.

    Returns ``(ok, screen)``. We wait for the CLI's CONFIRMATION, never for a duration: an
    ``npm install -g`` takes as long as the registry takes. On timeout the caller refuses — an
    update we cannot prove finished is not an update we may depart on."""
    timeout = _UPDATE_MAX_S if timeout is None else timeout
    poll = _POLL_S if poll is None else poll
    deadline = time.time() + timeout
    screen = ""
    while time.time() < deadline:
        screen = _read(transport, handle)
        if codex_update_succeeded(screen):
            return (True, screen)
        time.sleep(poll)
    return (False, screen)


def _spawn_scratch_codex(transport) -> Optional[panes.PaneHandle]:
    """ONE scratch codex pane: a tmp cwd (NEVER the card's repo) + the pane-local update check ON."""
    handle = transport.spawn(role="preflight", runtime="codex",
                             cwd=calibration._scratch_dir(),
                             extra_args=CODEX_UPDATE_CHECK_ARGS)
    _bind_scratch(handle, "codex")
    return handle


#: ptyd's answer when the session is not there (a 404 on the targeted DELETE). This is a CLOSE
#: SUCCESS, not a failure: "the pane is not running" is the whole point, and codex EXITS ITSELF
#: after an update ("Please restart Codex") — so the pane we are closing may already be gone.
_ALREADY_GONE = ("no such session",)
_CLOSE_TRIES = 3
_CLOSE_RETRY_S = 0.5


def _close(transport, handle) -> tuple:
    """Force-DELETE ONLY the pane we spawned, and REPORT whether it is really gone.

    Returns ``(gone, why)``. FAILS CLOSED: unless ptyd confirms the session is gone (a 200, or a 404
    meaning it was gone already), we say so and the caller refuses the departure.

    Caught in audit: this used to swallow the result, so a close that returned ``{"ok": False}`` —
    ptyd unreachable, a DELETE that did not take — still produced a PASSING pre-flight, and the
    departure proceeded while a LIVE codex pane the pre-flight had spawned was left running. That
    breaks the one-scratch-pane boundary this module promises, and leaves an unattended agent pane
    on the operator's board. A pre-flight that cannot prove it cleaned up has not passed.
    """
    why = ""
    for attempt in range(_CLOSE_TRIES):
        try:
            res = transport.close(handle) or {}
        except Exception as exc:  # noqa: BLE001
            why = repr(exc)
        else:
            if res.get("ok"):
                return (True, "")
            err = str(res.get("error") or "").lower()
            if any(g in err for g in _ALREADY_GONE):
                return (True, "")            # already gone — that IS closed
            why = str(res.get("error") or "the close reported not-ok")
        if attempt < _CLOSE_TRIES - 1:
            time.sleep(_CLOSE_RETRY_S)
    return (False, why)


def _require_closed(result: "PreflightResult", transport, handle, open_panes: list) -> "PreflightResult":
    """Close the scratch pane and REQUIRE it gone — else the pre-flight FAILS, whatever the screen said.

    A pre-flight that leaves a live codex pane behind has not passed: the pane it promised to clean
    up is still there, and on the accept path a surviving old pane would also mean the "re-spawn" is
    not a restart at all."""
    gone, why = _close(transport, handle)
    if gone:
        if handle in open_panes:
            open_panes.remove(handle)
        return result
    result.state = "close_failed"
    result.detail = (f"the scratch {result.runtime or 'codex'} pane ({handle.session_id}) could NOT be closed — {why}. "
                     f"Refusing to depart rather than leave a live pane behind.")
    return result


def _close_best_effort(transport, handle) -> None:
    """Last-ditch cleanup on a path that is already failing (or raising) — nothing may outlive us."""
    try:
        transport.close(handle)
    except Exception:  # noqa: BLE001
        log.warning("pre-flight: closing the scratch pane failed", exc_info=True)


def _restart_codex_service() -> dict:
    """Restart Codex's shared background service once (common/codex_service.py). A seam for tests."""
    from common import codex_service
    from observatory import config
    if not codex_service.enabled():
        return {"ok": False, "detail": "automatic Codex service repair is switched off"}
    return codex_service.restart_service(config.crew_runtime_argv("codex")[0],
                                         reason="train pre-flight scratch pane died at boot")


def _codex_preflight(transport, *, _healed: bool = False) -> PreflightResult:  # TRAIN-MODULE: codex boot update-menu pre-flight — see /train + docs/archive/CREW_TRAIN_PLAN.md
    """Absorb a pending codex update BEFORE the departure, or refuse the departure.

    Changed 2026-11-11: a scratch pane that dies of a stuck Codex service is recognised at once;
    the service is restarted ONCE and the whole pre-flight re-runs on a fresh pane. A second
    crash, or a failed restart, refuses with the exact cause and the manual fix."""
    r = PreflightResult(runtime="codex")
    handle = _spawn_scratch_codex(transport)
    if handle is None:
        r.state = "spawn_failed"
        r.detail = "could not spawn a scratch codex pane (is ptyd up?)"
        return r

    # Every pane we spawn goes in here and comes out only when it is CONFIRMED closed; whatever
    # is left at the end (a failing path, an exception) gets a last-ditch close. Nothing this
    # module spawns may outlive it.
    open_panes = [handle]
    try:
        state, screen = _await_boot(transport, handle)
        r.screen = screen
        if state == "service_crash":
            r = _require_closed(r, transport, handle, open_panes)
            if r.state == "close_failed":
                return r
            r.state = "service_stuck"
            if _healed:
                r.detail = ("codex still died at boot after its background service was restarted "
                            "('failed to load workspace requirements') — refusing to depart. Run "
                            "'codex doctor' and 'codex app-server daemon restart' by hand.")
                return r
            healed = _restart_codex_service()
            if not healed.get("ok"):
                r.detail = ("codex died at boot: its shared background service is stuck ('failed to "
                            f"load workspace requirements'); automatic restart failed: "
                            f"{healed.get('detail')}. Fix: codex app-server daemon restart")
                return r
            retry = _codex_preflight(transport, _healed=True)
            retry.checks.insert(0, f"stuck Codex service repaired ({healed.get('detail')}); "
                                   "re-checked on a fresh pane")
            return retry
        if state == "clean":
            r.state = "clean"
            r.checks.append("clean prompt on first boot")
            return _require_closed(r, transport, handle, open_panes)
        if state != "menu":
            # We do NOT know this screen — so we do NOT touch it. This is the run-0004 rule.
            r.state = "unknown_screen" if awaiting_choice(screen) else "timeout"
            r.detail = (f"codex showed a screen the pre-flight does not recognize "
                        f"(no update menu, no clean prompt) within {_BOOT_MAX_S:.0f}s — refusing to "
                        f"send any keystroke to it")
            _log_refused(handle, popups.detect(screen or "", "codex"), screen or "",
                         why=r.detail)
            return r

        # ---- the accept path. The menu is up and POSITIVELY matched.
        if not codex_cursor_on_update_now(screen):
            # The menu is real but the cursor is not where we think. Enter would select whatever it
            # IS on (Skip, or worse). Refuse rather than guess — we do not move a cursor we did not
            # expect to have to move.
            r.state = "menu_cursor_unexpected"
            r.detail = ("the update menu is up but the cursor is NOT on '1. Update now' — refusing "
                        "to press Enter on a row we did not expect")
            _log_refused(handle, popups.detect(screen or "", "codex"), screen or "",
                         why=r.detail)
            return r
        r.checks.append("update menu detected, cursor on '1. Update now'")
        # accept "Update now" — the ONE gated keystroke, DECLARED to the send funnel's pop-up guard
        # (an update-preflight-only pop-up is refused to every sender that does not declare it)
        # (the funnel logs "answered: Update now" in the pop-up log only if the key LANDS)
        with panes.actions.answering_popup(_CODEX_UPDATE_ENTRY.id):
            pressed = transport.send_key(handle, "enter")
        if isinstance(pressed, dict) and pressed.get("ok") is False:
            r.state = "update_refused"
            r.detail = (f"the Enter on 'Update now' did not go in "
                        f"({pressed.get('error') or 'refused'}) — nothing was accepted")
            return r
        ok, screen = _await_update(transport, handle)
        r.screen = screen
        if not ok:
            r.state = "update_timeout"
            r.detail = (f"accepted the update but codex never confirmed 'Update ran successfully' "
                        f"within {_UPDATE_MAX_S:.0f}s")
            return r
        r.checks.append("codex confirmed 'Update ran successfully'")

        # The close BEFORE the restart proof is LOAD-BEARING, not cleanup: if the updated pane is
        # still alive, the "re-spawn" is not a restart at all — and codex asked to be restarted.
        r = _require_closed(r, transport, handle, open_panes)
        if r.state == "close_failed":
            return r

        # ---- the restart proof. Codex asks to be restarted after updating; the RE-SPAWN IS THAT
        # RESTART, and a clean prompt on the fresh pane is the proof the new binary boots.
        handle2 = _spawn_scratch_codex(transport)
        if handle2 is None:
            r.state = "respawn_failed"
            r.detail = ("the update ran, but the post-update re-spawn (the restart proof) "
                        "could not spawn")
            return r
        open_panes.append(handle2)
        state, screen = _await_boot(transport, handle2, timeout=_RESPAWN_MAX_S)
        r.screen = screen
        if state != "clean":
            r.state = "respawn_dirty"
            r.detail = (f"the update ran, but the post-update re-spawn did NOT come up at a clean "
                        f"prompt (saw: {state}) — refusing to depart onto an unproven codex")
            return r

        r.state = "updated"
        r.checks.append("post-update re-spawn reached a clean prompt")
        r.detail = "menu accepted, npm install confirmed, fresh pane booted clean"
        return _require_closed(r, transport, handle2, open_panes)
    finally:
        for h in open_panes:                 # anything still open here is on a failing/raising path
            _close_best_effort(transport, h)


# --------------------------------------------------------------- claude: the pre-flight
#: A booted claude at its input prompt: the banner names it ("Claude Code v2.1.322") and its prompt
#: is drawn — its VERIFIED composer (``popups.has_composer``: the ``❯`` in column 0 between two
#: plain rules — never a menu's indented ``❯ 1.`` cursor row) or its status hint. Pinned on the
#: 2.1.322 screens of run 2026-11-12_0001 (``tests/fixtures/popups``) and a live scratch pane.
_CLAUDE_BANNER = "claudecode"
_CLAUDE_PROMPT_TELLS = ("forshortcuts", "bypasspermissions", "shift+tabtocycle")


def claude_clean_prompt(screen: str) -> bool:
    """True iff ``screen`` is a booted claude at its prompt with NO pop-up showing.

    Same inversion as :func:`codex_clean_prompt`: the banner is persistent (a modal draws BELOW it),
    so "clean" also requires that NOTHING on screen awaits a choice — the pop-up catalogue sees no
    pop-up (known or unknown) AND :func:`awaiting_choice` sees no chooser. The ready-prompt test
    never overrides visible chooser evidence (audit rework #4: a 30-option menu's ``❯ 1.`` cursor
    row once passed for claude's composer)."""
    flat = _flat(screen)
    if _CLAUDE_BANNER not in flat:
        return False
    if not (popups.has_composer(screen) or any(t in flat for t in _CLAUDE_PROMPT_TELLS)):
        return False
    return not (awaiting_choice(screen) or popups.detect(screen, "claude").showing)


def _press(transport, handle, key: str, view) -> None:  # TRAIN-MODULE: pre-flight catalogue keystroke
    with panes.actions.answering_popup(view.id):
        transport.send_key(handle, key)


def _await_popups(transport, handle, runtime: str, clean, *, timeout: Optional[float] = None,
                  poll: Optional[float] = None) -> tuple:  # TRAIN-MODULE: pre-flight boot-screen reader (catalogue)
    """Poll a fresh scratch pane until it is CLEAN, answering every catalogued pop-up on the way.

    Returns ``(state, screen, answered)``: ``clean`` (``clean(screen)`` held
    :data:`_CLEAN_HOLD_POLLS` polls), ``blocked`` (a pop-up the catalogue does not let us answer —
    unknown, or a kind not answered at boot — that held still: NO key was sent to it) or
    ``timeout``. ``answered``: the catalogue ids answered, in order."""
    timeout = _BOOT_MAX_S if timeout is None else timeout
    poll = _POLL_S if poll is None else poll
    deadline = time.time() + timeout
    answered: list = []
    clean_holds = 0
    seen_blocked = None
    screen = ""
    while time.time() < deadline:
        screen = _read(transport, handle)
        view = popups.detect(screen, runtime)
        if view.state == "known" and view.entry.kind in popups.ANSWERABLE:
            res = popups.answer(lambda: _read(transport, handle),
                                lambda key, v: _press(transport, handle, key, v),
                                runtime=runtime, ready=lambda _s: True,
                                sleep=lambda sec: time.sleep(sec), settle_s=popups.SETTLE_S,
                                enter_pause=2.5, poll=max(poll, 0.2), first_screen=screen)
            answered += res.answered
            screen = res.screen
            _log_pass(handle, res)                  # the pop-up log: answered / refused
            if res.blocked is not None:
                return ("blocked", screen, answered)
            clean_holds = 0
            continue
        if view.showing:
            # Unknown (or not ours to answer at boot): NEVER touched. One settle look, then refuse.
            key = popups.flat(view.excerpt)
            if key == seen_blocked:
                _log_refused(handle, view, screen)
                return ("blocked", screen, answered)
            seen_blocked = key
            clean_holds = 0
            time.sleep(max(poll, popups.SETTLE_S))
            continue
        seen_blocked = None
        if clean(screen):
            clean_holds += 1
            if clean_holds >= _CLEAN_HOLD_POLLS:
                return ("clean", screen, answered)
        else:
            clean_holds = 0
        time.sleep(poll)
    return ("timeout", screen, answered)


def _bind_scratch(handle, runtime: str) -> None:
    """The pop-up log's context for a scratch pane: the departure pre-flight."""
    if handle is not None and getattr(handle, "session_id", ""):
        popup_log.bind(handle.session_id, system="preflight", role="scratch", cli=runtime)


def _log_pass(handle, res) -> None:
    if handle is not None:
        popup_log.log_answered(handle.session_id, res, system="preflight")


def _log_refused(handle, view, screen: str, *, why: str = "") -> None:
    if handle is not None:
        popup_log.record(handle.session_id, what=view.what or "unknown", decision="refused",
                         reason=why or f"the pre-flight sends no key to {view.describe()}",
                         screen=screen, key=view.excerpt or why, dedupe=False,
                         system="preflight")


def _claude_preflight(transport) -> PreflightResult:  # TRAIN-MODULE: claude boot pop-up pre-flight — see /train + docs/archive/CREW_TRAIN_PLAN.md
    """Read a scratch claude's boot screens BEFORE any role pane exists (run 2026-11-12_0001).

    Claude updates itself in the background, so no update menu blocks its boot — but each release
    can add a boot POP-UP (2.1.322: the fullscreen-renderer upsell, whose "Yes" rewrote the
    operator's ~/.claude/settings.json). ONE scratch claude pane is spawned in calibration's stable
    tmp cwd, where nothing is at stake:

    * a catalogued pop-up (trust menu, upsell…) → answered there, by text, cursor verified;
    * a pop-up the catalogue does not know → NOT touched; the departure is REFUSED, quoting the
      screen, before any role pane exists — the card stays 🚉 on the rails;
    * a clean prompt → PASS. The scratch pane is always closed, by its own id."""
    r = PreflightResult(runtime="claude")
    handle = transport.spawn(role="preflight", runtime="claude", cwd=calibration._scratch_dir())
    _bind_scratch(handle, "claude")
    if handle is None:
        r.state = "spawn_failed"
        r.detail = "could not spawn a scratch claude pane (is ptyd up?)"
        return r
    open_panes = [handle]
    try:
        state, screen, answered = _await_popups(transport, handle, "claude", claude_clean_prompt)
        r.screen = screen
        r.checks += [f"answered the catalogued pop-up '{pid}'" for pid in answered]
        if state == "clean":
            r.state = "clean"
            r.detail = ("answered: " + ", ".join(answered)) if answered else ""
            r.checks.append("clean prompt")
            return _require_closed(r, transport, handle, open_panes)
        if state == "blocked":
            r.state = "unknown_screen"
            r.detail = ("claude booted into a pop-up the catalogue does not know — refusing to send "
                        "any keystroke to it. Answer it once by hand in a claude session (or add it to "
                        "common/popups.py with a fixture test), then let the card depart")
            return r
        r.state = "timeout"
        r.detail = (f"claude never reached a clean prompt within {_BOOT_MAX_S:.0f}s — refusing to "
                    f"depart onto an unproven claude")
        return r
    finally:
        for h in open_panes:                 # anything still open here is on a failing/raising path
            _close_best_effort(transport, h)


# ------------------------------------------------------------------- the per-runtime seam
#: THE SEAM. One entry per CLI that needs a boot pre-flight. Adding another runtime's pre-flight is
#: a new entry HERE and nothing else — :func:`check_departure` and the departure path never learn a
#: second runtime's name. codex blocks its own boot on an update menu; claude (since 2026-11-12,
#: run 2026-11-12_0001) can boot into a new POP-UP with any release, so its boot screens are read
#: on a scratch pane first. opencode updates silently and has shown no boot pop-up, so it needs none
#: (an absent entry is "nothing to pre-flight", not an oversight).
_PREFLIGHTS: dict = {
    "codex": _codex_preflight,
    "claude": _claude_preflight,
}


def runtimes_needing_preflight(card: Mapping) -> list:
    """The distinct runtimes in ``card``'s sealed loadout that have a pre-flight, in role order
    (the optional second coder ``CO2`` last — it may be spawned mid-run, so it is checked too)."""
    loadout = (card or {}).get("loadout") or {}
    out: list = []
    for role in ("SU", "CO", "AU", "CO2"):
        agent = str(((loadout.get(role) or {}).get("agent") or "")).strip().lower()
        if agent in _PREFLIGHTS and agent not in out:
            out.append(agent)
    return out


def check_departure(card: Mapping, *, transport=None,
                    audit: Optional[Callable[[str], None]] = None) -> PreflightResult:
    """THE ENTRY POINT: run every pre-flight this card's loadout needs, ONCE, before it departs.

    Called by :func:`conveyor_engine.departure.depart_and_run` before ANY role pane is spawned (and
    before the board is touched at all), so a refusal leaves the card 🚉 ON RAILS with nothing
    written. Returns the FIRST failing :class:`PreflightResult`, or a passing one; the caller
    refuses the departure iff ``not result.ok``. Every outcome — pass or fail — is emitted through
    ``audit`` so it lands in the engine log the operator reads on /train.

    :func:`ptyd_check` runs FIRST, for every card: a ptyd that is down or full refuses here.

    A card with no pre-flight-needing runtime is ``not_applicable`` and departs unchanged: this
    costs a claude-only card one ptyd ``/health`` read and zero panes.
    """
    say = audit if audit is not None else (lambda text: log.info(text))
    daemon = ptyd_check()
    if not daemon.ok:
        say(daemon.line())
        return daemon
    needed = runtimes_needing_preflight(card)
    if not needed:
        r = PreflightResult()
        say(r.line())
        return r
    result = PreflightResult()
    for runtime in needed:
        try:
            result = _PREFLIGHTS[runtime](transport or panes.LiveTransport())
        except Exception as exc:  # noqa: BLE001 — a pre-flight that CRASHES refuses; it never
            # takes the departure down with it, and it never fails OPEN into a live spawn.
            log.exception("pre-flight %s: crashed", runtime)
            result = PreflightResult(runtime=runtime, state="crashed",
                                     detail=f"the pre-flight itself crashed: {exc!r}")
        say(result.line())
        if not result.ok:
            return result
    return result
