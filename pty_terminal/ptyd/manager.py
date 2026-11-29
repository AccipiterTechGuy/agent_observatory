"""
SessionManager — owns the live set of PtySessions, enforces the resource caps,
and periodically reaps exited children / prunes dead sessions.

Caps exist because the box has 0 swap (PLAN.md "Resource safety"): a runaway
spawn loop or unbounded buffers can OOM the machine. MAX_SESSIONS bounds count;
the per-session ring bounds memory; optional idle-kill bounds lifetime.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from collections import OrderedDict

from .session import PtySession, DEFAULT_RING_BYTES

MAX_SESSIONS = 16
PRUNE_INTERVAL = 2.0  # seconds between reap/prune sweeps
DEAD_RETAIN = 30.0  # keep an exited session listed this long (so UI can show exit)
#: How many client-requested closes GET /sessions keeps reporting after the row itself is gone.
#: A force DELETE drops the row at once, so without this list a reader that polls (the pane
#: recorder) cannot tell a closed pane from one that crashed. Count-bounded, not time-bounded:
#: an observatory restarted an hour later still finds the panes closed while it was down.
CLOSED_ON_REQUEST_KEEP = 512


class SessionLimitError(RuntimeError):
    pass


class SessionManager:
    def __init__(
        self,
        max_sessions: int = MAX_SESSIONS,
        ring_bytes: int = DEFAULT_RING_BYTES,
        idle_kill_seconds: float | None = None,
    ) -> None:
        self.max_sessions = max_sessions
        self.ring_bytes = ring_bytes
        self.idle_kill_seconds = idle_kill_seconds
        self._sessions: dict[str, PtySession] = {}
        self._dead_since: dict[str, float] = {}
        self._closed_on_request: "OrderedDict[str, float]" = OrderedDict()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._prune_task: asyncio.Task | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    # ---- counts / lookup -------------------------------------------------

    @property
    def live_count(self) -> int:
        return sum(1 for s in self._sessions.values() if s.alive)

    def get(self, sid: str) -> PtySession | None:
        return self._sessions.get(sid)

    def list(self) -> list[dict]:
        return [s.info() for s in self._sessions.values()]

    def closed_on_request(self) -> list[dict]:
        """The sessions a client asked to end, newest last: ``[{id, requested_at}]``."""
        return [{"id": sid, "requested_at": at} for sid, at in self._closed_on_request.items()]

    def _note_close_request(self, sess: PtySession) -> None:
        if sess.close_requested_at is None:
            sess.close_requested_at = time.time()
        self._closed_on_request[sess.id] = sess.close_requested_at
        self._closed_on_request.move_to_end(sess.id)
        while len(self._closed_on_request) > CLOSED_ON_REQUEST_KEEP:
            self._closed_on_request.popitem(last=False)

    # ---- spawn / kill ----------------------------------------------------

    def spawn(
        self,
        argv: list[str],
        cwd: str,
        env: dict[str, str] | None = None,
        cols: int = 80,
        rows: int = 24,
        label: str | None = None,
        transcript_path: str | None = None,
    ) -> PtySession:
        if self.live_count >= self.max_sessions:
            raise SessionLimitError(
                f"session cap reached ({self.max_sessions} live)"
            )
        if not argv:
            raise ValueError("argv is empty")
        cwd = cwd or os.getcwd()
        if not os.path.isdir(cwd):
            raise ValueError(f"cwd does not exist: {cwd}")

        sid = secrets.token_hex(6)
        sess = PtySession(
            sid, argv, cwd, env=env, cols=cols, rows=rows,
            ring_bytes=self.ring_bytes, label=label,
            transcript_path=transcript_path,
        )
        sess.start()
        if self._loop is not None:
            sess.attach_reader(self._loop)
        self._sessions[sid] = sess
        return sess

    def kill(self, sid: str, sig: int | None = None, *, close_request: bool = False) -> bool:
        """Signal a session. ``close_request`` marks it as ended by a client (the DELETE door)."""
        sess = self._sessions.get(sid)
        if sess is None:
            return False
        if close_request:
            self._note_close_request(sess)
        sess.kill(sig)
        return True

    def remove(self, sid: str, *, close_request: bool = False) -> bool:
        """Force-kill and drop a session from the table entirely.

        SIGKILL is prompt but not instantaneous for a multi-process child (a node/
        claude tree). Reaping ONCE right after the kill can race the exit and leave a
        ``<defunct>`` zombie — and if we've already dropped the session, the pruner
        never sees it again, so the zombie lingers until ptyd exits. So: reap with a
        brief retry, and only drop the session once the child is actually reaped; if it
        somehow isn't, keep it tracked so the pruner's sweep finishes the reap.
        """
        sess = self._sessions.get(sid)
        if sess is None:
            return False
        if close_request:
            self._note_close_request(sess)
        sess.kill(sess._pty.force_kill_signal)
        for _ in range(100):              # up to ~1s; a SIGKILL'd process dies in ms
            if sess.reap():
                break
            time.sleep(0.01)
        if sess.exit_code is not None:    # reaped -> safe to drop from the table now
            self._sessions.pop(sid, None)
            self._dead_since.pop(sid, None)
        # else: leave it tracked; _sweep() keeps reaping it and DEAD_RETAIN prunes it.
        return True

    # ---- background maintenance -----------------------------------------

    def start_pruner(self) -> None:
        if self._prune_task is None and self._loop is not None:
            self._prune_task = self._loop.create_task(self._prune_loop())

    async def _prune_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(PRUNE_INTERVAL)
                self._sweep()
        except asyncio.CancelledError:
            pass

    def _sweep(self) -> None:
        now = time.time()
        for sid, sess in list(self._sessions.items()):
            # Reap exited children (zombie prevention).
            if sess.alive:
                sess.reap()
            # Optional idle-kill.
            if (
                sess.alive
                and self.idle_kill_seconds is not None
                and (now - sess.last_activity) > self.idle_kill_seconds
            ):
                sess.kill()
            # Track / expire dead sessions.
            if not sess.alive:
                self._dead_since.setdefault(sid, now)
                if (now - self._dead_since[sid]) > DEAD_RETAIN:
                    self._sessions.pop(sid, None)
                    self._dead_since.pop(sid, None)

    def shutdown(self, kill_children: bool) -> None:
        """Stop the pruner. If kill_children, SIGTERM->SIGKILL every child."""
        if self._prune_task is not None:
            self._prune_task.cancel()
            self._prune_task = None
        if kill_children:
            for sess in self._sessions.values():
                sess.kill()
            time.sleep(0.2)
            for sess in self._sessions.values():
                sess.reap()
                if sess.alive:
                    sess.kill(sess._pty.force_kill_signal)
