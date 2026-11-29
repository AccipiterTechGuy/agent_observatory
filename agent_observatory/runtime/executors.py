"""Separate executors, per-endpoint admission and event-loop timing (capacity card 2).

THE PROBLEM (synthesis row 4, train run 2026-11-21_0001). Every blocking call in the observatory
went through ``asyncio.to_thread``, i.e. ONE default pool of min(32, cpus + 4) = 32 threads. A
verified send holds its thread 1.2-5 s in settle/verify sleeps, a close holds one through the
ledger drain and the kill, and the poller and archiver passes hold one each. Fifty sends at once
took every thread, so page reads — the Terminal tab, Current Live Sessions, the Crew page — queued
behind sleeping sends until the browser gave up. A bigger shared pool does not fix that: the reads
would still queue behind whatever burst arrived first.

THE LANES. Three executors, each sized for its own work, none able to starve another:

* ``SENDS`` — pane-mutating requests: send, close, bulk close, stop, spawn, and the crew engine's
  sends and closes. Mostly sleeping (settle/verify waits), so it is wide (``OBSERVATORY_SEND_WORKERS``,
  default 64): fifty concurrent sends overlap instead of queueing, and a sleeping thread costs no
  GIL. Order between sends to ONE pane is unchanged — the routes' own locks and the ordered outcome
  chain (``api/pane_actions.py``) decide it, never the pool.
* ``BACKGROUND`` — the poller's passes, the chat-history archive sweep and reply catch-ups
  (``runtime/loops.py``). They run one after another on their own loops, so a few threads suffice
  (``OBSERVATORY_BACKGROUND_WORKERS``, default 4).
* reads — everything else (page data, settings, the train/crew routes, the engines' long ticks) stays
  on the loop's DEFAULT executor, which :func:`install` replaces with a same-sized timed pool so
  its queue wait is measured too.

ADMISSION (:class:`Admission`). A hot per-pane read route takes a slot before it starts work. With
all slots busy it does not queue more work behind the slow ones: it answers with that key's
last-good body (``X-Observatory-Stale: 1``) when one is younger than ``stale_s``, else 503 with
``Retry-After: 1``. The pages already keep their last view on a failed poll. Under normal load no
route ever reaches its bound, so nothing a page shows changes.

TIMING (``common/phase_timing``, the capacity cards' instrument): every task's QUEUE WAIT per lane
(``queue_wait_<lane>``), the EVENT-LOOP LAG (``event_loop_lag``: how late a 0.5 s sleep wakes) and
admission rejections, as per-minute summaries plus a rate-limited SLOW line — the numbers the
operator's 50-pane capacity test reads from ``obs.log``.

This module never writes a file.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from common import phase_timing

log = logging.getLogger("agent_observatory")


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(os.environ.get(name, "") or default)
    except ValueError:
        value = default
    return max(lo, min(hi, value))


class TimedExecutor(ThreadPoolExecutor):
    """A ThreadPoolExecutor that records each task's queue wait (submit -> a worker starts it)."""

    def __init__(self, lane: str, max_workers: int):
        super().__init__(max_workers=max_workers, thread_name_prefix=f"obs-{lane}")
        self.lane = lane
        self.workers = max_workers
        self._depth = 0
        self._depth_lock = threading.Lock()

    def submit(self, fn, /, *args, **kwargs):
        submitted = time.perf_counter()
        with self._depth_lock:
            self._depth += 1
            depth = self._depth

        def timed():
            wait = time.perf_counter() - submitted
            try:
                phase_timing.note(f"queue_wait_{self.lane}", wait, depth=depth,
                                  workers=self.workers)
            except Exception:  # noqa: BLE001 — an instrument never breaks the task
                pass
            return fn(*args, **kwargs)

        def leave(_future):
            with self._depth_lock:
                self._depth -= 1

        try:
            future = super().submit(timed)
        except BaseException:
            leave(None)
            raise
        # Done = ran, raised OR was cancelled while still queued: the depth counts every one of
        # them out exactly once (a decrement inside the task body missed cancelled tasks).
        future.add_done_callback(leave)
        return future

    def depth(self) -> int:
        """Tasks submitted and not yet finished (queued + running)."""
        with self._depth_lock:
            return self._depth


SENDS = TimedExecutor("sends", _env_int("OBSERVATORY_SEND_WORKERS", 64, 4, 256))
BACKGROUND = TimedExecutor("background", _env_int("OBSERVATORY_BACKGROUND_WORKERS", 4, 2, 32))
READS_WORKERS = _env_int("OBSERVATORY_READ_WORKERS", min(32, (os.cpu_count() or 1) + 4), 4, 128)


async def _run_on(executor: ThreadPoolExecutor, fn, *args, **kwargs):
    """``asyncio.to_thread`` on a chosen executor (same contextvars copy as ``to_thread``)."""
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    call = functools.partial(ctx.run, fn, *args, **kwargs)
    return await loop.run_in_executor(executor, call)


async def run_send(fn, *args, **kwargs):
    """Run a pane-mutating blocking call (send, close, stop, spawn) on the SENDS lane."""
    return await _run_on(SENDS, fn, *args, **kwargs)


async def run_background(fn, *args, **kwargs):
    """Run a background pass (poller, archiver, catch-up) on the BACKGROUND lane."""
    return await _run_on(BACKGROUND, fn, *args, **kwargs)


# ------------------------------------------------------------------ install / event-loop lag

