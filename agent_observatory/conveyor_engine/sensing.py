"""sensing.py — read-only turn/verdict/join detection over ptyd + the run log (COPY-adapt).

The conveyor loop advances a turn only on the AND rule the crew engine proved: a pane must
have SETTLED to IDLE **and** the acting role must have posted a NEW ``log.md`` entry (or a
verdict) past the turn's grant point. A frozen screen never advances; a log entry the agent
actually wrote is the definitive "turn done" signal (opencode/codex animations keep the pane
tail moving forever, so a pure idle heuristic would stall).

⚖ SEPARATION CONTRACT: this module never imports ``crew``. It reads only allowed shared
surfaces: ``observatory.holo_terminal`` (the per-run PaneState idle heuristic) and
``observatory.log_readers`` (the ONE shared log.md reader set), plus the train's own ``runs``
module for the run dir's ``log.md``. No pane is WRITTEN here — sensing is read-only; the loop
owns every send. The log.md readers USED to be a self-labelled "COPY of the crew log readers"
that had drifted at the token layer; B1 moved that one set into ``observatory.log_readers`` and
re-exports it here (the imports just below), so ``conveyor_engine.sensing.<reader>`` still
resolves and the two engines can never drift again. The per-run sensor CLASSES below
(:class:`ProcActivity`, :class:`IdleTimer`, :class:`ConveyorSensor`) stay engine-local by design
— each departure owns its own PaneState, exactly as a crew does.
"""
from __future__ import annotations

from typing import Optional

from observatory import config, holo_terminal, transcript

# B1: the log.md reader BODIES that used to be COPY-pasted at the bottom of this module now live
# in the ONE shared home, observatory.log_readers, and are re-exported here so every
# `conveyor_engine.sensing.<reader>` call site (loop.py, transitions, tests) keeps working
# unchanged. This is the death of the self-labelled COPY — one set of crew/train log readers,
# drift impossible.
from observatory.log_readers import (  # noqa: F401 (re-export facade)
    newest_entry_index,
    newest_verdict_after,
    newest_entry_after,
    entries_after,
    newest_done_after,
    is_done_entry,
    join_status,
    is_blocker_entry,
    scan_blocker_entry,
    scan_blocker,
    parse_adjudication,
    hold_target,
    hold_question,
    scan_adjudication,
    is_operator_ruling,
    operator_rulings_after,
    is_operator_question,
    operator_question_text,
    scan_operator_question,
    scan_coder_switch,
)


class ProcActivity:
    """The pane's PROCESS TREE as a liveness signal — the one the screen cannot fake.

    THE DEFECT (live, run 2026-07-13_0002): the coder ran the full observatory suite (1933 tests,
    ~15 min) inside ONE Bash tool call. The claude CLI renders a running-tool box that does not
    animate, so the pane tail was BYTE-IDENTICAL for the whole run: PaneState said IDLE and the
    tail-change window (:data:`loop._TAIL_LIVENESS_S`) saw nothing. Both screen signals agreed the
    pane was dead while it was working hardest, the idle timeout fired at 04:06, and the coder's
    work — DONE at 04:27, all goals met — had to be hand-rescued off the run branch (3rd time).

    THE SIGNAL: ptyd knows each session's shell pid, and a working agent's tool (pytest, a build, a
    git push) is a DESCENDANT of it burning CPU. Sampling the tree's cumulative CPU ticks between
    two polls gives a rate in CPU-cores that no static screen can suppress. Measured live on the
    running panes: an IDLE claude pane peaks at 0.013 cores; a working one 0.128-0.170; a test suite
    saturates a core. :data:`config.CREW_PROC_BUSY_CORES` (0.05) is the threshold between them.

    WHY CPU AND NOT PROCESS CHURN: "a descendant appeared/vanished" was the other candidate, but a
    CLI with a periodic statusline/hook child would then look busy FOREVER and a dead pane would
    never time out — the one property we must not break. (The live idle panes showed zero churn over
    30 polls, so churn would have worked *today*; CPU is the signal that stays safe if a CLI ever
    starts spawning hook children.) The cost of CPU-only is honest: work that burns no CPU (a pane
    blocked on a slow download) still reads as quiet — exactly today's behavior, no regression.

    Read-only and ptyd-free: the tree walk is :func:`observatory.transcript._descendants` (one
    ``/proc`` scan on Linux, psutil on macOS/Windows — the reader the Conversation view uses) — it never touches the daemon, so
    this signal adds ZERO ptyd polling. State is per-pid (the previous sample), like PaneState's
    per-pane tail hash. Any unreadable pid degrades to "no signal" (``None``) — never a crash.
    """

    def __init__(self, min_cores: Optional[float] = None) -> None:
        self.min_cores = config.CREW_PROC_BUSY_CORES if min_cores is None else min_cores
        self._last: dict[int, tuple] = {}      # pid -> (ts, cpu_seconds, n_procs)
        self._note: dict[int, str] = {}        # pid -> human detail for the run log

    @staticmethod
    def _cpu_seconds(pid: int) -> Optional[float]:
        """``utime + stime`` of one pid in seconds, or None if it is gone/unreadable. Read
        through the platform sensor: ``/proc/<pid>/stat`` on Linux, psutil elsewhere."""
        return transcript._proc_cpu_seconds(pid)  # noqa: SLF001 — same codebase, read-only reader

    def _sample(self, root: int) -> Optional[tuple]:
        """(cpu_seconds, n_procs) for ``root``'s whole tree — None once the root is gone."""
        if self._cpu_seconds(root) is None:
            return None                        # the pane's own process is dead → no tree, no work
        secs, n = 0.0, 0
        for pid in [root] + transcript._descendants(root):  # noqa: SLF001 — one tree scan
            t = self._cpu_seconds(pid)
            if t is not None:                  # a child that exited mid-scan just drops out
                secs += t
                n += 1
        return (secs, n)

    def busy(self, pid: Optional[int], now: float) -> Optional[bool]:
        """Is ``pid``'s process tree WORKING right now? ``None`` = no reading yet / unreadable.

        The FIRST call for a pid only baselines (CPU ticks are cumulative — a rate needs two
        samples), so it returns ``None``: the caller must treat that as "no signal" and fall back to
        the screen signals, exactly as a driver with no ``pane_busy`` seam does. Every later call
        returns ``True`` iff the tree burned >= :attr:`min_cores` CPU-cores since the previous
        sample. A DEAD root (process gone) returns ``False``, not ``None`` — a dead pane must still
        die on schedule."""
        if pid is None:
            return None
        s = self._sample(pid)
        prev = self._last.get(pid)
        if s is None:                          # root gone → definitively not working
            self._last.pop(pid, None)
            self._note[pid] = "process gone"
            return False
        secs, n = s
        self._last[pid] = (now, secs, n)
        if prev is None:
            return None                        # baseline only — no rate yet
        dt = now - prev[0]
        if dt <= 0:                            # clock did not advance → no meaningful rate
            return None
        cores = (secs - prev[1]) / dt
        self._note[pid] = f"{cores:.2f} cores across {n} proc{'s' if n != 1 else ''}"
        return cores >= self.min_cores

    def note(self, pid: Optional[int]) -> str:
        """The last reading in words (``'0.97 cores across 6 procs'``) — for the run-log evidence."""
        return self._note.get(pid, "") if pid is not None else ""


