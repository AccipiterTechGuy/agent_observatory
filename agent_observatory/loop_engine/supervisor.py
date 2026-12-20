"""The pure tick — ``tick_once`` evaluates each watched pane and returns a list of Decisions, with NO
I/O. ``runner.py`` gathers the inputs and acts on the decisions. Order is non-negotiable
(CLI_PATTERN_FORMAT.md precedence): busy/ASKING gate ▸ anti-retrigger ▸ ALWAYS_BLOCKING ▸ LIMIT ▸
ERROR ▸ delay-guard ▸ native-retry ▸ schedule/loop ▸ safety ▸ SEND.

What ``tick_once`` mutates: per-pane *detection* bookkeeping on the passed records (matched_rule,
first/last_detected_at, next_retry_at, incident_state). What it does NOT mutate: retry_count /
match_fingerprint / recent_fires — those advance only AFTER a real send, in ``runner.register_send``,
so a send that fails (pane closed) can't be double-counted.
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Callable, Mapping, MutableMapping, Optional, Sequence

from . import cli_quirks, matcher, native_retry, safety, scheduler
from .decisions import Decision
from .models import (EVENT_SCHEDULE_ARMED, EVENT_SCHEDULE_CANCELLED,
                     EVENT_SCHEDULE_DEFERRED, EVENT_SCHEDULE_FIRED, EngineConfig,
                     MatchEvidence, PaneRecord, PaneSnapshot, Rule, RuleSet, logical_lines)
from .timeparse import (add_safety_buffer, parse_clock_reset, parse_relative_reset)

SAFETY_WINDOW_LINES = 80
# TRIGGER matching sees only the CURRENT screen — the last N lines. An error/limit keyword buried in
# older scrollback (e.g. an agent DISCUSSING "timeout"/"rate limit" 100 lines ago) must NOT trigger a
# nudge; only a keyword on the pane's current screen counts. (The safety scan still uses 80 lines.)
MATCH_WINDOW_LINES = 20
# The window counts only rows that HOLD TEXT (safety.last_text_rows): a tall pane's empty rows
# between the last output and the input box at the bottom must not push the banner out of it.
# A wait-for-reset rule whose reset time is NOT on screen (e.g. the quota line scrolled out of the
# tail) must never fire immediately — fall back to this long wait so a limited pane is never hammered.
DEFAULT_RESET_FALLBACK_S = 3600.0

def fingerprint(text: str) -> str:
    """Stable id of the on-screen evidence (anti-retrigger). sha1 of the trimmed text."""
    return hashlib.sha1((text or "").strip().encode("utf-8", "replace")).hexdigest()


def screen_fingerprint(tail: str) -> str:
    """Anti-retrigger id keyed on the CURRENT screen (last MATCH_WINDOW_LINES) — the same region the
    matcher triggers on. Runner uses this after a send so it matches what evaluate_pane compares."""
    return fingerprint(safety.last_text_rows(tail, MATCH_WINDOW_LINES))


def _reset_wait_seconds(rule: Rule, tail: str, *, roll_past: bool = True,
                        now: Optional[float] = None) -> Optional[float]:
    """Seconds to wait for a clock/relative reset named in the tail, per the rule's action family.

    ``now`` is the TICK's clock. Passing it matters: the returned wait is added to that same ``now``
    by the caller, so letting the parser read its own ``datetime.now()`` would measure the gap from
    one instant and apply it to another. Also what makes an armed schedule deterministic under test.
    """
    action = rule.action
    # Read the reset off the SAME logical lines the matcher saw: a wrap between "try again at" and
    # the clock must not hide the clock from the parser.
    tail = "\n".join(text for _, text in logical_lines(tail.splitlines()))
    # LOCAL-aware, not UTC: a banner with no zone ("try again at 6:16 PM", codex) is printed in the
    # CLI's local time, and the parser assumes ``now``'s zone for it. A UTC ``now`` read that 6:16 PM
    # as 18:16 UTC and armed the pane's keep-going three hours late (EEST).
    at = datetime.fromtimestamp(now).astimezone() if now is not None else None
    relative = parse_relative_reset(tail, rule.relative_reset_patterns)
    clock = parse_clock_reset(tail, rule.reset_time_patterns, now=at, roll_past=roll_past)
    if action == "wait_until_reset_then_continue":
        base = clock
    elif action == "wait_relative_reset_then_continue":
        base = relative
    elif action in ("wait_relative_or_clock_reset_then_continue",
                    "wait_or_stop_for_manual_model_change"):
        base = relative if relative is not None else clock
    else:
        base = None
    if base is None:
        return None
    return add_safety_buffer(base, rule.safety_buffer_minutes)


def _initial_wait(rule: Rule, tail: str, *, roll_past: bool = True,
                  now: Optional[float] = None) -> tuple[Optional[float], bool, bool]:
    """(wait_seconds, must_stop, from_reset_clock) for the FIRST action on a freshly-detected rule.

    must_stop is True only for ``wait_or_stop_for_manual_model_change`` when no reset time is present
    (a plan/model cap a human must resolve). For reset actions with no parseable time we fall back to
    the rule's schedule (or immediate) rather than guessing.

    ``from_reset_clock`` says the wait was computed from a reset time/duration actually READ OFF THE
    SCREEN. Only such a wait becomes a durable armed schedule: the engine promises to come back
    because it knows WHEN the limit clears. A guessed fallback wait gets no such promise.

    ``roll_past`` is passed straight through to the clock parser: False when the caller can prove the
    banner is on screen RIGHT NOW (a blocking panel), so an already-passed clock reads as "cleared"
    instead of "tomorrow". See timeparse.parse_clock_reset.
    """
    if rule.action.startswith("wait_"):
        reset = _reset_wait_seconds(rule, tail, roll_past=roll_past, now=now)
        if reset is not None:
            return reset, False, True
        if rule.action == "wait_or_stop_for_manual_model_change":
            return None, True, False
        # reset time not parseable (e.g. the quota line scrolled out) → fall back to the rule's
        # schedule, else a LONG wait. NEVER 0: a session-limit must not fast-fire into a limited pane.
        sched = scheduler.schedule_wait_seconds(rule, 0)
        return (sched if sched is not None else DEFAULT_RESET_FALLBACK_S), False, False
    sched = scheduler.schedule_wait_seconds(rule, 0)
    return (sched if sched is not None else 0.0), False, False


def _reset_record(rec: PaneRecord) -> None:
    """A pane recovered (went busy / clean) — clear the per-incident DETECTION state.

    What survives, deliberately:
      * ``recent_fires`` — so loop protection still sees a crash-loop across recoveries;
      * ``pace_until``   — so the retry SCHEDULE keeps pacing across recoveries. This is the
        2026-07-17 fix: a nudge made the pane busy, busy-recovery wiped ``next_retry_at``, the next
        tick treated the same banner as a brand-new incident and re-armed a fresh 30s window. Three
        sends in three minutes on a schedule that reads 30s/2m/5m;
      * ``armed_*``      — a parsed reset clock is a PROMISE (see _arm_schedule); recovery is not one
        of the hard reasons that may break it.
    """
    rec.matched_rule = None
    rec.match_fingerprint = None
    rec.incident_state = "idle"
    rec.native_retry_first_seen_at = None
    rec.first_detected_at = None
    rec.next_retry_at = None
    # retry_count is NOT zeroed here — see the new-incident branch in evaluate_pane. Zeroing it on
    # every recovery is what let the same banner walk back to the top of a 30s/2m/5m ladder over and
    # over. It is reset only when a genuinely DIFFERENT rule takes over the pane.


# ── the durable armed schedule ────────────────────────────────────────────────────────────────────
# How long past its due time an armed send may keep being deferred (pane busy / at a human prompt)
# before we give up on it. Generous: the point is to survive a busy stretch, not to hover forever.
MAX_DEFER_S = 3600.0
# How long to wait before re-checking a deferred armed send.
DEFER_RECHECK_S = 60.0


def _arm_schedule(rec: PaneRecord, rule: Rule, fire_at: float, now: float,
                  ev: Optional[MatchEvidence]) -> dict:
    """Make the promise: come back at ``fire_at`` and send once. Returns the audit event.

    This exists because the EVIDENCE is transient and the PROMISE is not. A Claude session-limit
    banner ("resets 10:50pm Europe/Athens") is on screen for seconds — the pane repaints, the banner
    scrolls, the recorder's rolling tail stops matching — but the limit is real for hours. Keying the
    retry to whether the banner is still visible is what lost the keep-going on pane 0ba06a0ce106.
    """
    rec.armed_rule = rule.name
    rec.armed_send_at = fire_at
    rec.armed_at = now
    rec.armed_evidence = (ev.line if ev else "")[:300] or None
    rec.armed_defers = 0
    rec.next_retry_at = fire_at
    return {"event": EVENT_SCHEDULE_ARMED, "rule": rule.name, "action": rule.action,
            "fire_at": fire_at, "wait_seconds": round(fire_at - now, 3),
            "safety_buffer_minutes": rule.safety_buffer_minutes,
            "matched_pattern": ev.pattern if ev else None,
            "matched_line": (ev.line[:300] if ev else None)}


def _cancel_schedule(rec: PaneRecord, why: str) -> Optional[dict]:
    """Break the promise — ONLY for a hard reason. Returns the audit event (never a silent drop)."""
    if not rec.has_armed_schedule:
        return None
    event = {"event": EVENT_SCHEDULE_CANCELLED, "rule": rec.armed_rule,
             "reason": why, "fire_at": rec.armed_send_at,
             "armed_at": rec.armed_at, "matched_line": rec.armed_evidence}
    rec.armed_rule = None
    rec.armed_send_at = None
    rec.armed_at = None
    rec.armed_evidence = None
    rec.armed_defers = 0
    return event


def _defer_schedule(rec: PaneRecord, why: str, now: float) -> dict:
    """The promise came due but the pane is not safe to type into — push it out, keep the promise."""
    rec.armed_defers += 1
    rec.next_retry_at = now + DEFER_RECHECK_S
    return {"event": EVENT_SCHEDULE_DEFERRED, "rule": rec.armed_rule, "reason": why,
            "fire_at": rec.armed_send_at, "defers": rec.armed_defers,
            "recheck_at": rec.next_retry_at}


def _armed_due(rec: PaneRecord, now: float) -> bool:
    """True if an armed send has come due (used by the busy/asking gates to DEFER, not cancel)."""
    return rec.has_armed_schedule and now >= rec.armed_send_at


def _dismiss_panel(pane: PaneSnapshot, why: str, screen: str, tail: str, rec: PaneRecord,
                   ruleset: RuleSet, rule_name: Optional[str],
                   evidence: Optional[MatchEvidence], audit: tuple[dict, ...]) -> Optional[Decision]:
    """Press the ONE key that clears this CLI's own blocking panel, or None if there is nothing to press.

    Claude Code and Kimi park such a panel, and only the one harmless option each ("Stop and wait for
    limit to reset" / "Compact and continue") may be confirmed — ``cli_quirks.dismiss_key`` owns that
    judgement. The panel never clears itself, so without this the armed keep-going would defer every
    60s until the defer window expired and the pane would sit at a limit that had already reset — the
    2026-07-31 failure.

    ONE PRESS PER SCREEN (``dismissed_fingerprint``, the KEY-verdict twin of ``match_fingerprint``):
    a panel that does not clear is a bug to surface, never a reason to hold Enter down.
    """
    sid = pane.pane_id
    key = cli_quirks.dismiss_key(pane, screen)
    if key is None:
        return None
    if rec.dismissed_fingerprint == fingerprint(screen):
        return None                       # already spent a press on this exact screen
    # A keypress is still a write into a terminal: the same danger scan that guards a send guards it.
    blocked = safety.is_safe_to_send(ruleset, tail, window_lines=SAFETY_WINDOW_LINES)
    if blocked is not None:
        return Decision.stop(sid, f"safety_scan:{blocked}", rule=rule_name,
                             matched_text=tail[-200:], evidence=evidence, audit=audit)
    return Decision.press(sid, key, rule=rule_name, matched_text=tail[-200:], evidence=evidence,
                          reason=f"dismiss_limit_panel:{why}", audit=audit)


def _answer_panel_without_clock(pane: PaneSnapshot, why: str, screen: str, tail: str,
                                rec: PaneRecord, ruleset: RuleSet, now: float) -> Decision:
    """The panel is up but nothing on screen carries a reset clock — answer it anyway (Kimi, 2026-08-10).

    Claude's panel always sits on a banner with a time, so the original gate could refuse to act
    without one. Kimi's cache-expired panel carries no clock at all: it is a *cost* decision, not a
    limit. Refusing to act there means the pane sits on the menu until a human presses Enter, which is
    the whole failure. Only a screen this CLI has a dismiss key for reaches the press.

    THE FOLLOW-UP WORD IS STILL KEYWORD-DRIVEN. Clearing the panel does not resume the turn, so the
    ERROR rule that names the panel (``kimi_cache_expired_panel``) arms the short schedule that types
    the continue word once the pane is idle again — no timer trigger, no unconditional send. Arming
    happens ONLY alongside a real press: the fingerprint check runs first, so a panel that has already
    been answered on this exact screen cannot re-arm a fresh window every tick.
    """
    sid = pane.pane_id
    if cli_quirks.dismiss_key(pane, screen) is None:
        return Decision.skip(sid, why)
    if rec.dismissed_fingerprint == fingerprint(screen):
        return Decision.skip(sid, why)      # already answered this exact panel
    rule_name, evidence, audit = None, None, ()
    found = matcher.first_text_match_ev(ruleset.errors, screen)
    if found is not None:
        hit, evidence = found
        wait, _must_stop, _from_reset = _initial_wait(hit, screen, now=now)
        rec.matched_rule = hit.name
        rec.first_detected_at = now
        rec.last_detected_at = now
        rule_name = hit.name
        audit = (_arm_schedule(rec, hit, now + (wait or 0.0), now, evidence),)
    return (_dismiss_panel(pane, why, screen, tail, rec, ruleset, rule_name, evidence, audit)
            or Decision.skip(sid, why))


def _prompt_gate(pane: PaneSnapshot, why: str, screen: str, tail: str, rec: PaneRecord,
                 ruleset: RuleSet, now: float) -> Decision:
    """The no-send prompt gate. Skips — unless this CLI's screen may still be READ for a limit banner
    (``cli_quirks.arms_through_prompt``), in which case a parsed reset clock is armed on the way out
    and, for a CLI whose panel must be answered before it will ever clear, one key is pressed.

    ARMING IS NOT SENDING. The promise made here is discharged by :func:`_fire_armed`, which re-runs
    both prompt checks at send time and DEFERS while the prompt is still up. Without this, Antigravity
    parks a rating survey on top of its own quota banner and the banner is never read at all — the
    2026-07-29 incident, where a limited pane sat past its own reset with no schedule armed.

    DISMISSING IS NOT SENDING EITHER. The keypress types no text and confirms only a preselected
    "wait for the limit to reset" option; the keep-going word still goes through the armed schedule.
    """
    sid = pane.pane_id
    if not cli_quirks.arms_through_prompt(pane, screen):
        return Decision.skip(sid, why)

    # An already-armed pane keeps its promise, but its panel may still be up — the promise is useless
    # while a blocking panel owns the screen, so the dismissal still runs.
    if rec.has_armed_schedule:
        return (_dismiss_panel(pane, why, screen, tail, rec, ruleset, rec.armed_rule, None, ())
                or Decision.skip(sid, why))

    # LIMIT rules only: a limit banner is the one thing that carries a reset clock, and a clock is the
    # only evidence that justifies a durable promise. ERROR rules pace off a schedule and can wait for
    # the prompt to clear.
    found = matcher.first_text_match_ev(ruleset.limits, screen)
    if found is None:
        return _answer_panel_without_clock(pane, why, screen, tail, rec, ruleset, now)
    hit, evidence = found
    # A blocking panel is proof the banner is CURRENT, so a clock that has already passed means the
    # window cleared rather than "same time tomorrow" (roll_past=False).
    wait, _must_stop, from_reset = _initial_wait(
        hit, screen, roll_past=not cli_quirks.blocking_panel(pane, screen), now=now)
    if not from_reset or wait is None:
        # A limit rule matched but printed no clock — no durable promise is justified, yet the panel
        # in front of it must still be answered or the pane stays parked on the menu forever.
        return _answer_panel_without_clock(pane, why, screen, tail, rec, ruleset, now)

    # Seed the same detection bookkeeping the normal new-incident path seeds, minus anything that
    # only a real SEND may advance (match_fingerprint / retry_count / recent_fires).
    rec.matched_rule = hit.name
    rec.first_detected_at = now
    rec.last_detected_at = now
    armed = _arm_schedule(rec, hit, now + wait, now, evidence)
    dismissed = _dismiss_panel(pane, why, screen, tail, rec, ruleset, hit.name, evidence, (armed,))
    if dismissed is not None:
        return dismissed                    # the armed event rides along on the KEY decision
    return Decision.wait(sid, hit.name, rec.armed_send_at, f"armed_through_prompt:{why}",
                         evidence=evidence, audit=(armed,))


def _fire_armed(pane: PaneSnapshot, tail: str, screen: str, rec: PaneRecord, config: EngineConfig,
                ruleset: RuleSet, now: float,
                prompt_checker: Optional[Callable[[str], bool]]) -> Optional[Decision]:
    """The armed schedule has come due. Re-check EVERY gate at SEND TIME, then send exactly once.

    The pane's liveness/busy/human-prompt state was checked when the promise was made, but that was
    possibly hours ago — nothing about it can be trusted now. Returns the Decision, or None to let
    normal evaluation continue (only when the promise had to be abandoned for a hard reason).
    """
    sid = pane.pane_id
    rule = ruleset.by_name(rec.armed_rule)
    if rule is None or not rule.enabled:
        # the rule was edited away / disabled in the Settings editor while the promise stood
        return Decision.skip(sid, "armed_rule_gone",
                             audit=(_cancel_schedule(rec, "rule_removed_or_disabled"),))

    # give up on a promise that has been deferred past all reason (pane busy for an hour+)
    if (now - rec.armed_send_at) > MAX_DEFER_S:
        return Decision.skip(sid, "armed_expired",
                             audit=(_cancel_schedule(rec, "defer_window_exceeded"),))

    # SEND-TIME GATES — live, nudgeable, not busy, not awaiting a human. (dead/busy/asking already
    # deferred above; these two catch a prompt that only the TEXT reveals.)
    if prompt_checker is not None and prompt_checker(tail):
        return Decision.wait(sid, rule.name, rec.next_retry_at, "armed_deferred",
                             audit=(_defer_schedule(rec, "prompt_gate", now),))
    if safety.looks_interactive(tail):
        return Decision.wait(sid, rule.name, rec.next_retry_at, "armed_deferred",
                             audit=(_defer_schedule(rec, "prompt_gate_interactive", now),))

    # the hard caps still bind — an armed promise is not a licence to exceed them
    if scheduler.send_cap_reached(rec):
        return Decision.stop(sid, "send_cap", rule=rule.name,
                             audit=(_cancel_schedule(rec, "send_cap"),))
    if scheduler.loop_protection_tripped(rec, now):
        return Decision.stop(sid, "loop_protection", rule=rule.name,
                             audit=(_cancel_schedule(rec, "loop_protection"),))
    if not config.word_is_allowed:
        return Decision.stop(sid, "word_not_allowlisted", rule=rule.name,
                             audit=(_cancel_schedule(rec, "word_not_allowlisted"),))
    blocked = safety.is_safe_to_send(ruleset, tail, window_lines=SAFETY_WINDOW_LINES)
    if blocked is not None:
        return Decision.stop(sid, f"safety_scan:{blocked}", rule=rule.name, matched_text=tail[-200:],
                             audit=(_cancel_schedule(rec, f"safety_scan:{blocked}"),))

    fired = {"event": EVENT_SCHEDULE_FIRED, "rule": rule.name,
             "armed_at": rec.armed_at, "fire_at": rec.armed_send_at,
             "late_by_seconds": round(now - rec.armed_send_at, 3),
             "defers": rec.armed_defers, "matched_line": rec.armed_evidence,
             "word": config.continue_word}
    evidence = MatchEvidence(rule.name, "<armed schedule>", rec.armed_evidence or "", 0)
    # The promise is discharged here, BEFORE the send: exactly one send per armed schedule, even if
    # the send itself fails. A failed delivery re-enters through normal detection, not through a
    # standing promise that could fire again.
    _cancel_schedule(rec, "fired")
    rec.matched_rule = rule.name
    return Decision.send(sid, config.continue_word, rule.name, matched_text=tail[-200:],
                         evidence=evidence, reason="armed_schedule", audit=(fired,))


def evaluate_pane(pane: PaneSnapshot, tail: Optional[str], rec: PaneRecord,
                  config: EngineConfig, ruleset: RuleSet, now: float,
                  prompt_checker: Optional[Callable[[str], bool]] = None) -> Decision:
    sid = pane.pane_id

    # GATE 0 — never touch a busy / human-waiting / dead pane. A recovery also resets retry state.
    # An ARMED schedule outlives all of these except death: the pane is coming back from a limit.
    if pane.dead:
        ev = _cancel_schedule(rec, "pane_dead")     # the pane is gone — the promise cannot be kept
        return Decision.skip(sid, "dead", audit=(ev,) if ev else ())
    if pane.needs_human:
        if _armed_due(rec, now):
            return Decision.wait(sid, rec.armed_rule, rec.next_retry_at, "armed_deferred",
                                 audit=(_defer_schedule(rec, "asking", now),))
        # ASKING is where a CLI that stacks a menu on its OWN limit banner disappears: the numbered
        # options flip the pane to `waiting`, and a bare skip here means the banner behind them — and
        # the reset clock on it — is never read at all. OBSERVING IS NOT TYPING: route these panes
        # through the same prompt gate as the text-level check below, which may arm a schedule and
        # (Claude only) press the one key that clears the panel. Every other pane still just skips.
        if tail is not None and cli_quirks.may_arm_through_prompt(pane):
            return _prompt_gate(pane, "asking", safety.last_text_rows(tail, MATCH_WINDOW_LINES),
                                tail, rec, ruleset, now)
        return Decision.skip(sid, "asking")
    if pane.is_busy:
        if _armed_due(rec, now):
            return Decision.wait(sid, rec.armed_rule, rec.next_retry_at, "armed_deferred",
                                 audit=(_defer_schedule(rec, "busy", now),))
        if rec.matched_rule is not None:
            _reset_record(rec)            # it's working again → the prior incident resolved
        return Decision.skip(sid, "busy")
    if not pane.is_nudgeable:
        if _armed_due(rec, now):
            return Decision.wait(sid, rec.armed_rule, rec.next_retry_at, "armed_deferred",
                                 audit=(_defer_schedule(rec, f"state:{pane.visual_state}", now),))
        return Decision.skip(sid, f"state:{pane.visual_state or 'unknown'}")

    # The runner only supplies evidence text when something changed (cheap stat/state gate). No text =
    # nothing new happened since last look → don't re-read, don't re-act. An armed schedule that is
    # NOT yet due also parks here; the runner forces a read once it comes due.
    if tail is None:
        return Decision.skip(sid, "unchanged")

    # CURRENT SCREEN ONLY — trigger matching sees the last MATCH_WINDOW_LINES, never old scrollback.
    screen = safety.last_text_rows(tail, MATCH_WINDOW_LINES)

    # 1 — ALWAYS_BLOCKING: a hit STOPS, never sends. Checked BEFORE the armed schedule, because a
    # dangerous command on screen must be able to break even a standing promise.
    ab = matcher.first_text_match_ev(ruleset.always_blocking, screen)
    if ab is not None:
        hit, ev = ab
        cancel = _cancel_schedule(rec, f"always_blocking:{hit.name}")
        return Decision.stop(sid, "always_blocking", rule=hit.name, matched_text=screen[-200:],
                             evidence=ev, audit=(cancel,) if cancel else ())

    # 2 — THE ARMED SCHEDULE. A promise made off a parsed reset clock. It is honoured whether or not
    # the banner is still on screen, and — crucially — SCHEDULE BEATS FINGERPRINT: a re-armed
    # fingerprint (the screen changed, possibly because OUR OWN typed word echoed into it) never
    # permits a send before armed_send_at. The engine's own send is not new evidence.
    if rec.has_armed_schedule:
        if now < rec.armed_send_at:
            return Decision.wait(sid, rec.armed_rule, rec.armed_send_at, "armed_schedule")
        fired = _fire_armed(pane, tail, screen, rec, config, ruleset, now, prompt_checker)
        if fired is not None:
            return fired

    # GATE 0b — belt-and-suspenders human-prompt re-check on the TAIL itself (ARCHITECTURE §1). The
    # visual_state=="waiting" gate above can be stale or the snapshot built from the wrong source; a
    # y/N / menu prompt in the text is an ABSOLUTE no-send regardless of visual_state. It sits below
    # the armed block only because _fire_armed runs these SAME two checks itself (and DEFERS on them
    # rather than dropping the promise) — nothing can reach a send without passing them.
    # Both gates route through _prompt_gate: still an absolute NO-SEND, but a CLI that stacks a prompt
    # on top of its own limit banner (agy — see cli_quirks) may arm its reset clock on the way out.
    if prompt_checker is not None and prompt_checker(tail):
        return _prompt_gate(pane, "prompt_gate", screen, tail, rec, ruleset, now)
    # engine-local belt: catch interactive menus the injected checker may miss (e.g. antigravity's
    # "[1] Good  [2] Fine  [3] Bad" bracket menu) — NEVER type into a prompt, always-on / pure.
    if safety.looks_interactive(tail):
        return _prompt_gate(pane, "prompt_gate", screen, tail, rec, ruleset, now)
    # A CLI's OWN blocking panel is a prompt even when neither generic gate recognises its grammar:
    # kimi's cache-expired menu is worded options under a bare `›`, with no numbers, no y/N and no
    # "press enter to". STRUCTURE, PER CLI — the shape lives in cli_quirks, never as a token here.
    # Cursor position is NOT part of this test: a menu the engine may not press is still a menu it
    # must not type into.
    if cli_quirks.panel_on_screen(pane, screen):
        return _prompt_gate(pane, "cli_panel", screen, tail, rec, ruleset, now)

    # ANTI-RE-TRIGGER — we already acted on this exact screen; wait for genuinely new output.
    fp = fingerprint(screen)
    if rec.match_fingerprint is not None and fp == rec.match_fingerprint:
        return Decision.skip(sid, "stale_tail")

    # PACE FLOOR — the retry_schedule, not the screen, is the pacer. Survives every reset path.
    if rec.pace_until is not None and now < rec.pace_until:
        return Decision.wait(sid, rec.matched_rule or "", rec.pace_until, "paced")

    # 2/3 — LIMIT then ERROR text rules (first-hit, LIMIT precedence). KEYWORD-ONLY, CURRENT-SCREEN-ONLY:
    # the engine acts only on a keyword on the pane's current screen — no idle/delay trigger, and a
    # keyword in old scrollback (agent prose about "timeout"/"rate limit") does not count.
    found = (matcher.first_text_match_ev(ruleset.limits, screen)
             or matcher.first_text_match_ev(ruleset.errors, screen))
    hit, evidence = found if found is not None else (None, None)
    if hit is None:
        # a clean / no-rule tail means a prior incident RECOVERED — reset its retry state so a future
        # same-rule error sends fresh (else it stays poisoned as schedule_exhausted). recent_fires is
        # kept so loop protection still spans the recovery.
        if rec.matched_rule is not None:
            _reset_record(rec)
            return Decision.noop(sid, "recovered")
        return Decision.noop(sid, "no_rule")

    # native-CLI-retry: don't fight a client that is already retrying (current screen).
    if native_retry.detect(screen) or rec.incident_state == "native_retry_active":
        if rec.native_retry_first_seen_at is None:
            rec.native_retry_first_seen_at = now
        rec.incident_state = "native_retry_active"
        if native_retry.within_observation_window(rec.native_retry_first_seen_at, now):
            # schedule a re-read at window end so a FROZEN banner (no new output → no change signal)
            # still gets re-evaluated when the observation window expires, instead of sitting forever.
            rec.next_retry_at = (rec.native_retry_first_seen_at
                                 + native_retry.DEFAULT_OBSERVATION_MINUTES * 60.0)
            return Decision.watch(sid, "native_retry_active", rule=hit.name)
        rec.incident_state = "idle"       # window passed, still stuck → fall through and act

    # first detection of THIS rule → seed detection bookkeeping + the initial wait window.
    armed_event: tuple[dict, ...] = ()
    new_incident = rec.matched_rule != hit.name
    if new_incident:
        _reset_record(rec)
        rec.matched_rule = hit.name
        rec.first_detected_at = now
        rec.last_detected_at = now      # only stamped on a NEW incident — NOT per tick (no churn / LRU only)
        # RESUMING vs RESTARTING the ladder. If this is the same rule whose schedule is already
        # pacing the pane, the incident never really ended — the pane just bounced busy→idle, or the
        # banner blinked out and back. Keep its position on the ladder and let pace_until govern;
        # restarting at step 0 here is precisely what turned a 30s/2m/5m schedule into three sends in
        # three minutes on 2026-07-17. A genuinely different rule starts fresh.
        resuming = (rec.pace_rule == hit.name and rec.pace_until is not None)
        if resuming:
            # keep retry_count (our rung on the ladder) and let pace_until be the gate. If it has
            # ALREADY elapsed we fall straight through to the send path — pacing is a delay, not a
            # silent kill; a still-broken pane must still get the retry its schedule promised.
            rec.next_retry_at = rec.pace_until
            if now < rec.pace_until:
                return Decision.wait(sid, hit.name, rec.pace_until, "paced", evidence=evidence)
        else:
            rec.retry_count = 0
        # A resumed incident already has its wait window (pace_until); recomputing an INITIAL wait
        # here would push it back out by a full first-step every time the pane blinked.
        wait, must_stop, from_reset = ((None, False, False) if resuming
                                       else _initial_wait(hit, screen, now=now))
        if must_stop:
            return Decision.stop(sid, "manual_model_change", rule=hit.name,
                                 matched_text=screen[-200:], evidence=evidence)
        if from_reset and wait is not None:
            # A PARSED RESET CLOCK — make the durable promise. This is the requirement-3 path:
            # "resets 10:50pm Europe/Athens" ⇒ one keep-going at 10:53pm, kept even though the
            # banner scrolls away and every later screen fails to match.
            armed_event = (_arm_schedule(rec, hit, now + wait, now, evidence),)
            return Decision.wait(sid, hit.name, rec.armed_send_at, "armed_schedule",
                                 evidence=evidence, audit=armed_event)
        if not resuming:
            rec.next_retry_at = (now + wait) if wait else None

    # non-sending actions resolve here.
    if hit.action == "stop":
        return Decision.stop(sid, "rule_stop", rule=hit.name, matched_text=tail[-200:],
                             evidence=evidence)
    if hit.action in ("print_hint", "restart"):
        return Decision.noop(sid, f"action:{hit.action}")

    # sending actions: hard send-cap → exhaustion → rate cap → schedule due → safety → SEND.
    if scheduler.send_cap_reached(rec):
        return Decision.stop(sid, "send_cap", rule=hit.name, evidence=evidence)  # absolute ceiling
    if scheduler.is_exhausted(hit, rec):
        return Decision.stop(sid, "schedule_exhausted", rule=hit.name, evidence=evidence)
    if scheduler.loop_protection_tripped(rec, now):           # >= 3 sends in the last hour → stop
        return Decision.stop(sid, "loop_protection", rule=hit.name, evidence=evidence)
    if not scheduler.is_due(rec, now):
        return Decision.wait(sid, hit.name, rec.next_retry_at, evidence=evidence)

    # an empty/whitespace tail can't be safety-scanned (a recorder hiccup returns ""); never send
    # blind. Text rules can't reach here on an empty tail (they need a match), so this only guards
    # visual_state delay-guard sends on a blank screen.
    if not tail.strip():
        return Decision.skip(sid, "empty_tail")

    # the word boundary lives HERE: only ever an allowlisted word may be sent.
    if not config.word_is_allowed:
        return Decision.stop(sid, "word_not_allowlisted", rule=hit.name)

    blocked = safety.is_safe_to_send(ruleset, tail, window_lines=SAFETY_WINDOW_LINES)
    if blocked is not None:
        return Decision.stop(sid, f"safety_scan:{blocked}", rule=hit.name, matched_text=tail[-200:],
                             evidence=evidence)

    return Decision.send(sid, config.continue_word, hit.name, matched_text=tail[-200:],
                         evidence=evidence)


def tick_once(panes: Sequence[PaneSnapshot], tails: Mapping[str, Optional[str]],
              records: MutableMapping[str, PaneRecord], config: EngineConfig,
              ruleset: RuleSet, now: float,
              prompt_checker: Optional[Callable[[str], bool]] = None) -> list[Decision]:
    """Evaluate every watched pane (``panes`` is already the enabled+live+enrolled set). ``tails``
    holds a tail string for panes the runner read this tick, or None/absent for the ones it skipped.
    ``prompt_checker`` (the runner injects ``holo_terminal.is_prompt``) is the no-send prompt gate."""
    out: list[Decision] = []
    for pane in panes:
        rec = records.get(pane.pane_id)
        if rec is None:
            rec = PaneRecord(pane_id=pane.pane_id, command=pane.command)
            records[pane.pane_id] = rec
        tail = tails.get(pane.pane_id)
        out.append(evaluate_pane(pane, tail, rec, config, ruleset, now, prompt_checker))
    return out
