"""The I/O shell: gather inputs → pure ``tick_once`` → execute decisions → persist. Two parts:

  * ``run_tick`` — one synchronous tick (all the impure work), dependency-injected so it unit-tests
    without ptyd/FastAPI and never imports ``app`` (the lifespan injects ``gather_panes``);
  * ``supervisor_loop`` — the async wrapper started in ``app._lifespan`` that sleeps ~interval and
    runs ``run_tick`` off the event loop via ``to_thread``, with a never-die guard.

The two-phase change gate is here: for each watched pane decide CHEAPLY (visual_state + size/mtime +
pending due) whether to do the expensive tail read at all — so a quiet fleet does almost no work and
the disk is written only when a record actually changes (dirty-flag).
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from . import (cli_quirks, enrollment, incidents, scheduler, settings, state_store,
               supervisor, watcher)
from .decisions import Verdict
from .models import EngineConfig, PaneRecord, PaneSnapshot, RuleSet
from .patterns import load_ruleset

log = logging.getLogger(__name__)

DEFAULT_INTERVAL_S = 12.0
MAX_RECORDS = 512


def _default_send(pane_id: str, word: str, allowed: Sequence[str], dry_run: bool) -> dict:
    from .sender import send_word
    return send_word(pane_id, word, allowed, dry_run=dry_run)


def _default_press_key(pane_id: str, key: str, dry_run: bool) -> dict:
    from .sender import press_key
    return press_key(pane_id, key, dry_run=dry_run)


def _default_is_prompt(tail: str) -> bool:
    """The no-send prompt gate — re-runs the observatory's pure is_prompt on the tail (lazy import so
    the engine package still loads without observatory present)."""
    try:
        from observatory import holo_terminal
        return bool(holo_terminal.is_prompt(tail))
    except Exception:  # noqa: BLE001
        return False


@dataclass
class Deps:
    """Everything ``run_tick`` touches the outside world through (injected → testable)."""
    gather_panes: Callable[[], Sequence[PaneSnapshot]]
    # The pane's evidence text. Defaults to the LIVE SCREEN (pyte-rendered terminal grid) with the
    # recorder's rolling tail as fallback — see watcher.read_evidence. The field keeps its old name so
    # existing injectors keep working.
    read_tail: Callable[[str], str] = watcher.read_evidence
    stat: Callable[[str], dict] = watcher.stat
    load_config: Callable[[], EngineConfig] = settings.load_config
    send: Callable[[str, str, Sequence[str], bool], dict] = _default_send
    # The narrow second write: ONE key, no text (clears a CLI's own limit panel — see cli_quirks).
    press_key: Callable[[str, str, bool], dict] = _default_press_key
    is_prompt: Callable[[str], bool] = _default_is_prompt
    now: Callable[[], float] = time.time


def _should_read(pane: PaneSnapshot, rec: Optional[PaneRecord], info: dict,
                 prev: Optional[dict], now: float) -> bool:
    """Cheap gate: read the tail only when something could have changed or an action is pending."""
    if rec is not None and rec.has_armed_schedule and now >= (rec.armed_send_at or 0.0):
        # An armed reset-schedule that has COME DUE must be evaluated even on a pane that is busy or
        # at a prompt — the supervisor DEFERS it there (keeping the promise) instead of dropping it.
        # Checked before the busy/asking gate for exactly that reason.
        return True
    if pane.dead or pane.is_busy:
        return False                                  # gated out before any read
    if pane.needs_human and not cli_quirks.may_arm_through_prompt(pane):
        # A pane waiting on a human is normally not even read. The exception is a CLI that stacks its
        # OWN prompt on its OWN limit banner (Claude's limit panel / Antigravity's survey): the pane
        # reads as ASKING precisely BECAUSE it is limited, so refusing to look is how the 2026-07-31
        # stall happened. Those CLIs fall through to the ordinary change gates below — so they are
        # still read only when the screen actually changed, not every tick. Reading is not typing.
        return False
    if rec is not None and rec.has_armed_schedule:
        return True                                   # an armed pane is re-checked while it waits
    if prev is None:
        return True                                   # first sight
    if prev.get("visual_state") != pane.visual_state:
        return True                                   # e.g. idle -> long_idle
    if prev.get("size") != info.get("size") or prev.get("mtime") != info.get("mtime"):
        return True                                   # new output on screen
    if rec is not None and rec.next_retry_at is not None and now >= rec.next_retry_at:
        return True                                   # a scheduled retry is due
    # NOTE: an active incident does NOT force a per-tick read — a waiting pane is re-read only when
    # its screen actually changes (size/mtime) or its scheduled retry comes due, so a long wait window
    # does no work and writes nothing (the recovery-to-busy case is caught cheaply by the state change).
    return False


def run_tick(deps: Deps, ruleset: RuleSet, records: dict[str, PaneRecord],
             ram: dict[str, dict]) -> list:
    """One tick. Mutates ``records`` (durable) + ``ram`` (volatile change-detection). Persists only if
    a durable record actually changed."""
    config = deps.load_config()
    if not config.enabled:
        ram.clear()
        return []
    panes = list(deps.gather_panes())
    watched = enrollment.watched_panes(panes, config)
    now = deps.now()

    tails: dict[str, Optional[str]] = {}
    for p in watched:
        rec = records.get(p.pane_id)
        info = deps.stat(p.pane_id)
        prev = ram.get(p.pane_id)
        tails[p.pane_id] = deps.read_tail(p.pane_id) if _should_read(p, rec, info, prev, now) else None
        ram[p.pane_id] = {"visual_state": p.visual_state,
                          "size": info.get("size"), "mtime": info.get("mtime")}

    before = {sid: records[sid].to_dict() for sid in tails if sid in records}
    decisions = supervisor.tick_once(watched, tails, records, config, ruleset, now, deps.is_prompt)

    for d in decisions:
        if d.is_send:
            res = deps.send(d.pane_id, d.word, config.allowed_words, config.dry_run)
            # advance on a well-formed send (res.ok) even in dry_run, so dry_run FAITHFULLY models
            # live cadence (fingerprint locks → one send per evidence) instead of re-emitting SEND
            # every due tick. A refused word / delivery failure (ok False) does NOT advance.
            if res.get("ok"):
                rule = ruleset.by_name(d.rule)
                rec = records[d.pane_id]
                if rule is not None:
                    scheduler.register_fire(rec, rule, now)
                rec.match_fingerprint = supervisor.screen_fingerprint(tails.get(d.pane_id) or "")
            elif res.get("reason") == "not_delivered" and d.pane_id in records:
                # The word was typed but NOT DELIVERED (card 2026-11-28): it does not advance (no
                # rung spent, no fire registered), and the evidence is locked so the same screen
                # never gets the word typed a second time — it re-arms when the screen changes.
                records[d.pane_id].match_fingerprint = supervisor.screen_fingerprint(
                    tails.get(d.pane_id) or "")
            incidents.append(d, now=now, extra={"send_result": res})
        elif d.is_key:
            res = deps.press_key(d.pane_id, d.key, config.dry_run)
            if res.get("ok"):
                # ONE press per screen. Fingerprinted like a send so a panel that refuses to clear
                # surfaces as a stuck pane instead of a pane being held down on Enter. Deliberately
                # NOT register_fire: a keypress spends no rung of the retry ladder and consumes no
                # send budget — the keep-going word itself has not been typed yet.
                records[d.pane_id].dismissed_fingerprint = supervisor.screen_fingerprint(
                    tails.get(d.pane_id) or "")
            incidents.append(d, now=now, extra={"key_result": res})
        else:
            if d.verdict is Verdict.STOP and d.pane_id in records:
                # quiesce a STOPped pane: lock the fingerprint + clear any due wait so it is NOT
                # re-read / re-STOPped / re-logged every tick on the same evidence (it re-arms only
                # when the screen changes or the pane goes busy → reset).
                rec = records[d.pane_id]
                rec.match_fingerprint = supervisor.screen_fingerprint(tails.get(d.pane_id) or "")
                if not rec.has_armed_schedule:
                    # never quiesce away a standing reset promise — a STOP that must break it has
                    # already cancelled it explicitly (with an audited reason).
                    rec.next_retry_at = None
            incidents.append(d, now=now)   # logs only SEND/STOP; WAIT/WATCH/SKIP/NOOP are dropped

    # prune the volatile baseline + cap durable records (absence debounce by keeping live ids).
    live = {p.pane_id for p in panes}
    for sid in list(ram):
        if sid not in {p.pane_id for p in watched}:
            ram.pop(sid, None)
    if len(records) > MAX_RECORDS:
        for sid in sorted(records, key=lambda s: records[s].last_detected_at or 0.0)[:len(records) - MAX_RECORDS]:
            if sid not in live:
                records.pop(sid, None)

    after = {sid: records[sid].to_dict() for sid in tails if sid in records}
    if before != after or any(d.is_send for d in decisions):
        state_store.save(records)
    return decisions


class RulesetHolder:
    """The live ruleset, RELOADED when the rule files change — no observatory restart needed.

    The supervisor used to load the ruleset once at start and hold it for the process lifetime, so an
    operator edit in the Settings rules editor (or in the .md files directly) did nothing until the
    app was restarted. The signature covers both the API revision counter and the files' mtime/size,
    so either path takes effect on the next tick.
    """

    def __init__(self) -> None:
        self._ruleset: Optional[RuleSet] = None
        self._signature = None

    def current(self) -> RuleSet:
        try:
            from .rules_editor import rules_signature
            signature = rules_signature()
        except Exception:  # noqa: BLE001 — never let a stat failure stop the engine
            signature = None
        if self._ruleset is None or signature is None or signature != self._signature:
            self._ruleset = load_ruleset()
            self._signature = signature
            log.info("loop_engine: ruleset loaded (%d rules)", self._ruleset.total)
        return self._ruleset


async def supervisor_loop(gather_panes: Callable[[], Sequence[PaneSnapshot]], *,
                          interval: float = DEFAULT_INTERVAL_S,
                          deps: Optional[Deps] = None) -> None:
    """Async tick loop for ``app._lifespan``. Never dies on a tick error (logs + continues)."""
    deps = deps or Deps(gather_panes=gather_panes)
    rules = RulesetHolder()
    records = state_store.load()
    ram: dict[str, dict] = {}
    log.info("loop_engine: supervisor started (interval=%.0fs, rules=%d)",
             interval, rules.current().total)
    while True:
        try:
            await asyncio.sleep(interval)
            await asyncio.to_thread(run_tick, deps, rules.current(), records, ram)
        except asyncio.CancelledError:
            log.info("loop_engine: supervisor stopped")
            raise
        except Exception:  # noqa: BLE001 — one bad tick must not kill the loop
            log.exception("loop_engine: tick failed (continuing)")