class IdleTimer:
    """An IDLE-based turn timer (COPY of ``crew.sensing.IdleTimer``, unchanged semantics).

    A turn must not be killed while the agent is still *working*. The deadline RESETS on every
    poll where the pane is active (``mark(now, active=True)``); the turn only expires after
    ``idle_s`` of continuous *inactivity* (pane settled to IDLE, no progress), or a generous
    ``hard_s`` wall-clock backstop against a genuine runaway. Callers pass ``active=not done``,
    where ``done`` is :meth:`ConveyorSensor.is_done_with_turn`'s settled-idle flag.
    """

    def __init__(self, now: float, *, idle_s: float, hard_s: float) -> None:
        self.start = now
        self.last_active = now
        self.idle_s = idle_s
        self.hard_s = hard_s

    def mark(self, now: float, *, active: bool) -> None:
        if active:
            self.last_active = now

    def expired(self, now: float) -> Optional[str]:
        """None while alive; 'hard' if the backstop tripped; 'idle' on inactivity timeout."""
        if now - self.start >= self.hard_s:
            return "hard"
        if now - self.last_active >= self.idle_s:
            return "idle"
        return None


class ConveyorSensor:
    """Per-run idle sensor. Wraps its OWN ``holo_terminal.PaneState`` (COPY of ``CrewSensor``).

    Owning a private PaneState (never the board singleton) avoids racing the unlocked board
    dict — one departure senses its three panes in isolation, exactly as a crew does.
    """

    def __init__(self) -> None:
        self._panes = holo_terminal.PaneState()

    def pane_state(self, pane_id: str, now: float) -> str:
        """'PROCESSING' | 'ASKING' | 'IDLE' | 'WAITING' for a pane (blocking capture)."""
        return self._panes.update(pane_id, now)

    def status_busy(self, pane_id: str) -> Optional[str]:
        """This pane's CLI-STATUS busy token, or None — the third liveness signal (COPY of
        ``CrewSensor.status_busy``). See :func:`holo_terminal.status_busy_token` for the
        MOVEMENT vs PRESENCE contract."""
        return holo_terminal.status_busy_token(pane_id)

    def is_done_with_turn(self, pane_id: str, now: float, *,
                          settle_s: Optional[float] = None) -> tuple:
        """(done, state). Done iff IDLE has been held continuously >= settle_s.

        PROCESSING/ASKING => not done (ASKING also means the operator must answer). Mirrors
        the crew contract so the same IdleTimer/loop logic drives both engines.
        """
        settle = config.CREW_TURN_SETTLE_S if settle_s is None else settle_s
        state = self._panes.update(pane_id, now)
        if state in ("PROCESSING", "ASKING"):
            return (False, state)
        if state == "IDLE":
            since = self._panes.state_since(pane_id)
            if since is not None and (now - since) >= settle:
                return (True, state)
        return (False, state)