LAG_INTERVAL_S = 0.5
_monitors: dict = {}            # loop -> lag monitor task


async def _lag_monitor() -> None:
    """How late a ``LAG_INTERVAL_S`` sleep wakes up = how long the event loop was blocked."""
    loop = asyncio.get_running_loop()
    while True:
        started = loop.time()
        await asyncio.sleep(LAG_INTERVAL_S)
        lag = max(0.0, loop.time() - started - LAG_INTERVAL_S)
        phase_timing.note("event_loop_lag", lag)


def install(loop=None) -> None:
    """At startup: give ``loop`` a timed default (reads) executor and start the lag monitor.

    A fresh reads pool per loop: ``asyncio.run`` shuts its loop's default executor down on exit,
    so a module-level one would be dead for the next loop (tests run many)."""
    loop = loop or asyncio.get_running_loop()
    loop.set_default_executor(TimedExecutor("reads", READS_WORKERS))
    task = _monitors.get(loop)
    if task is None or task.done():
        _monitors[loop] = loop.create_task(_lag_monitor())


async def uninstall(loop=None) -> None:
    """At shutdown: stop the lag monitor (the default executor is the loop's to shut down)."""
    loop = loop or asyncio.get_running_loop()
    task = _monitors.pop(loop, None)
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass


# ------------------------------------------------------------------ admission

class Admission:
    """At most ``limit`` concurrent requests of one route; beyond that, last-good or 503.

    ``try_enter`` / ``leave`` bracket the route's work. ``remember(key, body)`` keeps the newest
    successful body per key (bounded); ``overloaded(key)`` is the answer for a request that found
    every slot busy. Single event loop, so the counters need no lock."""

    def __init__(self, name: str, limit: int, *, stale_s: float = 30.0, keep: int = 64):
        self.name = name
        self.limit = max(1, int(limit))
        self.stale_s = float(stale_s)
        self.keep = max(1, int(keep))
        self.inflight = 0
        self._last: dict = {}           # key -> (monotonic, body bytes, media type, status)

    def try_enter(self) -> bool:
        if self.inflight >= self.limit:
            return False
        self.inflight += 1
        return True

    def leave(self) -> None:
        self.inflight = max(0, self.inflight - 1)

    def remember(self, key, body: bytes, media_type: str = "application/json",
                 status: int = 200) -> None:
        if status != 200 or body is None:
            return
        self._last.pop(key, None)
        self._last[key] = (time.monotonic(), body, media_type, status)
        while len(self._last) > self.keep:
            self._last.pop(next(iter(self._last)))

    def overloaded(self, key):
        """The response for a request turned away: the key's recent last-good body, else 503."""
        from fastapi.responses import JSONResponse, Response
        hit = self._last.get(key)
        stale = hit is not None and time.monotonic() - hit[0] <= self.stale_s
        phase_timing.note(f"admission_{self.name}", 0.0, served="last_good" if stale else "503",
                          limit=self.limit)
        if stale:
            return Response(content=hit[1], media_type=hit[2], status_code=hit[3],
                            headers={"X-Observatory-Stale": "1",
                                     "Cache-Control": "no-store"})
        return JSONResponse({"ok": False, "error": "busy", "overloaded": self.name},
                            status_code=503, headers={"Retry-After": "1",
                                                      "Cache-Control": "no-store"})

    def reset(self) -> None:
        """Forget slots and bodies (tests)."""
        self.inflight = 0
        self._last.clear()


def admitted(admission: Admission, key_fields=(), *, last_good: bool = True):
    """Decorator for an ``async def`` route returning a Response: admission + last-good memory.

    The last-good slot is named by the route's ``key_fields`` arguments (defaults applied, so a
    direct call and an HTTP call with the same values share it). ``last_good=False`` for routes
    whose stale answer could mislead an action (a reply a voice head speaks, a menu a click
    answers): a turned-away request there is always a 503."""
    import inspect

    def wrap(route):
        sig = inspect.signature(route)

        @functools.wraps(route)
        async def inner(*args, **kwargs):
            try:
                bound = sig.bind_partial(*args, **kwargs)
                bound.apply_defaults()
                key = tuple(bound.arguments.get(name) for name in key_fields)
            except TypeError:
                key = None
            if not admission.try_enter():
                return admission.overloaded(key if last_good else object())
            try:
                response = await route(*args, **kwargs)
            finally:
                admission.leave()
            if last_good and key is not None:
                try:
                    body = getattr(response, "body", None)
                    if isinstance(body, (bytes, bytearray)):
                        admission.remember(key, bytes(body),
                                           getattr(response, "media_type", None)
                                           or "application/json",
                                           getattr(response, "status_code", 200))
                except Exception:  # noqa: BLE001 — remembering is best-effort
                    pass
            return response
        return inner
    return wrap


#: Concurrent requests per hot read route before it serves last-good / 503. The reads executor has
#: ~32 threads; a bound of 8 per route keeps any one page's burst from taking all of them.
READ_ROUTE_LIMIT = _env_int("OBSERVATORY_READ_ROUTE_LIMIT", 8, 1, 128)
ADMISSIONS: dict = {}


def admission(name: str, limit: int | None = None) -> Admission:
    """The named route's :class:`Admission` (one per route, created on first use)."""
    adm = ADMISSIONS.get(name)
    if adm is None:
        adm = ADMISSIONS[name] = Admission(name, READ_ROUTE_LIMIT if limit is None else limit)
    return adm
