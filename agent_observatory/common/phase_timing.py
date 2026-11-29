"""Cheap per-phase timing for the observatory's hot passes (capacity card 2026-11-20_0001).

The research behind the capacity cards could not take a live stack sample, so it asked for timing
logs around the work that scales with the pane count: the ``/api/terminals`` build, the poller's
history pass, the chat-history archive sweep and each phase of a pane close. This module is that
instrument, and nothing more: it only measures and logs.

Usage — one clock per pass, a lap mark after each phase::

    clock = phase_timing.PassClock("history_pass")
    ...list the panes...
    clock.mark("list")
    ...capture each pane...
    clock.mark("capture")
    clock.finish(panes=12, captured=3)

WHAT IS LOGGED, at INFO on the ``agent_observatory.timing`` logger:

* a pass slower than ``SLOW_S`` (1 s): one line with its total and every phase, immediately;
* a pass started with ``always=True`` (a pane close — rare and operator-driven): one line, always;
* every other pass is folded into a per-name summary that is written once a minute while that
  pass runs (count, mean and max total, mean per phase).

A per-pass line for every fast build would add ~10 MB a day to ``obs.log`` while a page is open;
the summary keeps the steady-state numbers and the slow line keeps the incidents.

Single values that are not passes — an executor's queue wait, the event-loop lag, an admission
turn-away (capacity card 2) — go through :func:`note`: the same per-minute summary, and a SLOW line
rate-limited per name.

Cost: two ``time.perf_counter()`` calls per mark and a dict update per pass. Thread-safe.
"""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("agent_observatory.timing")

SLOW_S = 1.0
SUMMARY_EVERY_S = 60.0

_LOCK = threading.Lock()
_STATS: dict = {}      # name -> {"n", "total", "max", "phases": {phase: seconds}, "since"}


def _fmt_phases(phases) -> str:
    return " ".join(f"{name}={secs:.3f}s" for name, secs in phases)


def _fmt_fields(fields: dict) -> str:
    return " ".join(f"{k}={v}" for k, v in fields.items())


class PassClock:
    """Lap timer for one pass. ``mark(phase)`` closes the phase that has just run."""

    __slots__ = ("name", "always", "_t0", "_last", "_phases")

    def __init__(self, name: str, *, always: bool = False):
        self.name = name
        self.always = always
        self._t0 = self._last = time.perf_counter()
        self._phases: list = []

    def mark(self, phase: str) -> None:
        now = time.perf_counter()
        self._phases.append((phase, now - self._last))
        self._last = now

    def finish(self, **fields) -> float:
        """Close the pass, log it as described above, and return its total seconds."""
        total = time.perf_counter() - self._t0
        try:
            _record(self.name, total, self._phases, fields, always=self.always)
        except Exception:  # noqa: BLE001 — an instrument must never break the pass it measures
            pass
        return total


def _record(name: str, total: float, phases: list, fields: dict, *, always: bool,
            quiet: bool = False) -> None:
    if not quiet and (always or total >= SLOW_S):
        log.info("timing %s%s total=%.3fs %s%s", name, "" if always else " SLOW", total,
                 _fmt_phases(phases), (" " + _fmt_fields(fields)) if fields else "")
    now = time.monotonic()
    summary = None
    with _LOCK:
        st = _STATS.get(name)
        if st is None:
            st = _STATS[name] = {"n": 0, "total": 0.0, "max": 0.0, "phases": {}, "since": now}
        st["n"] += 1
        st["total"] += total
        st["max"] = max(st["max"], total)
        for phase, secs in phases:
            st["phases"][phase] = st["phases"].get(phase, 0.0) + secs
        if now - st["since"] >= SUMMARY_EVERY_S:
            n = st["n"]
            summary = (n, st["total"] / n, st["max"], now - st["since"],
                       [(p, s / n) for p, s in st["phases"].items()])
            _STATS[name] = {"n": 0, "total": 0.0, "max": 0.0, "phases": {}, "since": now}
    if summary is not None:
        n, mean, peak, window, mean_phases = summary
        log.info("timing %s summary: %d passes in %.0fs, mean=%.3fs max=%.3fs | mean %s%s",
                 name, n, window, mean, peak, _fmt_phases(mean_phases),
                 (" | last " + _fmt_fields(fields)) if fields else "")


#: A ``note`` line for the same name is written at most this often (seconds); the per-minute
#: summary still counts every observation. Under a 50-pane burst a per-task line would flood the log.
NOTE_LINE_EVERY_S = 10.0
_NOTE_LAST_LINE: dict = {}      # name -> monotonic time of its last note line


def note(name: str, seconds: float, *, line: bool = False, slow_s: float | None = None,
         **fields) -> None:
    """Record ONE measured value (no phases) — a queue wait, an event-loop lag, an admission turn-
    away (capacity card 2). It joins ``name``'s per-minute summary like a pass would; a value of at
    least ``slow_s`` (default ``SLOW_S``; or ``line=True``) also logs a line, at most once per
    ``NOTE_LINE_EVERY_S`` per name, carrying how many were held back since the last one. Never
    raises."""
    try:
        seconds = float(seconds)
        slow = SLOW_S if slow_s is None else float(slow_s)
        now = time.monotonic()
        emit = False
        with _LOCK:
            st = _NOTE_LAST_LINE.get(name)
            if line or seconds >= slow:
                if st is None or now - st[0] >= NOTE_LINE_EVERY_S:
                    emit, held = True, (st[1] if st else 0)
                    _NOTE_LAST_LINE[name] = (now, 0)
                else:
                    _NOTE_LAST_LINE[name] = (st[0], st[1] + 1)
        if emit:
            log.info("timing %s%s value=%.3fs%s%s", name, " SLOW" if seconds >= slow else "",
                     seconds, (" " + _fmt_fields(fields)) if fields else "",
                     f" (+{held} more since the last line)" if held else "")
        _record(name, seconds, [], fields, always=False, quiet=True)
    except Exception:  # noqa: BLE001 — an instrument must never break what it measures
        pass


def reset() -> None:
    """Forget every pending summary (tests)."""
    with _LOCK:
        _STATS.clear()
        _NOTE_LAST_LINE.clear()
